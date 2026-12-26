import datetime as dt
import json
import subprocess
from unittest.mock import MagicMock
from unittest.mock import patch

from syncer.config import RepoConfig
from syncer.config import SyncerConfig
from syncer.config import ToolConfig
from syncer.repos import fork_answers
from syncer.stats import format_duration
from syncer.stats import latest_runs
from syncer.stats import repo_rows
from syncer.stats import show_stats
from syncer.stats import summarize_history
from syncer.stats import time_ago
from syncer.stats import unanswered_fork_count
from syncer.stats import without_forks
from syncer.tracking import RepoSnapshot
from syncer.tracking import RunSummary
from syncer.tracking import SyncRunEvent


def make_snapshot(name='repo1', status='synced', uncommitted=0, **kwargs):
    return RepoSnapshot(name=name, path=f'~/code/{name}', status=status, uncommitted=uncommitted, **kwargs)


def make_event(repos=None, timestamp=None, config_name='default', **summary_overrides):
    repos = repos or [make_snapshot()]
    ts = timestamp or dt.datetime.now(dt.UTC)
    defaults = {'total': len(repos), 'synced': len(repos), 'pulled': 0, 'pushed': 0, 'issues': 0, 'duration_ms': 100}
    defaults.update(summary_overrides)
    return SyncRunEvent(timestamp=ts, config_name=config_name, repos=repos, summary=RunSummary(**defaults))


class TestTimeAgo:
    def test_just_now(self):
        assert time_ago(dt.datetime.now(dt.UTC)) == 'just now'

    def test_minutes(self):
        assert time_ago(dt.datetime.now(dt.UTC) - dt.timedelta(minutes=30)) == '30m ago'

    def test_hours(self):
        assert time_ago(dt.datetime.now(dt.UTC) - dt.timedelta(hours=3)) == '3h ago'

    def test_days(self):
        assert time_ago(dt.datetime.now(dt.UTC) - dt.timedelta(days=5)) == '5d ago'

    def test_months(self):
        assert time_ago(dt.datetime.now(dt.UTC) - dt.timedelta(days=60)) == '2mo ago'

    def test_years(self):
        assert time_ago(dt.datetime.now(dt.UTC) - dt.timedelta(days=400)) == '1y ago'


class TestShowStats:
    def test_renders_a_history_without_raising(self, tmp_path):
        events = [
            make_event(
                repos=[
                    make_snapshot(),
                    make_snapshot(name='dirty', status='issues', uncommitted=3),
                ],
                timestamp=dt.datetime.now(dt.UTC) - dt.timedelta(days=2),
                issues=1,
            ),
            make_event(
                repos=[
                    make_snapshot(),
                    make_snapshot(name='dirty', status='issues', uncommitted=2),
                ],
                timestamp=dt.datetime.now(dt.UTC) - dt.timedelta(hours=1),
                issues=1,
            ),
        ]
        config = SyncerConfig(owner='test', host='https://github.com', repos=[])
        with patch('syncer.stats.read_events', return_value=events):
            show_stats(config, ToolConfig(), tmp_path / 'events.jsonl')

    def test_summary_counts_the_runs_in_the_window(self):
        events = [make_event(timestamp=dt.datetime.now(dt.UTC) - dt.timedelta(days=i), issues=i % 3) for i in range(5)]
        assert summarize_history(events).runs == 5

    def test_recent_runs_are_newest_first(self):
        older = dt.datetime(2025, 1, 10, tzinfo=dt.UTC)
        newer = dt.datetime(2025, 1, 12, tzinfo=dt.UTC)
        events = [make_event(timestamp=older, issues=2), make_event(timestamp=newer)]
        assert [event.timestamp for event in latest_runs(events)] == [newer, older]

    def test_repos_are_sorted_by_last_active(self, tmp_path):
        for name in ('old-repo', 'new-repo'):
            (tmp_path / name / '.git').mkdir(parents=True)

        config = SyncerConfig(
            owner='test',
            host='https://github.com',
            repos=[
                RepoConfig(name='old-repo', path=str(tmp_path / 'old-repo')),
                RepoConfig(name='new-repo', path=str(tmp_path / 'new-repo')),
            ],
        )
        old_date = (dt.datetime.now(dt.UTC) - dt.timedelta(days=90)).isoformat()
        new_date = (dt.datetime.now(dt.UTC) - dt.timedelta(days=1)).isoformat()

        def make_repo(repo_config, config, tool_config):
            m = MagicMock()
            m.total_commits = 50 if repo_config.name == 'old-repo' else 200
            m.last_commit_date = old_date if repo_config.name == 'old-repo' else new_date
            return m

        with patch('syncer.stats.repo_for', side_effect=make_repo):
            rows = repo_rows(config, ToolConfig(), [])
        assert [row.name for row in rows] == ['new-repo', 'old-repo']


class TestFormatDuration:
    def test_days(self):
        assert format_duration(15) == '15d'

    def test_zero_days(self):
        assert format_duration(0) == '0d'

    def test_months(self):
        assert format_duration(60) == '2mo'

    def test_exactly_30_days(self):
        assert format_duration(30) == '1mo'

    def test_years_with_months(self):
        assert format_duration(400) == '1y 1mo'

    def test_years_without_months(self):
        assert format_duration(365) == '1y'

    def test_multiple_years(self):
        assert format_duration(1000) == '2y 9mo'


class TestWithoutForks:
    def test_one_call_covers_every_repo_and_an_unanswered_one_stays(self, tmp_path):
        """GitHub answers null for a repo it cannot show, and gh then exits 1 with the rest intact."""
        for name in ('mine', 'forked', 'private'):
            (tmp_path / name / '.git').mkdir(parents=True)
        config = SyncerConfig(
            owner='test',
            host='https://github.com',
            repos=[RepoConfig(name=name, path=str(tmp_path / name)) for name in ('mine', 'forked', 'private')],
        )
        rows = repo_rows(config, ToolConfig(), [])
        answer = json.dumps({'data': {'r0': {'isFork': False}, 'r1': {'isFork': True}, 'r2': None}})
        with patch('syncer.repos.run_command', return_value=subprocess.CompletedProcess([], 1, answer, '')) as run_command:
            answers = fork_answers(row.clone for row in rows if row.clone)
        assert [row.name for row in without_forks(rows, answers)] == ['mine', 'private']
        assert unanswered_fork_count(rows, answers) == 1
        run_command.assert_called_once()
