"""What `syncer issues` finds: where the registry and the filesystem disagree.

`find_registry_issues` only looks, and the renderer and the JSON both read what it yields, so the
two cannot report different issues.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from syncer.config import SyncerConfig
from syncer.config import ToolConfig
from syncer.config import repo_for
from syncer.output import ICON_MOVE
from syncer.output import ICON_WARN
from syncer.output import console
from syncer.output import status_line
from syncer.report import origin_fix_lines
from syncer.report import screen_label
from syncer.repos import PathState
from syncer.repos import find_repo_in_search_paths
from syncer.repos import find_untracked_repos
from syncer.repos import origin_mismatch
from syncer.repos import path_state


class IssueKind(StrEnum):
    PATH_MISMATCH = 'path_mismatch'
    MISSING = 'missing'
    NOT_CLONED = 'not_cloned'
    ORIGIN_MISMATCH = 'origin_mismatch'
    USING_MASTER = 'using_master'
    UNTRACKED = 'untracked'


@dataclass(frozen=True)
class RegistryIssue:
    kind: IssueKind
    name: str
    # As the registry spells it, or where the clone was found for one the registry does not list.
    path: str
    label: str
    # PATH_MISMATCH only: where a clone of the same name is.
    found_path: str | None = None
    # ORIGIN_MISMATCH only: the clone's origin, and the URL the registry resolves to.
    origin: str | None = None
    expected_origin: str | None = None
    # USING_MASTER only, since no other kind asks the host.
    is_fork: bool | None = None

    def as_json(self) -> dict:
        return {
            'kind': self.kind.value,
            'name': self.name,
            'path': self.path,
            'found_path': self.found_path,
            'origin': self.origin,
            'expected_origin': self.expected_origin,
            'is_fork': self.is_fork,
        }


def find_registry_issues(config: SyncerConfig, tool_config: ToolConfig) -> Iterator[RegistryIssue]:
    """Yield each issue as it is found, so a report over many repos prints as it goes."""
    search_paths = [Path(p).expanduser() for p in config.search_paths]
    claimed_paths = config.registered_paths()

    for repo_config in config.unretired_repos():
        path = Path(repo_config.path).expanduser()
        name = repo_config.name
        label = screen_label(repo_config)

        state = path_state(path)
        if state is PathState.ABSENT:
            found = find_repo_in_search_paths(name, search_paths, claimed_paths)
            if found:
                yield RegistryIssue(IssueKind.PATH_MISMATCH, name, repo_config.path, label, found_path=str(found))
            else:
                yield RegistryIssue(IssueKind.MISSING, name, repo_config.path, label)
            continue

        if state is PathState.NO_REPO:
            # Every path on a machine mid-setup. Skipping it would give that machine an all-clear.
            yield RegistryIssue(IssueKind.NOT_CLONED, name, repo_config.path, label)
            continue

        # Every check below reads a clone's origin. In a linked worktree that is the owning repo's
        # rather than this path's.
        if state is PathState.FOREIGN_GIT:
            continue

        repo = repo_for(repo_config, config, tool_config)

        # A clone pointing somewhere the registry never named is silent drift: `gh repo clone
        # <bare-name>` resolves to the authenticated user, so a reference repo that also exists
        # under your own account gets your fork as origin and pulls from it forever. Report
        # only — a deliberate fork is indistinguishable from a mistake without asking.
        actual_origin = origin_mismatch(repo)
        if actual_origin:
            yield RegistryIssue(IssueKind.ORIGIN_MISMATCH, name, repo_config.path, label, origin=actual_origin, expected_origin=repo.url)

        # Only nag about master where the naming is ours to change. A third-party clone's
        # default branch is upstream's decision and a work repo's is the org's — either way
        # the check would report forever with nothing to do about any of them.
        is_ours = bool(config.owner) and repo.owner == config.owner
        if config.owns_branch_naming and is_ours and repo.default_branch == 'master':
            yield RegistryIssue(IssueKind.USING_MASTER, name, repo_config.path, label, is_fork=repo.is_fork)

    known_paths = {path.resolve() for path in claimed_paths}
    excluded = {Path(p).expanduser().resolve() for p in config.exclude_paths}
    for search_path in search_paths:
        for found in find_untracked_repos(search_path, known_paths, excluded):
            found_path = str(found).replace(str(Path.home()), '~')
            yield RegistryIssue(IssueKind.UNTRACKED, found.name, found_path, found_path)


def render_registry_issue(issue: RegistryIssue) -> None:
    """One issue as its status line, then what to do about it where the line alone does not say."""
    match issue.kind:
        case IssueKind.PATH_MISMATCH:
            console.print(status_line(ICON_MOVE, issue.label, 'path mismatch', 'yellow'))
            console.print(f'    found at {issue.found_path} — record that path: syncer config edit registry')
        case IssueKind.MISSING:
            console.print(status_line(ICON_WARN, issue.label, 'missing', 'yellow'))
            console.print('    not here: syncer apply clones it; to drop it: syncer config edit registry')
        case IssueKind.NOT_CLONED:
            console.print(status_line(ICON_WARN, issue.label, 'not cloned', 'yellow'))
            console.print('    a directory is here but holds no repo — syncer apply clones into it')
        case IssueKind.ORIGIN_MISMATCH:
            console.print(status_line(ICON_WARN, issue.label, 'origin mismatch', 'yellow'))
            console.print(f'    origin is {issue.origin}')
            console.print(f'    registry expects {issue.expected_origin}')
            for line in origin_fix_lines(issue.path, issue.expected_origin or ''):
                console.print(f'    {line}')
        case IssueKind.USING_MASTER:
            # None is a question GitHub left unanswered, so it is not printed as "not a fork".
            fork_note = {True: ' (fork)', None: ' (fork unknown)'}.get(issue.is_fork, '')
            message = f'using master{fork_note}'
            console.print(status_line(ICON_WARN, issue.label, message, 'yellow', branch='master'))
        case IssueKind.UNTRACKED:
            console.print(status_line(ICON_WARN, issue.label, 'untracked (not in the registry)', 'yellow'))
    console.print()
