from __future__ import annotations

import datetime as dt
from operator import itemgetter
from pathlib import Path

from rich.table import Table

from syncer.config import SyncerConfig
from syncer.config import ToolConfig
from syncer.config import repo_for
from syncer.output import LINE_WIDTH
from syncer.output import console
from syncer.report import screen_label
from syncer.tracking import RepoSnapshot
from syncer.tracking import SyncRunEvent
from syncer.tracking import find_stale_repos
from syncer.tracking import read_events

BLOCK_FULL = '\u2588'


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


def show_summary(events: list[SyncRunEvent]) -> None:
    console.print('  [bold]Summary (last 30 days)[/bold]')
    console.print('  ' + '\u2500' * 42)

    now = dt.datetime.now(dt.UTC)
    recent = [e for e in events if (now - e.timestamp).days <= 30]

    if not recent:
        console.print('  No runs in the last 30 days.')
        return

    total_runs = len(recent)
    last_run = max(recent, key=lambda e: e.timestamp)
    avg_issues = sum(e.summary.issues for e in recent) / total_runs

    console.print(f'  Total runs:     {total_runs}')
    console.print(f'  Last run:       {time_ago(last_run.timestamp)}')
    console.print(f'  Avg issues:     {avg_issues:.1f} per run')


def show_commits_graph(config: SyncerConfig, tool_config: ToolConfig) -> None:
    rows: list[tuple[str, int]] = []
    for repo_config in config.repos:
        path = Path(repo_config.path).expanduser()
        if not path.exists() or not (path / '.git').is_dir():
            continue
        repo = repo_for(repo_config, config, tool_config)
        try:
            is_fork = repo.is_fork
        except Exception:
            is_fork = False
        if is_fork:
            continue
        commits = repo.total_commits
        if commits > 0:
            rows.append((screen_label(repo_config), commits))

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


def show_repo_age(config: SyncerConfig, tool_config: ToolConfig) -> None:
    rows: list[tuple[str, int]] = []
    for repo_config in config.repos:
        path = Path(repo_config.path).expanduser()
        if not path.exists() or not (path / '.git').is_dir():
            continue
        repo = repo_for(repo_config, config, tool_config)
        try:
            is_fork = repo.is_fork
        except Exception:
            is_fork = False
        if is_fork:
            continue
        first = repo.first_commit_date
        if not first:
            continue
        try:
            first_commit = dt.datetime.fromisoformat(first)
        except ValueError:
            continue
        age_days = (dt.datetime.now(dt.UTC) - first_commit).days
        if age_days >= 0:
            rows.append((screen_label(repo_config), age_days))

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


def show_frequently_dirty(events: list[SyncRunEvent]) -> None:
    now = dt.datetime.now(dt.UTC)
    recent = [e for e in events if (now - e.timestamp).days <= 30]
    if not recent:
        return

    total_runs = len(recent)
    dirty_counts: dict[str, int] = {}
    labels: dict[str, str] = {}
    for event in recent:
        for snap in event.repos:
            if snap.uncommitted > 0 or snap.unpushed > 0:
                dirty_counts[snap.path] = dirty_counts.get(snap.path, 0) + 1
                labels[snap.path] = snapshot_label(snap)

    # Only show repos dirty in >25% of runs
    threshold = max(2, total_runs // 4)
    frequent = [(path, count) for path, count in dirty_counts.items() if count >= threshold]
    if not frequent:
        return

    frequent.sort(key=itemgetter(1), reverse=True)

    console.print()
    console.print('  [bold]Frequently Dirty Repos[/bold]')
    console.print('  ' + '\u2500' * 42)

    label_width = max(len(labels[path]) for path, _ in frequent)
    suffix_width = max(len(f'{count} of {total_runs} runs ({count / total_runs:.0%})') for _, count in frequent)
    max_bar = bar_room(label_width, suffix_width, 13)
    for path, count in frequent:
        pct = count / total_runs
        bar_len = max(1, round(pct * max_bar))
        bar = BLOCK_FULL * bar_len
        console.print(f'  {labels[path]:<{label_width}s} {bar}  {count} of {total_runs} runs ({pct:.0%})')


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


def show_all_repos(config: SyncerConfig, tool_config: ToolConfig, events: list[SyncRunEvent]) -> None:
    # Build latest status from most recent event
    latest_status: dict[str, str] = {}
    if events:
        last_event = max(events, key=lambda e: e.timestamp)
        for snap in last_event.repos:
            if snap.status == 'synced':
                latest_status[snap.name] = 'synced'
            elif snap.uncommitted > 0:
                latest_status[snap.name] = f'{snap.uncommitted} uncommitted'
            elif snap.unpushed > 0:
                latest_status[snap.name] = f'{snap.unpushed} unpushed'
            elif snap.behind > 0:
                latest_status[snap.name] = f'{snap.behind} behind'
            else:
                latest_status[snap.name] = snap.status

    console.print()
    console.print('  [bold]All Repos[/bold]')
    console.print('  ' + '\u2500' * 62)

    table = Table(show_header=True, show_edge=False, pad_edge=False, padding=(0, 2))
    table.add_column('Path', style='white', min_width=30)
    table.add_column('Commits', justify='right')
    table.add_column('Last Active', justify='right')
    table.add_column('Status')

    rows: list[tuple[str, str, str, str, dt.datetime | None]] = []
    for repo_config in config.repos:
        path = Path(repo_config.path).expanduser()
        label = screen_label(repo_config)
        last_dt: dt.datetime | None = None

        if path.exists() and (path / '.git').is_dir():
            repo = repo_for(repo_config, config, tool_config)
            commits = str(repo.total_commits)
            last_date = repo.last_commit_date
            if last_date:
                try:
                    last_dt = dt.datetime.fromisoformat(last_date)
                    last_active = time_ago(last_dt)
                except ValueError:
                    last_active = last_date
            else:
                last_active = '-'
        else:
            commits = '-'
            last_active = '-'

        status = latest_status.get(repo_config.name, '-')
        status_style = 'green' if status == 'synced' else 'yellow' if status != '-' else 'dim'
        rows.append((label, commits, last_active, f'[{status_style}]{status}[/{status_style}]', last_dt))

    rows.sort(key=lambda r: r[4] or dt.datetime.min.replace(tzinfo=dt.UTC), reverse=True)
    for label, commits, last_active, status_text, _ in rows:
        table.add_row(label, commits, last_active, status_text)

    console.print(table)


def show_recent_runs(events: list[SyncRunEvent]) -> None:
    if not events:
        return

    console.print()
    console.print('  [bold]Recent Runs[/bold]')
    console.print('  ' + '\u2500' * 62)

    sorted_events = sorted(events, key=lambda e: e.timestamp, reverse=True)

    for event in sorted_events[:10]:
        date_str = event.timestamp.strftime('%b %d  %H:%M')
        parts = []
        if event.summary.synced:
            parts.append(f'{event.summary.synced} synced')
        if event.summary.cloned:
            parts.append(f'{event.summary.cloned} cloned')
        if event.summary.pulled:
            parts.append(f'{event.summary.pulled} pulled')
        if event.summary.pushed:
            parts.append(f'{event.summary.pushed} pushed')
        if event.summary.issues:
            parts.append(f'{event.summary.issues} issues')
        summary = ', '.join(parts)
        console.print(f'  {date_str}   {summary}')


def show_stats(config: SyncerConfig, tool_config: ToolConfig, events_file: Path) -> None:
    events = read_events(events_file)

    console.print()
    console.print('[bold]Syncer Stats[/bold]')
    console.print('\u2550' * 64)
    console.print()

    show_summary(events)
    show_commits_graph(config, tool_config)
    show_repo_age(config, tool_config)
    show_frequently_dirty(events)
    show_stale(events)
    show_all_repos(config, tool_config, events)
    show_recent_runs(events)
    console.print()
