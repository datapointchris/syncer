from __future__ import annotations

import datetime as dt
from collections import Counter
from dataclasses import dataclass
from operator import itemgetter
from pathlib import Path

from rich.table import Table

from syncer.config import SyncerConfig
from syncer.config import ToolConfig
from syncer.config import repo_for
from syncer.output import LINE_WIDTH
from syncer.output import RUN_COUNTERS
from syncer.output import console
from syncer.report import screen_label
from syncer.repos import PathState
from syncer.repos import Repo
from syncer.repos import fork_answers
from syncer.repos import path_state
from syncer.tracking import RepoSnapshot
from syncer.tracking import SyncRunEvent
from syncer.tracking import find_stale_repos
from syncer.tracking import read_events

BLOCK_FULL = '\u2588'

SUMMARY_WINDOW_DAYS = 30
RECENT_RUNS_SHOWN = 10


def bar_room(label_width: int, suffix_width: int, preferred: int) -> int:
    """The longest bar, up to `preferred`, that keeps `  {label} {bar}  {suffix}` within LINE_WIDTH.

    A row past the width wraps mid-phrase, so a long label shortens the bar rather than the row
    running on. A bar is never shorter than one block.
    """
    return max(1, min(preferred, LINE_WIDTH - 2 - label_width - 1 - 2 - suffix_width))


def snapshot_label(snap: RepoSnapshot) -> str:
    """How a recorded repo is named on screen, by the rule screen_label applies to the registry."""
    return snap.path if snap.path.startswith('~') else snap.name


def time_ago(moment: dt.datetime) -> str:
    now = dt.datetime.now(dt.UTC)
    delta = now - moment
    minutes = int(delta.total_seconds() / 60)
    if minutes < 1:
        return 'just now'
    if minutes < 60:
        return f'{minutes}m ago'
    hours = minutes // 60
    if hours < 24:
        return f'{hours}h ago'
    days = hours // 24
    if days < 30:
        return f'{days}d ago'
    months = days // 30
    if months < 12:
        return f'{months}mo ago'
    years = days // 365
    return f'{years}y ago'


def format_duration(days: int) -> str:
    if days >= 365:
        years = days // 365
        months = (days % 365) // 30
        return f'{years}y {months}mo' if months else f'{years}y'
    if days >= 30:
        months = days // 30
        return f'{months}mo'
    return f'{days}d'


def events_in_window(events: list[SyncRunEvent]) -> list[SyncRunEvent]:
    now = dt.datetime.now(dt.UTC)
    return [e for e in events if (now - e.timestamp).days <= SUMMARY_WINDOW_DAYS]


@dataclass(frozen=True)
class HistorySummary:
    """The runs of the last SUMMARY_WINDOW_DAYS. With no run there is no last one and no average."""

    runs: int
    last_run: dt.datetime | None
    average_issues: float | None


def summarize_history(events: list[SyncRunEvent]) -> HistorySummary:
    recent = events_in_window(events)
    if not recent:
        return HistorySummary(runs=0, last_run=None, average_issues=None)
    return HistorySummary(
        runs=len(recent),
        last_run=max(e.timestamp for e in recent),
        average_issues=sum(e.summary.issues for e in recent) / len(recent),
    )


def show_summary(events: list[SyncRunEvent]) -> None:
    console.print(f'  [bold]Summary (last {SUMMARY_WINDOW_DAYS} days)[/bold]')
    console.print('  ' + '\u2500' * 42)

    summary = summarize_history(events)
    if summary.last_run is None:
        console.print(f'  No runs in the last {SUMMARY_WINDOW_DAYS} days.')
        return

    console.print(f'  Total runs:     {summary.runs}')
    console.print(f'  Last run:       {time_ago(summary.last_run)}')
    console.print(f'  Avg issues:     {summary.average_issues:.1f} per run')


def show_commits_graph(repos: list[RepoRow]) -> None:
    rows = [(repo.label, repo.commits) for repo in repos if repo.commits]
    if not rows:
        return

    console.print()
    console.print('  [bold]Commits by Repo[/bold]')
    console.print('  ' + '\u2500' * 42)

    max_commits = max(c for _, c in rows)
    label_width = max(len(label) for label, _ in rows)
    max_bar = bar_room(label_width, len(str(max_commits)), 30)
    for label, commits in sorted(rows, key=itemgetter(1), reverse=True):
        bar_len = max(1, round(commits / max_commits * max_bar))
        bar = BLOCK_FULL * bar_len
        console.print(f'  {label:<{label_width}s} {bar}  {commits}')


def show_repo_age(repos: list[RepoRow]) -> None:
    rows: list[tuple[str, int]] = []
    for repo in repos:
        first_commit = parse_commit_date(repo.clone.first_commit_date) if repo.clone else None
        if first_commit is None:
            continue
        age_days = (dt.datetime.now(dt.UTC) - first_commit).days
        if age_days >= 0:
            rows.append((repo.label, age_days))

    if not rows:
        return

    console.print()
    console.print('  [bold]Repo Age[/bold]')
    console.print('  ' + '\u2500' * 42)

    max_age = max(d for _, d in rows)
    label_width = max(len(label) for label, _ in rows)
    max_bar = bar_room(label_width, max(len(format_duration(d)) for _, d in rows), 30)
    for label, age_days in sorted(rows, key=itemgetter(1), reverse=True):
        bar_len = max(1, round(age_days / max_age * max_bar)) if max_age > 0 else 1
        bar = BLOCK_FULL * bar_len
        console.print(f'  {label:<{label_width}s} {bar}  {format_duration(age_days)}')


@dataclass(frozen=True)
class DirtyRepo:
    """How many of the window's runs found this repo with uncommitted or unpushed work."""

    path: str
    label: str
    dirty_runs: int
    runs: int


def frequently_dirty(events: list[SyncRunEvent]) -> list[DirtyRepo]:
    """The repos dirty in about a quarter of the window's runs or more, and in two at least, the most
    often dirty first."""
    recent = events_in_window(events)
    dirty_counts: Counter[str] = Counter()
    labels: dict[str, str] = {}
    for event in recent:
        for snap in event.repos:
            if snap.uncommitted > 0 or snap.unpushed > 0:
                dirty_counts[snap.path] += 1
                labels[snap.path] = snapshot_label(snap)

    threshold = max(2, len(recent) // 4)
    return [
        DirtyRepo(path=path, label=labels[path], dirty_runs=count, runs=len(recent))
        for path, count in dirty_counts.most_common()
        if count >= threshold
    ]


def show_frequently_dirty(events: list[SyncRunEvent]) -> None:
    frequent = frequently_dirty(events)
    if not frequent:
        return

    console.print()
    console.print('  [bold]Frequently Dirty Repos[/bold]')
    console.print('  ' + '\u2500' * 42)

    suffixes = [f'{repo.dirty_runs} of {repo.runs} runs ({repo.dirty_runs / repo.runs:.0%})' for repo in frequent]
    label_width = max(len(repo.label) for repo in frequent)
    max_bar = bar_room(label_width, max(len(suffix) for suffix in suffixes), 13)
    for repo, suffix in zip(frequent, suffixes, strict=True):
        bar = BLOCK_FULL * max(1, round(repo.dirty_runs / repo.runs * max_bar))
        console.print(f'  {repo.label:<{label_width}s} {bar}  {suffix}')


def show_stale(events: list[SyncRunEvent]) -> None:
    stale = find_stale_repos(events)
    if not stale:
        return
    labels: dict[str, str] = {}
    for event in events:
        labels.update({snap.path: snapshot_label(snap) for snap in event.repos})

    console.print()
    console.print('  [bold]Stale Repos (uncommitted > 3 days)[/bold]')
    console.print('  ' + '\u2500' * 42)
    for path, days in stale:
        console.print(f'  [yellow]\u26a0 {labels[path]:<30s} {days} days[/yellow]')


@dataclass(frozen=True)
class RepoRow:
    """One registry repo: what its clone holds now, and what the latest run recorded of it."""

    name: str
    path: str
    label: str
    # None where the path holds no clone, and then nothing below was read from git either.
    clone: Repo | None
    commits: int | None
    last_commit: str | None
    last_commit_at: dt.datetime | None
    # None where the latest run did not cover this repo, or nothing has run.
    latest: RepoSnapshot | None


def parse_commit_date(date: str | None) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(date) if date else None
    except ValueError:
        return None


def repo_rows(config: SyncerConfig, tool_config: ToolConfig, events: list[SyncRunEvent]) -> list[RepoRow]:
    """Every unretired repo, the most recently committed to first."""
    latest: dict[str, RepoSnapshot] = {}
    if events:
        latest = {snap.path: snap for snap in max(events, key=lambda e: e.timestamp).repos}

    rows = []
    for repo_config in config.unretired_repos():
        path = Path(repo_config.path).expanduser()
        clone = repo_for(repo_config, config, tool_config) if path_state(path) is PathState.CLONE else None
        last_commit = clone.last_commit_date if clone else None
        rows.append(
            RepoRow(
                name=repo_config.name,
                path=repo_config.path,
                label=screen_label(repo_config),
                clone=clone,
                # A count of 0 is a failed `rev-list`, since a HEAD git can read has one commit.
                commits=(clone.total_commits or None) if clone else None,
                last_commit=last_commit,
                last_commit_at=parse_commit_date(last_commit),
                latest=latest.get(repo_config.path),
            )
        )
    return sorted(rows, key=lambda row: row.last_commit_at or dt.datetime.min.replace(tzinfo=dt.UTC), reverse=True)


def without_forks(repos: list[RepoRow], answers: dict[Repo, bool]) -> list[RepoRow]:
    """The rows both graphs draw, since a fork's commits and age are mostly its parent's.

    A repo GitHub gave no answer for stays. Leaving those out would empty both graphs whenever
    `gh` is missing, so `unanswered_fork_count` says how many were kept unchecked instead.
    """
    return [row for row in repos if not (row.clone and answers.get(row.clone))]


def unanswered_fork_count(repos: list[RepoRow], answers: dict[Repo, bool]) -> int:
    """The GitHub repos whose fork status GitHub did not give."""
    return sum(1 for row in repos if row.clone and row.clone.is_github and row.clone not in answers)


def status_text(snap: RepoSnapshot | None) -> str:
    if snap is None:
        return '-'
    if snap.status == 'synced':
        return 'synced'
    if snap.uncommitted > 0:
        return f'{snap.uncommitted} uncommitted'
    if snap.unpushed > 0:
        return f'{snap.unpushed} unpushed'
    if snap.behind > 0:
        return f'{snap.behind} behind'
    return snap.status


def show_all_repos(repos: list[RepoRow]) -> None:
    console.print()
    console.print('  [bold]All Repos[/bold]')
    console.print('  ' + '\u2500' * 62)

    table = Table(show_header=True, show_edge=False, pad_edge=False, padding=(0, 2))
    table.add_column('Path', style='white', min_width=30)
    table.add_column('Commits', justify='right')
    table.add_column('Last Active', justify='right')
    table.add_column('Status')

    for row in repos:
        commits = '-' if row.commits is None else str(row.commits)
        last_active = time_ago(row.last_commit_at) if row.last_commit_at else row.last_commit or '-'
        status = status_text(row.latest)
        status_style = 'green' if status == 'synced' else 'yellow' if status != '-' else 'dim'
        table.add_row(row.label, commits, last_active, f'[{status_style}]{status}[/{status_style}]')

    console.print(table)


def latest_runs(events: list[SyncRunEvent]) -> list[SyncRunEvent]:
    return sorted(events, key=lambda e: e.timestamp, reverse=True)[:RECENT_RUNS_SHOWN]


def show_recent_runs(events: list[SyncRunEvent]) -> None:
    if not events:
        return

    console.print()
    console.print('  [bold]Recent Runs[/bold]')
    console.print('  ' + '\u2500' * 62)

    for event in latest_runs(events):
        date_str = event.timestamp.strftime('%b %d  %H:%M')
        summary = ', '.join(
            f'{count} {counter.text}' for counter in RUN_COUNTERS if (count := counter.count(event.summary)) or counter.always_shown
        )
        console.print(f'  {date_str}   {summary}')


def repo_row_json(row: RepoRow) -> dict:
    return {
        'name': row.name,
        'path': row.path,
        'cloned': row.clone is not None,
        'commits': row.commits,
        'first_commit': row.clone.first_commit_date if row.clone else None,
        'last_commit': row.last_commit,
        'latest_run': row.latest.model_dump(include={'status', 'uncommitted', 'unpushed', 'behind'}) if row.latest else None,
    }


def stats_json(config: SyncerConfig, tool_config: ToolConfig, events_file: Path) -> dict:
    """What `show_stats` draws, as plain data. Ages and shares are left to the reader to derive."""
    events = read_events(events_file)
    summary = summarize_history(events)
    return {
        'summary': {
            'days': SUMMARY_WINDOW_DAYS,
            'runs': summary.runs,
            'last_run': summary.last_run.isoformat() if summary.last_run else None,
            'average_issues': summary.average_issues,
        },
        'repos': [repo_row_json(row) for row in repo_rows(config, tool_config, events)],
        'frequently_dirty': [{'path': repo.path, 'dirty_runs': repo.dirty_runs, 'runs': repo.runs} for repo in frequently_dirty(events)],
        'stale': [{'path': path, 'days': days} for path, days in find_stale_repos(events)],
        'recent_runs': [
            {'timestamp': event.timestamp.isoformat(), 'dry_run': event.dry_run, 'summary': event.summary.model_dump()}
            for event in latest_runs(events)
        ],
    }


def show_stats(config: SyncerConfig, tool_config: ToolConfig, events_file: Path) -> None:
    events = read_events(events_file)

    console.print()
    console.print('[bold]Syncer Stats[/bold]')
    console.print('\u2550' * 64)
    console.print()

    show_summary(events)
    repos = repo_rows(config, tool_config, events)
    answers = fork_answers(row.clone for row in repos if row.clone)
    not_forked = without_forks(repos, answers)
    unanswered = unanswered_fork_count(repos, answers)
    if unanswered:
        which = (
            '1 repo is a fork, so the graphs below include it'
            if unanswered == 1
            else f'{unanswered} repos are forks, so the graphs below include them'
        )
        console.print()
        console.print(f'  [dim]GitHub did not say whether {which}.[/dim]')
    show_commits_graph(not_forked)
    show_repo_age(not_forked)
    show_frequently_dirty(events)
    show_stale(events)
    show_all_repos(repos)
    show_recent_runs(events)
    console.print()
