from __future__ import annotations

import datetime as dt
import os
from contextlib import suppress
from operator import itemgetter
from pathlib import Path
from typing import Literal

from pydantic import BaseModel
from pydantic import ValidationError

from syncer.config import LEGACY_DATA_DIR
from syncer.config import STATE_DIR

# The single global stream that predates per-registry events. Adopted once by the default
# registry (see migrate_legacy_events) rather than orphaned.
LEGACY_EVENTS_FILE = LEGACY_DATA_DIR / 'events.jsonl'

# How much of the stream's end one read takes. A run over many repos can need several.
TAIL_BLOCK_BYTES = 64 * 1024


def events_file_for(repos_file: Path) -> Path:
    """Event stream for one registry, keyed on the registry file that defines it.

    One stream per registry, because a shared file makes `stats` a blend of two unrelated
    working sets, and find_stale_repos() scopes to the paths in the most recent run — so
    alternating registries would make each set's dirty-repo warnings vanish on the other's run.
    """
    return STATE_DIR / f'{repos_file.stem}-events.jsonl'


# MIGRATION (v5.0.0): run history moved from ~/.local/share/syncer (XDG data) to
# $XDG_STATE_HOME/syncer, and from a single global events.jsonl to one stream per registry.
# Retire once every machine you run syncer on has run >= 5.0.0, observable as
# ~/.local/share/syncer being absent on all of them.
def migrate_legacy_events(events_file: Path, adopt_global: bool = False) -> None:
    """Move any run history left in the old data dir into the state dir.

    Two shapes exist out there, because a machine may have skipped the release that split the
    stream per registry: already-split `*-events.jsonl` files, which keep their names, and the
    pre-split global `events.jsonl`, which belongs to the default registry alone — an explicit
    --repos-file names a set that never contributed to it, hence `adopt_global`.

    Renames, never copies, so it runs exactly once and cannot re-adopt a stream another registry
    has since claimed. An existing target always wins.
    """
    if not LEGACY_DATA_DIR.is_dir():
        return

    events_file.parent.mkdir(parents=True, exist_ok=True)
    for legacy_stream in sorted(LEGACY_DATA_DIR.glob('*-events.jsonl')):
        target = events_file.parent / legacy_stream.name
        if not target.exists():
            legacy_stream.rename(target)

    if adopt_global and LEGACY_EVENTS_FILE.exists() and not events_file.exists():
        LEGACY_EVENTS_FILE.rename(events_file)

    # Leaving an empty directory behind would make the retirement condition above unobservable.
    with suppress(OSError):
        LEGACY_DATA_DIR.rmdir()


# The write-side vocabulary. Kept as a Literal so a typo where snapshots are built is a type
# error, but never used to *parse* a stored event — see RepoSnapshot.status.
RepoStatus = Literal[
    'synced',
    'issues',
    # An action is decided and nothing would refuse it, but nothing has run — the `check` half of
    # what 'pulled'/'pushed' record for `apply`. Distinct from both: a dry run recording 'pulled'
    # would make the history claim a mutation that never happened.
    'pending',
    'pulled',
    'pushed',
    'pull_pushed',
    'cloned',
    'missing',
    'not_git',
    'no_remote',
    'path_mismatch',
    # 'we tried and git rejected it', kept apart from 'missing' so history tells a failed clone
    # from a repo nobody has got round to cloning.
    'clone_failed',
    # A repo whose state could not be measured. Distinct from 'issues', which means the state
    # was read and is untidy.
    'unverified',
]


class BranchSnapshot(BaseModel):
    """Per-branch detail captured on a run. Added additively — older events have none."""

    branch: str
    primary: str
    ahead: int = 0
    behind: int = 0
    is_default: bool = False
    is_current: bool = False
    action: str | None = None
    outcome: str | None = None
    # git's stderr for a failed outcome, so history records why a push failed as well as that it
    # did. By the time anyone looks, the run is long gone.
    outcome_message: str | None = None
    # Whether a `prompt:` rule decided the action, and what its question got when that kept the
    # action from running. A `str`, not `Answer`, for the reason RepoSnapshot.status is one.
    asks_first: bool = False
    outcome_answer: str | None = None


class RepoSnapshot(BaseModel):
    name: str
    path: str
    # `str`, not RepoStatus, deliberately. The vocabulary below is the *write* contract, checked
    # by mypy where snapshots are built; a closed Literal here is a *read* contract, and it makes
    # every older syncer choke on a stream a newer one wrote, so one new status member would make
    # the release before it refuse its own history file. An append-only record read across
    # versions has to tolerate values it does not know; stats.py falls through to the raw string
    # for anything it does not recognize.
    status: str
    branch: str | None = None
    uncommitted: int = 0
    unpushed: int = 0
    behind: int = 0
    stashes: int = 0
    # Additive per-branch fields (default empty → old events still validate, stats.py unaffected).
    policy: str | None = None
    branches: list[BranchSnapshot] = []
    # The local branches the policy's scope left unclassified. None where no branch list was read.
    out_of_scope_branches: list[str] | None = None
    # When this repo was first found dirty, with no clean run since. Each run copies it from the
    # one before, so the last event alone says how long. None where the repo is clean.
    dirty_since: dt.datetime | None = None


class RunSummary(BaseModel):
    total: int
    synced: int
    cloned: int = 0
    pulled: int
    pushed: int
    pull_pushed: int = 0
    # Repos `apply` would act on, counted on a `check` run. Defaulted, so events written before
    # the field existed still parse.
    pending: int = 0
    issues: int
    # Repos whose state could not be established at all, counted apart from `issues`: a run
    # where nothing could be verified is not the same as a run where everything needs a push.
    failed: int = 0
    duration_ms: int


class SyncRunEvent(BaseModel):
    timestamp: dt.datetime
    config_name: str
    dry_run: bool = False
    repos: list[RepoSnapshot]
    summary: RunSummary


def emit_event(event: SyncRunEvent, events_file: Path) -> None:
    events_file.parent.mkdir(parents=True, exist_ok=True)
    with events_file.open('a') as f:
        f.write(event.model_dump_json() + '\n')


def read_events(events_file: Path) -> list[SyncRunEvent]:
    """Parse the run history, skipping any line that will not parse.

    Skipping rather than raising because history is a side channel: the sync report is the
    thing the user asked for, and a single unreadable line — a truncated write, or one written
    by a version this one predates — must not take the whole run down with it.
    """
    if not events_file.exists():
        return []
    events = []
    for line in events_file.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(SyncRunEvent.model_validate_json(line))
        except ValidationError:
            continue
    return events


def last_event(events_file: Path) -> SyncRunEvent | None:
    """The newest run in the stream, read from the end of the file, or None if it will not parse."""
    if not events_file.exists():
        return None
    tail = b''
    with events_file.open('rb') as f:
        position = f.seek(0, os.SEEK_END)
        while position > 0 and b'\n' not in tail.rstrip():
            step = min(TAIL_BLOCK_BYTES, position)
            position = f.seek(position - step)
            tail = f.read(step) + tail
    try:
        return SyncRunEvent.model_validate_json(tail.rstrip().rpartition(b'\n')[2])
    except ValidationError:
        return None


def dirty_since_after(event: SyncRunEvent, before: dict[str, dt.datetime]) -> dict[str, dt.datetime]:
    """When each repo that `event` found dirty was first found so, with no clean run in between.

    `before` is the same answer for the run before it. Only paths this run covered are kept, because
    a renamed or removed repo would otherwise stay dirty forever.
    """
    return {snap.path: snap.dirty_since or before.get(snap.path, event.timestamp) for snap in event.repos if snap.uncommitted > 0}


def dirty_since_over(events: list[SyncRunEvent]) -> dict[str, dt.datetime]:
    """`dirty_since_after`, applied to a whole history from its oldest run to its newest."""
    since: dict[str, dt.datetime] = {}
    for event in sorted(events, key=lambda e: e.timestamp):
        since = dirty_since_after(event, since)
    return since


def dirty_since_last_run(events_file: Path) -> dict[str, dt.datetime]:
    """What `dirty_since_over` answers for the recorded history, from its last run alone.

    The history grows with every run, so reading it whole would make each run slower than the one
    before. It is read whole only when the last run cannot answer: it will not parse, or an older
    syncer recorded a dirty repo without `dirty_since`.
    """
    last = last_event(events_file)
    if last is None or any(snap.uncommitted > 0 and snap.dirty_since is None for snap in last.repos):
        return dirty_since_over(read_events(events_file))
    return dirty_since_after(last, {})


def stale_repos(dirty_since: dict[str, dt.datetime], threshold_days: int = 3) -> list[tuple[str, int]]:
    """The repos dirty for `threshold_days` or more, as (repo_path, days_stale), the longest first."""
    now = dt.datetime.now(dt.UTC)
    days = {path: (now - since).days for path, since in dirty_since.items()}
    return sorted(((path, count) for path, count in days.items() if count >= threshold_days), key=itemgetter(1), reverse=True)


def find_stale_repos(events: list[SyncRunEvent], threshold_days: int = 3) -> list[tuple[str, int]]:
    """Find repos with uncommitted changes persisting across recent runs.

    Returns list of (repo_path, days_stale) tuples.
    """
    return stale_repos(dirty_since_over(events), threshold_days)
