import ast
import subprocess
from itertools import chain
from pathlib import Path

import pytest

import syncer
from syncer.classify import classify_branch
from syncer.execute import ACTION_DOCS
from syncer.execute import CHECKOUT_REFUSALS
from syncer.execute import MUTATING_ACTIONS
from syncer.execute import REFUSAL_TEXT
from syncer.execute import Outcome
from syncer.execute import Refusal
from syncer.execute import checkout_refusal
from syncer.execute import describe_refusal
from syncer.execute import dirty_refusal
from syncer.execute import execute
from syncer.execute import worktree_refusal
from syncer.policy import PROTECTED_ALLOWED
from syncer.policy import STATE_DOCS
from syncer.policy import Action
from syncer.policy import BranchState
from syncer.policy import Policy
from syncer.policy import PrimaryState
from syncer.repos import Repo
from tests.cloned_repos import make_cloned_repo

FORCE_FLAGS = ('--force', '-f', '--force-with-lease')

# Executor tests exercise actions directly, so the policy only supplies guard settings
# (merge_target); the default of None means 'the repo's default branch', as in the built-ins.
POLICY = Policy(name='test')


def git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(['git', *args], cwd=path, capture_output=True, text=True)


def make_repo(path: Path) -> Repo:
    return Repo(name='test-repo', path=path, owner='user', url='https://github.com/user/test-repo')


def commit(path: Path, filename: str, message: str, content: str | None = None) -> None:
    (path / filename).write_text(content if content is not None else f'{filename}\n')
    git(path, 'add', '.')
    git(path, 'commit', '-m', message)


def head(repo: Repo) -> str:
    return repo._git('rev-parse', 'HEAD').stdout.strip()


def state_for(repo: Repo, branch: str) -> BranchState:
    return classify_branch(
        repo,
        branch,
        default=repo.default_branch,
        current=repo.current_branch,
        dirty_current=bool(repo.uncommitted_changes),
        stashed=repo.stash_count > 0,
    )


@pytest.fixture
def cloned_repo(tmp_path):
    """A working clone of a bare remote with one pushed commit on main."""
    return make_cloned_repo(tmp_path, 'repo', remote='remote')


def second_clone_pushes(tmp_path: Path, filename: str = 'remote.txt', content: str | None = None) -> None:
    bare = tmp_path / 'remote.git'
    second = tmp_path / 'second'
    if not second.exists():
        subprocess.run(['git', 'clone', str(bare), str(second)], capture_output=True)
        git(second, 'config', 'user.email', 'test@test.com')
        git(second, 'config', 'user.name', 'Test')
    commit(second, filename, 'remote change', content)
    git(second, 'push')


class GitSpy:
    """Record every git argv issued through a Repo, so invariant tests can assert no
    --force* ever reaches git."""

    def __init__(self, repo: Repo):
        self.calls: list[tuple[str, ...]] = []
        self._original = repo._git
        repo._git = self._record  # type: ignore[method-assign]

    def _record(self, *args: str, **kwargs):
        # **kwargs so the spy stays transparent to _git's keyword-only options (probe=), rather
        # than needing an edit every time one is added.
        self.calls.append(args)
        return self._original(*args, **kwargs)

    @property
    def flat_args(self) -> list[str]:
        return list(chain.from_iterable(self.calls))


# ---------- L3: effects (in-precondition) ---------- #


class TestExecuteEffects:
    def test_pull_ff_fast_forwards_current(self, cloned_repo, tmp_path):
        second_clone_pushes(tmp_path)
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'main')
        assert state.primary == PrimaryState.BEHIND
        outcome = execute(Action.PULL_FF, state, repo, POLICY)
        assert outcome.status == 'done'
        assert state_for(repo, 'main').primary == PrimaryState.SYNCED

    def test_ff_ref_advances_noncurrent_branch(self, cloned_repo, tmp_path):
        # Create and push a feature branch, move it ahead on the remote, then leave main current.
        git(cloned_repo, 'checkout', '-b', 'feature')
        git(cloned_repo, 'push', '-u', 'origin', 'feature')
        bare = tmp_path / 'remote.git'
        second = tmp_path / 'second'
        subprocess.run(['git', 'clone', '-b', 'feature', str(bare), str(second)], capture_output=True)
        git(second, 'config', 'user.email', 'test@test.com')
        git(second, 'config', 'user.name', 'Test')
        commit(second, 'f.txt', 'feature work')
        git(second, 'push')
        git(cloned_repo, 'checkout', 'main')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'feature')
        assert state.primary == PrimaryState.BEHIND
        assert state.is_current is False
        outcome = execute(Action.FF_REF, state, repo, POLICY)
        assert outcome.status == 'done'
        assert state_for(repo, 'feature').primary == PrimaryState.SYNCED

    def test_push_publishes_ahead_commits(self, cloned_repo):
        commit(cloned_repo, 'new.py', 'feat')
        repo = make_repo(cloned_repo)
        state = state_for(repo, 'main')
        assert state.primary == PrimaryState.AHEAD
        outcome = execute(Action.PUSH, state, repo, POLICY)
        assert outcome.status == 'done'
        # After a successful push the remote-tracking ref advances → back to synced.
        assert state_for(repo, 'main').primary == PrimaryState.SYNCED

    def test_merge_push_lands_a_diverged_branch_on_its_remote_with_origin_first(self, cloned_repo, tmp_path):
        """Origin's first-parent line keeps every commit it published, and neither side's commit
        changes sha. The bare refuses a non-fast-forward, so the push landing proves no force."""
        git(tmp_path / 'remote.git', 'config', 'receive.denyNonFastForwards', 'true')
        commit(cloned_repo, 'local.py', 'feat: local work\n\nCo-authored-by: A <a@example.com>')
        second_clone_pushes(tmp_path, 'remote.py')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'main')
        assert state.primary == PrimaryState.DIVERGED
        local, remote = head(repo), git(cloned_repo, 'rev-parse', 'origin/main').stdout.strip()
        spy = GitSpy(repo)

        outcome = execute(Action.MERGE_PUSH, state, repo, POLICY)

        assert outcome.status == 'done', outcome.message
        assert not set(FORCE_FLAGS) & set(spy.flat_args)
        merge = git(tmp_path / 'remote.git', 'rev-parse', 'main').stdout.strip()
        assert head(repo) == merge
        assert git(cloned_repo, 'rev-parse', 'HEAD^1', 'HEAD^2').stdout.split() == [remote, local]
        assert git(cloned_repo, 'log', '-1', '--format=%s').stdout.strip() == f'chore: merge commit {local[:12]} into main'
        trailers = git(cloned_repo, 'log', '--no-walk', '--format=%(trailers:unfold)', 'HEAD', 'HEAD^2').stdout.strip().split('\n\n')
        assert trailers[0] == trailers[1] and 'Co-authored-by: A <a@example.com>' in trailers[0]
        assert remote in git(tmp_path / 'remote.git', 'rev-list', '--first-parent', 'main').stdout.split()
        assert state_for(repo, 'main').primary == PrimaryState.SYNCED

    def test_merge_push_never_publishes_a_commit_origin_removed(self, cloned_repo, tmp_path):
        """Origin replaced a commit this clone already pulled. Merging would push it back."""
        second_clone_pushes(tmp_path, 'remote.py')
        git(cloned_repo, 'pull')
        removed = head(make_repo(cloned_repo))
        commit(cloned_repo, 'local.py', 'local work')
        second = tmp_path / 'second'
        git(second, 'switch', '-c', 'rewrite', 'HEAD~1')
        commit(second, 'remote.py', 'remote change, rewritten', content='rewritten\n')
        git(second, 'push', 'origin', 'HEAD:refs/heads/rewrite')
        bare = tmp_path / 'remote.git'
        git(bare, 'update-ref', 'refs/heads/main', git(bare, 'rev-parse', 'rewrite').stdout.strip())
        rewritten = git(bare, 'rev-parse', 'main').stdout
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'main')
        assert state.primary == PrimaryState.DIVERGED

        outcome = execute(Action.MERGE_PUSH, state, repo, POLICY)

        assert outcome.reason is Refusal.UPSTREAM_REWROTE, outcome.message
        assert removed[:12] in outcome.message
        assert git(bare, 'rev-parse', 'main').stdout == rewritten

    def test_merge_push_merges_a_moved_base_into_the_branch_and_publishes_nothing(self, cloned_repo, tmp_path):
        """A branch tracking origin/main is work on a base that moved, so the base merges in with
        the branch first. Publishing the branch is `push`'s job."""
        git(cloned_repo, 'checkout', '-b', 'feature', '--track', 'origin/main')
        commit(cloned_repo, 'feature.py', 'feature work')
        second_clone_pushes(tmp_path, 'remote.py')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'feature')
        assert state.primary == PrimaryState.DIVERGED
        local, base = head(repo), git(cloned_repo, 'rev-parse', 'origin/main').stdout.strip()

        outcome = execute(Action.MERGE_PUSH, state, repo, POLICY)

        assert outcome.status == 'done', outcome.message
        assert git(cloned_repo, 'rev-parse', 'HEAD^1', 'HEAD^2').stdout.split() == [local, base]
        assert git(cloned_repo, 'log', '-1', '--format=%s').stdout.strip() == 'chore: merge origin/main into feature'
        assert git(tmp_path / 'remote.git', 'for-each-ref', '--format=%(refname)', 'refs/heads').stdout.split() == ['refs/heads/main']
        assert git(tmp_path / 'remote.git', 'rev-parse', 'main').stdout.strip() == base

    def test_set_upstream_push_sets_tracking(self, cloned_repo):
        git(cloned_repo, 'checkout', '-b', 'feature/new')
        commit(cloned_repo, 'x.py', 'wip')
        repo = make_repo(cloned_repo)
        state = state_for(repo, 'feature/new')
        assert state.primary == PrimaryState.NO_UPSTREAM
        outcome = execute(Action.SET_UPSTREAM_PUSH, state, repo, POLICY)
        assert outcome.status == 'done'
        assert state_for(repo, 'feature/new').upstream == 'origin/feature/new'

    def test_delete_local_removes_merged_gone_branch(self, cloned_repo):
        git(cloned_repo, 'checkout', '-b', 'feature/merged')
        git(cloned_repo, 'push', '-u', 'origin', 'feature/merged')
        git(cloned_repo, 'push', 'origin', '--delete', 'feature/merged')
        git(cloned_repo, 'checkout', 'main')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'feature/merged')
        assert state.primary == PrimaryState.GONE
        assert state.merged_into_target is True
        outcome = execute(Action.DELETE_LOCAL, state, repo, POLICY)
        assert outcome.status == 'done'
        assert 'feature/merged' not in repo.local_branches()


class TestFastForwardDispatchesOnCheckoutState:
    """fast_forward is the intent behind pull_ff and ff_ref; it must succeed in both
    checkout states, which is precisely where naming either mechanism directly fails."""

    def test_advances_the_current_branch(self, cloned_repo, tmp_path):
        second_clone_pushes(tmp_path)
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'main')
        assert state.is_current is True
        assert state.primary == PrimaryState.BEHIND
        outcome = execute(Action.FAST_FORWARD, state, repo, POLICY)
        assert outcome.status == 'done'
        assert outcome.action == Action.FAST_FORWARD
        assert state_for(repo, 'main').primary == PrimaryState.SYNCED

    def test_advances_a_non_current_branch(self, cloned_repo, tmp_path):
        git(cloned_repo, 'checkout', '-b', 'feature')
        git(cloned_repo, 'push', '-u', 'origin', 'feature')
        bare = tmp_path / 'remote.git'
        second = tmp_path / 'second'
        subprocess.run(['git', 'clone', '-b', 'feature', str(bare), str(second)], capture_output=True)
        git(second, 'config', 'user.email', 'test@test.com')
        git(second, 'config', 'user.name', 'Test')
        commit(second, 'f.txt', 'feature work')
        git(second, 'push')
        git(cloned_repo, 'checkout', 'main')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'feature')
        assert state.is_current is False
        assert state.primary == PrimaryState.BEHIND
        outcome = execute(Action.FAST_FORWARD, state, repo, POLICY)
        assert outcome.status == 'done'
        assert outcome.action == Action.FAST_FORWARD
        assert state_for(repo, 'feature').primary == PrimaryState.SYNCED

    def test_refuses_a_dirty_current_branch(self, cloned_repo, tmp_path):
        second_clone_pushes(tmp_path)
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        (cloned_repo / 'README.md').write_text('# dirty edit\n')
        before = head(repo)
        outcome = execute(Action.FAST_FORWARD, state_for(repo, 'main'), repo, POLICY)
        assert outcome.status == 'refused'
        assert outcome.reason is Refusal.DIRTY_TREE
        assert head(repo) == before

    def test_refuses_when_not_strictly_behind(self, cloned_repo, tmp_path):
        commit(cloned_repo, 'local.py', 'local')
        second_clone_pushes(tmp_path, 'remote.py')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        before = head(repo)
        outcome = execute(Action.FAST_FORWARD, state_for(repo, 'main'), repo, POLICY)
        assert outcome.status == 'refused'
        assert head(repo) == before


class TestDeleteLocalIntegrationProof:
    """A develop-centric flow never makes a feature branch an ancestor of the default branch,
    so the guard has to check the branch the work is actually integrated into — and has to
    accept the squash merges that Bitbucket and GitHub perform by default."""

    def _develop_flow(self, cloned_repo) -> None:
        git(cloned_repo, 'checkout', '-b', 'develop')
        git(cloned_repo, 'push', '-u', 'origin', 'develop')
        git(cloned_repo, 'checkout', '-b', 'feature/x')
        commit(cloned_repo, 'feature.py', 'feat')
        git(cloned_repo, 'push', '-u', 'origin', 'feature/x')
        git(cloned_repo, 'checkout', 'develop')

    def test_merged_into_target_but_not_into_default(self, cloned_repo):
        self._develop_flow(cloned_repo)
        git(cloned_repo, 'merge', '--no-ff', '-m', 'merge feature/x', 'feature/x')
        git(cloned_repo, 'push')
        git(cloned_repo, 'push', 'origin', '--delete', 'feature/x')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'feature/x')
        assert state.primary == PrimaryState.GONE
        # Default target is the repo default (main), which the branch never reaches in this flow.
        assert execute(Action.DELETE_LOCAL, state, repo, POLICY).status == 'refused'
        assert 'feature/x' in repo.local_branches()
        outcome = execute(Action.DELETE_LOCAL, state, repo, Policy(name='work', merge_target='develop'))
        assert outcome.status == 'done'
        assert 'feature/x' not in repo.local_branches()

    def test_squash_merged_into_target(self, cloned_repo):
        self._develop_flow(cloned_repo)
        git(cloned_repo, 'merge', '--squash', 'feature/x')
        git(cloned_repo, 'commit', '-m', 'squash feature/x')
        git(cloned_repo, 'push')
        git(cloned_repo, 'push', 'origin', '--delete', 'feature/x')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        assert repo.is_merged_into('feature/x', 'develop') is False  # ancestry cannot see a squash
        state = state_for(repo, 'feature/x')
        outcome = execute(Action.DELETE_LOCAL, state, repo, Policy(name='work', merge_target='develop'))
        assert outcome.status == 'done'
        assert 'feature/x' not in repo.local_branches()

    def test_refused_when_absent_from_the_target(self, cloned_repo):
        self._develop_flow(cloned_repo)
        git(cloned_repo, 'push', 'origin', '--delete', 'feature/x')  # deleted without merging
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'feature/x')
        outcome = execute(Action.DELETE_LOCAL, state, repo, Policy(name='work', merge_target='develop'))
        assert outcome.status == 'refused'
        assert outcome.reason is Refusal.NOT_INTEGRATED and 'develop' in outcome.message
        assert 'feature/x' in repo.local_branches()

    def test_refused_for_the_merge_target_itself(self, cloned_repo):
        """contains_branch(develop, develop) is trivially true, so without an explicit guard a
        deleted origin/develop would take the local trunk with it."""
        self._develop_flow(cloned_repo)
        git(cloned_repo, 'checkout', 'main')
        git(cloned_repo, 'push', 'origin', '--delete', 'develop')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'develop')
        assert state.primary == PrimaryState.GONE
        outcome = execute(Action.DELETE_LOCAL, state, repo, Policy(name='work', merge_target='develop'))
        assert outcome.status == 'refused'
        assert outcome.reason is Refusal.DELETE_MERGE_TARGET
        assert 'develop' in repo.local_branches()


# ---------- L3: refusals (out-of-precondition → no mutation) ---------- #


class TestExecuteRefusals:
    def test_pull_ff_refused_when_dirty(self, cloned_repo, tmp_path):
        second_clone_pushes(tmp_path)
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        (cloned_repo / 'README.md').write_text('# dirty edit\n')
        before = head(repo)
        state = state_for(repo, 'main')
        outcome = execute(Action.PULL_FF, state, repo, POLICY)
        assert outcome.status == 'refused'
        assert outcome.reason is Refusal.DIRTY_TREE
        assert head(repo) == before  # invariant 2: tree/HEAD untouched

    def test_pull_ff_refused_when_diverged(self, cloned_repo, tmp_path):
        commit(cloned_repo, 'local.py', 'local')
        second_clone_pushes(tmp_path, 'remote.py')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        before = head(repo)
        state = state_for(repo, 'main')
        outcome = execute(Action.PULL_FF, state, repo, POLICY)
        assert outcome.status == 'refused'  # invariant 3: not strictly behind
        assert head(repo) == before

    def test_ff_ref_refused_on_current_branch(self, cloned_repo, tmp_path):
        second_clone_pushes(tmp_path)
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'main')  # main is current and behind
        outcome = execute(Action.FF_REF, state, repo, POLICY)
        assert outcome.status == 'refused'

    def test_push_refused_when_diverged(self, cloned_repo, tmp_path):
        commit(cloned_repo, 'local.py', 'local')
        second_clone_pushes(tmp_path, 'remote.py')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'main')
        outcome = execute(Action.PUSH, state, repo, POLICY)
        assert outcome.status == 'refused'

    def test_push_refused_when_dirty(self, cloned_repo):
        commit(cloned_repo, 'new.py', 'feat')
        (cloned_repo / 'dirty.txt').write_text('uncommitted\n')
        git(cloned_repo, 'add', 'dirty.txt')
        repo = make_repo(cloned_repo)
        state = state_for(repo, 'main')
        outcome = execute(Action.PUSH, state, repo, POLICY)
        assert outcome.status == 'refused'
        assert outcome.reason is Refusal.DIRTY_TREE

    def test_delete_local_refused_when_not_merged(self, cloned_repo):
        git(cloned_repo, 'checkout', '-b', 'feature/unmerged')
        commit(cloned_repo, 'extra.py', 'extra')  # diverges from main
        git(cloned_repo, 'push', '-u', 'origin', 'feature/unmerged')
        git(cloned_repo, 'push', 'origin', '--delete', 'feature/unmerged')
        git(cloned_repo, 'checkout', 'main')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'feature/unmerged')
        assert state.primary == PrimaryState.GONE
        outcome = execute(Action.DELETE_LOCAL, state, repo, POLICY)
        assert outcome.status == 'refused'
        assert 'feature/unmerged' in repo.local_branches()  # not deleted

    def test_delete_local_refused_on_default_branch(self, cloned_repo):
        repo = make_repo(cloned_repo)
        # Hand-build a GONE state for main to prove the ¬default guard holds.
        state = BranchState(branch='main', primary=PrimaryState.GONE, is_default=True, merged_into_target=True)
        outcome = execute(Action.DELETE_LOCAL, state, repo, POLICY)
        assert outcome.status == 'refused'
        assert 'main' in repo.local_branches()


# ---------- L3/L4: hard-invariant enforcement ---------- #


class TestInvariants:
    def test_merge_push_conflict_changes_nothing(self, cloned_repo, tmp_path):
        """Invariant 4: the conflict is found before any write, so there is nothing to abort."""
        commit(cloned_repo, 'README.md', 'local edit', content='local\n')
        second_clone_pushes(tmp_path, 'README.md', content='remote\n')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'main')
        assert state.primary == PrimaryState.DIVERGED
        refs_before = git(cloned_repo, 'for-each-ref').stdout
        remote_before = git(tmp_path / 'remote.git', 'rev-parse', 'main').stdout

        outcome = execute(Action.MERGE_PUSH, state, repo, POLICY)

        assert outcome.status == 'refused'
        assert outcome.reason is Refusal.MERGE_CONFLICT
        assert 'README.md' in outcome.message
        assert git(cloned_repo, 'for-each-ref').stdout == refs_before
        assert git(tmp_path / 'remote.git', 'rev-parse', 'main').stdout == remote_before
        assert repo.uncommitted_changes == []
        assert not (cloned_repo / '.git' / 'MERGE_HEAD').exists()
        assert repo.failures == []

    def test_no_force_flag_ever_issued(self, cloned_repo, tmp_path):
        """Sweep every action against a battery of real states; assert git never sees --force*."""
        # Build a diverged main and a gone feature branch in one repo.
        git(cloned_repo, 'checkout', '-b', 'feature/gone')
        git(cloned_repo, 'push', '-u', 'origin', 'feature/gone')
        git(cloned_repo, 'push', 'origin', '--delete', 'feature/gone')
        git(cloned_repo, 'checkout', 'main')
        commit(cloned_repo, 'README.md', 'local', content='local\n')
        second_clone_pushes(tmp_path, 'README.md', content='remote\n')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        spy = GitSpy(repo)

        for branch in ('main', 'feature/gone'):
            state = state_for(repo, branch)
            for action in Action:
                execute(action, state, repo, POLICY)

        for flag in FORCE_FLAGS:
            assert flag not in spy.flat_args, f'{flag} was issued to git'
        assert not any(arg.startswith('--force') for arg in spy.flat_args)

    def test_dirty_tree_never_mutated_across_actions(self, cloned_repo, tmp_path):
        """With a dirty current tree, no mutating action may change HEAD or the tree."""
        second_clone_pushes(tmp_path)
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        (cloned_repo / 'README.md').write_text('# dirty\n')
        before_head = head(repo)
        before_dirty = repo.uncommitted_changes
        state = state_for(repo, 'main')
        for action in (Action.FAST_FORWARD, Action.PULL_FF, Action.MERGE_PUSH, Action.PUSH):
            outcome = execute(action, state, repo, POLICY)
            assert outcome.status == 'refused'
        assert head(repo) == before_head
        assert repo.uncommitted_changes == before_dirty


# ---------- non-mutating actions ---------- #


class TestNonMutatingActions:
    def test_skip(self, cloned_repo):
        repo = make_repo(cloned_repo)
        outcome = execute(Action.SKIP, state_for(repo, 'main'), repo, POLICY)
        assert outcome.status == 'skipped'

    def test_report(self, cloned_repo):
        repo = make_repo(cloned_repo)
        outcome = execute(Action.REPORT, state_for(repo, 'main'), repo, POLICY)
        assert outcome.status == 'reported'

    def test_prompt_degrades_to_report(self, cloned_repo):
        repo = make_repo(cloned_repo)
        outcome = execute(Action.PROMPT, state_for(repo, 'main'), repo, POLICY)
        assert outcome.status == 'reported'
        assert isinstance(outcome, Outcome)


class TestDirtyRefusalMatchesExecute:
    """dirty_refusal() mirrors invariant 2 for the reporter, so a report-only run does not
    promise a push that a dirty tree is going to make apply decline.

    A mirror can drift from what it mirrors, and this is the drift that matters: the report is
    only worth reading if the arrow it prints is what the next command does. Both directions are
    asserted here rather than trusting the two to be edited together.
    """

    def _dirty(self, repo_path: Path) -> None:
        (repo_path / 'README.md').write_text('# Test\nuncommitted\n')

    def test_no_action_refuses_for_dirt_the_reporter_would_not_predict(self, cloned_repo):
        repo = make_repo(cloned_repo)
        self._dirty(cloned_repo)
        state = state_for(repo, 'main')
        for action in MUTATING_ACTIONS:
            outcome = execute(action, state, repo, POLICY)
            if outcome.reason is Refusal.DIRTY_TREE:
                assert dirty_refusal(action, state, dirty=True) is not None, (
                    f'{action.value} refuses on a dirty tree but the report shows it unblocked'
                )

    def test_ff_ref_really_is_indifferent_to_the_tree(self, cloned_repo, tmp_path):
        """The one exemption in _WORKTREE_SAFE, proved rather than asserted: update-ref moves a
        ref that is not checked out, so it succeeds on a tree every other mutator refuses."""
        git(cloned_repo, 'checkout', '-b', 'feature')
        git(cloned_repo, 'push', '-u', 'origin', 'feature')
        git(cloned_repo, 'checkout', 'main')
        second = tmp_path / 'second'
        subprocess.run(['git', 'clone', '-b', 'feature', str(tmp_path / 'remote.git'), str(second)], capture_output=True)
        git(second, 'config', 'user.email', 'test@test.com')
        git(second, 'config', 'user.name', 'Test')
        commit(second, 'remote.txt', 'remote change')
        git(second, 'push')

        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        self._dirty(cloned_repo)
        state = state_for(repo, 'feature')
        assert state.primary == PrimaryState.BEHIND
        assert repo.is_dirty

        assert dirty_refusal(Action.FF_REF, state, dirty=True) is None
        assert dirty_refusal(Action.FAST_FORWARD, state, dirty=True) is None  # dispatches to ff_ref
        assert execute(Action.FAST_FORWARD, state, repo, POLICY).status == 'done'

    def test_delete_local_really_is_indifferent_to_the_tree(self, cloned_repo):
        """The second exemption in TREE_INDEPENDENT, proved the same way. Uncommitted changes
        belong to a tree, never to a branch, so a dirty tree is no evidence about the ref being
        deleted — and refusing on it left every merged branch in a repo with work in progress
        uncollectable, which on a repo somebody works in daily is permanently."""
        git(cloned_repo, 'checkout', '-b', 'merged-then-deleted')
        git(cloned_repo, 'push', '-u', 'origin', 'merged-then-deleted')
        git(cloned_repo, 'checkout', 'main')
        git(cloned_repo, 'push', 'origin', '--delete', 'merged-then-deleted')

        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        self._dirty(cloned_repo)
        state = state_for(repo, 'merged-then-deleted')
        assert state.primary == PrimaryState.GONE
        assert repo.is_dirty
        before_dirty = repo.uncommitted_changes

        assert dirty_refusal(Action.DELETE_LOCAL, state, dirty=True) is None
        assert execute(Action.DELETE_LOCAL, state, repo, POLICY).status == 'done'
        assert 'merged-then-deleted' not in repo.local_branches()
        assert repo.uncommitted_changes == before_dirty  # the work in the tree is untouched

    def test_a_clean_tree_blocks_nothing(self, cloned_repo):
        repo = make_repo(cloned_repo)
        state = state_for(repo, 'main')
        assert all(dirty_refusal(action, state, dirty=False) is None for action in Action)

    def test_non_mutating_actions_are_never_blocked_by_dirt(self, cloned_repo):
        """skip/report/prompt write nothing, so a dirty tree has no bearing on them — marking
        them 'would refuse' would put a refusal on the row of every dirty repo that is otherwise
        perfectly synced."""
        repo = make_repo(cloned_repo)
        self._dirty(cloned_repo)
        state = state_for(repo, 'main')
        for action in set(Action) - MUTATING_ACTIONS:
            assert dirty_refusal(action, state, dirty=True) is None, action


# ---------- linked worktrees (invariant 9) ---------- #


def worktree_behind(cloned_repo: Path, tmp_path: Path, branch: str = 'wt-branch') -> tuple[Repo, Path]:
    """A branch checked out in a linked worktree, one commit behind its upstream.

    The exact shape the fast-forward path meets on a machine that uses worktrees at all: from the
    main checkout the branch is not current, which is the condition ff_ref reads as 'no tree to
    disturb'.
    """
    git(cloned_repo, 'push', 'origin', f'main:refs/heads/{branch}')
    git(cloned_repo, 'fetch')
    git(cloned_repo, 'branch', branch, f'origin/{branch}')
    worktree = tmp_path / 'linked'
    git(cloned_repo, 'worktree', 'add', str(worktree), branch)

    second = tmp_path / 'second'
    subprocess.run(['git', 'clone', '-b', branch, str(tmp_path / 'remote.git'), str(second)], capture_output=True)
    git(second, 'config', 'user.email', 'test@test.com')
    git(second, 'config', 'user.name', 'Test')
    commit(second, 'remote.txt', 'remote change')
    git(second, 'push')

    repo = make_repo(cloned_repo)
    repo.fetch_prune()
    return repo, worktree


def worktree_gone(cloned_repo: Path, tmp_path: Path, branch: str = 'wt-gone') -> tuple[Repo, Path]:
    """A merged branch whose remote is deleted, still checked out in a linked worktree.

    The shape a worktree-per-branch workflow leaves behind on every merged PR: nothing is wrong
    with the branch, delete_local's whole guard passes, and the only thing standing in the way is
    the worktree still holding the ref.
    """
    git(cloned_repo, 'push', 'origin', f'main:refs/heads/{branch}')
    git(cloned_repo, 'fetch')
    git(cloned_repo, 'branch', branch, f'origin/{branch}')
    worktree = tmp_path / 'linked-gone'
    git(cloned_repo, 'worktree', 'add', str(worktree), branch)
    git(cloned_repo, 'push', 'origin', '--delete', branch)

    repo = make_repo(cloned_repo)
    repo.fetch_prune()
    return repo, worktree


class TestWorktreeCheckout:
    """Invariant 9. `is_current` is this checkout's HEAD alone, so a branch a linked worktree
    holds reads as 'not checked out' — and update-ref is the mechanism git does not protect at
    all, unlike `branch -f` and `branch -D` which refuse for themselves.

    Left unguarded this moved a live worktree's HEAD while its index stayed at the old commit,
    so files added by the new commit showed up staged for deletion in a tree syncer never
    measured the dirtiness of. Proved against real worktrees rather than a mocked ref, because
    the whole failure was a wrong belief about what git does here.
    """

    def test_ff_ref_refuses_and_the_worktree_is_untouched(self, cloned_repo, tmp_path):
        repo, worktree = worktree_behind(cloned_repo, tmp_path)
        state = state_for(repo, 'wt-branch')
        assert state.primary == PrimaryState.BEHIND
        before = git(worktree, 'rev-parse', 'HEAD').stdout.strip()

        outcome = execute(Action.FF_REF, state, repo, POLICY)

        assert outcome.status == 'refused'
        assert outcome.reason is Refusal.WORKTREE_CHECKOUT
        assert git(worktree, 'rev-parse', 'HEAD').stdout.strip() == before
        # The real damage was never the ref — it was the tree left describing a commit it no
        # longer pointed at, which a bare HEAD check would not have caught.
        assert git(worktree, 'status', '--porcelain').stdout == ''

    def test_fast_forward_dispatches_into_the_worktree_instead_of_refusing(self, cloned_repo, tmp_path):
        """The intent takes the mechanism that fits where the branch is checked out, and for a
        linked worktree that is a merge inside it. The ref moving is the easy half — the half
        that matters is the index and tree moving with it, which is exactly what update-ref
        failed to do and why writing the ref from outside is still forbidden."""
        repo, worktree = worktree_behind(cloned_repo, tmp_path)
        state = state_for(repo, 'wt-branch')
        assert state.primary == PrimaryState.BEHIND

        outcome = execute(Action.FAST_FORWARD, state, repo, POLICY)

        assert outcome.status == 'done'
        upstream = git(cloned_repo, 'rev-parse', 'origin/wt-branch').stdout.strip()
        assert git(worktree, 'rev-parse', 'HEAD').stdout.strip() == upstream
        assert git(worktree, 'status', '--porcelain').stdout == ''
        assert (worktree / 'remote.txt').exists()  # the new commit's file is really on disk

    def test_the_report_predicts_the_ff_ref_refusal_and_not_the_intent(self, cloned_repo, tmp_path):
        """The mirror splits where the dispatch does. Writing the ref from outside is still
        refused; the intent is not, because it no longer takes that route."""
        repo, _ = worktree_behind(cloned_repo, tmp_path)
        state = state_for(repo, 'wt-branch')
        assert state.worktree is not None
        assert state.worktree_dirty is False
        assert worktree_refusal(Action.FF_REF, state) is Refusal.WORKTREE_CHECKOUT
        assert worktree_refusal(Action.FAST_FORWARD, state) is None

    def test_a_dirty_worktree_refuses_and_the_report_predicts_it(self, cloned_repo, tmp_path):
        """The one gate between a worktree-held branch and an ordinary fast-forward. It is the
        worktree's own tree — the main checkout's dirtiness has no bearing either way, which is
        the whole reason a worktree exists."""
        repo, worktree = worktree_behind(cloned_repo, tmp_path)
        (worktree / 'scratch.txt').write_text('work in progress\n')
        state = state_for(repo, 'wt-branch')
        before = git(worktree, 'rev-parse', 'HEAD').stdout.strip()

        assert state.worktree_dirty is True
        assert worktree_refusal(Action.FAST_FORWARD, state) is Refusal.WORKTREE_DIRTY

        outcome = execute(Action.FAST_FORWARD, state, repo, POLICY)

        assert outcome.status == 'refused'
        assert outcome.reason is Refusal.WORKTREE_DIRTY
        assert git(worktree, 'rev-parse', 'HEAD').stdout.strip() == before
        assert (worktree / 'scratch.txt').read_text() == 'work in progress\n'

    def test_ff_worktree_refuses_a_branch_no_worktree_holds(self, cloned_repo, tmp_path):
        """The mechanism's own side of the split, so naming it in a rule cannot reach a branch
        it does not cover — the reason rules name the intent."""
        repo, _ = worktree_behind(cloned_repo, tmp_path)
        state = state_for(repo, 'main')
        assert state.worktree is None
        assert worktree_refusal(Action.FF_WORKTREE, state) is Refusal.NO_WORKTREE
        assert execute(Action.FF_WORKTREE, state, repo, POLICY).reason is Refusal.NO_WORKTREE

    def test_a_dirty_main_checkout_does_not_block_the_worktree(self, cloned_repo, tmp_path):
        """The inverse of the guard above, and the case that makes it worth having: syncer's own
        repo had 16 uncommitted files in the main checkout while every worktree was clean."""
        repo, worktree = worktree_behind(cloned_repo, tmp_path)
        (cloned_repo / 'README.md').write_text('# uncommitted, in the main checkout\n')
        state = state_for(repo, 'wt-branch')
        assert repo.is_dirty
        assert state.worktree_dirty is False

        assert dirty_refusal(Action.FF_WORKTREE, state, dirty=True) is None
        assert execute(Action.FAST_FORWARD, state, repo, POLICY).status == 'done'
        assert git(worktree, 'status', '--porcelain').stdout == ''

    def test_an_ordinary_non_current_branch_still_fast_forwards(self, cloned_repo, tmp_path):
        """The guard must cost nothing where no worktree is involved — otherwise it would refuse
        every non-current branch and disable ff_ref outright."""
        git(cloned_repo, 'checkout', '-b', 'feature')
        git(cloned_repo, 'push', '-u', 'origin', 'feature')
        git(cloned_repo, 'checkout', 'main')
        second_clone_pushes(tmp_path)
        second = tmp_path / 'second'
        git(second, 'checkout', '-b', 'feature', 'origin/feature')
        commit(second, 'more.txt', 'on feature')
        git(second, 'push', 'origin', 'feature')

        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'feature')
        assert state.worktree is None
        assert worktree_refusal(Action.FF_REF, state) is None
        assert execute(Action.FF_REF, state, repo, POLICY).status == 'done'

    def test_unreadable_worktree_list_refuses_rather_than_proceeds(self, cloned_repo, tmp_path):
        """Cannot-verify has to answer the way that refuses, the same polarity as is_dirty. The
        opposite reading is what made a failed `git status` mean permission to mutate."""
        repo, worktree = worktree_behind(cloned_repo, tmp_path)
        state = state_for(repo, 'wt-branch')
        before = git(worktree, 'rev-parse', 'HEAD').stdout.strip()
        repo.__dict__['linked_worktree_branches'] = None  # as if `git worktree list` had failed

        outcome = execute(Action.FF_REF, state, repo, POLICY)

        assert outcome.reason is Refusal.WORKTREE_CHECKOUT
        assert git(worktree, 'rev-parse', 'HEAD').stdout.strip() == before

    def test_git_refuses_the_destructive_paths_too(self, cloned_repo, tmp_path):
        """git's own refusal, established rather than assumed. It is why the ref never moves —
        and, on its own, not why syncer refuses: see the delete_local tests below."""
        repo, worktree = worktree_behind(cloned_repo, tmp_path)
        assert git(cloned_repo, 'branch', '-D', 'wt-branch').returncode != 0
        assert git(cloned_repo, 'branch', '-f', 'wt-branch', 'origin/wt-branch').returncode != 0
        assert git(worktree, 'rev-parse', '--abbrev-ref', 'HEAD').stdout.strip() == 'wt-branch'

    def test_delete_local_refuses_a_branch_a_worktree_holds(self, cloned_repo, tmp_path):
        """Inheriting git's refusal is not the same as making one. git returns it as a failure
        carrying prose, so the outcome was `failed` with no key on it — and the reporter, which
        runs no git at all, could not predict it, printing `gone → delete_local` on a row apply
        was always going to bounce."""
        repo, worktree = worktree_gone(cloned_repo, tmp_path)
        state = state_for(repo, 'wt-gone')
        assert state.primary == PrimaryState.GONE

        outcome = execute(Action.DELETE_LOCAL, state, repo, POLICY)

        assert outcome.status == 'refused'
        assert outcome.reason is Refusal.WORKTREE_CHECKOUT
        assert 'wt-gone' in repo.local_branches()
        assert git(worktree, 'rev-parse', '--abbrev-ref', 'HEAD').stdout.strip() == 'wt-gone'

    def test_the_report_predicts_the_delete_refusal(self, cloned_repo, tmp_path):
        repo, _ = worktree_gone(cloned_repo, tmp_path)
        state = state_for(repo, 'wt-gone')
        assert worktree_refusal(Action.DELETE_LOCAL, state) is Refusal.WORKTREE_CHECKOUT

    def test_removing_the_worktree_is_all_that_stands_in_the_way(self, cloned_repo, tmp_path):
        """The rest of the guard passes, which is what makes the refusal worth a remedy rather
        than a full stop: the branch is merged and the remote is gone."""
        repo, worktree = worktree_gone(cloned_repo, tmp_path)
        assert git(cloned_repo, 'worktree', 'remove', str(worktree)).returncode == 0

        repo = make_repo(cloned_repo)
        outcome = execute(Action.DELETE_LOCAL, state_for(repo, 'wt-gone'), repo, POLICY)

        assert outcome.status == 'done'
        assert 'wt-gone' not in repo.local_branches()


def current_and_gone(cloned_repo: Path, tmp_path: Path) -> tuple[Repo, BranchState]:
    """A branch whose remote was deleted, still checked out here. Its own clone, so the caller's
    checkout stays on main and the other states in a battery keep their meaning.

    This is the only shape that reaches DELETE_CURRENT. On any branch that is not gone, NOT_GONE
    answers first, so a fixture on `main` walks past the guard without ever testing it.
    """
    origin = git(cloned_repo, 'remote', 'get-url', 'origin').stdout.strip()
    second = tmp_path / 'gone-clone'
    subprocess.run(['git', 'clone', origin, str(second)], capture_output=True)
    git(second, 'config', 'user.email', 'test@test.com')
    git(second, 'config', 'user.name', 'Test')
    git(second, 'checkout', '-b', 'feature/gone')
    git(second, 'push', '-u', 'origin', 'feature/gone')
    git(second, 'push', 'origin', '--delete', 'feature/gone')

    repo = make_repo(second)
    repo.fetch_prune()
    return repo, state_for(repo, 'feature/gone')


class TestCheckoutRefusal:
    """The static current/non-current gate, mirrored for the report. mirror's
    `*:diverged = merge_push` selects every diverged branch, and execute refuses each one not
    checked out here."""

    def test_merge_push_is_predicted_refused_off_the_current_branch(self, cloned_repo):
        repo = make_repo(cloned_repo)
        state = state_for(repo, 'main').model_copy(update={'is_current': False})
        assert checkout_refusal(Action.MERGE_PUSH, state) is Refusal.NOT_CURRENT
        assert checkout_refusal(Action.PULL_FF, state) is Refusal.NOT_CURRENT

    def test_ff_ref_is_predicted_refused_on_it(self, cloned_repo):
        repo = make_repo(cloned_repo)
        state = state_for(repo, 'main')
        assert state.is_current
        assert checkout_refusal(Action.FF_REF, state) is Refusal.IS_CURRENT

    def test_fast_forward_is_never_gated_on_checkout(self, cloned_repo):
        """It dispatches between the mechanisms precisely so neither side of the split refuses
        it, which is why policies name the intent."""
        repo = make_repo(cloned_repo)
        current = state_for(repo, 'main')
        assert checkout_refusal(Action.FAST_FORWARD, current) is None
        assert checkout_refusal(Action.FAST_FORWARD, current.model_copy(update={'is_current': False})) is None

    def test_delete_local_is_predicted_refused_on_the_current_branch(self, cloned_repo, tmp_path):
        """`mirror`'s `*:gone = delete_local` selects the branch you are standing on too.

        The mirror was silent here, so a current branch whose remote had been deleted printed
        `gone → delete_local` and apply refused every time — the arrow that promises an action
        apply never makes, which is the failure this whole gate exists to prevent.
        """
        repo, state = current_and_gone(cloned_repo, tmp_path)

        assert state.is_current
        assert state.primary == 'gone'
        assert checkout_refusal(Action.DELETE_LOCAL, state) is Refusal.DELETE_CURRENT
        assert execute(Action.DELETE_LOCAL, state, repo, POLICY).reason is Refusal.DELETE_CURRENT
        assert 'feature/gone' in repo.local_branches()

    def test_the_mirror_agrees_with_execute_for_every_action(self, cloned_repo, tmp_path):
        """Both directions, as the dirty mirror does.

        Over-predicting puts a refusal on a row apply would have cleared. Under-predicting is the
        worse half and is what the second assertion catches: the report draws an arrow, apply
        declines, and the only part of a row anyone acts on was wrong. CHECKOUT_REFUSALS is what
        makes that direction expressible — a mutator refusing with one of those is a fact about
        which branch is checked out, so the mirror owed the reporter a prediction of it.

        The gone-and-current repo is in the battery because it is the state DELETE_CURRENT needs
        and no other fixture reaches it. Without it the guard is unreachable behind NOT_GONE, and
        the loop passes over a branch that was never the shape in question.
        """
        plain = make_repo(cloned_repo)
        gone_repo, gone_state = current_and_gone(cloned_repo, tmp_path)
        batteries = [
            (plain, state_for(plain, 'main')),
            (plain, state_for(plain, 'main').model_copy(update={'is_current': False})),
            (gone_repo, gone_state),
            (gone_repo, gone_state.model_copy(update={'is_current': False})),
        ]

        for repo, state in batteries:
            for action in MUTATING_ACTIONS:
                predicted = checkout_refusal(action, state)
                reason = execute(action, state, repo, POLICY).reason
                if predicted is not None:
                    assert reason is predicted, f'{action} over-predicted'
                if reason in CHECKOUT_REFUSALS:
                    assert predicted is reason, f'{action} refused on checkout with no prediction'


# ---------- protected branches (invariant 8) ---------- #


class TestProtectedBranches:
    """Protecting a shared branch used to rely on remembering an exact-name rule for it; forget
    one under a fallback like '*:ahead = push' and a stray local commit reaches it. This is the
    guard that makes it structural, checked centrally before any action dispatches."""

    def test_push_is_refused_and_the_remote_is_untouched(self, cloned_repo, tmp_path):
        git(cloned_repo, 'checkout', '-b', 'develop')
        git(cloned_repo, 'push', '-u', 'origin', 'develop')
        commit(cloned_repo, 'local.txt', 'local work')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'develop')
        assert state.primary == PrimaryState.AHEAD
        remote_head_before = git(tmp_path / 'remote.git', 'rev-parse', 'develop').stdout.strip()

        outcome = execute(Action.PUSH, state, repo, Policy(name='p', protected=['develop']))
        assert outcome.status == 'refused'
        assert outcome.reason is Refusal.PROTECTED and 'develop' in outcome.message
        assert git(tmp_path / 'remote.git', 'rev-parse', 'develop').stdout.strip() == remote_head_before

    def test_fast_forward_still_runs(self, cloned_repo, tmp_path):
        """Protection stops publishing and destroying, not catching up. Advancing to what the
        upstream already contains does neither — and refusing it would make the setting useless
        for exactly the long-lived branches it exists to protect."""
        second_clone_pushes(tmp_path)
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'main')
        assert state.primary == PrimaryState.BEHIND

        outcome = execute(Action.FAST_FORWARD, state, repo, Policy(name='p', protected=['main']))
        assert outcome.status == 'done'
        assert state_for(repo, 'main').primary == PrimaryState.SYNCED

    def test_delete_local_is_refused_on_a_protected_branch(self, cloned_repo, tmp_path):
        git(cloned_repo, 'checkout', '-b', 'release/1.0')
        git(cloned_repo, 'push', '-u', 'origin', 'release/1.0')
        git(cloned_repo, 'push', 'origin', '--delete', 'release/1.0')
        git(cloned_repo, 'checkout', 'main')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'release/1.0')
        assert state.primary == PrimaryState.GONE

        outcome = execute(Action.DELETE_LOCAL, state, repo, Policy(name='p', protected=['release/*']))
        assert outcome.status == 'refused'
        assert outcome.reason is Refusal.PROTECTED and 'release/*' in outcome.message
        assert 'release/1.0' in repo.local_branches()

    def test_glob_patterns_match_like_rule_selectors(self, cloned_repo):
        repo = make_repo(cloned_repo)
        state = state_for(repo, 'main')
        assert execute(Action.PUSH, state, repo, Policy(name='p', protected=['ma*'])).reason is Refusal.PROTECTED
        # A non-matching pattern leaves the action to its own preconditions, whatever they say.
        assert execute(Action.PUSH, state, repo, Policy(name='p', protected=['release/*'])).reason is not Refusal.PROTECTED

    def test_every_publishing_action_is_refused(self, cloned_repo, tmp_path):
        """Iterate Action rather than listing the mutators: PROTECTED_ALLOWED is an allowlist, so
        an action added later is refused by default and this test proves it stays that way."""
        git(cloned_repo, 'checkout', '-b', 'develop')
        commit(cloned_repo, 'local.txt', 'local work')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        spy = GitSpy(repo)
        state = state_for(repo, 'develop')
        policy = Policy(name='p', protected=['develop'])
        head_before = head(repo)

        for action in Action:
            outcome = execute(action, state, repo, policy)
            if action in PROTECTED_ALLOWED:
                assert outcome.reason is not Refusal.PROTECTED
            else:
                assert outcome.status == 'refused', action
                assert outcome.reason is Refusal.PROTECTED, action

        assert head(repo) == head_before
        # A refusal is decided before dispatch, so no mutating git command is even attempted.
        assert not any(arg in ('push', 'branch', 'update-ref', 'commit-tree') for arg in spy.flat_args)

    def test_an_unprotected_policy_changes_nothing(self, cloned_repo, tmp_path):
        second_clone_pushes(tmp_path)
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = state_for(repo, 'main')
        assert execute(Action.FAST_FORWARD, state, repo, POLICY).status == 'done'


class TestActionDocs:
    """ACTION_DOCS is user-facing reference material for a tool whose product is trust, so every
    claim in it is checked against the guards rather than maintained alongside them."""

    def test_every_action_is_documented(self):
        """A new Action fails here rather than rendering a blank record in `policy actions show`."""
        assert set(ACTION_DOCS) == set(Action)

    def test_every_state_is_documented(self):
        """Same, for the state meanings `policy rules` groups its table by."""
        assert set(STATE_DOCS) == set(PrimaryState)

    def test_only_mutators_declare_what_they_run(self):
        for action, doc in ACTION_DOCS.items():
            assert (doc.runs is not None) == (action in MUTATING_ACTIONS), action

    def _clone(self, tmp_path: Path, tag: str) -> Path:
        path = tmp_path / f'c-{tag}'
        subprocess.run(['git', 'clone', str(tmp_path / 'remote.git'), str(path)], capture_output=True)
        git(path, 'config', 'user.email', 'test@test.com')
        git(path, 'config', 'user.name', 'Test')
        return path

    def _advance_origin(self, path: Path, tag: str) -> str:
        """Push one commit to origin/main from this clone; return the sha main sat at before.

        Self-contained rather than using the shared second-clone helper: as soon as any case
        pushes main from a different clone, that helper is behind and its push is rejected — with
        output captured, so it fails silently and the next fixture is quietly the wrong state.
        """
        git(path, 'fetch', 'origin')
        git(path, 'checkout', '-B', 'main', 'origin/main')
        before = git(path, 'rev-parse', 'HEAD').stdout.strip()
        commit(path, f'adv-{tag}.txt', 'advance')
        git(path, 'push', 'origin', 'main')
        return before

    def _case(self, state: PrimaryState, tmp_path: Path, tag: str) -> tuple[Repo, str]:
        """A repo genuinely in `state`, freshly built. The guards read live git, so a BranchState
        merely asserting a state would prove nothing — and a successful action mutates the repo,
        so every (state, action) pair needs its own."""
        path = self._clone(tmp_path, tag)
        if state is PrimaryState.NO_UPSTREAM:
            git(path, 'checkout', '-b', 'orphan')
            commit(path, 'orphan.txt', 'orphan')
            return make_repo(path), 'orphan'
        if state is PrimaryState.GONE:
            git(path, 'checkout', '-b', 'feature')
            commit(path, 'feature.txt', 'feature')
            git(path, 'push', '-u', 'origin', 'feature')
            git(path, 'checkout', 'main')
            git(path, 'merge', 'feature')
            git(path, 'push', 'origin', 'main')
            git(path, 'push', 'origin', '--delete', 'feature')
            git(path, 'fetch', '--prune', 'origin')
            return make_repo(path), 'feature'
        if state in (PrimaryState.BEHIND, PrimaryState.DIVERGED):
            before = self._advance_origin(path, tag)
            git(path, 'checkout', '-B', 'main', before)
        if state in (PrimaryState.AHEAD, PrimaryState.DIVERGED):
            commit(path, f'local-{tag}.txt', 'local')
        return make_repo(path), 'main'

    def _behind_noncurrent(self, tmp_path: Path, tag: str) -> tuple[Repo, str]:
        """A behind branch that is *not* checked out — the only shape ff_ref can act on, and
        without it applies_to={behind} would look unreachable for it."""
        path = self._clone(tmp_path, tag)
        before = self._advance_origin(path, tag)
        git(path, 'branch', 'stale', before)
        git(path, 'branch', '--set-upstream-to=origin/main', 'stale')
        return make_repo(path), 'stale'

    def _behind_worktree(self, tmp_path: Path, tag: str) -> tuple[Repo, str]:
        """The same branch, checked out in a clean linked worktree — the only shape ff_worktree
        can act on. This is what `worktree new` leaves behind on any branch you have not
        committed to yet: made off origin/main, tracking it, drifting as main moves."""
        path = self._clone(tmp_path, tag)
        before = self._advance_origin(path, tag)
        git(path, 'branch', 'parked', before)
        git(path, 'branch', '--set-upstream-to=origin/main', 'parked')
        git(path, 'worktree', 'add', str(tmp_path / f'wt-{tag}'), 'parked')
        return make_repo(path), 'parked'

    # Every state, plus the checkout variants that change which mechanism can act. There is one
    # per place a branch can be checked out, so this list grows with the dispatch.
    CASES = (
        *(state for state in PrimaryState if state is not PrimaryState.DETACHED),
        'behind-noncurrent',
        'behind-worktree',
    )

    _VARIANTS = {'behind-noncurrent': _behind_noncurrent, 'behind-worktree': _behind_worktree}

    def _build(self, case, tmp_path: Path, tag: str) -> tuple[Repo, str, PrimaryState]:
        if case in self._VARIANTS:
            repo, branch = self._VARIANTS[case](self, tmp_path, tag)
            return repo, branch, PrimaryState.BEHIND
        repo, branch = self._case(case, tmp_path, tag)
        return repo, branch, case

    def test_applies_to_is_exactly_where_an_action_can_act(self, cloned_repo, tmp_path):
        """Both directions. Outside applies_to nothing ever mutates — the safety claim, and the
        reason the set can be declared rather than derived. Inside it, every state is genuinely
        reachable, so a doc widened to states the guard rejects fails here instead of sending
        someone to set a rule that would refuse forever."""
        reachable: dict[Action, set[PrimaryState]] = {action: set() for action in MUTATING_ACTIONS}
        for case in self.CASES:
            for action in MUTATING_ACTIONS:
                repo, branch, state = self._build(case, tmp_path, f'{case}-{action.value}')
                classified = state_for(repo, branch)
                assert classified.primary == state, f'fixture {case} classified as {classified.primary}'
                outcome = execute(action, classified, repo, POLICY)
                if outcome.status != 'refused':
                    reachable[action].add(state)
                    assert state in ACTION_DOCS[action].applies_to, f'{action} acted on undocumented state {state}'
        for action in MUTATING_ACTIONS:
            assert reachable[action] == set(ACTION_DOCS[action].applies_to), (
                f'{action}: reachable {sorted(s.value for s in reachable[action])} '
                f'!= documented {sorted(s.value for s in ACTION_DOCS[action].applies_to)}'
            )

    def test_every_refusal_is_documented(self, cloned_repo, tmp_path):
        """Whatever a guard refuses on, `policy actions show` already lists it.

        Compared by Refusal key, never by message text: the wording lives once in REFUSAL_TEXT,
        so rewriting a sentence is not supposed to fail anything, and a test that pinned the
        prose would fail with nothing wrong.
        """
        for case in self.CASES:
            for action in MUTATING_ACTIONS:
                repo, branch, _ = self._build(case, tmp_path, f'r-{case}-{action.value}')
                outcome = execute(action, state_for(repo, branch), repo, POLICY)
                if outcome.status != 'refused':
                    continue
                assert outcome.reason in ACTION_DOCS[action].refuses, f'{action} on {case}: undocumented refusal {outcome.reason}'

    def test_every_refusal_key_renders(self):
        """Every key has wording, and no template is missing a field it needs at render time."""
        assert set(REFUSAL_TEXT) == set(Refusal)
        # describe_refusal fills every template field from DOC_FIELDS, so a template growing a
        # new placeholder without a stand-in raises KeyError here rather than in the CLI.
        for reason in Refusal:
            assert describe_refusal(reason)


COMPONENT_REFUSALS = frozenset({'protection_refusal', 'checkout_refusal', 'worktree_refusal', 'dirty_refusal'})


def test_only_blocking_refusal_reaches_the_component_refusals():
    """Outside execute.py, a gate is consulted through blocking_refusal, never one at a time.

    blocking_refusal composes the four static gates so a caller cannot consult three and miss the
    fourth. A row that consulted them itself and missed one would draw an arrow `apply` refuses.
    Read from the package source, so a module added later is covered without editing this test.
    execute.py is exempt: it defines the four, and execute() runs the protection gate itself.
    """
    package = Path(syncer.__file__).parent
    offenders = []
    for module in sorted(package.rglob('*.py')):
        if module == package / 'execute.py':
            continue
        for node in ast.walk(ast.parse(module.read_text())):
            if not isinstance(node, ast.Name | ast.Attribute | ast.alias):
                continue
            name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else node.name
            if name in COMPONENT_REFUSALS:
                offenders.append(f'{module.relative_to(package)}:{node.lineno}: {name}')
    assert not offenders, offenders
