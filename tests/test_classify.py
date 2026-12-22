import subprocess
from pathlib import Path
from typing import Any

import pytest

from syncer.classify import classify_branch
from syncer.classify import classify_repo
from syncer.policy import BUILTIN_POLICIES
from syncer.policy import BranchState
from syncer.policy import Policy
from syncer.policy import PrimaryState
from syncer.policy import Scope
from syncer.repos import Repo
from tests.cloned_repos import make_cloned_repo


def git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(['git', *args], cwd=path, capture_output=True, text=True)


def make_repo(path: Path) -> Repo:
    return Repo(name='test-repo', path=path, owner='user', url='https://github.com/user/test-repo')


@pytest.fixture
def cloned_repo(tmp_path):
    """A working clone of a bare remote with one pushed commit on the default branch."""
    return make_cloned_repo(tmp_path, 'repo', remote='remote')


def commit(path: Path, filename: str, message: str) -> None:
    (path / filename).write_text(f'{filename}\n')
    git(path, 'add', '.')
    git(path, 'commit', '-m', message)


def second_clone_pushes(tmp_path: Path, filename: str = 'remote.txt') -> None:
    """Push a commit to the bare remote from an independent clone (moves origin ahead)."""
    bare = tmp_path / 'remote.git'
    second = tmp_path / 'second'
    subprocess.run(['git', 'clone', str(bare), str(second)], capture_output=True)
    git(second, 'config', 'user.email', 'test@test.com')
    git(second, 'config', 'user.name', 'Test')
    commit(second, filename, 'remote change')
    git(second, 'push')


def classify_main(repo: Repo) -> BranchState:
    return classify_branch(repo, 'main', default='main', current='main', dirty_current=False, stashed=False)


class TestClassifyBranchStates:
    def test_synced(self, cloned_repo):
        repo = make_repo(cloned_repo)
        state = classify_main(repo)
        assert state.primary == PrimaryState.SYNCED
        assert state.ahead == 0
        assert state.behind == 0
        assert state.upstream == 'origin/main'

    def test_ahead(self, cloned_repo):
        commit(cloned_repo, 'feature.py', 'feat')
        repo = make_repo(cloned_repo)
        state = classify_main(repo)
        assert state.primary == PrimaryState.AHEAD
        assert state.ahead == 1
        assert state.behind == 0

    def test_behind(self, cloned_repo, tmp_path):
        second_clone_pushes(tmp_path)
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = classify_main(repo)
        assert state.primary == PrimaryState.BEHIND
        assert state.ahead == 0
        assert state.behind == 1

    def test_diverged(self, cloned_repo, tmp_path):
        commit(cloned_repo, 'local.py', 'local work')
        second_clone_pushes(tmp_path)
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = classify_main(repo)
        assert state.primary == PrimaryState.DIVERGED
        assert state.ahead == 1
        assert state.behind == 1

    def test_no_upstream(self, cloned_repo):
        git(cloned_repo, 'checkout', '-b', 'feature/local-only')
        commit(cloned_repo, 'wip.py', 'wip')
        repo = make_repo(cloned_repo)
        state = classify_branch(
            repo, 'feature/local-only', default='main', current='feature/local-only', dirty_current=False, stashed=False
        )
        assert state.primary == PrimaryState.NO_UPSTREAM
        assert state.upstream is None

    def test_gone(self, cloned_repo):
        # Push a branch (sets upstream), then delete it on the remote and prune.
        git(cloned_repo, 'checkout', '-b', 'feature/gone')
        commit(cloned_repo, 'gone.py', 'gone')
        git(cloned_repo, 'push', '-u', 'origin', 'feature/gone')
        git(cloned_repo, 'push', 'origin', '--delete', 'feature/gone')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = classify_branch(repo, 'feature/gone', default='main', current='feature/gone', dirty_current=False, stashed=False)
        assert state.primary == PrimaryState.GONE
        # feature/gone was based on main + one commit, not merged into main
        assert state.merged_into_target is False

    def test_gone_merged_into_target(self, cloned_repo):
        # A branch pointing exactly at main (no extra commits) is an ancestor of main.
        git(cloned_repo, 'checkout', '-b', 'feature/merged')
        git(cloned_repo, 'push', '-u', 'origin', 'feature/merged')
        git(cloned_repo, 'push', 'origin', '--delete', 'feature/merged')
        git(cloned_repo, 'checkout', 'main')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()
        state = classify_branch(repo, 'feature/merged', default='main', current='main', dirty_current=False, stashed=False)
        assert state.primary == PrimaryState.GONE
        assert state.merged_into_target is True

    def test_merge_target_overrides_the_default_branch(self, cloned_repo):
        """The classified state has to agree with what the delete_local guard will decide,
        so classify resolves integration against the policy's merge_target too."""
        git(cloned_repo, 'checkout', '-b', 'develop')
        git(cloned_repo, 'push', '-u', 'origin', 'develop')
        git(cloned_repo, 'checkout', '-b', 'feature/x')
        commit(cloned_repo, 'feature.py', 'feat')
        git(cloned_repo, 'push', '-u', 'origin', 'feature/x')
        git(cloned_repo, 'checkout', 'develop')
        git(cloned_repo, 'merge', '--no-ff', '-m', 'merge feature/x', 'feature/x')
        git(cloned_repo, 'push')
        git(cloned_repo, 'push', 'origin', '--delete', 'feature/x')
        repo = make_repo(cloned_repo)
        repo.fetch_prune()

        args: dict[str, Any] = {'default': 'main', 'current': 'develop', 'dirty_current': False, 'stashed': False}
        assert classify_branch(repo, 'feature/x', **args).merged_into_target is False
        assert classify_branch(repo, 'feature/x', merge_target='develop', **args).merged_into_target is True


class TestClassifyModifiers:
    def test_dirty_only_on_current_branch(self, cloned_repo):
        (cloned_repo / 'README.md').write_text('# changed\n')
        repo = make_repo(cloned_repo)
        # main is current → dirty flows through
        current = classify_branch(repo, 'main', default='main', current='main', dirty_current=True, stashed=False)
        assert current.dirty is True
        # if some other branch were current, main's ref isn't dirty
        noncurrent = classify_branch(repo, 'main', default='main', current='other', dirty_current=True, stashed=False)
        assert noncurrent.dirty is False

    def test_is_default_and_is_current_flags(self, cloned_repo):
        repo = make_repo(cloned_repo)
        state = classify_branch(repo, 'main', default='main', current='main', dirty_current=False, stashed=False)
        assert state.is_default is True
        assert state.is_current is True

    def test_a_branch_in_a_linked_worktree_records_where(self, cloned_repo, tmp_path):
        """Without this a worktree branch is indistinguishable from one nothing has checked out,
        which is the distinction invariant 9 turns on and the one a hint has to name."""
        git(cloned_repo, 'branch', 'side')
        linked = tmp_path / 'linked'
        git(cloned_repo, 'worktree', 'add', str(linked), 'side')
        repo = make_repo(cloned_repo)
        state = classify_branch(repo, 'side', default='main', current='main', dirty_current=False, stashed=False)
        assert state.is_current is False
        assert state.worktree == str(linked)

    def test_the_current_branch_is_never_also_a_worktree(self, cloned_repo):
        """is_current already says this checkout holds it, and the guards read the two fields as
        alternatives — a branch reported as both would be refused twice for one fact."""
        repo = make_repo(cloned_repo)
        state = classify_branch(repo, 'main', default='main', current='main', dirty_current=False, stashed=False)
        assert state.worktree is None


class TestClassifyRepoScope:
    def test_scope_default_only_returns_default(self, cloned_repo):
        git(cloned_repo, 'checkout', '-b', 'feature/extra')
        git(cloned_repo, 'checkout', 'main')
        repo = make_repo(cloned_repo)
        policy = Policy(name='p', scope=Scope.DEFAULT, prune=True)
        states = classify_repo(repo, policy)
        assert [s.branch for s in states] == ['main']

    def test_scope_all_returns_every_local_branch(self, cloned_repo):
        git(cloned_repo, 'checkout', '-b', 'feature/extra')
        git(cloned_repo, 'checkout', 'main')
        repo = make_repo(cloned_repo)
        policy = Policy(name='p', scope=Scope.ALL, prune=True)
        branches = {s.branch for s in classify_repo(repo, policy)}
        assert branches == {'main', 'feature/extra'}

    def test_scope_tracked_excludes_untracked_branch(self, cloned_repo):
        git(cloned_repo, 'checkout', '-b', 'feature/local-only')
        git(cloned_repo, 'checkout', 'main')
        repo = make_repo(cloned_repo)
        policy = Policy(name='p', scope=Scope.TRACKED, prune=True)
        branches = {s.branch for s in classify_repo(repo, policy)}
        assert branches == {'main'}  # feature/local-only has no upstream

    def test_detached_head_emits_detached_state(self, cloned_repo):
        commit(cloned_repo, 'second.py', 'second')
        head = git(cloned_repo, 'rev-parse', 'HEAD').stdout.strip()
        git(cloned_repo, 'checkout', head)
        repo = make_repo(cloned_repo)
        assert repo.is_detached is True
        states = classify_repo(repo, BUILTIN_POLICIES['observe'])  # scope=all
        assert any(s.primary == PrimaryState.DETACHED for s in states)


class TestClassifyRepoRemediation:
    def test_stale_origin_head_repointed_after_rename(self, cloned_repo, tmp_path):
        """The original incident: origin/HEAD points at a renamed-away default. classify_repo
        runs set-head --auto so default resolves to the real remote default, not the stale ref."""
        # Point origin/HEAD at a branch that doesn't exist on the remote.
        git(cloned_repo, 'symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/master')
        repo = make_repo(cloned_repo)
        classify_repo(repo, BUILTIN_POLICIES['standard'])
        # After set-head --auto, default resolves to the real default (main), never 'master'.
        assert repo.default_branch == 'main'

    def test_a_checkout_tracking_a_local_branch_still_measures_against_origin(self, cloned_repo, tmp_path):
        """git's own choice of remote there is `.`, and that fetch succeeds without reaching origin."""
        git(cloned_repo, 'checkout', '-b', 'topic', '--track', 'main')
        second_clone_pushes(tmp_path)
        states = {state.branch: state for state in classify_repo(make_repo(cloned_repo), BUILTIN_POLICIES['standard'])}
        assert states['main'].behind == 1

    def test_original_master_incident_end_to_end(self, cloned_repo, tmp_path):
        """L5 regression — the 2026-07 incident that motivated this feature.

        A clone is left on a local `master` tracking `origin/master`; the remote's `master`
        was renamed away (deleted) so `origin/master` is stale, `origin/HEAD` still points at
        it, `origin/main` is ahead, and an untracked file is present. The old logic resolved
        the default to `master`, compared master↔origin/master (both frozen), and reported a
        false "synced". Assert classify_repo now (a) prunes the stale ref and repoints
        origin/HEAD, (b) resolves the real default, (c) surfaces the orphaned master as GONE.
        """
        # Local master tracking origin/master; origin/HEAD points at master (pre-rename default).
        git(cloned_repo, 'checkout', '-b', 'master')
        git(cloned_repo, 'push', '-u', 'origin', 'master')
        git(cloned_repo, 'remote', 'set-head', 'origin', 'master')

        # A second clone advances origin/main and deletes master on the remote, so THIS clone's
        # origin/master stays stale until it prunes (deleting via this clone would clean it now).
        second = tmp_path / 'second'
        subprocess.run(['git', 'clone', '-b', 'main', str(tmp_path / 'remote.git'), str(second)], capture_output=True)
        git(second, 'config', 'user.email', 'test@test.com')
        git(second, 'config', 'user.name', 'Test')
        commit(second, 'ahead.txt', 'ahead on main')
        git(second, 'push')
        git(second, 'push', 'origin', '--delete', 'master')

        # Clone left on master with an untracked file.
        (cloned_repo / 'uv.lock').write_text('lock\n')
        git(cloned_repo, 'checkout', 'master')
        repo = make_repo(cloned_repo)

        # Precondition: the stale ref and stale origin/HEAD are present before remediation.
        assert repo._git('rev-parse', '--verify', 'refs/remotes/origin/master').returncode == 0
        assert repo._git('symbolic-ref', 'refs/remotes/origin/HEAD').stdout.strip().endswith('origin/master')

        states = classify_repo(repo, BUILTIN_POLICIES['standard'])

        # (a) stale ref pruned
        assert repo._git('rev-parse', '--verify', 'refs/remotes/origin/master').returncode != 0
        # (b) real default resolved (never the stale master)
        assert repo.default_branch == 'main'
        # (c) orphaned master surfaced as GONE, and main is behind — not a false "synced"
        by_branch = {state.branch: state for state in states}
        assert by_branch['master'].primary == PrimaryState.GONE
        assert by_branch['main'].primary == PrimaryState.BEHIND
        assert by_branch['main'].is_default is True
