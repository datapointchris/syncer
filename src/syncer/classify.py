"""Impure half of the pipeline: turn real git state into BranchState objects.

classify_repo() runs the read-side remediation the design calls for — a pruning fetch
that also repoints origin/HEAD — so a renamed default resolves correctly and
stale remote-tracking refs are gone before anything is classified. It performs no
mutation of local branches; that is execute()'s job (a later slice).
"""

from __future__ import annotations

from syncer.diagnose import classify_failure
from syncer.policy import BranchState
from syncer.policy import Policy
from syncer.policy import PrimaryState
from syncer.policy import Scope
from syncer.repos import BranchTracking
from syncer.repos import GitFailure
from syncer.repos import Repo
from syncer.repos import WorkingTree
from syncer.repos import fetch_repoints_head


class ClassifyError(Exception):
    """A branch's state could not be measured even though the fetch succeeded.

    Raised rather than guessed at: every fallback value available here is indistinguishable
    from a real state — (0, 0) reads as SYNCED, an empty upstream reads as NO_UPSTREAM — so
    the caller turns this into a repo-level error instead of a plausible-looking branch row.
    """

    def __init__(self, branch: str, failure: GitFailure) -> None:
        super().__init__(f'could not classify {branch}: {failure.command}')
        self.branch = branch
        self.failure = failure


def primary_from_counts(ahead: int, behind: int) -> PrimaryState:
    if ahead == behind == 0:
        return PrimaryState.SYNCED
    if behind == 0:
        return PrimaryState.AHEAD
    if ahead == 0:
        return PrimaryState.BEHIND
    return PrimaryState.DIVERGED


def classify_branch(
    repo: Repo,
    branch: str,
    *,
    default: str | None,
    current: str,
    dirty_current: bool,
    stashed: bool,
    tracking: dict[str, BranchTracking] | None = None,
) -> BranchState:
    """Measure one branch. `tracking` holds every branch the caller already read, and is read here
    for this one branch when it has not."""
    is_current = branch == current
    is_default = branch == default
    # dirty only gates the *current* branch — a non-current branch's tree isn't checked out here.
    # A linked worktree has a tree of its own and ff_worktree writes into it, so it is measured
    # separately; one `git status` per worktree-held branch, and only for those.
    dirty = dirty_current and is_current
    worktree = None if is_current else repo.worktree_for(branch)
    worktree_dirty = worktree is not None and repo.worktree_is_dirty(worktree)
    tracked = (read_tracking(repo, branch) if tracking is None else tracking).get(branch)

    if tracked is None or not tracked.upstream:
        primary = PrimaryState.NO_UPSTREAM
    elif tracked.gone:
        primary = PrimaryState.GONE
    else:
        primary = primary_from_counts(tracked.ahead, tracked.behind)

    return BranchState(
        branch=branch,
        primary=primary,
        ahead=tracked.ahead if tracked else 0,
        behind=tracked.behind if tracked else 0,
        is_current=is_current,
        is_default=is_default,
        dirty=dirty,
        stashed=stashed,
        upstream=(tracked.upstream or None) if tracked else None,
        worktree=worktree,
        worktree_dirty=worktree_dirty,
    )


def read_tracking(repo: Repo, branch: str = '') -> dict[str, BranchTracking]:
    """Every local branch against its upstream, or the one named. Raises when git could not say,
    because an empty answer would report a repo with no branches as synced."""
    tracking = repo.branch_tracking(branch)
    if tracking is None:
        raise ClassifyError(branch or 'any branch', repo.failures[-1])
    return tracking


def branches_in_scope(
    scope: Scope, default: str | None, current: str, detached: bool, tracking: dict[str, BranchTracking] | None
) -> list[str]:
    """The names to classify. `tracking` is needed only by the two scopes that cover many branches."""
    if scope == Scope.DEFAULT:
        return [default] if default else []
    if scope == Scope.CURRENT:
        return [] if detached else [current]
    tracking = tracking or {}
    if scope == Scope.TRACKED:
        # Where a tag shares a branch's name, git reads the bare name as the tag. A merge check on
        # it would then vouch for deleting commits the tag does not have, so it is left out.
        return [branch for branch, tracked in tracking.items() if tracked.upstream and tracked.short_name == branch]
    return [tracked.short_name for tracked in tracking.values()]


def tracking_for(repo: Repo, scope: Scope) -> dict[str, BranchTracking] | None:
    """Every local branch against its upstream, read only for the scopes that cover many branches."""
    return read_tracking(repo) if scope in (Scope.TRACKED, Scope.ALL) else None


def branches_out_of_scope(scope: Scope, tracking: dict[str, BranchTracking] | None) -> list[str] | None:
    """The local branches a scope leaves unclassified, or None where no branch list was read.

    A report of the classified branches alone reads as the whole repo, so a local-only branch
    holding unpushed commits under scope `tracked` would pass as synced with nothing said.
    """
    if tracking is None:
        return None
    selected = set(branches_in_scope(scope, None, '', False, tracking))
    return sorted(branch for branch in tracking if branch not in selected)


def refresh_remote(repo: Repo, policy: Policy, remotes: list[str] | None = None) -> GitFailure | None:
    """Run the read-side remediation, returning the fetch's failure if it had one.

    Split out of classify_repo so the caller can stop before classifying: every state below is
    measured against remote-tracking refs, so a dead fetch does not degrade the report, it
    invalidates it. set_head_auto's own failure is deliberately not escalated — it is
    remediation for a renamed default, not the measurement.

    One fetch does it all where origin is the only remote and git can repoint origin/HEAD itself.
    When that fetch fails for a cause diagnose names, the remote was not reached and three more
    calls would each fail the same way. Any other failure may be one refused tag, so the branches
    are then measured without tags. `remotes` is what the caller already read.
    """
    remotes = repo.remotes() if remotes is None else remotes
    # Named, because git's own choice is `.` on a branch that tracks a local one. With several
    # remotes the choice stays git's.
    remote = 'origin' if remotes == ['origin'] else None
    if remote and fetch_repoints_head():
        failure = repo.fetch_origin_whole(prune=policy.prune)
        if failure is None:
            return None
        if classify_failure(failure) is not None:
            repo.failures.append(failure)
            return failure
    failure = repo.fetch_prune(remote) if policy.prune else repo.fetch(remote)
    if failure is not None:
        return failure
    repo.fetch_tags(prune=policy.prune, remote=remote)
    repo.set_head_auto()
    return None


def classify_repo(
    repo: Repo,
    policy: Policy,
    tree: WorkingTree | None = None,
    *,
    fetched: bool = False,
    tracking: dict[str, BranchTracking] | None = None,
) -> list[BranchState]:
    """Classify every branch the policy's scope selects, after prune + set-head.

    `fetched=True` when the caller already ran refresh_remote and checked its result. `tree` and
    `tracking` are what the caller already read, and each is read here when it has not.
    """
    if not fetched:
        refresh_remote(repo, policy)

    default = repo.default_branch
    current = repo.current_branch
    detached = current == 'HEAD'
    tree = tree or repo.working_tree()
    dirty_current = tree.dirty
    stashed = tree.stashes > 0
    tracking = tracking if tracking is not None else tracking_for(repo, policy.scope)

    states = [
        classify_branch(
            repo,
            branch,
            default=default,
            current=current,
            dirty_current=dirty_current,
            stashed=stashed,
            tracking=tracking,
        )
        for branch in branches_in_scope(policy.scope, default, current, detached, tracking)
    ]

    if detached and policy.scope in (Scope.CURRENT, Scope.ALL):
        states.append(
            BranchState(
                branch='(detached)',
                primary=PrimaryState.DETACHED,
                is_current=True,
                dirty=dirty_current,
                stashed=stashed,
            )
        )

    return states
