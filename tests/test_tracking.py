import datetime as dt
from pathlib import Path

import pytest

from syncer.tracking import BranchSnapshot
from syncer.tracking import RepoSnapshot
from syncer.tracking import RepoStatus
from syncer.tracking import RunSummary
from syncer.tracking import SyncRunEvent
from syncer.tracking import dirty_since_last_run
from syncer.tracking import emit_event
from syncer.tracking import events_file_for
from syncer.tracking import find_stale_repos
from syncer.tracking import migrate_legacy_events
from syncer.tracking import read_events


def make_snapshot(name: str = 'repo1', status: RepoStatus = 'synced', uncommitted: int = 0, **kwargs) -> RepoSnapshot:
    return RepoSnapshot(name=name, path=f'~/code/{name}', status=status, uncommitted=uncommitted, **kwargs)


def make_event(
    repos: list[RepoSnapshot] | None = None,
    timestamp: dt.datetime | None = None,
    config_name: str = 'default',
    **summary_overrides,
) -> SyncRunEvent:
    repos = repos or [make_snapshot()]
    ts = timestamp or dt.datetime.now(dt.UTC)
    defaults = {'total': len(repos), 'synced': len(repos), 'pulled': 0, 'pushed': 0, 'issues': 0, 'duration_ms': 100}
    defaults.update(summary_overrides)
    return SyncRunEvent(timestamp=ts, config_name=config_name, repos=repos, summary=RunSummary(**defaults))


class TestRepoSnapshot:
    def test_defaults(self):
        snap = RepoSnapshot(name='r', path='/r', status='synced')
        assert snap.uncommitted == 0
        assert snap.unpushed == 0
        assert snap.behind == 0
        assert snap.stashes == 0
        assert snap.branch is None

    def test_branches_default_empty(self):
        snap = RepoSnapshot(name='r', path='/r', status='synced')
        assert snap.branches == []
        assert snap.policy is None

    def test_legacy_event_without_branches_still_parses(self):
        # Events written before the per-branch schema have no `branches`/`policy` keys.
        legacy = (
            '{"timestamp": "2026-01-01T00:00:00+00:00", "config_name": "me", '
            '"repos": [{"name": "r", "path": "~/r", "status": "synced", "uncommitted": 0}], '
            '"summary": {"total": 1, "synced": 1, "pulled": 0, "pushed": 0, "issues": 0, "duration_ms": 5}}'
        )
        event = SyncRunEvent.model_validate_json(legacy)
        assert event.repos[0].branches == []
        assert event.repos[0].policy is None
        # Every field added since must default, or a schema change silently orphans the history
        # it was added to make sense of.
        assert event.summary.failed == 0

    def test_per_branch_snapshot_round_trip(self):
        snap = RepoSnapshot(
            name='r',
            path='~/r',
            status='synced',
            policy='standard',
            branches=[BranchSnapshot(branch='main', primary='synced', is_default=True, action='skip', outcome='skipped')],
        )
        restored = RepoSnapshot.model_validate_json(snap.model_dump_json())
        assert restored.policy == 'standard'
        assert restored.branches[0].branch == 'main'
        assert restored.branches[0].outcome == 'skipped'

    def test_an_unreadable_line_does_not_take_the_run_down(self, tmp_path):
        """History is a side channel; the sync report is what the user asked for. A truncated
        write or a line from a version this one predates must not abort the whole run."""
        events_file = tmp_path / 'events.jsonl'
        emit_event(make_event(), events_file)
        with events_file.open('a') as handle:
            handle.write('{"not": "an event"}\n')
        emit_event(make_event(config_name='after'), events_file)

        events = read_events(events_file)
        assert len(events) == 2
        assert events[-1].config_name == 'after'

    def test_an_unknown_status_still_parses(self):
        """Inverted deliberately — this used to assert a ValidationError.

        The event stream is an append-only record read across versions, so a closed Literal on
        the read side means every older syncer chokes on a stream a newer one wrote: adding one
        status member was enough to make the previous release refuse to read its own history
        file with a pydantic traceback. The write-side vocabulary is still constrained, by
        typing repo_status as RepoStatus so mypy checks every literal at the point it is built.
        """
        snap = RepoSnapshot(name='r', path='/r', status='a-status-from-a-future-version')
        assert snap.status == 'a-status-from-a-future-version'


class TestSyncRunEvent:
    def test_round_trip_json(self):
        event = make_event()
        json_str = event.model_dump_json()
        restored = SyncRunEvent.model_validate_json(json_str)
        assert restored.config_name == event.config_name
        assert restored.timestamp == event.timestamp
        assert len(restored.repos) == len(event.repos)

    def test_dry_run_default_false(self):
        event = make_event()
        assert event.dry_run is False


class TestEmitAndRead:
    def test_emit_creates_file(self, tmp_path):
        events_file = tmp_path / 'events.jsonl'
        event = make_event()
        emit_event(event, events_file=events_file)
        assert events_file.exists()

    def test_round_trip(self, tmp_path):
        events_file = tmp_path / 'events.jsonl'
        event = make_event(config_name='test')
        emit_event(event, events_file=events_file)
        events = read_events(events_file=events_file)
        assert len(events) == 1
        assert events[0].config_name == 'test'

    def test_multiple_events_append(self, tmp_path):
        events_file = tmp_path / 'events.jsonl'
        for i in range(3):
            emit_event(make_event(config_name=f'run{i}'), events_file=events_file)
        events = read_events(events_file=events_file)
        assert len(events) == 3
        assert events[2].config_name == 'run2'

    def test_read_missing_file(self, tmp_path):
        events = read_events(events_file=tmp_path / 'nonexistent.jsonl')
        assert events == []

    def test_emit_creates_parent_dirs(self, tmp_path):
        events_file = tmp_path / 'deep' / 'nested' / 'events.jsonl'
        emit_event(make_event(), events_file=events_file)
        assert events_file.exists()

    def test_preserves_repo_data(self, tmp_path):
        events_file = tmp_path / 'events.jsonl'
        snap = make_snapshot(name='myrepo', status='issues', uncommitted=5, branch='main', stashes=2)
        emit_event(make_event(repos=[snap], issues=1, synced=0), events_file=events_file)
        events = read_events(events_file=events_file)
        restored_snap = events[0].repos[0]
        assert restored_snap.name == 'myrepo'
        assert restored_snap.uncommitted == 5
        assert restored_snap.stashes == 2
        assert restored_snap.branch == 'main'


class TestPerRegistryEventStreams:
    """Two registries are two working sets. Sharing one stream makes `stats` a blend of both,
    and find_stale_repos() scopes to the paths in the most recent run — so alternating a
    personal and a work run would make each set's dirty-repo warnings vanish on the other's."""

    def test_stream_is_keyed_on_the_registry_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr('syncer.tracking.STATE_DIR', tmp_path)
        personal = events_file_for(Path('~/registries/repos.json'))
        work = events_file_for(Path('~/registries/work-repos.json'))
        assert personal != work
        assert personal.name == 'repos-events.jsonl'
        assert work.name == 'work-repos-events.jsonl'

    def test_separate_registries_do_not_share_history(self, tmp_path):
        personal = tmp_path / 'repos-events.jsonl'
        work = tmp_path / 'work-repos-events.jsonl'
        emit_event(make_event(config_name='personal'), personal)
        emit_event(make_event(config_name='work'), work)
        assert [event.config_name for event in read_events(personal)] == ['personal']
        assert [event.config_name for event in read_events(work)] == ['work']


class TestLegacyStateMigration:
    """Run history is machine-local, so it exists separately on every box that ever ran syncer.
    Both shapes have to land: a machine that skipped the per-registry split still has the single
    global stream sitting in the old data dir."""

    @pytest.fixture
    def dirs(self, tmp_path, monkeypatch):
        data_dir = tmp_path / 'share' / 'syncer'
        state_dir = tmp_path / 'state' / 'syncer'
        monkeypatch.setattr('syncer.tracking.LEGACY_DATA_DIR', data_dir)
        monkeypatch.setattr('syncer.tracking.LEGACY_EVENTS_FILE', data_dir / 'events.jsonl')
        monkeypatch.setattr('syncer.tracking.STATE_DIR', state_dir)
        return data_dir, state_dir

    def test_global_stream_is_adopted_by_the_default_registry(self, dirs):
        data_dir, state_dir = dirs
        emit_event(make_event(config_name='history'), data_dir / 'events.jsonl')

        migrate_legacy_events(state_dir / 'repos-events.jsonl', adopt_global=True)
        assert not (data_dir / 'events.jsonl').exists()  # renamed, so no second registry claims it
        assert [event.config_name for event in read_events(state_dir / 'repos-events.jsonl')] == ['history']

    def test_global_stream_is_not_adopted_by_a_named_registry(self, dirs):
        data_dir, state_dir = dirs
        emit_event(make_event(config_name='history'), data_dir / 'events.jsonl')

        migrate_legacy_events(state_dir / 'work-repos-events.jsonl', adopt_global=False)
        assert read_events(state_dir / 'work-repos-events.jsonl') == []
        assert (data_dir / 'events.jsonl').exists()

    def test_split_streams_move_under_their_own_names(self, dirs):
        data_dir, state_dir = dirs
        emit_event(make_event(config_name='personal'), data_dir / 'repos-events.jsonl')
        emit_event(make_event(config_name='work'), data_dir / 'work-repos-events.jsonl')

        migrate_legacy_events(state_dir / 'repos-events.jsonl', adopt_global=True)
        assert [event.config_name for event in read_events(state_dir / 'repos-events.jsonl')] == ['personal']
        assert [event.config_name for event in read_events(state_dir / 'work-repos-events.jsonl')] == ['work']

    def test_never_overwrites_an_existing_stream(self, dirs):
        data_dir, state_dir = dirs
        emit_event(make_event(config_name='legacy'), data_dir / 'repos-events.jsonl')
        emit_event(make_event(config_name='legacy-global'), data_dir / 'events.jsonl')
        emit_event(make_event(config_name='current'), state_dir / 'repos-events.jsonl')

        migrate_legacy_events(state_dir / 'repos-events.jsonl', adopt_global=True)
        assert [event.config_name for event in read_events(state_dir / 'repos-events.jsonl')] == ['current']
        assert (data_dir / 'repos-events.jsonl').exists()
        assert (data_dir / 'events.jsonl').exists()

    def test_runs_exactly_once(self, dirs):
        data_dir, state_dir = dirs
        emit_event(make_event(config_name='history'), data_dir / 'events.jsonl')
        target = state_dir / 'repos-events.jsonl'

        migrate_legacy_events(target, adopt_global=True)
        emit_event(make_event(config_name='after-migration'), target)
        migrate_legacy_events(target, adopt_global=True)

        assert [event.config_name for event in read_events(target)] == ['history', 'after-migration']

    def test_empty_data_dir_is_removed_so_the_migration_is_observably_done(self, dirs):
        data_dir, state_dir = dirs
        emit_event(make_event(), data_dir / 'events.jsonl')
        migrate_legacy_events(state_dir / 'repos-events.jsonl', adopt_global=True)
        assert not data_dir.exists()

    def test_no_op_on_a_fresh_install(self, dirs):
        _, state_dir = dirs
        migrate_legacy_events(state_dir / 'repos-events.jsonl', adopt_global=True)
        assert not (state_dir / 'repos-events.jsonl').exists()


class TestDirtySinceLastRun:
    def test_the_last_run_answers_alone_unless_it_predates_the_field(self, tmp_path):
        first = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
        later = first + dt.timedelta(days=2)
        events_file = tmp_path / 'repos-events.jsonl'
        without_field = make_snapshot(name='dirty', uncommitted=1, status='issues')
        for timestamp in (first, later):
            emit_event(make_event(repos=[without_field], timestamp=timestamp), events_file)
        assert dirty_since_last_run(events_file) == {'~/code/dirty': first}

        # An answer the earlier runs could not give shows that nothing before the last was read.
        carried = make_snapshot(name='dirty', uncommitted=1, status='issues', dirty_since=first - dt.timedelta(days=9))
        emit_event(make_event(repos=[carried, make_snapshot()], timestamp=later), events_file)
        assert dirty_since_last_run(events_file) == {'~/code/dirty': carried.dirty_since}


class TestFindStaleRepos:
    def test_no_events(self):
        assert find_stale_repos([]) == []

    def test_no_stale_when_clean(self):
        events = [make_event(repos=[make_snapshot()])]
        assert find_stale_repos(events) == []

    def test_dirty_but_not_stale(self):
        """Dirty for less than threshold days is not stale."""
        event = make_event(
            repos=[make_snapshot(uncommitted=3, status='issues')],
            timestamp=dt.datetime.now(dt.UTC) - dt.timedelta(days=1),
        )
        assert find_stale_repos([event], threshold_days=3) == []

    def test_stale_detected(self):
        """Dirty across runs for > threshold days is stale."""
        old = dt.datetime.now(dt.UTC) - dt.timedelta(days=5)
        recent = dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)
        snap = make_snapshot(name='dirty', uncommitted=3, status='issues')
        events = [
            make_event(repos=[snap], timestamp=old),
            make_event(repos=[snap], timestamp=recent),
        ]
        stale = find_stale_repos(events, threshold_days=3)
        assert len(stale) == 1
        assert stale[0][0] == '~/code/dirty'
        assert stale[0][1] >= 5

    def test_clean_run_resets_staleness(self):
        """If a repo becomes clean in a later run, it's no longer stale."""
        day1 = dt.datetime.now(dt.UTC) - dt.timedelta(days=10)
        day5 = dt.datetime.now(dt.UTC) - dt.timedelta(days=5)
        day6 = dt.datetime.now(dt.UTC) - dt.timedelta(days=4)
        dirty = make_snapshot(name='repo', uncommitted=2, status='issues')
        clean = make_snapshot(name='repo')
        events = [
            make_event(repos=[dirty], timestamp=day1),
            make_event(repos=[clean], timestamp=day5),
            make_event(repos=[dirty], timestamp=day6),
        ]
        # Dirty since day6 (4 days ago), threshold is 5
        stale = find_stale_repos(events, threshold_days=5)
        assert len(stale) == 0

    def test_multiple_stale_sorted_by_days(self):
        old = dt.datetime.now(dt.UTC) - dt.timedelta(days=10)
        newer = dt.datetime.now(dt.UTC) - dt.timedelta(days=4)
        snap1 = make_snapshot(name='older', uncommitted=1, status='issues')
        snap2 = make_snapshot(name='newer', uncommitted=2, status='issues')
        events = [
            make_event(repos=[snap1], timestamp=old),
            make_event(repos=[snap1, snap2], timestamp=newer),
        ]
        stale = find_stale_repos(events, threshold_days=3)
        assert len(stale) == 2
        # older should be first (more days stale)
        assert stale[0][0] == '~/code/older'
        assert stale[1][0] == '~/code/newer'

    def test_renamed_repo_path_not_stale(self):
        """A repo path that was dirty but no longer appears in the latest event is ignored."""
        old = dt.datetime.now(dt.UTC) - dt.timedelta(days=10)
        recent = dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)
        old_snap = RepoSnapshot(name='myrepo', path='~/code/old-dir/myrepo', status='issues', uncommitted=1)
        new_snap = RepoSnapshot(name='myrepo', path='~/code/new-dir/myrepo', status='synced', uncommitted=0)
        events = [
            make_event(repos=[old_snap], timestamp=old),
            make_event(repos=[new_snap], timestamp=recent),
        ]
        stale = find_stale_repos(events, threshold_days=3)
        assert stale == []
