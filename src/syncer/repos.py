from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from enum import auto
from functools import cache
from functools import cached_property
from itertools import batched
from pathlib import Path

# Ceiling on a single git invocation. Generous enough for a fetch over a VPN; the point is that
# a wedged call eventually reports instead of holding a worker thread forever.
GIT_TIMEOUT_SECONDS = 120
# Cloning a large repo legitimately takes minutes, and it happens once per repo. A multiple of
# the configured timeout rather than a constant, so raising git_timeout_seconds for a slow network
# raises the clone ceiling too — which is what config.toml and the README always claimed.
CLONE_TIMEOUT_MULTIPLIER = 5
# Where clone_into_existing builds a repo's git dir, inside the directory it adopts, until the
# checkout has succeeded. Inside rather than beside it, so the closing rename onto `.git` stays on
# one filesystem and is a single step.
ADOPT_STAGE = '.syncer-adopt.git'
# Exit code for a timeout, matching the shell's convention for a command killed by `timeout`.
TIMEOUT_RETURNCODE = 124
# Exit code for a call syncer itself killed, matching the shell's convention for SIGINT. Recorded
# like any other failure, because to the caller that is what it is: a fetch that did not happen
# leaves every branch state below it measured against refs nobody refreshed. Its stderr matches no
# diagnosis, so it can never be mistaken for a fact about the remote.
ABORTED_RETURNCODE = 130
# A fetch with these touches no tag, so no tag can fail it. `--no-prune-tags` drops the tag refspec
# `fetch.pruneTags` adds, which is the one that refuses a tag origin moved; `--no-tags` drops
# auto-follow and tagOpt.
BRANCHES_ONLY = ('--no-tags', '--no-prune-tags')
# git's line for a tag it refused to overwrite: ` ! [rejected]   v1   -> v1  (would clobber existing tag)`.
MOVED_TAG = re.compile(r'^\s*!\s+\[rejected\]\s+(\S+)\s+->\s+\S+\s+\(would clobber existing tag\)', re.MULTILINE)

# The first git with `merge-tree --write-tree`, which merge_push builds its merge with.
MIN_GIT_VERSION = (2, 38)
# The first git with `remote.<name>.followRemoteHEAD`. An older one ignores the setting silently.
FOLLOW_REMOTE_HEAD_VERSION = (2, 48)
GIT_VERSION = re.compile(r'git version (\d+)\.(\d+)')

# Repos named in one GraphQL query, so a large registry stays well inside GitHub's query limits.
FORK_QUERY_SIZE = 100


def parse_git_version(text: str) -> tuple[int, int] | None:
    """The major and minor version in `git --version`'s output, vendor suffixes and all."""
    match = GIT_VERSION.search(text)
    return (int(match[1]), int(match[2])) if match else None


@dataclass(frozen=True, slots=True)
class GitFailure:
    """A git call that failed, kept so the reason can reach the user.

    Every accessor below returns one of these rather than a benign-looking value ([] branches,
    (0,0) counts, a clean tree), because a repo whose fetch died would otherwise report `synced`.
    """

    argv: tuple[str, ...]
    returncode: int
    stderr: str

    @property
    def timed_out(self) -> bool:
        return self.returncode == TIMEOUT_RETURNCODE

    @property
    def command(self) -> str:
        return ' '.join(('git', *self.argv))


@dataclass(frozen=True, slots=True)
class MergedTree:
    """What `git merge-tree --write-tree` answered: a tree, the paths that conflict, or git's error."""

    tree: str | None = None
    conflicts: tuple[str, ...] = ()
    error: str = ''


@dataclass(frozen=True, slots=True)
class WorkingTree:
    """What one `git status` and one `git stash list` said about a repo's own tree."""

    # True as well when git could not say, so it can differ from `uncommitted > 0`.
    dirty: bool
    uncommitted: int
    stashes: int


@dataclass(frozen=True, slots=True)
class BranchTracking:
    """Where one local branch stands against its upstream."""

    # The shortest name git reads as this branch: `heads/<name>` where a tag has the same name.
    short_name: str
    # '' when the branch tracks nothing.
    upstream: str
    # The branch tracks a remote branch that is no longer there.
    gone: bool
    ahead: int
    behind: int


# git's `%(upstream:track,nobracket)`: `ahead 1, behind 2`, either half alone, `gone`, or nothing.
TRACK_COUNT = re.compile(r'(ahead|behind) (\d+)')

REMOTES_PREFIX = 'refs/remotes/'
TAGS_PREFIX = 'refs/tags/'


@dataclass(frozen=True, slots=True)
class RefMoves:
    """What one fetch changed, read by comparing `Repo.remote_refs` before and after it.

    Short names throughout: `origin/main` for a remote-tracking ref and `v1.2.0` for a tag. A tag
    only ever appears here as new, because the fetch never forces one and never prunes one.
    """

    updated: tuple[str, ...] = ()
    pruned: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()

    @classmethod
    def between(cls, before: dict[str, str], after: dict[str, str]) -> RefMoves:
        changed = sorted(name for name, sha in after.items() if before.get(name) != sha)
        return cls(
            updated=tuple(name.removeprefix(REMOTES_PREFIX) for name in changed if name.startswith(REMOTES_PREFIX)),
            pruned=tuple(
                sorted(name.removeprefix(REMOTES_PREFIX) for name in before.keys() - after.keys() if name.startswith(REMOTES_PREFIX))
            ),
            tags=tuple(name.removeprefix(TAGS_PREFIX) for name in changed if name.startswith(TAGS_PREFIX)),
        )

    def __bool__(self) -> bool:
        return bool(self.updated or self.pruned or self.tags)


def normalize_remote_url(url: str) -> str:
    """Reduce a clone URL to `host/path` so equivalent forms compare equal.

    The same repo is reachable as `https://host/o/r`, `git@host:o/r.git` and
    `ssh://git@host:7999/o/r.git`. Comparing raw strings would report every repo cloned over
    SSH against an https registry as a mismatch, which is noise that would get the check
    ignored — and an ignored check is how a wrong origin survives for months.
    """
    url = url.strip().rstrip('/')
    url = re.sub(r'^[A-Za-z][A-Za-z0-9+.\-]*://', '', url)
    url = re.sub(r'^[^/@]+@', '', url)
    host, separator, rest = url.partition(':')
    if separator:
        # A numeric segment is a port; anything else is scp-style `host:owner/repo`.
        port, slash, tail = rest.partition('/')
        url = f'{host}/{tail}' if port.isdigit() and slash else f'{host}/{rest}'
    return url.removesuffix('.git').lower()


def origin_mismatch(repo: Repo) -> str | None:
    """The clone's actual origin when it disagrees with the registry, else None.

    Report-only by design: a deliberate fork with a legitimately different origin is
    indistinguishable from a mistake without asking, so this never rewrites a remote.
    """
    actual = repo.origin_url
    if actual is None or normalize_remote_url(actual) == normalize_remote_url(repo.url):
        return None
    return actual


class PathState(Enum):
    """What a registry entry's path holds. `apply` clones only into the first two."""

    ABSENT = auto()
    # Something is here with no `.git` in it, as where setting a machine up seeds a repo's
    # gitignored files before the clone exists.
    NO_REPO = auto()
    # A `.git` that is no directory: a linked worktree keeps its own as a file. `git init` here
    # would write through that link into the repo that owns it.
    FOREIGN_GIT = auto()
    CLONE = auto()


def path_state(path: Path) -> PathState:
    """Read a registry path's state from the filesystem alone, running no git."""
    git_dir = path / '.git'
    if git_dir.is_dir():
        return PathState.CLONE
    if git_dir.exists():
        return PathState.FOREIGN_GIT
    return PathState.NO_REPO if path.exists() else PathState.ABSENT


def same_dir(left: str | Path, right: str | Path) -> bool:
    """Whether two paths name the same directory, symlinks and relative spellings folded out.

    `git worktree list` prints fully resolved paths while a registry entry is whatever the user
    typed, so a plain == would read this repo's own working directory as a linked worktree of
    itself on any machine whose home or /tmp is a symlink — macOS being the obvious one.
    """
    try:
        return Path(left).resolve() == Path(right).resolve()
    except OSError:
        return Path(left) == Path(right)


def add_git_config(env: dict[str, str], key: str, value: str) -> None:
    """Append the environment form of `git -c key=value`, keeping any the caller already set.

    The env form rather than argv because every git call in the tool goes through run_command and
    only some of them are built here — a clone has no repo to run inside, and doctor's ls-remote
    probe is assembled elsewhere. A setting threaded through argv reaches whichever call sites
    remembered it; one in the environment reaches all of them, including the ones added later.
    """
    try:
        index = int(env.get('GIT_CONFIG_COUNT', '0'))
    except ValueError:
        index = 0
    env[f'GIT_CONFIG_KEY_{index}'] = key
    env[f'GIT_CONFIG_VALUE_{index}'] = value
    env['GIT_CONFIG_COUNT'] = str(index + 1)


def noninteractive_env() -> dict[str, str]:
    """Git environment that fails fast rather than blocking on a prompt or opening a window.

    Prompting is what concurrency turns into a hang: git asks for credentials on /dev/tty, which
    capture_output does not redirect, so an expired credential or an unknown host key would leave
    every worker thread blocked on the same terminal with nothing explaining why. BatchMode covers
    ssh's password *and* host-key confirmation prompts, and is appended to any GIT_SSH_COMMAND the
    user already configured rather than replacing it.

    GIT_TERMINAL_PROMPT does not cover this on its own: it disables git's *own* terminal prompt
    and nothing else. An askpass program and a credential helper are separate mechanisms that git
    prefers over the terminal, and neither reads that variable — so on a machine with a GUI
    credential manager an expired token spawns one helper process per repo, all of them at once,
    each waiting on a window nobody asked for. The machine slows to a crawl and syncer prints
    nothing, because every worker is still blocked. Each line below closes one of those paths:

    - `GIT_ASKPASS` empty stops git consulting an askpass at all. Git reads GIT_ASKPASS, then
      `core.askpass`, then SSH_ASKPASS, and takes the first that is *set* — so an empty value
      short-circuits the whole chain rather than falling through it.
    - `SSH_ASKPASS_REQUIRE=never` stops ssh reaching for a GUI on its own, which it will do with
      no terminal attached even though BatchMode has already ruled out asking.
    - `credential.interactive=false` and `GCM_INTERACTIVE=never` are Git Credential Manager's two
      spellings of the same switch, config and environment. A stored credential still answers;
      only the window is refused. This is why the helper is left configured rather than reset
      with `credential.helper=` — that would break every https remote whose credential is fine.
    """
    env = os.environ.copy()
    env['GIT_TERMINAL_PROMPT'] = '0'
    env['GIT_ASKPASS'] = ''
    env['SSH_ASKPASS'] = ''
    env['SSH_ASKPASS_REQUIRE'] = 'never'
    ssh_command = env.get('GIT_SSH_COMMAND', 'ssh')
    env['GIT_SSH_COMMAND'] = f'{ssh_command} -o BatchMode=yes'
    env['GCM_INTERACTIVE'] = 'never'
    add_git_config(env, 'credential.interactive', 'false')
    return env


# Every git process syncer currently has running, so a Ctrl-C can end them instead of waiting out
# each one's timeout. Module-level because run_command is reached from every layer and threading a
# handle down to it would put cancellation plumbing in signatures that are about repos.
active_lock = threading.Lock()
active_processes: set[subprocess.Popen[str]] = set()
aborted = threading.Event()


def abort_running_commands() -> None:
    """End every in-flight git call and make every later one return without running.

    Without it a Ctrl-C does nothing visible: ThreadPoolExecutor's shutdown waits for running
    tasks, so an interrupt during a fetch storm sits there for the remainder of git_timeout_seconds — two
    minutes of a terminal that has already been told to stop.
    """
    aborted.set()
    with active_lock:
        processes = list(active_processes)
    for process in processes:
        # The process can exit between the snapshot and the signal, and a race there is not worth
        # reporting: it is already gone, which is what was being asked for.
        with contextlib.suppress(OSError):
            process.terminate()


def reset_abort() -> None:
    """Re-arm for a fresh run. A long-lived process (the test suite) reuses the module."""
    aborted.clear()


def run_command(args: list[str], *, cwd: Path | None = None, timeout: int) -> subprocess.CompletedProcess[str]:
    """Run a command non-interactively, turning a timeout or an abort into a non-zero result.

    Every caller branches on returncode, so neither can raise — an exception out of a worker
    thread would lose the whole repo's report instead of the one call that hung.

    Popen rather than subprocess.run so the handle is visible to abort_running_commands; run()
    owns its child privately, which is precisely what left a Ctrl-C with nothing to signal.
    """
    if aborted.is_set():
        return subprocess.CompletedProcess(args, returncode=ABORTED_RETURNCODE, stdout='', stderr='aborted')
    process = subprocess.Popen(  # nosec B603 B607
        args,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=noninteractive_env(),
    )
    with active_lock:
        active_processes.add(process)
    try:
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate()
        return subprocess.CompletedProcess(args, returncode=TIMEOUT_RETURNCODE, stdout='', stderr=f'timed out after {timeout}s')
    finally:
        with active_lock:
            active_processes.discard(process)
    if aborted.is_set() and process.returncode != 0:
        # A killed git exits non-zero with whatever it had managed to say. Reporting that as a
        # repo problem would fill the run's failure summary with the consequences of the Ctrl-C.
        return subprocess.CompletedProcess(args, returncode=ABORTED_RETURNCODE, stdout=stdout, stderr='aborted')
    return subprocess.CompletedProcess(args, returncode=process.returncode, stdout=stdout, stderr=stderr)


@cache
def fetch_repoints_head() -> bool:
    """Whether this machine's git can repoint origin/HEAD inside a fetch. Asked once per process."""
    version = parse_git_version(run_command(['git', '--version'], timeout=GIT_TIMEOUT_SECONDS).stdout)
    return version is not None and version >= FOLLOW_REMOTE_HEAD_VERSION


class Repo:
    def __init__(self, name: str, path: Path, owner: str, url: str, timeout: int = GIT_TIMEOUT_SECONDS):
        self.name = name
        self.path = path
        self.owner = owner
        # Resolved by the caller: config.resolve_clone_url owns the clone-URL rules.
        self.url = url
        self.timeout = timeout
        # Thread-confined: report.py builds one Repo per worker task, so a plain list is safe.
        self.failures: list[GitFailure] = []
        # What fetch_tags found. Never a failure: the branches were measured without tags.
        self.moved_tags: list[str] = []
        self.tag_fetch_error: str | None = None

    def _git(self, *args: str, probe: bool = False, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        """Run git in this repo, recording a non-zero exit unless it is a probe.

        Recording is the default so a git call added later is visible without anyone
        remembering to opt in — the same direction PROTECTED_ALLOWED takes. `probe=True` is for
        the handful of calls that ask a yes/no question, where non-zero *is* the answer and
        recording it would bury the real failures in noise.

        `timeout` is for the one call that does a clone's work from inside a repo: the first
        fetch of a full history. Everything else is sized by git_timeout_seconds.
        """
        result = run_command(['git', *args], cwd=self.path, timeout=timeout or self.timeout)
        if result.returncode != 0 and not probe:
            self.failures.append(GitFailure(argv=args, returncode=result.returncode, stderr=result.stderr.strip()))
        return result

    def remotes(self) -> list[str] | None:
        """Configured remote names, or None when git could not be asked.

        Distinguished because they need different words: a repo with no remote is a repo you
        never pushed anywhere, while a `git remote` that failed says nothing about remotes at
        all — reporting the second as 'no remote' sends you to fix something that is fine.
        """
        result = self._git('remote')
        if result.returncode != 0:
            return None
        return [line for line in result.stdout.strip().splitlines() if line]

    @cached_property
    def origin_url(self) -> str | None:
        """Where this clone actually points, as opposed to where the registry says it should.

        Cached because it is read twice per repo — once to pick the host the failure breaker
        keys on, once for the origin-mismatch check — and a remote does not move mid-run. Safe
        because a Repo is confined to the worker thread that built it.
        """
        # probe: a repo with no remote named `origin` is an ordinary answer, and this is asked of
        # every repo. Recording it would bury the failures that mean something.
        result = self._git('remote', 'get-url', 'origin', probe=True)
        return (result.stdout.strip() or None) if result.returncode == 0 else None

    @property
    def contacted_url(self) -> str:
        """The URL git actually talks to: the clone's real origin, else what the registry resolved.

        The distinction matters wherever a *host* is the subject — grouping failures, and deciding
        that a host is not answering — because a clone whose origin drifted reaches a different
        host than the registry names, and filing its outage under the registry's host would blame
        a machine that is fine.
        """
        return self.origin_url or self.url

    @property
    def current_branch(self) -> str:
        result = self._git('rev-parse', '--abbrev-ref', 'HEAD')
        return result.stdout.strip()

    @property
    def default_branch(self) -> str | None:
        # probe: every call here asks "does this ref exist", and walking the fallback chain is
        # the normal path on a repo whose origin/HEAD was never set.
        result = self._git('symbolic-ref', 'refs/remotes/origin/HEAD', probe=True)
        if result.returncode == 0:
            branch = result.stdout.strip().replace('refs/remotes/origin/', '')
            # Verify the tracking ref exists (could be stale after a rename)
            if self._git('rev-parse', '--verify', f'refs/remotes/origin/{branch}', probe=True).returncode == 0:
                return branch
        for branch in ('main', 'master'):
            check = self._git('rev-parse', '--verify', f'refs/heads/{branch}', probe=True)
            if check.returncode == 0:
                return branch
        return None

    @property
    def is_detached(self) -> bool:
        return self.current_branch == 'HEAD'

    @property
    def is_dirty(self) -> bool:
        """True when the tree has changes *or* git could not tell us.

        Invariant 2 is 'never mutate a tree you cannot verify is clean'. Returning a list and
        letting callers test its truthiness made a failing `git status` read as clean — i.e. as
        permission to mutate — so the unknown case has to answer True, which a `list | None`
        could never do: None is falsy.
        """
        changes = self._changed_paths()
        return changes is None or bool(changes)

    @property
    def uncommitted_changes(self) -> list[str]:
        """The changed paths, for counting only. Use is_dirty for any safety decision."""
        return self._changed_paths() or []

    def _changed_paths(self) -> list[str] | None:
        """One line per changed path, or None when git could not say."""
        result = self._git('status', '--porcelain')
        if result.returncode != 0:
            return None
        return [line for line in result.stdout.strip().splitlines() if line]

    def working_tree(self) -> WorkingTree:
        """Read this repo's tree and stashes once, for a report that asks several things of them.

        Never cached here. A guard in execute.py has to see the tree as it is when it writes.
        """
        changes = self._changed_paths()
        return WorkingTree(dirty=changes is None or bool(changes), uncommitted=len(changes or []), stashes=self.stash_count)

    def local_branches(self) -> list[str]:
        result = self._git('for-each-ref', '--format=%(refname:short)', 'refs/heads/')
        if result.returncode != 0:
            return []
        return [line for line in result.stdout.splitlines() if line]

    def remote_only_branches(self) -> list[str]:
        """Branches on origin with no local counterpart, newest commit first.

        The refs are already here — a fetch brings down every branch — but the pipeline only
        ever iterates local branches, so a long-lived branch you deliberately never check out
        (develop/uat/prod) is invisible: nothing tells you origin/prod moved.
        """
        result = self._git('for-each-ref', '--sort=-committerdate', '--format=%(refname:short)', 'refs/remotes/origin/')
        if result.returncode != 0:
            return []
        local = set(self.local_branches())
        remote = (line.removeprefix('origin/') for line in result.stdout.splitlines() if line)
        return [branch for branch in remote if branch != 'HEAD' and branch not in local]

    @cached_property
    def linked_worktree_branches(self) -> dict[str, str] | None:
        """Branch -> path for every branch checked out in a *linked* worktree, or None if unasked.

        This repo's own working directory is excluded: a branch checked out here is `is_current`,
        which the pipeline already models. What it does not model is a branch that is current
        somewhere *else*, and the two are not interchangeable for a mutator.

        `git branch -f` and `git branch -D` both refuse a branch a worktree holds, so most of the
        menu inherits git's own protection. `update-ref` is plumbing and does not check, so
        ff_ref moved a live worktree's HEAD out from under it — leaving that tree's index
        describing a commit it no longer points at, with files from the new commit staged as
        deletions, in a tree syncer never looked at and whose dirtiness it never measured.

        None (not {}) when git could not say, so the two readers can take the polarity each needs:
        a guard must refuse what it cannot verify, while a hint that stays silent costs nothing.
        Cached because every branch in a repo asks the same question of one unchanging answer.
        """
        result = self._git('worktree', 'list', '--porcelain')
        if result.returncode != 0:
            return None
        found: dict[str, str] = {}
        path = ''
        for line in result.stdout.splitlines():
            keyword, _, value = line.partition(' ')
            if keyword == 'worktree':
                path = value
            elif keyword == 'branch' and path and not same_dir(path, self.path):
                found[value.removeprefix('refs/heads/')] = path
        return found

    def worktree_for(self, branch: str) -> str | None:
        """Path of the linked worktree holding `branch`, or None if none does — or git could not say.

        For naming a directory in a hint. Use `held_by_worktree` for anything gating a write.
        """
        return (self.linked_worktree_branches or {}).get(branch)

    def held_by_worktree(self, branch: str) -> bool:
        """True when another worktree has `branch` checked out — *or* git could not tell us.

        The same polarity as is_dirty, for the same reason: this gates a write, and "cannot
        verify" has to answer the way that refuses.
        """
        worktrees = self.linked_worktree_branches
        return True if worktrees is None else branch in worktrees

    def branch_age(self, ref: str) -> str:
        """Human-readable age of a ref's last commit ('3 days ago'), or '' if it can't be read."""
        result = self._git('log', '-1', '--format=%ar', ref)
        return result.stdout.strip() if result.returncode == 0 else ''

    def branch_tracking(self, branch: str = '') -> dict[str, BranchTracking] | None:
        """Every local branch against its upstream, by name, or None when git could not say.

        One call answers for all of them, so a repo with fifty branches costs what one does. Naming
        a `branch` reads only that one. The counts are the ones `ahead_behind` gives.
        """
        fields = '%(refname)%09%(refname:short)%09%(upstream:short)%09%(upstream:track,nobracket)'
        result = self._git('for-each-ref', f'--format={fields}', f'refs/heads/{branch}')
        if result.returncode != 0:
            return None
        found: dict[str, BranchTracking] = {}
        for line in result.stdout.splitlines():
            ref, short_name, upstream, track = line.split('\t')
            counts = {word: int(count) for word, count in TRACK_COUNT.findall(track)}
            found[ref.removeprefix('refs/heads/')] = BranchTracking(
                short_name=short_name,
                upstream=upstream,
                gone=track == 'gone',
                ahead=counts.get('ahead', 0),
                behind=counts.get('behind', 0),
            )
        return found

    def ahead_behind(self, branch: str, upstream: str) -> tuple[int, int] | None:
        """(ahead, behind) commit counts of `branch` vs `upstream`, or None if git could not say.

        None rather than (0, 0): the counts feed primary_from_counts, which reads (0, 0) as
        SYNCED. A missing remote-tracking ref after a failed fetch would then report a repo that
        never reached its remote as fully in sync.
        """
        result = self._git('rev-list', '--left-right', '--count', f'{branch}...{upstream}')
        if result.returncode != 0:
            return None
        parts = result.stdout.split()
        if len(parts) != 2:
            return None
        return int(parts[0]), int(parts[1])

    def _target_ref(self, target: str) -> str:
        ref = f'origin/{target}'
        if self._git('rev-parse', '--verify', ref, probe=True).returncode != 0:
            ref = target
        return ref

    def is_merged_into(self, branch: str, target: str) -> bool:
        """True if `branch` is an ancestor of `target` (prefer origin/<target> if present)."""
        # probe: --is-ancestor answers with its exit code; non-zero means "no", not "broke".
        return self._git('merge-base', '--is-ancestor', branch, self._target_ref(target), probe=True).returncode == 0

    def is_patch_applied_in(self, branch: str, target: str) -> bool:
        """True if every commit unique to `branch` has a patch-equivalent commit in `target`.

        Catches squash and cherry-pick integration, which rewrite commits so ancestry can never
        see them. `git cherry` marks a commit '-' when its patch-id is already present upstream
        and '+' when it is not. A multi-commit branch collapsed into a single squash commit has
        no matching patch-ids and correctly reports '+' — a false negative costs only a refusal.
        """
        # probe: a missing target ref is an ordinary "cannot prove it", and the caller's only
        # response is to refuse the delete — which is already the safe outcome.
        result = self._git('cherry', self._target_ref(target), branch, probe=True)
        if result.returncode != 0:
            return False
        return all(line.startswith('-') for line in result.stdout.splitlines() if line.strip())

    def contains_branch(self, branch: str, target: str) -> bool:
        """True if `target` already holds every change on `branch`, by ancestry or by patch."""
        return self.is_merged_into(branch, target) or self.is_patch_applied_in(branch, target)

    @property
    def stash_count(self) -> int:
        result = self._git('stash', 'list')
        if not result.stdout.strip():
            return 0
        return len(result.stdout.strip().splitlines())

    @property
    def last_commit_date(self) -> str | None:
        result = self._git('log', '-1', '--format=%aI')
        if result.returncode != 0 or not result.stdout.strip():
            return None
        return result.stdout.strip()

    @property
    def first_commit_date(self) -> str | None:
        result = self._git('log', '--reverse', '--format=%aI')
        if result.returncode != 0 or not result.stdout.strip():
            return None
        return result.stdout.strip().splitlines()[0]

    @property
    def total_commits(self) -> int:
        result = self._git('rev-list', '--count', 'HEAD')
        if result.returncode != 0:
            return 0
        return int(result.stdout.strip())

    def fetch_origin_whole(self, prune: bool) -> GitFailure | None:
        """Branches, tags and origin/HEAD in one round trip. Needs a git with `fetch_repoints_head`.

        A failure is returned without being recorded. It can be one refused tag beside branches that
        all arrived, so the caller decides whether it is a fact about the repo.

        The setting is passed with `-c` because only this call may have it. In the environment it
        would reach `git remote` as well, and that would then list an origin in a repo without one.
        """
        argv = ('-c', 'remote.origin.followRemoteHEAD=always', 'fetch', *(('--prune',) if prune else ()), 'origin')
        result = self._git(*argv, probe=True)
        return None if result.returncode == 0 else GitFailure(argv=argv, returncode=result.returncode, stderr=result.stderr.strip())

    def fetch(self, remote: str | None = None) -> GitFailure | None:
        """Refresh remote-tracking refs. Returns the failure, or None on success.

        Without a `remote`, git picks the current branch's own. That is `.` for a branch tracking a
        local one, and such a fetch succeeds without contacting anything.

        The return value is the measurement's validity: every branch state below is computed
        against these refs, so a caller that ignores it is reporting on stale or absent data.
        That is exactly what classify_repo did, which is how a repo that had never reached its
        remote reported as synced.

        Never `--quiet`. It buys nothing here — output is captured, and git already suppresses
        progress when stderr is not a tty — while costing the entire diagnosis: a fetch rejecting
        a tag exits 1 with *zero bytes* of stderr under `--quiet`, so the repo reported `fetch
        failed` with no detail line and nothing to act on. A recorded failure whose stderr is
        empty is the undiagnosable state `GitFailure` exists to prevent.

        No tag is fetched here. A tag origin moved is refused, and a refusal exiting 1 would mark
        every branch unmeasured when every one of them was fetched; fetch_tags takes the tags after.
        """
        result = self._git('fetch', *BRANCHES_ONLY, *((remote,) if remote else ()))
        return None if result.returncode == 0 else self.failures[-1]

    def fetch_prune(self, remote: str | None = None) -> GitFailure | None:
        """fetch --prune, so a deleted upstream branch classifies as gone rather than synced."""
        result = self._git('fetch', '--prune', *BRANCHES_ONLY, *((remote,) if remote else ()))
        return None if result.returncode == 0 else self.failures[-1]

    def fetch_tags(self, prune: bool, remote: str | None = None) -> None:
        """The fetch git's own config describes, run after the measuring one, for its tags.

        A probe, because its failure is not a measurement: a tag origin moved is named in
        `moved_tags`, and any other refusal is kept whole in `tag_fetch_error`. Neither is forced,
        so a local tag is never overwritten.
        """
        result = self._git('fetch', *(('--prune',) if prune else ()), *((remote,) if remote else ()), probe=True)
        if result.returncode == 0:
            return
        self.moved_tags = MOVED_TAG.findall(result.stderr)
        if not self.moved_tags:
            self.tag_fetch_error = result.stderr.strip() or f'git fetch exited {result.returncode}'

    def remote_refs(self) -> dict[str, str] | None:
        """Every remote-tracking ref and tag, by name, mapped to the object it points at.

        A symbolic ref is left out. `origin/HEAD` names the default branch, so counting it would
        report one moved branch twice. None when git could not list them, because an empty dict
        would read as a repo with no refs at all.
        """
        result = self._git('for-each-ref', '--format=%(refname) %(objectname) %(symref)', 'refs/remotes', 'refs/tags')
        if result.returncode != 0:
            return None
        refs: dict[str, str] = {}
        for line in result.stdout.splitlines():
            name, sha, symref = line.split(' ', 2)
            if not symref:
                refs[name] = sha
        return refs

    def set_head_auto(self) -> None:
        """Repoint origin/HEAD to the remote's real default (fixes stale ref after a
        default-branch rename). Every caller has already established that a remote exists."""
        self._git('remote', 'set-head', 'origin', '--auto')

    def resolve(self, *revisions: str) -> tuple[str, ...] | None:
        """Each revision's commit sha, in order, or None when any one does not resolve."""
        result = self._git('rev-parse', *(f'{revision}^{{commit}}' for revision in revisions))
        shas = tuple(result.stdout.split())
        return shas if result.returncode == 0 and len(shas) == len(revisions) else None

    def subjects(self, revision_range: str) -> list[str] | None:
        """The subjects of the non-merge commits in `revision_range`, newest first."""
        result = self._git('log', '--no-merges', '--format=%s', revision_range)
        return result.stdout.splitlines() if result.returncode == 0 else None

    def commits(self, revision_range: str) -> list[str] | None:
        """The shas in `revision_range`, newest first."""
        result = self._git('rev-list', revision_range)
        return result.stdout.split() if result.returncode == 0 else None

    def trailers(self, commit: str) -> str | None:
        """The trailer block of `commit`, unfolded, or '' when it has none."""
        result = self._git('log', '-1', '--format=%(trailers:unfold)', commit)
        return result.stdout.strip() if result.returncode == 0 else None

    def fork_point(self, upstream: str, commit: str) -> str | None:
        """Where `commit` forked from any value `upstream` has held, read from upstream's reflog.

        A probe, because git exits 1 whenever the reflog cannot answer, including when there is
        none. None is that, and every caller reads it as unverified.
        """
        result = self._git('merge-base', '--fork-point', upstream, commit, probe=True)
        return (result.stdout.strip() or None) if result.returncode == 0 else None

    def merge_tree(self, first: str, second: str) -> MergedTree:
        """The tree a merge of `first` and `second` would hold, made without moving a ref, the index or a file.

        git exits 1 both for a conflict and for a revision it cannot read. Only exit 1 with paths
        after the tree line counts as a conflict, which is why the call is a probe. Every other
        result is recorded as a `GitFailure`. `--write-tree` needs `MIN_GIT_VERSION`.
        """
        argv = ('merge-tree', '--write-tree', '--name-only', '--no-messages', first, second)
        result = self._git(*argv, probe=True)
        lines = result.stdout.splitlines()
        if result.returncode == 0 and lines:
            return MergedTree(tree=lines[0])
        if result.returncode == 1 and lines[1:]:
            return MergedTree(conflicts=tuple(line for line in lines[1:] if line))
        self.failures.append(GitFailure(argv=argv, returncode=result.returncode, stderr=result.stderr.strip()))
        return MergedTree(error=result.stderr.strip() or f'git merge-tree exited {result.returncode}')

    def commit_tree(self, tree: str, parents: tuple[str, ...], message: str) -> tuple[str | None, str]:
        """A commit of `tree` on `parents`, first parent first, made without moving any ref."""
        parent_args: list[str] = []
        for parent in parents:
            parent_args.extend(('-p', parent))
        result = self._git('commit-tree', tree, *parent_args, '-m', message)
        commit = result.stdout.strip()
        return (commit if result.returncode == 0 and commit else None), result.stderr.strip()

    def push_commit(self, commit: str, branch: str) -> tuple[bool, str]:
        """Push one commit to `branch` on origin, with no force, so origin takes it only as a descendant."""
        result = self._git('push', 'origin', f'{commit}:refs/heads/{branch}')
        return result.returncode == 0, result.stderr.strip()

    def merge_ff_only(self, target: str) -> tuple[bool, str]:
        """Fast-forward the current branch to `target`. Fails (never merges) if `target` is not
        strictly ahead."""
        result = self._git('merge', '--ff-only', target)
        return result.returncode == 0, result.stderr.strip()

    def merge_ff_only_in(self, worktree: str, upstream: str) -> tuple[bool, str]:
        """The same fast-forward, run inside the linked worktree that holds the branch.

        `-C` rather than a second cwd, so the recorded argv names the directory it ran in — a
        failure summary saying `merge --ff-only` with no location is unreadable on a repo with
        several worktrees. Everything else is identical to merge_ff_only, deliberately: git moves
        the index and the tree with the ref here, which is the whole difference from update_ref.
        """
        result = self._git('-C', worktree, 'merge', '--ff-only', upstream)
        return result.returncode == 0, result.stderr.strip()

    def worktree_is_dirty(self, worktree: str) -> bool:
        """True when a linked worktree's tree has changes *or* git could not tell us.

        The same polarity as is_dirty, for the same reason: this gates a write into that tree.
        A worktree whose directory has been removed but whose registration survives answers True
        here, which is the refusing direction and the one that is right — the tree cannot be
        measured, so it cannot be advanced.
        """
        result = self._git('-C', worktree, 'status', '--porcelain')
        return result.returncode != 0 or bool(result.stdout.strip())

    def update_ref(self, branch: str, target: str) -> tuple[bool, str]:
        """Advance a (non-current) local branch ref to `target` without a checkout."""
        result = self._git('update-ref', f'refs/heads/{branch}', target)
        return result.returncode == 0, result.stderr.strip()

    def push_branch(self, branch: str, set_upstream: bool = False) -> tuple[bool, str]:
        """Push a specific branch with an explicit refspec (never 'whatever is checked out')."""
        args = ['push']
        if set_upstream:
            args += ['-u', 'origin', branch]
        else:
            args += ['origin', f'{branch}:{branch}']
        result = self._git(*args)
        return result.returncode == 0, result.stderr.strip()

    def delete_local_branch(self, branch: str) -> tuple[bool, str]:
        """Delete a local branch. Uses -D because a GONE branch has no upstream for git's
        own merged-check to consult — safety is enforced upstream by the delete_local guard
        (merged-into-default, not current, not default, clean), not by git's -d heuristic."""
        result = self._git('branch', '-D', branch)
        return result.returncode == 0, result.stderr.strip()

    @property
    def is_github(self) -> bool:
        """Whether `gh` can answer questions about this repo at all. Judged from the resolved
        clone URL, which is where the repo actually lives — a url_template can point somewhere
        the registry `host` does not."""
        return 'github.com' in self.url

    @property
    def is_fork(self) -> bool | None:
        """Whether GitHub calls this repo a fork, or None where GitHub gave no answer."""
        return fork_answers([self]).get(self)

    def clone(self) -> tuple[bool, str]:
        """Clone into the registry path. Returns (ok, stderr), like every other mutator.

        Returning the stderr is what makes a failed clone diagnosable at all: auth, an unknown
        host key, DNS, a bad url_template and a timeout are otherwise indistinguishable, and
        capture_output means git's own message never reaches the terminal either.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # --quiet, as fetch does: git writes progress to stderr even when it succeeds, and
        # without it the returned text is chatter on success and chatter-plus-error on failure.
        # `--`: the URL and path come from the registry, and one starting with '-' stays an
        # argument rather than becoming an option to git.
        argv = ('clone', '--quiet', '--', self.url, str(self.path))
        # Not _git: there is no repo to run inside yet. Records by hand so a clone failure joins
        # the same set the failure summary groups by cause.
        result = run_command(['git', *argv], timeout=self.timeout * CLONE_TIMEOUT_MULTIPLIER)
        if result.returncode != 0:
            self.failures.append(GitFailure(argv=argv, returncode=result.returncode, stderr=result.stderr.strip()))
        return result.returncode == 0, result.stderr.strip()

    def clone_into_existing(self) -> tuple[bool, str]:
        """Clone into a directory that already holds files. Returns (ok, stderr), like clone().

        `git clone` refuses a non-empty destination outright, so the repo arrives as init + fetch
        + checkout instead. Checkout is what keeps the guarantee that refusal was standing in
        for: it will not write over a file already there, not even one whose content is
        identical, and it aborts whole rather than file by file. Nothing here deletes — the only
        thing removed is the staged git dir a failed attempt built.

        The git dir is built at ADOPT_STAGE and renamed onto `.git` only once the checkout has
        succeeded. Every reader takes a `.git` directory for a finished clone, so one built in
        place and left by a run killed partway would read as a repo with no branches, and so as
        synced, on every run after. Until the rename the path still reads as holding no repo.
        """
        git_dir = self.path / '.git'
        if git_dir.exists():
            # Checked live, right before the write. A linked worktree keeps its .git as a *file*.
            # `git init` there succeeds and reinitializes the repo that owns it through the
            # gitdir link, after which remote add and checkout would run against that repo.
            return False, f'{git_dir} already exists'
        stage = self.path / ADOPT_STAGE
        if stage.exists():
            # Left by a run that stopped partway. A born HEAD means its checkout finished, since
            # git moves HEAD only after the tree is written, so the rename alone completes it.
            if self._staged('rev-parse', '--verify', '--quiet', 'HEAD', probe=True).returncode == 0:
                return self._finish_adoption(stage)
            shutil.rmtree(stage, ignore_errors=True)
        ok, err = self._adopt_directory()
        if ok:
            return self._finish_adoption(stage)
        shutil.rmtree(stage, ignore_errors=True)
        if stage.exists():
            return False, f'{err}\ncould not remove the partial clone at {stage}'
        return False, err

    def _staged(self, *args: str, probe: bool = False, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        """Run git against the git dir clone_into_existing is building, with the path as its tree."""
        stage = self.path / ADOPT_STAGE
        return self._git('--git-dir', str(stage), '--work-tree', str(self.path), *args, probe=probe, timeout=timeout)

    def _adopt_directory(self) -> tuple[bool, str]:
        """The steps of clone_into_existing, all against the staged git dir."""
        init = self._staged('init', '--quiet')
        if init.returncode != 0:
            return False, init.stderr.strip()
        # `--` before the registry value, as clone() has it, so it cannot become an option.
        added = self._staged('remote', 'add', '--', 'origin', self.url)
        if added.returncode != 0:
            return False, added.stderr.strip()
        # A first fetch downloads what a clone downloads, so it gets a clone's ceiling.
        fetched = self._staged('fetch', '--quiet', 'origin', timeout=self.timeout * CLONE_TIMEOUT_MULTIPLIER)
        if fetched.returncode != 0:
            return False, fetched.stderr.strip()
        self._staged('remote', 'set-head', 'origin', '--auto')
        head = self._staged('symbolic-ref', '--short', 'refs/remotes/origin/HEAD', probe=True)
        branch = head.stdout.strip().removeprefix('origin/')
        if head.returncode != 0 or not branch:
            return False, f'fetched {self.url} but could not read which branch is its default'
        # HEAD is unborn, so this creates the branch from origin/<branch>, sets it tracking and
        # populates the tree — and refuses the whole checkout if any tracked path is occupied.
        checkout = self._staged('checkout', '--quiet', branch)
        if checkout.returncode != 0:
            return False, checkout.stderr.strip()
        return True, ''

    def _finish_adoption(self, stage: Path) -> tuple[bool, str]:
        """Move the staged git dir onto `.git` in one rename, which is what makes the clone exist."""
        # A git dir named with --work-tree can record that tree's absolute path, which would pin
        # the finished clone to where it was adopted. As `.git`, git finds the tree on its own.
        self._staged('config', '--unset', 'core.worktree', probe=True)
        try:
            stage.rename(self.path / '.git')
        except OSError as exc:
            return False, f'could not move the finished clone from {stage} to .git: {exc}'
        return True, ''


def fork_answers(repos: Iterable[Repo]) -> dict[Repo, bool]:
    """Whether GitHub calls each repo a fork, asked for in one `gh` call per FORK_QUERY_SIZE of them.

    A call per repo costs a process start and a round trip each, and GitHub throttles a burst of
    parallel ones. GitHub answers null for a repo it cannot show, and `gh` then exits 1 with every
    other answer still on stdout. So stdout is read whatever the exit code.

    Only the repos GitHub answered for are keys. A repo off GitHub, one GitHub answered null for,
    and each repo of a batch `gh` could not run for are absent, so a caller reads them as unknown
    rather than as no fork.
    """
    answers: dict[Repo, bool] = {}
    for batch in batched((repo for repo in repos if repo.is_github), FORK_QUERY_SIZE, strict=False):
        fields = ' '.join(
            f'r{index}: repository(owner: {json.dumps(repo.owner)}, name: {json.dumps(repo.name)}) {{ isFork }}'
            for index, repo in enumerate(batch)
        )
        try:
            result = run_command(['gh', 'api', 'graphql', '-f', f'query={{ {fields} }}'], timeout=batch[0].timeout)
            data = json.loads(result.stdout).get('data') or {}
        except (OSError, ValueError):  # no gh on this machine, or no JSON from it
            continue
        for index, repo in enumerate(batch):
            is_fork = (data.get(f'r{index}') or {}).get('isFork')
            if isinstance(is_fork, bool):
                answers[repo] = is_fork
    return answers


def find_repo_in_search_paths(name: str, search_paths: list[Path], claimed_paths: set[Path] | None = None) -> Path | None:
    """A clone named `name` that no registry entry claims, at most one directory below a search path.

    Each candidate path is tested directly. This runs once for every missing repo, and listing the
    directories under a search path costs far more than the one `.git` test the answer needs.
    """
    claimed = claimed_paths or set()
    for search_path in search_paths:
        if not search_path.exists():
            continue
        nested = (item / name for item in search_path.iterdir() if not item.name.startswith('.'))
        for candidate in (search_path / name, *nested):
            if (candidate / '.git').is_dir() and candidate not in claimed:
                return candidate
    return None


def find_untracked_repos(search_path: Path, known_paths: set[Path], excluded: set[Path] | None = None, max_depth: int = 3) -> list[Path]:
    """Find git repos under search_path that no registry entry claims.

    Recurses, because repos are routinely nested more than one level down
    (~/code/python-projects/, ~/code/sql/, ~/code/refs/). Scanning only direct
    children silently passed every one of those — which is exactly how twenty
    reference clones dropped out of tracking without a word.

    Matches on resolved path, not name: two repos can share a basename.
    Descent stops at a repo, so nested worktrees and vendored checkouts are not
    reported separately.
    """
    excluded = excluded or set()
    if max_depth <= 0 or not search_path.is_dir() or search_path.resolve() in excluded:
        return []

    found: list[Path] = []
    try:
        entries = sorted(search_path.iterdir())
    except PermissionError:
        return []

    for item in entries:
        if not item.is_dir() or item.is_symlink() or item.name.startswith('.'):
            continue
        if (item / '.git').exists():
            if item.resolve() not in known_paths:
                found.append(item)
            continue
        found.extend(find_untracked_repos(item, known_paths, excluded, max_depth - 1))
    return found
