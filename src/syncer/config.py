from __future__ import annotations

import json
import os
import shlex
import sys
import tomllib
from pathlib import Path
from typing import Any
from typing import Literal
from typing import NamedTuple

from pydantic import BaseModel
from pydantic import ValidationError
from pydantic import field_validator
from pydantic import model_validator

from syncer.output import error
from syncer.output import hint
from syncer.policy import BUILTIN_POLICIES
from syncer.policy import Policy
from syncer.repos import GIT_TIMEOUT_SECONDS
from syncer.repos import Repo


def xdg_config_home() -> Path:
    override = os.environ.get('XDG_CONFIG_HOME')
    return Path(override).expanduser() if override else Path.home() / '.config'


def xdg_state_home() -> Path:
    override = os.environ.get('XDG_STATE_HOME')
    return Path(override).expanduser() if override else Path.home() / '.local' / 'state'


CONFIG_DIR = xdg_config_home() / 'syncer'
TOOL_CONFIG_PATH = CONFIG_DIR / 'config.toml'

# Registry location when config.toml names none. Deliberately a syncer-owned path: sharing one
# registry with other tools is an arrangement between them, so it belongs in repos_registry on the
# machines that want it — never in the default.
DEFAULT_REPOS_FILE = CONFIG_DIR / 'repos.json'

# Run history is state, not data: it persists across runs, nobody authors it, and deleting it
# changes behavior (stale-repo warnings restart) rather than merely costing a recompute.
STATE_DIR = xdg_state_home() / 'syncer'

# A data directory that may still hold run history. migrate_legacy_events() moves it into STATE_DIR.
LEGACY_DATA_DIR = Path.home() / '.local' / 'share' / 'syncer'

# Two pairs, deliberately: STARTER_* is what `config init` writes, TEMPLATE_* is what
# `config example` prints.
#
# The two teach and scaffold, and those pull apart. An example earns its place by showing every
# option, so it holds a custom policy, a repo override and sample repos. A scaffold has nothing in
# it to delete: a sample policy would list beside the built-ins as if it were one, and a sample
# repo would make the first `syncer` run report a clone of a repo that does not exist.
#
# Neither can drift from the schema. The round-trip test in test_config_cmd.py parses all four
# back into their models, and the discoverability test asserts every PrimaryState and Action
# appears in TEMPLATE_TOOL_CONFIG.

STARTER_TOOL_CONFIG = """\
# syncer tool config — machine-local. Every option, annotated: syncer config example config

default_policy = "standard"
"""

# No `repos_registry` line, not even commented out. It is the one setting whose correct value differs
# per machine and whose wrong value fails every run outright rather than degrading — a config
# deployed from a shared source pointed one machine at a directory that only existed on another.
# A scaffold should not put the idea in front of someone unprompted.

STARTER_REGISTRY = """\
{
  "owner": "",
  "host": "https://github.com",
  "search_paths": [],
  "repos": []
}
"""

TEMPLATE_TOOL_CONFIG = """\
# syncer tool config — machine-local. Policies live here rather than in the repo registry
# because they are a property of this box: the same repo can sync aggressively on an always-on
# desktop and report-only on a laptop.

# Repo registry to read. Defaults to whatever `syncer config path registry` prints, which is the
# file `syncer config init` scaffolds. Point it elsewhere only when another tool reads the same
# registry, in which case every machine that has that file names the shared path here — a machine
# without it must leave this commented out, or every run fails on a path it cannot have.
# $SYNCER_REPOS_REGISTRY overrides this for one run, and -c/--repos-file overrides both.
# repos_registry = "~/shared/repos.json"

# Policy for any repo that names no other. Built-ins: standard, observe, mirror.
default_policy = "standard"

# Ceiling on a single git call, in seconds; clones get five times this. Machine-local because it
# is a property of this box's network — a VPN fetching a large monorepo needs more headroom.
git_timeout_seconds = 120

# Per-repo policy, keyed by the name in the registry. Beats the registry's sync_policy hint,
# loses to --policy.
[repo_overrides]
"some-shared-repo" = "observe"

# Changing one decision does not need a policy of your own. A [policies.*] table is merged onto
# whatever that name already is, so naming a built-in patches it cell by cell and leaves the rest
# of its table alone. Here: prune a feature branch whose remote is gone. standard's own
# "default:gone" = "report" still wins on the default branch, because a role selector beats "*".
[policies.standard.rules]
"*:gone" = "delete_local"

# A policy of your own. Its name is the table key, so this one is `--policy laptop`. Every field
# below is optional; a table naming no built-in and no `extend` starts from the model defaults.
[policies.laptop]
# Start from an existing policy instead of restating its table. Only needed when the name is not
# already a built-in's — `[policies.standard]` patches standard without this.
extend = "standard"
# Which branches are evaluated: default | current | tracked | all
scope = "all"
# Prune remote-tracking refs on fetch, so a deleted upstream branch classifies as gone rather
# than sitting there looking synced forever.
prune = true
# Action when no rule below matches.
fallback = "report"
# Branch a gone branch must provably be integrated into before delete_local will touch it.
# Defaults to the repo's default branch. Set it where the trunk you merge into is not the
# default: a develop-centric flow never makes a feature branch an ancestor of main, so the
# default-branch guard would refuse every genuinely merged branch forever.
merge_target = "develop"

# Branches nothing may publish to or destroy. fnmatch patterns, the same grammar the rule
# selectors use. Enforced in execute() before any action runs, so it is a hard guard rather
# than a matter of writing the right exact-name rule for every branch — under a fallback like
# "*:ahead" = "push", one forgotten branch is one stray local commit on a shared branch.
# push, merge_push, set_upstream_push and delete_local are refused; fast_forward still runs,
# because advancing to what the upstream already contains publishes nothing and destroys
# nothing. `syncer policy show <name> --branch develop` marks exactly which actions this stops.
protected = ["develop", "dev", "uat", "prod", "release/*"]

# Branches to report on even when you have no local copy. A fetch already brings down every
# remote branch, but the pipeline only iterates local ones, so a long-lived branch you
# deliberately never check out is invisible — nothing tells you origin/prod moved. Purely
# informational: there is no local branch to sync, so no action is ever taken. Opt-in and empty
# by default, because every repo has remote branches you will never care about and a check that
# fires on all of them is one you learn to ignore. Browse one with `git log origin/<branch>`.
watch_remote = ["develop", "dev", "uat", "prod"]

# Rules are "<selector>:<state>" = "<action>". Run `syncer policy show laptop` to see the
# decision this table actually produces for every state — that matrix is computed from the
# rules engine itself, so it cannot drift from what `syncer apply` will do.
#
#   selector   exact branch name  >  glob  >  role (default > current)  >  "*"
#   state      synced | ahead | behind | diverged | no_upstream | gone | detached
#   action     skip | report | fast_forward | push | merge_push | set_upstream_push
#              | delete_local | pull_ff | ff_worktree | ff_ref
#   prompt:    prefix any action that changes something, as "prompt:delete_local", and
#              `syncer apply` asks y/N before running it. With no terminal to ask on, as under a
#              timer, it does not run.
#
# Name intents, not mechanisms: fast_forward dispatches on where the branch is checked out, to
# pull_ff (merge --ff-only, here), ff_worktree (the same merge, inside the linked worktree that
# holds it) or ff_ref (update-ref, for a branch checked out nowhere). A rule naming a mechanism
# directly is refused every time the branch is somewhere that mechanism does not cover.
[policies.laptop.rules]
"main:diverged"       = "merge_push"
"release/*:ahead"     = "report"
"default:synced"      = "skip"
"default:ahead"       = "push"
"current:no_upstream" = "set_upstream_push"
"*:behind"            = "fast_forward"
"*:ahead"             = "report"
"*:diverged"          = "report"
"*:detached"          = "report"
"*:gone"              = "prompt:delete_local"
"""

# JSON carries no comments, so the annotation rides in the `description` field of each entry —
# a real field, and the one place prose already belongs.
TEMPLATE_REGISTRY = """\
{
  "owner": "your-github-username",
  "host": "https://github.com",
  "url_template": "{host}/{owner}/{name}",
  "owns_branch_naming": true,
  "search_paths": ["~/code", "~/tools"],
  "exclude_paths": ["~/code/refs"],
  "repos": [
    {
      "name": "example-repo",
      "path": "~/code/example-repo",
      "status": "active",
      "description": "status is required and is active, dormant, or retired; retired repos are skipped"
    },
    {
      "name": "example-clone",
      "path": "~/code/refs/example-clone",
      "status": "dormant",
      "owner": "upstream-owner",
      "description": "owner overrides the registry owner; a repo that is not ours skips the 'using master' check"
    },
    {
      "name": "example-work-repo",
      "path": "~/code/work/example-work-repo",
      "status": "active",
      "sync_policy": "observe",
      "clone_url": "ssh://git@bitbucket.example.com:7999/proj/example-work-repo.git",
      "description": "sync_policy is a portable hint and must name a built-in; clone_url overrides url_template for one repo"
    }
  ]
}
"""


class RepoConfig(BaseModel):
    name: str
    path: str
    # Required by standards/data.md, 'A registry field that selects what tools act
    # on is required, never defaulted' — but modeled as optional, because this model
    # also parses the exemplar registry, whose entries have no lifecycle and carry no
    # status. Absent means undeclared rather than active: inventing a value here is
    # what let three readers disagree about which repos exist. `syncer config validate`
    # reports the entries that omit it.
    status: Literal['active', 'dormant', 'retired'] | None = None
    description: str | None = None
    owner: str | None = None
    # Weak, portable policy hint. Sits at precedence level 3 — below the CLI flag and
    # machine-local repo_overrides, above the machine default_policy. The one
    # policy-adjacent field in the registry — syncer reads nothing else here.
    sync_policy: str | None = None
    # Explicit clone URL, bypassing both url_template and the default three-part path. For the
    # one repo in a registry that does not follow the host's own convention.
    clone_url: str | None = None
    # Declared build surface (components, sql_dialect), owned and consumed by a separate tool.
    # syncer neither reads nor validates the shape; it is modeled only so the
    # registry schema documents what is actually in the file. Kept as a dict so
    # that tool can extend it without touching syncer.
    toolchain: dict[str, Any] | None = None


class SyncerConfig(BaseModel):
    # Fallback owner for repos that don't name their own. Optional because a
    # registry can be entirely third-party — the exemplar clones each carry their
    # own upstream owner, so there is no single owner for the file.
    owner: str = ''
    host: str = 'https://github.com'
    # Directories to scan for repos that exist on disk but aren't registered.
    # A registry that isn't a claim over any directory leaves this empty.
    search_paths: list[str] = []
    # Subtrees inside search_paths that this registry explicitly does not claim,
    # so they are never reported as untracked. Registries are separate sets: the
    # exemplar clones under ~/code/refs belong to exemplar-repos.json, and work
    # repos belong to no personal registry at all.
    exclude_paths: list[str] = []
    # Clone URL shape for this registry, in place of the default '{host}/{owner}/{name}'.
    # Placeholders: {host}, {owner}, {name}. The default path cannot express every host —
    # scp-style SSH (git@host:owner/repo.git) has no slash after the host, and Bitbucket Data
    # Center wants the .git suffix — and a registry is one host, so this belongs here rather
    # than repeated as a clone_url on all thirty entries.
    url_template: str | None = None
    # Whether default-branch naming is ours to change. `syncer issues` flags repos still
    # defaulting to master only where it is — at a company the default branch is the org's
    # decision, so the check would fire on every repo forever with nothing to do about any of them.
    owns_branch_naming: bool = True
    repos: list[RepoConfig]

    @field_validator('url_template')
    @classmethod
    def validate_url_template(cls, template: str | None) -> str | None:
        if template is None:
            return template
        if '{name}' not in template:
            raise ValueError(f'url_template {template!r} must include {{name}}')
        try:
            template.format(host='host', owner='owner', name='name')
        except (KeyError, IndexError) as exc:
            raise ValueError(f'url_template {template!r} has an unknown placeholder: {exc}') from exc
        return template

    @model_validator(mode='after')
    def validate_resolved_url_is_well_formed(self) -> SyncerConfig:
        """Catch a doubled scheme, which the default `host` makes an easy mistake.

        `host` ships as 'https://github.com' — scheme included — so writing the obvious-looking
        template 'https://{host}/{owner}/{name}' yields 'https://https://github.com/...'. git
        then reports `Could not resolve host: https`, which names neither setting responsible.
        Structural, so it belongs here rather than in a check that has to reach the network.
        """
        if self.url_template is None:
            return self
        sample = self.url_template.format(host=self.host, owner=self.owner or 'owner', name='name')
        if sample.count('://') > 1:
            raise ValueError(
                f'url_template and host both supply a scheme, giving {sample!r} — drop the scheme from one of them (host is {self.host!r})'
            )
        return self

    def unretired_repos(self) -> list[RepoConfig]:
        """Every repo syncer keeps in sync: dormant as well as active, because a dormant clone
        still falls behind its remote. This is wider than the registry's own `active`."""
        return [repo for repo in self.repos if repo.status != 'retired']

    def registered_paths(self) -> set[Path]:
        """Every path an entry claims, a retired one's included. A retired clone still on disk is
        neither untracked nor another repo that moved."""
        return {Path(repo.path).expanduser() for repo in self.repos}


# The built-in that applies where config.toml names no default_policy.
DEFAULT_POLICY = 'standard'


class ToolConfig(BaseModel):
    """Machine-local tool config from ~/.config/syncer/config.toml.

    Policies live here (never in repos.json) because they are per-machine: the same
    repo can sync aggressively on an always-on box and report-only on a laptop.
    """

    repos_registry: str | None = None
    default_policy: str = DEFAULT_POLICY
    policies: dict[str, Policy] = {}
    # policy name -> the policy it was merged onto, for `policy show` to mark which rules a patch
    # changed. Empty for a policy defined from nothing.
    policy_bases: dict[str, str] = {}
    repo_overrides: dict[str, str] = {}
    # Ceiling on a single git call. Machine-local because it is a property of this box's network
    # — a corporate VPN fetching a large monorepo needs more headroom than a home connection.
    git_timeout_seconds: int = GIT_TIMEOUT_SECONDS
    # The top-level keys config.toml itself set, so `config show` can say whether a value came
    # from the file or is the built-in default. Empty when no file exists.
    set_in_file: frozenset[str] = frozenset()

    @field_validator('default_policy')
    @classmethod
    def read_empty_as_unset(cls, name: str) -> str:
        """The one place an empty name is handled, so every reader can take the field as it is."""
        return name or DEFAULT_POLICY


class ConfigError(Exception):
    """A config file that cannot be loaded, carrying one readable line per problem.

    Every load path raises this instead of letting a pydantic ValidationError or a
    TOMLDecodeError escape, so a bad key reads as `policies.laptop.rules: ...` rather than a
    traceback — and so `config validate` and an ordinary run report the same text.
    """

    def __init__(self, problems: list[str]) -> None:
        super().__init__('\n'.join(problems))
        self.problems = problems


def validation_problems(exc: ValidationError, prefix: str = '') -> list[str]:
    """One line per pydantic error: the key path that failed, then why."""
    problems = []
    for err in exc.errors():
        parts = [prefix, *(str(part) for part in err['loc'])]
        location = '.'.join(part for part in parts if part) or '(root)'
        # Our own field_validators already write a complete sentence; pydantic's 'Value error, '
        # prefix just repeats what the red text and the key path already said.
        problems.append(f'{location}: {err["msg"].removeprefix("Value error, ")}')
    return problems


def report_config_error(path: Path, exc: ConfigError) -> None:
    error(f'{path} is invalid:')
    for problem in exc.problems:
        hint(f'  {problem}')


def load_repos_file(path: Path, source: str | None = None) -> SyncerConfig:
    """Load the repo registry from a JSON file.

    A missing registry names its own provenance, because the actionable fact is usually not that
    the file is absent but that something chose a path this machine was never going to have.
    """
    if not path.exists():
        error(f'Repo registry not found: {path}{registry_source_note(source)}')
        for way_out in missing_registry_exits(path, source):
            hint(f'  → {way_out}')
        sys.exit(1)
    try:
        config = parse_registry(json.loads(path.read_text()))
    except json.JSONDecodeError as exc:
        report_config_error(path, ConfigError([f'not valid JSON: {exc}']))
        sys.exit(1)
    except ConfigError as exc:
        report_config_error(path, exc)
        sys.exit(1)
    config.repos.sort(key=lambda r: r.path)
    return config


def parse_registry(raw: dict[str, Any]) -> SyncerConfig:
    """Build a SyncerConfig from parsed JSON, as a ConfigError on failure."""
    try:
        return SyncerConfig(**raw)
    except ValidationError as exc:
        raise ConfigError(validation_problems(exc)) from exc


# Keys a [policies.*] table may hold: every Policy field except the name (which is the table key)
# plus `extend`, which is config syntax rather than a property of a resolved policy. Checked
# explicitly because pydantic ignores unknown fields by default, so `extends = "standard"` would
# otherwise be dropped in silence — and a policy that silently did not inherit reads as syncer
# ignoring the whole block.
POLICY_BODY_KEYS = (set(Policy.model_fields) - {'name'}) | {'extend'}


def merged_policy_body(base: Policy | None, body: dict[str, Any]) -> dict[str, Any]:
    """A [policies.X] table applied over its base: only the keys actually present override.

    `rules` merges cell by cell rather than replacing the table, which is what makes patching one
    decision a one-line block. Merging at the raw-dict level is load-bearing: constructing a
    Policy from the body first would fill every absent field with a model default and clobber the
    base with it — patching `[policies.mirror.rules]` would silently reset mirror's scope from
    `all` to `tracked`.
    """
    if base is None:
        return {key: value for key, value in body.items() if key != 'extend'}
    merged = base.model_dump(exclude={'name'})
    merged['rules'] = {**base.rules, **body.get('rules', {})}
    merged.update({key: value for key, value in body.items() if key not in ('extend', 'rules')})
    return merged


def build_policies(raw_policies: dict[str, Any], bases: dict[str, str] | None = None) -> dict[str, Policy]:
    """Resolve every [policies.*] table against the policy it patches or extends.

    A table named for a built-in patches that built-in; `extend` names a base for a table that
    is not. Resolution is recursive so a policy may extend one the same file defines, with the
    in-progress set turning a cycle into a readable error rather than a RecursionError.
    """
    resolved: dict[str, Policy] = {}
    in_progress: list[str] = []
    # Which policy each entry was merged onto. Config metadata rather than policy semantics, so
    # it stays off Policy and out of decide()'s reach — `policy show` needs it to say which rules
    # a patch actually changed, and the merge is what discards it.
    bases = bases if bases is not None else {}

    def build(name: str) -> Policy:
        if name in resolved:
            return resolved[name]
        body = raw_policies.get(name)
        if body is None:
            builtin = BUILTIN_POLICIES.get(name)
            if builtin is None:
                raise ConfigError([f'unknown policy {name!r}; known: {", ".join(sorted(BUILTIN_POLICIES))}'])
            return builtin
        if name in in_progress:
            raise ConfigError([f'policies.{name}: extend cycle ({" -> ".join([*in_progress, name])})'])

        unknown = sorted(set(body) - POLICY_BODY_KEYS)
        if unknown:
            raise ConfigError([f'policies.{name}: unknown key {key!r}' for key in unknown])

        in_progress.append(name)
        try:
            base_name = body.get('extend')
            if base_name is None:
                # No `extend`: the base is the built-in of the same name, if there is one. This is
                # what makes patching a built-in and defining a new policy the same syntax.
                base = BUILTIN_POLICIES.get(name)
                if base is not None:
                    bases[name] = name
            else:
                try:
                    base = build(base_name)
                except ConfigError as exc:
                    raise ConfigError([f'policies.{name}: extend — {line}' for line in exc.problems]) from exc
                bases[name] = base_name
            try:
                resolved[name] = Policy(name=name, **merged_policy_body(base, body))
            except ValidationError as exc:
                raise ConfigError(validation_problems(exc, prefix=f'policies.{name}')) from exc
        finally:
            in_progress.pop()
        return resolved[name]

    for name in raw_policies:
        build(name)
    return resolved


# Every key this file may carry. Declared rather than inferred from the model, because the
# construction below reads each one by name and pydantic ignores what it is not handed —
# so a key dropped from that call would silently become "unknown" rather than unread.
TOOL_CONFIG_KEYS = frozenset({'repos_registry', 'default_policy', 'policies', 'repo_overrides', 'git_timeout_seconds'})

# A top-level key syncer once read, and the key that took its place. A config.toml is written
# and shipped apart from the syncer that reads it, so a file can carry a spelling this release
# renamed. Its refusal then names the key to write instead, rather than the whole known set.
RENAMED_TOOL_CONFIG_KEYS = {'repos_file': 'repos_registry', 'git_timeout': 'git_timeout_seconds'}


def unknown_key_problem(key: str) -> str:
    """The one line refusing a top-level key, naming its replacement where it was renamed."""
    renamed = RENAMED_TOOL_CONFIG_KEYS.get(key)
    if renamed:
        return f'unknown key {key!r}: it was renamed to {renamed!r}'
    return f'unknown key {key!r}; known: {", ".join(sorted(TOOL_CONFIG_KEYS))}'


def parse_tool_config(raw: dict[str, Any]) -> ToolConfig:
    """Build a ToolConfig from parsed TOML, injecting each policy's name from its table key.

    Split out from load_tool_config so `config validate` and the template round-trip test go
    through the same construction the real load does, rather than a second approximation of it.
    Policies are built one at a time so a bad rule reports which policy it is in — pydantic's
    own error names only `rules`, which is no help in a file holding several.

    A key syncer does not read is refused, at the top level as inside a `policies` table. A
    misspelt or retired key would otherwise read as a setting left unset. For `repos_registry`
    that means falling back to the default registry and reporting it empty, which looks exactly
    like a machine that has no repos.
    """
    unknown = sorted(set(raw) - TOOL_CONFIG_KEYS)
    if unknown:
        raise ConfigError([unknown_key_problem(key) for key in unknown])

    bases: dict[str, str] = {}
    policies = build_policies(raw.get('policies', {}), bases)

    try:
        return ToolConfig(
            repos_registry=raw.get('repos_registry'),
            default_policy=raw.get('default_policy', DEFAULT_POLICY),
            policies=policies,
            policy_bases=bases,
            repo_overrides=raw.get('repo_overrides', {}),
            git_timeout_seconds=raw.get('git_timeout_seconds', GIT_TIMEOUT_SECONDS),
            set_in_file=frozenset(raw),
        )
    except ValidationError as exc:
        raise ConfigError(validation_problems(exc)) from exc


def read_tool_config() -> dict[str, Any]:
    """Parse config.toml to raw TOML, as a ConfigError on a syntax error."""
    try:
        return tomllib.loads(TOOL_CONFIG_PATH.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError([f'not valid TOML: {exc}']) from exc


def load_tool_config() -> ToolConfig:
    """Load the machine-local tool config. Returns an empty ToolConfig when no file exists.

    A broken file prints exactly what is wrong with it and exits, rather than a traceback or a
    generic 'run validate' — the error the user needs is already in hand here.
    """
    if not TOOL_CONFIG_PATH.exists():
        return ToolConfig()
    try:
        return parse_tool_config(read_tool_config())
    except ConfigError as exc:
        report_config_error(TOOL_CONFIG_PATH, exc)
        sys.exit(1)


def init_tool_config() -> Path:
    """Write the minimal starter config. Callers check for an existing file first.

    The starter, not the annotated template: the annotated one is reference material, printed by
    `config example`, and scaffolding a file whose contents you must mostly delete is worse than
    scaffolding nothing.
    """
    TOOL_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOOL_CONFIG_PATH.write_text(STARTER_TOOL_CONFIG)
    return TOOL_CONFIG_PATH


def write_registry(path: Path, text: str) -> Path:
    """Write the registry, following the path rather than landing on top of it.

    Every write of this file goes through here, because the path is commonly a symlink to
    wherever the registry is really kept and a write has to follow it. A temp file renamed into
    place does not: it replaces the link, and the registry forks into two copies that are both
    valid JSON, so readers resolving the link get one and the original keeps looking
    authoritative while receiving nothing. Making this atomic means resolving the link before the
    rename, never dropping the follow — pinned by TestARegistryThatIsASymlink.

    Both parents are created, because for a symlink they are different directories and the write
    lands in the target's. Missing it raised FileNotFoundError naming the *link*, about a path
    that is visibly there.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.resolve().parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def init_registry(path: Path) -> Path:
    """Write an empty starter registry to the path syncer reads. Callers check for an existing
    file first: creating a registry that is absent is scaffolding, but rewriting one that exists
    would clobber shared infrastructure other tools may also read.
    """
    return write_registry(path, STARTER_REGISTRY)


def resolve_clone_url(repo_config: RepoConfig, config: SyncerConfig) -> str:
    """Clone URL for one repo: per-repo override, then registry template, then the default
    '{host}/{owner}/{name}'."""
    if repo_config.clone_url:
        return repo_config.clone_url
    owner = repo_config.owner or config.owner
    if config.url_template:
        return config.url_template.format(host=config.host, owner=owner, name=repo_config.name)
    return f'{config.host}/{owner}/{repo_config.name}'


def repo_for(repo_config: RepoConfig, config: SyncerConfig, tool_config: ToolConfig) -> Repo:
    """The Repo one registry entry describes, with its resolved clone URL and the configured
    git timeout. Every command builds its Repo here, so no caller can skip either."""
    return Repo(
        name=repo_config.name,
        path=Path(repo_config.path).expanduser(),
        owner=repo_config.owner or config.owner,
        url=resolve_clone_url(repo_config, config),
        timeout=tool_config.git_timeout_seconds,
    )


def resolve_policies(tool_config: ToolConfig) -> dict[str, Policy]:
    """Built-in policies overlaid with the config's own, which are already merged onto their base.

    The merge happened in build_policies, so a `[policies.standard]` entry here is the built-in
    with the file's cells applied — not a replacement for it.
    """
    merged = dict(BUILTIN_POLICIES)
    merged.update(tool_config.policies)
    return merged


class PolicyName(NamedTuple):
    """The policy that applies to a repo, plus the setting that named it."""

    name: str
    # Printed by `config show`, and the `source` of each repo in its JSON.
    source: str


def resolve_policy_name(repo_config: RepoConfig, tool_config: ToolConfig, cli_policy: str | None = None) -> PolicyName:
    """Resolve which policy applies to a repo (first hit wins):

    1. CLI --policy   2. machine repo_overrides   3. repos.json sync_policy hint
    4. machine default_policy, which is the built-in 'standard' where config.toml names none
    """
    if cli_policy:
        return PolicyName(cli_policy, '--policy')
    if repo_config.name in tool_config.repo_overrides:
        return PolicyName(tool_config.repo_overrides[repo_config.name], 'repo_overrides')
    if repo_config.sync_policy:
        return PolicyName(repo_config.sync_policy, 'registry hint')
    return PolicyName(tool_config.default_policy, 'default_policy')


class RegistryLocation(NamedTuple):
    """A resolved registry path plus why syncer is looking there.

    The provenance travels with the path because the path alone is not enough to act on: a
    machine that inherits a `repos_registry` naming a directory it does not have reads as syncer
    hard-coding someone else's layout, and no message said which file chose the path.
    """

    path: Path
    # None is the built-in default; anything else is a phrase naming what pointed here.
    source: str | None = None


def registry_source_note(source: str | None) -> str:
    """Parenthetical naming where a registry path came from; empty for the built-in default."""
    return f' (from {source})' if source else ''


def init_registry_command(path: Path, source: str | None) -> str:
    """The command that creates a registry at `path`. When a flag, the environment or config.toml
    chose the path, it is passed with -c, so the command creates the file where the message said."""
    if source is None:
        return 'syncer config init registry'
    return f'syncer config init registry -c {shlex.quote(str(path))}'


def missing_registry_exits(path: Path, source: str | None) -> list[str]:
    """What to do about a registry that is not at `path`, one line each, for every command that finds it so.

    When something explicitly chose the path, creating a registry there is only half the menu. A
    machine that was never going to have that path wants the other half.
    """
    create = f'create an empty one there: {init_registry_command(path, source)}'
    return [create, f'or drop {source} to fall back to {DEFAULT_REPOS_FILE}'] if source else [create]


def registry_location(tool_config: ToolConfig, override: Path | None = None) -> RegistryLocation:
    """Resolve the registry path: --repos-file, then $SYNCER_REPOS_REGISTRY, then config.toml's
    repos_registry, then the default.

    Takes an already-loaded ToolConfig so `config validate` can resolve the registry from the
    config it just parsed and diagnosed, instead of loading the same broken file a second time.

    Every rung is syncer's own, and no variable without the `SYNCER_` prefix names a registry. The
    machine's registry belongs in config.toml rather than in a variable, because a variable
    exported from a shell profile is absent from a process that sources none, such as one a
    systemd timer starts. config.toml reaches every process, except that XDG_CONFIG_HOME moves the
    directory it and the default registry sit in, so such a process needs that variable set too.

    The variable sits *above* the config rather than below, because the layers answer different
    questions: the variable is this shell and the config is this machine. A one-off run against
    another registry should not need the config edited and put back.
    """
    if override is not None:
        return RegistryLocation(override.expanduser(), 'the --repos-file flag')
    if declared := os.environ.get('SYNCER_REPOS_REGISTRY'):
        return RegistryLocation(Path(declared).expanduser(), '$SYNCER_REPOS_REGISTRY')
    if tool_config.repos_registry:
        return RegistryLocation(Path(tool_config.repos_registry).expanduser(), f'repos_registry in {TOOL_CONFIG_PATH}')
    return RegistryLocation(DEFAULT_REPOS_FILE)


def get_repos_file_path(override: Path | None = None) -> Path:
    return registry_location(load_tool_config(), override).path


def resolve_registry(repos_file: Path | None = None) -> tuple[SyncerConfig, Path]:
    """Load a repo registry and report the file it came from. Each registry is a self-contained
    set of repos: passing a different file swaps the whole working set, it does not merge with
    the default. The path comes back because it is the registry's identity — what the per-registry
    event stream is keyed on."""
    location = registry_location(load_tool_config(), repos_file)
    return load_repos_file(location.path, location.source), location.path


def resolve_config(repos_file: Path | None = None) -> SyncerConfig:
    """The registry alone, for callers that do not record history."""
    return resolve_registry(repos_file)[0]
