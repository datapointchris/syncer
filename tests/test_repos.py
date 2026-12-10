import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest
from rich.text import Text

from syncer.classify import refresh_remote
from syncer.diagnose import Cause
from syncer.diagnose import classify_failure
from syncer.output import ALL_ICONS
from syncer.output import ICON_OK
from syncer.output import ICON_WARN
from syncer.output import LINE_WIDTH
from syncer.output import SUMMARY_SEPARATOR
from syncer.output import display_width
from syncer.output import status_line
from syncer.output import summary_bar_lines
from syncer.policy import STANDARD_POLICY
from syncer.repos import ABORTED_RETURNCODE
from syncer.repos import TIMEOUT_RETURNCODE
from syncer.repos import GitFailure
from syncer.repos import Repo
from syncer.repos import abort_running_commands
from syncer.repos import find_repo_in_search_paths
from syncer.repos import find_untracked_repos
from syncer.repos import noninteractive_env
from syncer.repos import normalize_remote_url
from syncer.repos import origin_mismatch
from syncer.repos import reset_abort
from syncer.repos import run_command


class FakeProcess:
    """A git subprocess that never runs.

    run_command drives Popen directly rather than subprocess.run, because a Ctrl-C needs the
    handle in order to end the call — run() owns its child privately. So a patched
    `subprocess.run` intercepts nothing and the tests below stub this instead.
    """

    def __init__(self, *, returncode: int = 0, stdout: str = '', stderr: str = '', hangs: bool = False) -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._hangs = hangs
        self.killed = False

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        if self._hangs:
            # Cleared so the reap after kill() returns, as a real killed process does.
            self._hangs = False
            raise subprocess.TimeoutExpired(cmd='git', timeout=timeout or 1)
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True

    def terminate(self) -> None:
        self.killed = True


def patch_git(**kwargs):
    """Answer every git call in the block with a fresh canned process."""
    return patch('syncer.repos.subprocess.Popen', side_effect=lambda *_args, **_kwargs: FakeProcess(**kwargs))


def git(path: Path, *args: str) -> None:
    subprocess.run(['git', *args], cwd=path, capture_output=True, text=True)


def rev(path: Path, ref: str) -> str:
    """Resolve `ref`, or '' when it does not exist — so a setup that never built it compares
    unequal to a real object rather than blowing up somewhere less legible."""
    result = subprocess.run(['git', 'rev-parse', ref], cwd=path, capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else ''


@pytest.fixture
def git_repo(tmp_path):
    """Create a real git repo for testing."""
    repo_path = tmp_path / 'test-repo'
    repo_path.mkdir()
    subprocess.run(['git', 'init'], cwd=repo_path, capture_output=True)
    subprocess.run(['git', 'config', 'user.email', 'test@test.com'], cwd=repo_path, capture_output=True)
    subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=repo_path, capture_output=True)
    # Create initial commit so HEAD exists
    (repo_path / 'README.md').write_text('# Test\n')
    subprocess.run(['git', 'add', '.'], cwd=repo_path, capture_output=True)
    subprocess.run(['git', 'commit', '-m', 'init'], cwd=repo_path, capture_output=True)
    return repo_path


@pytest.fixture
def git_repo_with_remote(tmp_path):
    """Create a git repo cloned from a bare remote."""
    bare = tmp_path / 'remote' / 'test-repo.git'
    bare.mkdir(parents=True)
    subprocess.run(['git', 'init', '--bare', str(bare)], capture_output=True)

    repo_path = tmp_path / 'test-repo'
    subprocess.run(['git', 'clone', str(bare), str(repo_path)], capture_output=True)
    git(repo_path, 'config', 'user.email', 'test@test.com')
    git(repo_path, 'config', 'user.name', 'Test')
    (repo_path / 'README.md').write_text('# Test\n')
    git(repo_path, 'add', '.')
    git(repo_path, 'commit', '-m', 'init')
    git(repo_path, 'push')
    return repo_path


def make_repo(path: Path, **kwargs) -> Repo:
    kwargs.setdefault('url', 'https://github.com/user/test-repo')
    return Repo(name='test-repo', path=path, owner='user', **kwargs)


class TestDisplayWidth:
    def test_plain_text(self):
        assert display_width('hello') == 5

    def test_icon_counts_as_two(self):
        assert display_width(ICON_OK) == 2

    def test_mixed_text_and_icon(self):
        text = f'{ICON_OK}  syncer '
        assert display_width(text) == 2 + len('  syncer ')

    def test_all_icons_are_double_width(self):
        for icon in ALL_ICONS:
            assert display_width(icon) == 2


class TestStatusLine:
    """Rows align on LINE_WIDTH, and none runs past it, because the terminal wraps it mid-phrase."""

    @pytest.mark.parametrize('branch', [None, 'main'])
    @pytest.mark.parametrize(
        ('name', 'widths'),
        [
            pytest.param('myrepo', [LINE_WIDTH], id='short name pads to the width'),
            pytest.param('~/code/' + 'a' * 60, None, id='long name puts the message below'),
        ],
    )
    def test_a_row_never_runs_past_the_line_width(self, name, widths, branch):
        row = status_line(ICON_WARN, name, 'untracked (not in the registry)', 'yellow', branch=branch)
        measured = [display_width(line) for line in Text.from_markup(row).plain.splitlines()]

        if widths is None:
            assert len(measured) == 2
            assert max(measured) <= LINE_WIDTH
        else:
            assert measured == widths


class TestSummaryBar:
    """The bar breaks between counters, so no counter or separator is split across lines."""

    COUNTERS = [
        f'[green]{ICON_OK}  12 synced[/green]',
        f'[green]{ICON_OK}  3 cloned[/green]',
        f'[green]{ICON_OK}  4 pulled[/green]',
        f'[green]{ICON_OK}  5 pushed[/green]',
        f'[yellow]{ICON_WARN}  4 need you[/yellow]',
        f'[red]{ICON_WARN}  1 unverified[/red]',
    ]

    @pytest.mark.parametrize(('width', 'line_count'), [(LINE_WIDTH, 2), (200, 1)])
    def test_lines_fit_the_width_and_keep_every_counter_whole(self, width, line_count):
        lines = [Text.from_markup(line).plain for line in summary_bar_lines(self.COUNTERS, width)]

        assert len(lines) == line_count
        assert max(display_width(line) for line in lines) <= width
        counters_shown = []
        for line in lines:
            counters_shown.extend(line.split(SUMMARY_SEPARATOR))
        assert counters_shown == [Text.from_markup(c).plain for c in self.COUNTERS]


class TestRepo:
    def test_exists(self, tmp_path):
        repo = make_repo(tmp_path)
        assert repo.exists is True

    def test_not_exists(self, tmp_path):
        repo = make_repo(tmp_path / 'nope')
        assert repo.exists is False

    def test_is_git_repo(self, git_repo):
        repo = make_repo(git_repo)
        assert repo.is_git_repo is True

    def test_is_not_git_repo(self, tmp_path):
        repo = make_repo(tmp_path)
        assert repo.is_git_repo is False

    def test_has_no_remote(self, git_repo):
        repo = make_repo(git_repo)
        assert repo.has_remote is False

    def test_has_remote(self, git_repo_with_remote):
        repo = make_repo(git_repo_with_remote)
        assert repo.has_remote is True

    def test_current_branch(self, git_repo):
        repo = make_repo(git_repo)
        branch = repo.current_branch
        assert branch in ('main', 'master')

    def test_uncommitted_changes_empty(self, git_repo):
        repo = make_repo(git_repo)
        assert repo.uncommitted_changes == []

    def test_uncommitted_changes_detected(self, git_repo):
        (git_repo / 'newfile.txt').write_text('hello')
        repo = make_repo(git_repo)
        assert len(repo.uncommitted_changes) > 0

    def test_stash_count_zero(self, git_repo):
        repo = make_repo(git_repo)
        assert repo.stash_count == 0

    def test_stash_count_nonzero(self, git_repo):
        (git_repo / 'wip.txt').write_text('work\n')
        git(git_repo, 'add', '.')
        git(git_repo, 'stash', 'push', '-m', 'save')
        repo = make_repo(git_repo)
        assert repo.stash_count == 1

    def test_default_branch_detection(self, git_repo):
        repo = make_repo(git_repo)
        branch = repo.default_branch
        assert branch in ('main', 'master')

    def test_unpushed_commits_with_remote(self, git_repo_with_remote):
        (git_repo_with_remote / 'new.txt').write_text('new\n')
        git(git_repo_with_remote, 'add', '.')
        git(git_repo_with_remote, 'commit', '-m', 'new commit')
        repo = make_repo(git_repo_with_remote)
        assert repo.unpushed_commits == 1

    def test_behind_remote(self, tmp_path):
        """Create a repo that is behind its remote."""
        bare = tmp_path / 'remote' / 'repo.git'
        bare.mkdir(parents=True)
        subprocess.run(['git', 'init', '--bare', str(bare)], capture_output=True)

        repo_path = tmp_path / 'repo'
        subprocess.run(['git', 'clone', str(bare), str(repo_path)], capture_output=True)
        git(repo_path, 'config', 'user.email', 'test@test.com')
        git(repo_path, 'config', 'user.name', 'Test')
        (repo_path / 'README.md').write_text('# Test\n')
        git(repo_path, 'add', '.')
        git(repo_path, 'commit', '-m', 'init')
        git(repo_path, 'push')

        # Push from a second clone to get the repo behind
        second = tmp_path / 'second'
        subprocess.run(['git', 'clone', str(bare), str(second)], capture_output=True)
        git(second, 'config', 'user.email', 'test@test.com')
        git(second, 'config', 'user.name', 'Test')
        (second / 'update.txt').write_text('update\n')
        git(second, 'add', '.')
        git(second, 'commit', '-m', 'remote update')
        git(second, 'push')

        git(repo_path, 'fetch')
        repo = make_repo(repo_path)
        assert repo.behind_remote == 1


class TestGitStats:
    def test_total_commits(self, git_repo):
        repo = make_repo(git_repo)
        assert repo.total_commits == 1

    def test_total_commits_multiple(self, git_repo):
        (git_repo / 'file2.txt').write_text('content\n')
        git(git_repo, 'add', '.')
        git(git_repo, 'commit', '-m', 'second')
        repo = make_repo(git_repo)
        assert repo.total_commits == 2

    def test_last_commit_date(self, git_repo):
        repo = make_repo(git_repo)
        date = repo.last_commit_date
        assert date is not None
        # ISO 8601 format includes timezone offset
        assert 'T' in date

    def test_first_commit_date(self, git_repo):
        repo = make_repo(git_repo)
        date = repo.first_commit_date
        assert date is not None
        assert 'T' in date

    def test_first_and_last_differ_with_multiple_commits(self, git_repo):
        time.sleep(1)  # ensure different timestamps
        (git_repo / 'file2.txt').write_text('content\n')
        git(git_repo, 'add', '.')
        git(git_repo, 'commit', '-m', 'second')
        repo = make_repo(git_repo)
        assert repo.first_commit_date != repo.last_commit_date

    def test_stats_on_non_git_dir(self, tmp_path):
        repo = make_repo(tmp_path)
        assert repo.total_commits == 0
        assert repo.last_commit_date is None
        assert repo.first_commit_date is None


class TestDefaultBranchStaleRef:
    def test_stale_origin_head_falls_back_to_local(self, git_repo_with_remote):
        """If origin/HEAD points to a deleted branch, fall back to local branch detection."""
        # Point origin/HEAD to a non-existent branch
        git(git_repo_with_remote, 'symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/nonexistent')
        repo = make_repo(git_repo_with_remote)
        branch = repo.default_branch
        # Should not return 'nonexistent', should fall back
        assert branch != 'nonexistent'
        assert branch in ('main', 'master')

    def test_valid_origin_head_is_trusted(self, git_repo_with_remote):
        """If origin/HEAD points to a valid branch, use it."""
        repo = make_repo(git_repo_with_remote)
        branch = repo.default_branch
        assert branch in ('main', 'master')

    def test_no_remote_falls_back_to_local(self, git_repo):
        """Repo with no remote should still detect default branch from local refs."""
        repo = make_repo(git_repo)
        assert repo.default_branch in ('main', 'master')


class TestIsFork:
    def test_is_fork_true(self, git_repo):
        repo = make_repo(git_repo)
        with patch_git(stdout='true\n'):
            assert repo.is_fork is True

    def test_is_fork_false(self, git_repo):
        repo = make_repo(git_repo)
        with patch_git(stdout='false\n'):
            assert repo.is_fork is False

    def test_is_fork_gh_fails(self, git_repo):
        repo = make_repo(git_repo)
        with patch_git(returncode=1, stderr='error'):
            assert repo.is_fork is False

    def test_non_github_host_never_invokes_gh(self, git_repo):
        """gh only speaks to GitHub, so asking it about a Bitbucket repo is a subprocess per
        repo that always answers 'no'."""
        repo = make_repo(git_repo, url='git@bitbucket.org:myworkspace/payments.git')
        assert repo.is_github is False
        with patch('syncer.repos.subprocess.Popen') as popen:
            assert repo.is_fork is False
        popen.assert_not_called()

    def test_github_ssh_url_is_recognized(self, git_repo):
        assert make_repo(git_repo, url='git@github.com:datapointchris/syncer.git').is_github is True


class TestNonInteractiveExecution:
    """Git prompts on /dev/tty, which capture_output does not redirect, so a credential or
    host-key prompt would block a worker thread indefinitely with nothing on screen.

    GIT_TERMINAL_PROMPT disables git's *own* terminal prompt and nothing else. An askpass program
    and a credential helper are separate mechanisms git prefers over the terminal, and neither
    reads that variable — which is how an expired token spawned one GUI helper per repo, all at
    once, while syncer printed nothing.
    """

    def test_disables_git_terminal_prompting(self, monkeypatch):
        monkeypatch.delenv('GIT_TERMINAL_PROMPT', raising=False)
        assert noninteractive_env()['GIT_TERMINAL_PROMPT'] == '0'

    def test_disables_the_askpass_chain(self, monkeypatch):
        """Git takes the first of GIT_ASKPASS, core.askpass and SSH_ASKPASS that is *set*, so an
        empty value short-circuits the whole chain rather than falling through it."""
        monkeypatch.setenv('GIT_ASKPASS', '/usr/bin/some-gui-askpass')
        assert noninteractive_env()['GIT_ASKPASS'] == ''

    def test_stops_ssh_reaching_for_a_gui(self, monkeypatch):
        monkeypatch.delenv('SSH_ASKPASS_REQUIRE', raising=False)
        assert noninteractive_env()['SSH_ASKPASS_REQUIRE'] == 'never'

    def test_refuses_the_credential_manager_window_in_both_spellings(self, monkeypatch):
        """Git Credential Manager reads a config key and an environment variable for the same
        switch, and a machine can have either vintage installed."""
        monkeypatch.delenv('GIT_CONFIG_COUNT', raising=False)
        env = noninteractive_env()
        assert env['GCM_INTERACTIVE'] == 'never'
        assert env['GIT_CONFIG_KEY_0'] == 'credential.interactive'
        assert env['GIT_CONFIG_VALUE_0'] == 'false'
        assert env['GIT_CONFIG_COUNT'] == '1'

    def test_the_credential_helper_is_left_configured(self, monkeypatch):
        """Resetting it with `credential.helper=` would break every https remote whose stored
        credential is fine. A stored credential still answers; only the window is refused."""
        monkeypatch.delenv('GIT_CONFIG_COUNT', raising=False)
        env = noninteractive_env()
        keys = {env[f'GIT_CONFIG_KEY_{index}'] for index in range(int(env['GIT_CONFIG_COUNT']))}
        assert 'credential.helper' not in keys

    def test_a_config_the_user_already_set_is_kept(self, monkeypatch):
        monkeypatch.setenv('GIT_CONFIG_COUNT', '1')
        monkeypatch.setenv('GIT_CONFIG_KEY_0', 'http.sslVerify')
        monkeypatch.setenv('GIT_CONFIG_VALUE_0', 'false')
        env = noninteractive_env()
        assert env['GIT_CONFIG_KEY_0'] == 'http.sslVerify'
        assert env['GIT_CONFIG_KEY_1'] == 'credential.interactive'
        assert env['GIT_CONFIG_COUNT'] == '2'

    def test_the_injected_config_reaches_git_itself(self):
        """The environment form rather than argv, so it covers the calls assembled elsewhere — a
        clone has no repo to run inside, and doctor's probe is built in another module."""
        result = run_command(['git', 'config', '--get', 'credential.interactive'], timeout=10)
        assert result.stdout.strip() == 'false'

    def test_adds_ssh_batch_mode(self, monkeypatch):
        monkeypatch.delenv('GIT_SSH_COMMAND', raising=False)
        assert noninteractive_env()['GIT_SSH_COMMAND'] == 'ssh -o BatchMode=yes'

    def test_preserves_a_configured_ssh_command(self, monkeypatch):
        monkeypatch.setenv('GIT_SSH_COMMAND', 'ssh -i /keys/work')
        assert noninteractive_env()['GIT_SSH_COMMAND'] == 'ssh -i /keys/work -o BatchMode=yes'

    def test_environment_reaches_the_subprocess(self):
        result = run_command(['sh', '-c', 'echo "$GIT_TERMINAL_PROMPT"'], timeout=10)
        assert result.stdout.strip() == '0'

    def test_timeout_becomes_a_non_zero_result_not_an_exception(self):
        result = run_command(['sleep', '5'], timeout=1)
        assert result.returncode == TIMEOUT_RETURNCODE
        assert 'timed out' in result.stderr

    def test_a_timed_out_git_call_reads_as_failure(self, git_repo):
        repo = make_repo(git_repo, timeout=1)
        with patch_git(hangs=True):
            failure = repo.fetch_prune()
            assert failure is not None
            assert failure.timed_out
            assert repo.local_branches() == []
            assert repo.default_branch is None


class TestAbort:
    """A Ctrl-C used to appear ignored: the pool's shutdown waits for running tasks, so an
    interrupt during a fetch storm sat there for the remainder of git_timeout_seconds with nothing on
    screen. Ending the processes is what makes the interrupt land immediately."""

    @pytest.fixture(autouse=True)
    def _rearm(self):
        yield
        reset_abort()

    def test_a_running_command_is_ended(self):
        result: dict[str, subprocess.CompletedProcess] = {}
        thread = threading.Thread(target=lambda: result.update(done=run_command(['sleep', '30'], timeout=300)))
        started = time.monotonic()
        thread.start()
        time.sleep(0.3)  # long enough for the process to be registered
        abort_running_commands()
        thread.join(timeout=10)
        assert thread.is_alive() is False
        assert time.monotonic() - started < 5  # not the 300s timeout it was given
        assert result['done'].returncode == ABORTED_RETURNCODE

    def test_later_calls_return_without_running(self):
        abort_running_commands()
        result = run_command(['sleep', '30'], timeout=300)
        assert result.returncode == ABORTED_RETURNCODE

    def test_an_aborted_fetch_never_reads_as_a_successful_measurement(self, git_repo):
        """An abort is recorded like any other failure, because that is what it is to the caller:
        every branch state is measured against refs this fetch did not refresh. Returning None
        would let classify proceed against stale data, which is the `(0, 0)` reads as SYNCED bug
        wearing a different hat."""
        repo = make_repo(git_repo)
        abort_running_commands()
        failure = repo.fetch()
        assert failure is not None
        assert failure.returncode == ABORTED_RETURNCODE

    def test_an_aborted_call_carries_no_diagnosable_cause(self):
        """So it can never trip the host breaker: a Ctrl-C says nothing about the remote."""
        repo_failure = GitFailure(argv=('fetch',), returncode=ABORTED_RETURNCODE, stderr='aborted')
        assert classify_failure(repo_failure) is None

    def test_reset_re_arms_for_the_next_run(self):
        abort_running_commands()
        reset_abort()
        assert run_command(['echo', 'hi'], timeout=10).stdout.strip() == 'hi'


class TestFailureRecording:
    """Every accessor used to turn a non-zero exit into a benign value, so a broken git looked
    like a healthy repo. Recording is the default; probe=True is the argued-for exception."""

    def test_a_failed_call_is_recorded(self, git_repo):
        repo = make_repo(git_repo)
        repo._git('rev-parse', '--verify', 'refs/heads/nope')
        assert len(repo.failures) == 1
        assert repo.failures[0].returncode != 0
        assert repo.failures[0].command.startswith('git rev-parse')

    def test_a_probe_is_not_recorded(self, git_repo):
        repo = make_repo(git_repo)
        repo._git('rev-parse', '--verify', 'refs/heads/nope', probe=True)
        assert repo.failures == []

    def test_walking_the_default_branch_fallbacks_is_not_a_failure(self, git_repo):
        """default_branch probes several refs by design; recording those would bury the real
        failures under noise on every repo whose origin/HEAD was never set."""
        repo = make_repo(git_repo)
        # Not asserting the name: `git init` honors init.defaultBranch, so this is 'main' on a
        # configured machine and 'master' on a stock CI runner.
        assert repo.default_branch is not None
        assert repo.failures == []

    def test_a_successful_call_records_nothing(self, git_repo):
        repo = make_repo(git_repo)
        repo.local_branches()
        assert repo.failures == []


class TestTagFetch:
    """The branches are fetched without tags, and the tags after, so a tag git refuses is a note
    beside a measured repo rather than a repo nobody measured.

    Built with real git rather than a mock, because the finding is about which refspec git refuses
    under which config and which stream it says so on — a mocked CompletedProcess would assert our
    own guess.
    """

    def _upstream_and_clone(self, tmp_path: Path) -> tuple[Path, Path]:
        # --initial-branch, because the bare's HEAD is what a later clone checks out: left to
        # init.defaultBranch it said `master` on CI while the branch pushed below was `main`, so
        # the clone checked out nothing and had no HEAD for its tag to point at.
        bare = tmp_path / 'remote.git'
        subprocess.run(['git', 'init', '--bare', '--initial-branch=main', str(bare)], capture_output=True)

        # Every push names its branch and every checkout creates it. A bare `git push` onto an
        # empty remote only works where push.autoSetupRemote is configured, so it pushed nothing
        # on CI and the whole divergence this test is about was silently never built.
        upstream = tmp_path / 'upstream'
        subprocess.run(['git', 'clone', str(bare), str(upstream)], capture_output=True)
        git(upstream, 'config', 'user.email', 'test@test.com')
        git(upstream, 'config', 'user.name', 'Test')
        git(upstream, 'checkout', '-b', 'main')
        (upstream / 'README.md').write_text('one\n')
        git(upstream, 'add', '.')
        git(upstream, 'commit', '-m', 'one')
        git(upstream, 'push', 'origin', 'main')

        local = tmp_path / 'local'
        subprocess.run(['git', 'clone', str(bare), str(local)], capture_output=True)
        # Set here rather than inherited, so the test states the condition it is about. These are
        # what make a tag a pruned refspec instead of an auto-follow, and only an explicit refspec
        # rejects a changed tag — auto-follow skips one that already exists locally and exits 0.
        # They are on for every repo on the machine this was found on (~/.config/git/common.gitconfig)
        # and absent on CI, which is why the run there fetched clean.
        git(local, 'config', 'fetch.prune', 'true')
        git(local, 'config', 'fetch.pruneTags', 'true')
        return upstream, local

    def test_a_tag_origin_moved_is_named_and_the_branches_are_still_measured(self, tmp_path):
        """The tag is named from git's stderr, which `--quiet` empties: a tag-clobber fetch exits 1
        with zero bytes there, and nothing would say which tag."""
        upstream, local = self._upstream_and_clone(tmp_path)

        # The tag now means a different commit on each side, which is what git refuses to resolve.
        (upstream / 'README.md').write_text('two\n')
        git(upstream, 'add', 'README.md')
        git(upstream, 'commit', '-m', 'two')
        git(upstream, 'push', 'origin', 'main')
        git(upstream, 'tag', 'v1.0.0')
        git(upstream, 'push', 'origin', 'v1.0.0')
        git(local, 'tag', 'v1.0.0')

        # _git swallows a non-zero exit, so an unbuilt divergence would otherwise reach the
        # assertions below as a clean fetch and read as the bug being fixed. Both sides must
        # resolve: one missing tag is also a broken setup, and it also produces a clean fetch.
        local_tag, upstream_tag = rev(local, 'v1.0.0'), rev(upstream, 'v1.0.0')
        assert local_tag and upstream_tag
        assert local_tag != upstream_tag

        repo = make_repo(local)
        assert refresh_remote(repo, STANDARD_POLICY) is None
        assert repo.failures == []
        assert repo.moved_tags == ['v1.0.0']
        assert rev(local, 'v1.0.0') == local_tag
        assert rev(local, 'origin/main') == rev(upstream, 'main')

    def test_any_other_refusal_of_the_tag_fetch_is_kept_as_git_said_it(self, tmp_path):
        """A refusal naming no moved tag still reaches the reader. A stale lock is the
        deterministic case: it refuses one new tag and no branch."""
        upstream, local = self._upstream_and_clone(tmp_path)
        git(upstream, 'tag', 'v2.0.0')
        git(upstream, 'push', 'origin', 'v2.0.0')
        assert rev(upstream, 'v2.0.0')
        (local / '.git' / 'refs' / 'tags' / 'v2.0.0.lock').touch()

        repo = make_repo(local)
        assert refresh_remote(repo, STANDARD_POLICY) is None
        assert repo.failures == []
        assert repo.moved_tags == []
        assert repo.tag_fetch_error is not None


class TestLinkedWorktrees:
    """Which tree holds a branch, for the guard that stops update-ref moving a ref out from
    under a live worktree. The repo's own working directory is never one of these — a branch
    checked out there is `is_current`, which the pipeline already models."""

    def test_the_main_checkout_is_not_reported_as_a_linked_worktree(self, git_repo):
        repo = make_repo(git_repo)
        assert repo.linked_worktree_branches == {}
        assert repo.worktree_for(repo.current_branch) is None
        assert repo.held_by_worktree(repo.current_branch) is False

    def test_a_linked_worktree_is_found_by_branch(self, git_repo, tmp_path):
        git(git_repo, 'branch', 'side')
        linked = tmp_path / 'linked'
        git(git_repo, 'worktree', 'add', str(linked), 'side')
        repo = make_repo(git_repo)
        assert repo.worktree_for('side') == str(linked)
        assert repo.held_by_worktree('side') is True
        assert repo.held_by_worktree('nonexistent') is False

    def test_a_symlinked_repo_path_is_still_recognized_as_its_own(self, git_repo, tmp_path):
        """`git worktree list` prints fully resolved paths while a registry entry is whatever was
        typed, so a plain == would read the main checkout as a linked worktree of itself on any
        machine whose home or /tmp is a symlink."""
        link = tmp_path / 'via-symlink'
        link.symlink_to(git_repo)
        repo = make_repo(link)
        assert repo.linked_worktree_branches == {}

    def test_an_unreadable_answer_is_none_not_empty(self, tmp_path):
        """None and {} mean different things to the two callers: a guard must refuse what it
        cannot verify, while a hint that stays silent costs nothing. Collapsing them would make
        'git could not say' read as 'no worktree holds it', i.e. as permission to move the ref."""
        plain = tmp_path / 'not-a-repo'
        plain.mkdir()
        repo = make_repo(plain)
        assert repo.linked_worktree_branches is None
        assert repo.worktree_for('side') is None
        assert repo.held_by_worktree('side') is True

    def test_the_answer_is_read_once_per_repo(self, git_repo, tmp_path, monkeypatch):
        """Every branch asks the same question of an answer that cannot change mid-run, and a
        registry of eighty repos pays for it once each."""
        git(git_repo, 'branch', 'side')
        git(git_repo, 'worktree', 'add', str(tmp_path / 'linked'), 'side')
        repo = make_repo(git_repo)
        calls = []
        original = repo._git

        def recording(*args, **kwargs):
            calls.append(args)
            return original(*args, **kwargs)

        monkeypatch.setattr(repo, '_git', recording)
        for _ in range(3):
            repo.held_by_worktree('side')
        assert [args for args in calls if args[:2] == ('worktree', 'list')] == [('worktree', 'list', '--porcelain')]


class TestUnknownIsNotClean:
    """Invariant 2 gates on this. A failing `git status` returning [] read as a clean tree —
    i.e. as permission to mutate — which is the wrong direction for a safety check."""

    def test_a_dirty_tree_is_dirty(self, git_repo):
        (git_repo / 'new.txt').write_text('x\n')
        assert make_repo(git_repo).is_dirty is True

    def test_a_clean_tree_is_clean(self, git_repo):
        assert make_repo(git_repo).is_dirty is False

    def test_an_unreadable_tree_counts_as_dirty(self, git_repo):
        repo = make_repo(git_repo, timeout=1)
        with patch_git(hangs=True):
            assert repo.is_dirty is True

    def test_no_remotes_is_distinct_from_cannot_ask(self, git_repo):
        repo = make_repo(git_repo)
        assert repo.remotes() == []  # a repo you never pushed anywhere
        with patch_git(hangs=True):
            assert repo.remotes() is None  # says nothing about remotes at all

    def test_unreadable_counts_are_none_not_zero(self, git_repo):
        """(0, 0) is read as SYNCED by primary_from_counts, so it can never be the fallback."""
        repo = make_repo(git_repo, timeout=1)
        with patch_git(hangs=True):
            assert repo.ahead_behind('main', 'origin/main') is None


class TestClone:
    """A failed clone must carry git's own words. Auth, an unknown host key, DNS, a bad
    url_template and a timeout are otherwise one indistinguishable 'clone failed' line, and
    capture_output means git's message never reaches the terminal by itself."""

    def test_a_successful_clone_reports_no_error(self, tmp_path, git_repo):
        repo = make_repo(tmp_path / 'dest', url=str(git_repo))
        ok, err = repo.clone()
        assert ok is True
        assert err == ''
        assert (tmp_path / 'dest' / '.git').is_dir()

    def test_a_failed_clone_returns_gits_stderr(self, tmp_path):
        repo = make_repo(tmp_path / 'dest', url=str(tmp_path / 'no-such-repo.git'))
        ok, err = repo.clone()
        assert ok is False
        assert err  # the actual reason, not a bare False

    def test_a_clone_timeout_returns_its_reason(self, tmp_path):
        repo = make_repo(tmp_path / 'dest', url='https://example.invalid/x.git', timeout=1)
        with patch_git(hangs=True):
            ok, err = repo.clone()
        assert ok is False
        assert 'timed out' in err

    def test_clone_scales_its_timeout_from_the_configured_one(self, tmp_path):
        """config.toml and the README both promise clones get 5x git_timeout_seconds; before this the
        clone used a hard-coded 600s and ignored the setting entirely."""
        repo = make_repo(tmp_path / 'dest', url='https://example.invalid/x.git', timeout=30)
        with patch('syncer.repos.run_command') as run:
            run.return_value = subprocess.CompletedProcess([], returncode=0, stdout='', stderr='')
            repo.clone()
        assert run.call_args.kwargs['timeout'] == 150


class TestContainsBranch:
    """Integration has two proofs: ancestry, and patch equivalence for squash/cherry-pick
    integration, which rewrites commits so ancestry can never see them."""

    def _branch_with_commit(self, repo_path: Path, branch: str, filename: str) -> None:
        git(repo_path, 'checkout', '-b', branch)
        (repo_path / filename).write_text(f'{filename}\n')
        git(repo_path, 'add', '.')
        git(repo_path, 'commit', '-m', f'work on {branch}')
        git(repo_path, 'checkout', '-')

    def test_ancestry_proves_a_merged_branch(self, git_repo):
        self._branch_with_commit(git_repo, 'feature', 'a.txt')
        git(git_repo, 'merge', '--no-ff', '-m', 'merge feature', 'feature')
        repo = make_repo(git_repo)
        assert repo.is_merged_into('feature', 'master' if repo.default_branch == 'master' else 'main') is True
        assert repo.default_branch is not None
        assert repo.contains_branch('feature', repo.default_branch) is True

    def test_patch_equivalence_proves_a_squash_merged_branch(self, git_repo):
        self._branch_with_commit(git_repo, 'feature', 'a.txt')
        git(git_repo, 'merge', '--squash', 'feature')
        git(git_repo, 'commit', '-m', 'squash feature')
        repo = make_repo(git_repo)
        default = repo.default_branch
        assert default is not None
        assert repo.is_merged_into('feature', default) is False  # a squash rewrites the commit
        assert repo.is_patch_applied_in('feature', default) is True
        assert repo.contains_branch('feature', default) is True

    def test_unintegrated_branch_is_not_contained(self, git_repo):
        self._branch_with_commit(git_repo, 'feature', 'a.txt')
        repo = make_repo(git_repo)
        assert repo.default_branch is not None
        assert repo.contains_branch('feature', repo.default_branch) is False

    def test_missing_target_is_not_contained(self, git_repo):
        self._branch_with_commit(git_repo, 'feature', 'a.txt')
        repo = make_repo(git_repo)
        assert repo.contains_branch('feature', 'no-such-branch') is False


class TestFindRepoInSearchPaths:
    def test_find_direct(self, tmp_path):
        repo_dir = tmp_path / 'code' / 'myrepo'
        repo_dir.mkdir(parents=True)
        (repo_dir / '.git').mkdir()

        result = find_repo_in_search_paths('myrepo', [tmp_path / 'code'])
        assert result == repo_dir

    def test_find_nested(self, tmp_path):
        repo_dir = tmp_path / 'code' / 'subdir' / 'myrepo'
        repo_dir.mkdir(parents=True)
        (repo_dir / '.git').mkdir()

        result = find_repo_in_search_paths('myrepo', [tmp_path / 'code'])
        assert result == repo_dir

    def test_not_found(self, tmp_path):
        search = tmp_path / 'code'
        search.mkdir()

        result = find_repo_in_search_paths('myrepo', [search])
        assert result is None

    def test_skip_nonexistent_search_path(self, tmp_path):
        result = find_repo_in_search_paths('myrepo', [tmp_path / 'nonexistent'])
        assert result is None

    def test_skip_claimed_path_direct(self, tmp_path):
        repo_dir = tmp_path / 'code' / 'myrepo'
        repo_dir.mkdir(parents=True)
        (repo_dir / '.git').mkdir()

        result = find_repo_in_search_paths('myrepo', [tmp_path / 'code'], claimed_paths={repo_dir})
        assert result is None

    def test_skip_claimed_path_nested(self, tmp_path):
        repo_dir = tmp_path / 'code' / 'subdir' / 'myrepo'
        repo_dir.mkdir(parents=True)
        (repo_dir / '.git').mkdir()

        result = find_repo_in_search_paths('myrepo', [tmp_path / 'code'], claimed_paths={repo_dir})
        assert result is None


class TestNormalizeRemoteUrl:
    """The same repo is reachable over https, scp-style SSH and ssh:// with a port. Comparing
    raw strings would flag every SSH clone against an https registry — noise that gets the
    check ignored, and an ignored check is how a wrong origin survives for months."""

    def test_equivalent_forms_compare_equal(self):
        forms = [
            'https://github.com/khuedoan/homelab',
            'https://github.com/khuedoan/homelab.git',
            'https://github.com/khuedoan/homelab/',
            'git@github.com:khuedoan/homelab.git',
            'ssh://git@github.com/khuedoan/homelab.git',
        ]
        assert len({normalize_remote_url(form) for form in forms}) == 1

    def test_bitbucket_data_center_port_is_not_part_of_the_path(self):
        assert normalize_remote_url('ssh://git@bitbucket.corp:7999/proj/payments.git') == 'bitbucket.corp/proj/payments'

    def test_scp_style_colon_is_a_path_separator_not_a_port(self):
        assert normalize_remote_url('git@bitbucket.org:myworkspace/payments.git') == 'bitbucket.org/myworkspace/payments'

    def test_case_is_ignored(self):
        assert normalize_remote_url('https://GitHub.com/Owner/Repo') == normalize_remote_url('https://github.com/owner/repo')

    def test_different_owners_do_not_compare_equal(self):
        """The real incident: the same repo name under a different owner."""
        assert normalize_remote_url('https://github.com/datapointchris/homelab') != normalize_remote_url(
            'https://github.com/khuedoan/homelab'
        )


class TestOriginMismatch:
    """~/code/refs/homelab pointed at datapointchris/homelab while the exemplar registry
    declared khuedoan/homelab — undetected for 3.5 months, because nothing compared them.
    `gh repo clone <bare-name>` resolves to the authenticated user, so any reference repo that
    also exists under your own account silently gets your fork as origin."""

    def _repo_with_origin(self, tmp_path, origin, expected):
        path = tmp_path / 'clone'
        subprocess.run(['git', 'init', str(path)], capture_output=True)
        subprocess.run(['git', 'remote', 'add', 'origin', origin], cwd=path, capture_output=True)
        return Repo(name='homelab', path=path, owner='khuedoan', url=expected)

    def test_the_real_incident_is_flagged(self, tmp_path):
        repo = self._repo_with_origin(
            tmp_path,
            origin='https://github.com/datapointchris/homelab',
            expected='https://github.com/khuedoan/homelab',
        )
        assert origin_mismatch(repo) == 'https://github.com/datapointchris/homelab'

    def test_a_matching_origin_is_silent(self, tmp_path):
        repo = self._repo_with_origin(
            tmp_path,
            origin='https://github.com/khuedoan/homelab',
            expected='https://github.com/khuedoan/homelab',
        )
        assert origin_mismatch(repo) is None

    def test_an_ssh_clone_of_an_https_registry_entry_is_not_a_mismatch(self, tmp_path):
        repo = self._repo_with_origin(
            tmp_path,
            origin='git@github.com:khuedoan/homelab.git',
            expected='https://github.com/khuedoan/homelab',
        )
        assert origin_mismatch(repo) is None

    def test_a_repo_with_no_remote_is_not_a_mismatch(self, tmp_path):
        """`no remote` is already its own lifecycle status; reporting it twice is noise."""
        path = tmp_path / 'bare-init'
        subprocess.run(['git', 'init', str(path)], capture_output=True)
        repo = Repo(name='x', path=path, owner='me', url='https://github.com/me/x')
        assert origin_mismatch(repo) is None


class TestFindUntrackedRepos:
    """The untracked scan is the safety net that catches repos falling out of a
    registry. Scanning only direct children silently missed twenty of them."""

    def _repo(self, path):
        path.mkdir(parents=True, exist_ok=True)
        (path / '.git').mkdir(exist_ok=True)
        return path

    def test_finds_repos_nested_below_the_search_path(self, tmp_path):
        # ~/code/refs/<name> and ~/code/python-projects/<name> are the real shapes.
        nested = self._repo(tmp_path / 'refs' / 'bubbletea')
        found = find_untracked_repos(tmp_path, known_paths=set())
        assert nested in found

    def test_registered_repos_are_not_reported(self, tmp_path):
        known = self._repo(tmp_path / 'tools' / 'forge')
        found = find_untracked_repos(tmp_path, known_paths={known.resolve()})
        assert found == []

    def test_excluded_subtree_is_skipped_entirely(self, tmp_path):
        self._repo(tmp_path / 'refs' / 'fastapi')
        kept = self._repo(tmp_path / 'tools' / 'syncer')
        found = find_untracked_repos(tmp_path, known_paths=set(), excluded={(tmp_path / 'refs').resolve()})
        assert found == [kept]

    def test_does_not_descend_into_a_repo(self, tmp_path):
        outer = self._repo(tmp_path / 'outer')
        self._repo(outer / 'vendored')
        found = find_untracked_repos(tmp_path, known_paths=set())
        assert found == [outer]

    def test_hidden_directories_are_skipped(self, tmp_path):
        self._repo(tmp_path / '.cache' / 'thing')
        assert find_untracked_repos(tmp_path, known_paths=set()) == []


class TestAskpassIsNeverLaunched:
    """The leg GIT_TERMINAL_PROMPT never covered. An askpass program is just a path to an
    executable, so the failure reproduces with no credential manager and no Windows box: without
    the fix git runs it and blocks, which is one GUI per repo across a whole run.

    Served by a local 401 rather than an unreachable host. A refused connection never reaches the
    credential step at all, so asserting the askpass did not run would pass for the wrong reason —
    which is what the first draft of this did.
    """

    @pytest.fixture
    def askpass(self, tmp_path):
        """A stand-in for the GUI prompt: it records that it ran, and answers."""
        marker = tmp_path / 'was-run'
        script = tmp_path / 'askpass.sh'
        script.write_text(f'#!/bin/sh\ntouch {marker}\necho hunter2\n')
        script.chmod(0o755)
        return script, marker

    @pytest.fixture
    def unauthorized_url(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(401)
                self.send_header('WWW-Authenticate', 'Basic realm="git"')
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield f'http://127.0.0.1:{server.server_port}/x.git'
        server.shutdown()
        server.server_close()

    def test_git_does_not_run_a_configured_askpass(self, askpass, unauthorized_url, monkeypatch):
        script, marker = askpass
        monkeypatch.setenv('GIT_ASKPASS', str(script))
        result = run_command(['git', 'ls-remote', unauthorized_url], timeout=20)
        assert marker.exists() is False
        # Proves git got as far as needing a credential, so the assertion above means something.
        # Joined on diagnose's own table rather than on a phrase, since git's wording varies.
        assert result.returncode != 0
        assert classify_failure(GitFailure(argv=('ls-remote',), returncode=result.returncode, stderr=result.stderr)) is Cause.AUTH

    def test_the_same_holds_for_core_askpass(self, askpass, unauthorized_url, monkeypatch):
        """Emptying GIT_ASKPASS short-circuits the chain, so core.askpass is never consulted
        either — git takes the first of the three that is *set*, not the first that is usable."""
        script, marker = askpass
        monkeypatch.delenv('GIT_ASKPASS', raising=False)
        result = run_command(['git', '-c', f'core.askpass={script}', 'ls-remote', unauthorized_url], timeout=20)
        assert marker.exists() is False
        assert classify_failure(GitFailure(argv=('ls-remote',), returncode=result.returncode, stderr=result.stderr)) is Cause.AUTH

    def test_without_the_fix_git_runs_it(self, askpass, unauthorized_url):
        """The control. Without it both assertions above would pass on a git that never asked."""
        script, marker = askpass
        environment = {**os.environ, 'GIT_ASKPASS': str(script), 'GIT_TERMINAL_PROMPT': '0'}
        subprocess.run(
            ['git', '-c', 'credential.helper=', 'ls-remote', unauthorized_url],
            capture_output=True,
            text=True,
            env=environment,
            timeout=20,
        )
        assert marker.exists() is True


@pytest.fixture
def seeded_origin(tmp_path):
    """A bare origin tracking README.md and a .gitignore covering `*.env` and `.scratch/`.

    That is the shape a restore tool leaves behind on a new machine: the files it puts at a repo
    path before the repo exists are exactly the ones the repo ignores.
    """
    bare = tmp_path / 'origin.git'
    subprocess.run(['git', 'init', '--bare', '-b', 'main', str(bare)], capture_output=True)
    seed = tmp_path / 'seed'
    subprocess.run(['git', 'clone', str(bare), str(seed)], capture_output=True)
    git(seed, 'config', 'user.email', 'test@test.com')
    git(seed, 'config', 'user.name', 'Test')
    (seed / 'README.md').write_text('# Test\n')
    (seed / '.gitignore').write_text('*.env\n.scratch/\n')
    git(seed, 'add', 'README.md', '.gitignore')
    git(seed, 'commit', '-m', 'init')
    git(seed, 'push', '-u', 'origin', 'main')
    return bare


def occupied(tmp_path: Path, **files: str) -> Path:
    target = tmp_path / 'target'
    target.mkdir()
    for name, content in files.items():
        path = target / name.replace('__', '/')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return target


class TestCloneIntoExisting:
    """A directory standing where a repo belongs, holding files that arrived before the clone."""

    def _repo(self, target: Path, origin: Path) -> Repo:
        return Repo(name='target', path=target, owner='user', url=str(origin))

    def test_clones_around_files_the_repo_ignores(self, tmp_path, seeded_origin):
        target = occupied(tmp_path, **{'local.env': 'SECRET\n', '.scratch__notes.md': 'notes\n'})
        repo = self._repo(target, seeded_origin)

        ok, err = repo.clone_into_existing()

        assert (ok, err) == (True, '')
        assert (target / 'README.md').read_text() == '# Test\n'
        assert (target / 'local.env').read_text() == 'SECRET\n'
        assert (target / '.scratch' / 'notes.md').read_text() == 'notes\n'
        # Indistinguishable from a fresh clone: clean tree, tracking upstream.
        assert repo.is_dirty is False
        assert repo.current_branch == 'main'
        assert repo.branch_upstream('main') == ('origin/main', False)

    def test_a_tracked_path_already_occupied_is_refused_whole(self, tmp_path, seeded_origin):
        """git checkout declines the whole operation rather than overwriting one file, which is
        the guarantee `git clone` was standing in for when it declined the directory outright."""
        target = occupied(tmp_path, **{'README.md': 'MINE\n'})

        ok, err = self._repo(target, seeded_origin).clone_into_existing()

        assert ok is False
        assert err
        assert (target / 'README.md').read_text() == 'MINE\n'
        # The directory is left as it was found, so the next run reads it the same way this one did.
        assert (target / '.git').exists() is False
        assert sorted(p.name for p in target.iterdir()) == ['README.md']

    def test_identical_content_is_refused_too(self, tmp_path, seeded_origin):
        """The refusal is on the path, not the content. Relied on by the revert above: every file
        a checkout wrote is one it created, so removing .git cannot orphan a pre-existing file."""
        target = occupied(tmp_path, **{'README.md': '# Test\n'})

        ok, _ = self._repo(target, seeded_origin).clone_into_existing()

        assert ok is False
        assert (target / '.git').exists() is False

    def test_a_file_the_repo_neither_tracks_nor_ignores_is_kept(self, tmp_path, seeded_origin):
        """Kept, not deleted and not refused: the clone lands and the leftover shows as dirty,
        which is the vocabulary syncer already reports and already refuses to mutate."""
        target = occupied(tmp_path, **{'scratch.txt': 'mine\n'})
        repo = self._repo(target, seeded_origin)

        ok, _ = repo.clone_into_existing()

        assert ok is True
        assert (target / 'scratch.txt').read_text() == 'mine\n'
        assert repo.is_dirty is True

    def test_never_writes_where_git_state_already_lives(self, tmp_path, seeded_origin):
        """A linked worktree keeps its .git as a file, so `is_git_repo` reads False for one.
        Running `git init` there would point the path at another repo's gitdir."""
        target = occupied(tmp_path, **{'.git': 'gitdir: /somewhere/else\n'})

        ok, err = self._repo(target, seeded_origin).clone_into_existing()

        assert ok is False
        assert 'already exists' in err
        assert (target / '.git').read_text() == 'gitdir: /somewhere/else\n'

    def test_follows_the_remotes_default_branch_not_the_local_init_default(self, tmp_path, seeded_origin):
        """`git init` names the first branch from local config, which has nothing to do with
        what the remote calls its default."""
        target = occupied(tmp_path, **{'local.env': 'SECRET\n'})
        subprocess.run(['git', 'branch', '-m', 'main', 'trunk'], cwd=seeded_origin, capture_output=True)
        repo = self._repo(target, seeded_origin)

        ok, _ = repo.clone_into_existing()

        assert ok is True
        assert repo.current_branch == 'trunk'

    def test_an_unreachable_remote_leaves_the_directory_alone(self, tmp_path):
        target = occupied(tmp_path, **{'local.env': 'SECRET\n'})

        ok, err = self._repo(target, tmp_path / 'no-such-repo.git').clone_into_existing()

        assert ok is False
        assert err
        assert (target / '.git').exists() is False
        assert sorted(p.name for p in target.iterdir()) == ['local.env']
