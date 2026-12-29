"""The default `syncer` run: the full concurrent, policy-driven sync across all repos.

Report-first — it classifies every repo/branch and shows what each policy would do, but only
mutates (pull/push/ff/clone/delete) when apply=True. Reuses the shared concurrent core in
report.py (gather_reports + render_report) and adds repo-lifecycle handling, a summary line,
per-branch event emission, and stale-repo warnings.
"""

from __future__ import annotations

import datetime as dt
import time
from collections import Counter
from pathlib import Path
from typing import get_args

from syncer.config import SyncerConfig
from syncer.config import ToolConfig
from syncer.confirm import Answerer
from syncer.execute import ACTION_DOCS
from syncer.execute import Direction
from syncer.output import ICON_WARN
from syncer.output import RUN_COUNTERS
from syncer.output import console
from syncer.output import emit_json
from syncer.output import print_summary_bar
from syncer.report import DEFAULT_JITTER_SECONDS
from syncer.report import DEFAULT_JOBS
from syncer.report import LIFECYCLE_DOCS
from syncer.report import RepoBranchReport
from syncer.report import Severity
from syncer.report import failures_json
from syncer.report import gather_reports
from syncer.report import hidden_count
from syncer.report import is_unverified
from syncer.report import note_no_repo_covered
from syncer.report import render_failure_summary
from syncer.report import render_hidden_note
from syncer.report import render_report
from syncer.report import report_severity
from syncer.report import visible_reports
from syncer.tracking import BranchSnapshot
from syncer.tracking import RepoSnapshot
from syncer.tracking import RepoStatus
from syncer.tracking import RunSummary
from syncer.tracking import SyncRunEvent
from syncer.tracking import dirty_since_after
from syncer.tracking import dirty_since_last_run
from syncer.tracking import emit_event
from syncer.tracking import stale_repos

ISSUE_STATUSES = {'issues'} | {doc.status for doc in LIFECYCLE_DOCS.values() if doc.severity >= Severity.WARNING and not doc.unverified}
# Counted apart from ISSUE_STATUSES: these are runs where syncer could not find out, which is
# a different thing from finding out that a repo needs attention.
FAILED_STATUSES = {'unverified'} | {doc.status for doc in LIFECYCLE_DOCS.values() if doc.unverified}


def counter_for(status: str) -> str:
    """The RunSummary field a repo with this status adds to."""
    if status in ISSUE_STATUSES:
        return 'issues'
    if status in FAILED_STATUSES:
        return 'failed'
    if status in RunSummary.model_fields:
        return status
    raise ValueError(f'run status {status!r} adds to no RunSummary counter')


# Every RepoStatus member, mapped once. Built at import, so a status added to the vocabulary with
# no counter fails here instead of dropping out of every run's counts.
STATUS_COUNTER = {status: counter_for(status) for status in get_args(RepoStatus)}


def operation_status(report: RepoBranchReport) -> RepoStatus:
    """Status for a repo at severity OPERATION — syncer owns the next move here.

    No completed action means nothing ran, i.e. a `check`: the actions are decided and
    unobstructed but still pending. Recording one of the past-tense statuses there would put a
    mutation that never happened into the history that `stats` reads back.

    The status is read off the directions ACTION_DOCS declares for each completed action, so an
    action added to the menu is counted by what it declares rather than by a list kept here.
    """
    acted = {row.action for row in report.rows if row.outcome is not None and row.outcome.status == 'done'}
    if not acted:
        return 'pending'
    moved = frozenset[Direction]().union(*(ACTION_DOCS[action].directions for action in acted))
    if Direction.PULL in moved and Direction.PUSH in moved:
        return 'pull_pushed'
    if Direction.PUSH in moved:
        return 'pushed'
    if Direction.PULL in moved:
        return 'pulled'
    # Nothing moved between a branch and origin: only actions that carry no commits completed,
    # such as deleting a branch whose upstream is gone. At this severity syncer owned every row,
    # so the repo is in sync, and a past-tense status would record a pull or push that never ran.
    return 'synced'


def repo_status(report: RepoBranchReport) -> RepoStatus:
    if report.lifecycle:
        return LIFECYCLE_DOCS[report.lifecycle].status
    if report.skipped or report.error:
        # is_unverified rather than a second copy of the rule: it keys on git having failed, not
        # on the report being empty, since an unknown policy also produces no rows and that is a
        # config problem rather than a repo syncer could not read. The live display reads the same
        # predicate, so the count climbing during the run lands in the band it was counted under.
        return 'unverified' if is_unverified(report) else 'issues'
    severity = report_severity(report)
    if severity == Severity.SYNCED:
        return 'synced'
    if severity == Severity.OPERATION:
        return operation_status(report)
    return 'issues'


def snapshot(report: RepoBranchReport) -> RepoSnapshot:
    status = repo_status(report)
    branches = [
        BranchSnapshot(
            branch=row.state.branch,
            primary=row.state.primary.value,
            ahead=row.state.ahead,
            behind=row.state.behind,
            is_default=row.state.is_default,
            is_current=row.state.is_current,
            action=row.action.value,
            outcome=row.outcome.status if row.outcome is not None else None,
            outcome_message=row.outcome.message or None if row.outcome is not None else None,
            asks_first=row.asks_first,
            outcome_answer=row.outcome.answer.value if row.outcome is not None and row.outcome.answer else None,
        )
        for row in report.rows
    ]
    default_row = next((row for row in report.rows if row.state.is_default), None)
    return RepoSnapshot(
        name=report.name,
        path=report.path,
        status=status,
        branch=default_row.state.branch if default_row else None,
        uncommitted=report.uncommitted,
        unpushed=default_row.state.ahead if default_row else 0,
        behind=default_row.state.behind if default_row else 0,
        stashes=report.stashes,
        policy=report.policy_name,
        branches=branches,
        out_of_scope_branches=report.out_of_scope,
    )


def run_summary(snapshots: list[RepoSnapshot]) -> RunSummary:
    counts = Counter(STATUS_COUNTER[snap.status] for snap in snapshots)
    return RunSummary(total=len(snapshots), duration_ms=0, **{counter: counts[counter] for counter in set(STATUS_COUNTER.values())})


def print_summary_line(summary: RunSummary) -> None:
    # Worded from the shared table, so a counter cannot be spelled one way here and another in
    # the live display that was counting the same run seconds earlier.
    print_summary_bar(
        [
            f'[{counter.color}]{counter.icon}  {count} {counter.text}[/{counter.color}]'
            for counter in RUN_COUNTERS
            if (count := counter.count(summary)) or counter.always_shown
        ]
    )


def run_sync(
    config: SyncerConfig,
    tool_config: ToolConfig,
    events_file: Path,
    cli_policy: str | None = None,
    apply: bool = False,
    jobs: int = DEFAULT_JOBS,
    jitter: float = DEFAULT_JITTER_SECONDS,
    as_json: bool = False,
    verbose: bool = False,
    yes: bool = False,
    answer: Answerer | None = None,
) -> list[RepoBranchReport]:
    """Run the full sync and render it. Returns the reports so the caller can set an exit code."""
    start = time.monotonic()
    reports = gather_reports(
        config, tool_config, cli_policy, apply, jobs, jitter, include_lifecycle=True, show_progress=not as_json, yes=yes, answer=answer
    )
    snapshots = [snapshot(report) for report in reports]
    summary = run_summary(snapshots)

    if not as_json and not config.unretired_repos():
        note_no_repo_covered(config)
    elif not as_json:
        console.print()
        print_summary_line(summary)
        # The summary line is the count of everything; the rows below it are only the repos with
        # something to say. Which repos are synced is not information — how many are, is.
        visible = visible_reports(reports, verbose)
        render_hidden_note(hidden_count(reports, visible))
        console.print()
        # Reports are sorted synced → errors, so repos needing action land nearest the prompt.
        for report in visible:
            render_report(report, apply)
        render_failure_summary(reports)

    summary.duration_ms = int((time.monotonic() - start) * 1000)
    event = SyncRunEvent(
        timestamp=dt.datetime.now(dt.UTC),
        config_name=config.owner,
        dry_run=not apply,
        repos=snapshots,
        summary=summary,
    )
    dirty_since = dirty_since_after(event, dirty_since_last_run(events_file))
    for snap in event.repos:
        snap.dirty_since = dirty_since.get(snap.path)
    emit_event(event, events_file)

    stale = stale_repos(dirty_since)
    if as_json:
        # Built from the same snapshots the event stream records, so the JSON and the history
        # cannot disagree about what happened.
        emit_json(
            {
                'summary': summary.model_dump(),
                'repos': [snap.model_dump(mode='json') for snap in event.repos],
                'failures': failures_json(reports),
                'stale': [{'path': path, 'days': days} for path, days in stale],
            }
        )
        return reports

    if stale:
        console.print()
        for repo_path, days in stale:
            console.print(f'  [yellow]{ICON_WARN}  {repo_path} has had uncommitted changes for {days} days[/yellow]')
    return reports
