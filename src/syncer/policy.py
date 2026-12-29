"""Pure sync-policy core: state taxonomy, action catalog, and the decide() rules engine.

This module is intentionally free of any git or filesystem I/O. `decide()` is a pure
function of (BranchState, Policy), which is what makes the full cartesian product of
states x policies cheap to enumerate and exhaustively test (see tests/test_policy.py).
The impure half — turning real git state into a BranchState — lives in classify.py.
"""

from __future__ import annotations

import fnmatch
from enum import StrEnum
from typing import NamedTuple

from pydantic import BaseModel
from pydantic import field_validator


class PrimaryState(StrEnum):
    """Mutually exclusive, exhaustive per-branch state, computed after fetch --prune."""

    SYNCED = 'synced'
    AHEAD = 'ahead'
    BEHIND = 'behind'
    DIVERGED = 'diverged'
    NO_UPSTREAM = 'no_upstream'
    GONE = 'gone'
    DETACHED = 'detached'


# What each state means, for `syncer policy rules`, which groups its table by state. Here rather
# than in the CLI because the taxonomy is this module's: a state added to the enum without a line
# here fails a test, which is the only thing that keeps the two in step.
STATE_DOCS: dict[PrimaryState, str] = {
    PrimaryState.SYNCED: 'the branch and its upstream point at the same commit',
    PrimaryState.AHEAD: 'the branch has commits the upstream does not',
    PrimaryState.BEHIND: 'the upstream has commits the branch does not',
    PrimaryState.DIVERGED: 'both sides have commits the other does not',
    PrimaryState.NO_UPSTREAM: 'the branch tracks nothing — it has never been pushed',
    PrimaryState.GONE: 'the upstream existed and no longer does, after fetch --prune',
    PrimaryState.DETACHED: 'HEAD is not on a branch',
}


class Action(StrEnum):
    """The safe menu. Every action here is pre-vetted safe; a policy can never opt into
    an unsafe primitive (force-push, dirty-tree mutation, history rewrite).

    FAST_FORWARD is the intent 'advance this branch to its upstream'; PULL_FF, FF_WORKTREE and
    FF_REF are the three mechanisms that implement it, one per place the branch can be checked
    out — here, in a linked worktree, or nowhere. Each refuses in the states the others handle.
    Rules should name the intent: a rule naming a mechanism is refused whenever the branch is
    checked out somewhere that mechanism does not cover, which is most of the time.
    """

    SKIP = 'skip'
    REPORT = 'report'
    FAST_FORWARD = 'fast_forward'
    PULL_FF = 'pull_ff'
    FF_WORKTREE = 'ff_worktree'
    FF_REF = 'ff_ref'
    PUSH = 'push'
    MERGE_PUSH = 'merge_push'
    SET_UPSTREAM_PUSH = 'set_upstream_push'
    DELETE_LOCAL = 'delete_local'


class Scope(StrEnum):
    """Which branches a policy evaluates."""

    DEFAULT = 'default'
    CURRENT = 'current'
    TRACKED = 'tracked'
    ALL = 'all'


# The states each scope can never hand decide(), and why. `tracked` selects only branches with an
# upstream, so none is no_upstream, and neither it nor `default` adds the detached HEAD's row. A
# rule for one of these states never decides anything under that scope.
UNREACHABLE_STATES: dict[Scope, frozenset[PrimaryState]] = {
    Scope.DEFAULT: frozenset({PrimaryState.DETACHED}),
    Scope.CURRENT: frozenset(),
    Scope.TRACKED: frozenset({PrimaryState.NO_UPSTREAM, PrimaryState.DETACHED}),
    Scope.ALL: frozenset(),
}


def rule_is_reachable(key: str, scope: Scope) -> bool:
    """Whether a `selector:state` rule can ever decide a branch the scope selects."""
    return PrimaryState(key.rpartition(':')[2]) not in UNREACHABLE_STATES[scope]


VALID_STATES = {state.value for state in PrimaryState}
VALID_ACTIONS = {action.value for action in Action}

# A rule value carrying this prefix asks y/N before `apply` runs the action it names, as in
# `"*:gone" = "prompt:delete_local"`. Per rule rather than per policy, so one policy can confirm
# a delete while still fast-forwarding unasked.
ASK_PREFIX = 'prompt:'
# The actions that change nothing, so asking before one would confirm nothing.
NOTHING_TO_ASK = frozenset({Action.SKIP, Action.REPORT})

# What a protected branch still permits. An allowlist, not a denylist, so a new Action defaults
# to refused on a protected branch — the safe direction. Everything here either does nothing or
# advances the branch to what its upstream already contains: it publishes nothing and destroys
# nothing, which is the whole test for whether protection should care.
PROTECTED_ALLOWED = frozenset(
    {
        Action.SKIP,
        Action.REPORT,
        Action.FAST_FORWARD,
        Action.PULL_FF,
        Action.FF_WORKTREE,
        Action.FF_REF,
    }
)

# The mechanism half of the fast-forward split, as opposed to the FAST_FORWARD intent that
# dispatches between them. Each is refused whenever the branch is checked out somewhere that
# mechanism does not cover, so nothing may *suggest* one — TestBuiltinsNameIntentNotMechanism
# asserts the built-ins never decide one, and this is the same rule for anything that
# recommends an action.
MECHANISM_ACTIONS = frozenset({Action.PULL_FF, Action.FF_WORKTREE, Action.FF_REF})

# Selector words that are roles, not literal branch names or globs.
ROLE_SELECTORS = {'default', 'current'}
GLOB_CHARS = set('*?[]')


class BranchState(BaseModel):
    """The classified state of a single branch. Produced by classify(), consumed by decide()."""

    branch: str
    primary: PrimaryState
    ahead: int = 0
    behind: int = 0
    is_current: bool = False
    is_default: bool = False
    dirty: bool = False
    stashed: bool = False
    upstream: str | None = None
    # Path of a *linked* worktree holding this branch, when one does. `is_current` covers only
    # this checkout's HEAD, so without this a branch live in a worktree is indistinguishable from
    # one nothing has checked out — the distinction invariant 9 turns on. An execute-time gate
    # and a hint target, never a decision input: decide() is invariant to it.
    worktree: str | None = None
    # Whether that worktree's own tree has changes, which is the tree ff_worktree writes into.
    # `dirty` above is this checkout's and says nothing about it — the two are routinely opposite,
    # since the whole point of a worktree is to leave the main checkout alone. Another
    # execute-time gate, invisible to decide() like the rest.
    worktree_dirty: bool = False


def tracks_own_remote(state: BranchState) -> bool:
    """Whether the upstream is this branch's own counterpart on origin rather than a base branch.

    The whole name is compared, so `feature/x` matches `origin/feature/x`.
    """
    return state.upstream == f'origin/{state.branch}'


class MergePlan(NamedTuple):
    """How a diverged branch merges with its upstream. merge_push runs it, and its remedy prints it.

    `onto_remote` is one fact with three consequences. A branch tracking `origin/<itself>` merges
    into origin's head, so origin's first-parent line keeps every commit it published. The subject
    then names the commit it lands, since `merge main into main` would name nothing, and the merge
    is pushed to origin. A branch tracking a base merges the base in, branch first, and nothing is
    published: publishing a branch is `push`'s job.
    """

    first: str
    second: str
    onto_remote: bool

    def merged(self, landed: str) -> str:
        """What the merge brings in, by name. `landed` is the short sha of the branch's head, or a shell substitution for one."""
        return f'commit {landed}' if self.onto_remote else self.second

    def subject(self, branch: str, landed: str) -> str:
        return f'chore: merge {self.merged(landed)} into {branch}'


def merge_plan(state: BranchState) -> MergePlan:
    upstream = state.upstream or ''
    if tracks_own_remote(state):
        return MergePlan(first=upstream, second=state.branch, onto_remote=True)
    return MergePlan(first=state.branch, second=upstream, onto_remote=False)


class Policy(BaseModel):
    """A machine-local, user-named policy: a branch scope + a rule table + fetch options.

    Rule keys are '<selector>:<state>'. Unknown action names or states fail validation
    loudly here rather than silently no-op'ing at decide time.
    """

    name: str
    scope: Scope = Scope.TRACKED
    prune: bool = True
    rules: dict[str, str] = {}
    fallback: Action = Action.REPORT
    # Branch that a gone branch must be integrated into before delete_local will touch it.
    # None means the repo's default branch. Set it where the trunk you merge into is not the
    # default — a develop-centric flow never makes a feature branch an ancestor of main until
    # the release promotes it, so the default-branch guard refuses every merged branch forever.
    merge_target: str | None = None
    # Branch name patterns (fnmatch, the same grammar rule selectors use) that no action may
    # publish to or destroy. Enforced centrally in execute(), so protection is a hard guard
    # rather than a function of getting an exact-name rule right for every branch — forget one
    # under a fallback like '*:ahead = push' and a stray local commit reaches a shared branch.
    protected: list[str] = []
    # Branch name patterns (fnmatch) to report on even with no local copy. Opt-in and empty by
    # default: every repo has remote branches you will never care about, and a check that fires
    # on all of them forever is one that gets ignored. Purely informational — there is no local
    # branch to act on, so this never reaches decide() or the action menu.
    watch_remote: list[str] = []

    @field_validator('rules')
    @classmethod
    def validate_rules(cls, rules: dict[str, str]) -> dict[str, str]:
        for key, action in rules.items():
            selector, sep, state = key.partition(':')
            if not sep:
                raise ValueError(f"rule key {key!r} must be '<selector>:<state>'")
            if not selector:
                raise ValueError(f'rule key {key!r} has an empty selector')
            if state not in VALID_STATES:
                raise ValueError(f'rule key {key!r} has unknown state {state!r}; valid: {sorted(VALID_STATES)}')
            if action == ASK_PREFIX.rstrip(':'):
                raise ValueError(f"rule {key!r} maps to bare 'prompt'; name the action to confirm, as '{ASK_PREFIX}push'")
            name = action.removeprefix(ASK_PREFIX)
            if name not in VALID_ACTIONS:
                raise ValueError(f'rule {key!r} maps to unknown action {action!r}; valid: {sorted(VALID_ACTIONS)}')
            if name != action and Action(name) in NOTHING_TO_ASK:
                raise ValueError(f'rule {key!r} maps to {action!r}, and {name} changes nothing, so there is nothing to confirm')
        return rules


def is_watched_remote(branch: str, policy: Policy) -> bool:
    """Whether a remote-only branch matches the policy's watch_remote patterns."""
    return any(fnmatch.fnmatch(branch, pattern) for pattern in policy.watch_remote)


def matching_protection(branch: str, policy: Policy) -> str | None:
    """The first protected pattern matching `branch`, or None if it is unprotected.

    Returns the pattern rather than a bool so a refusal can name the config entry responsible:
    `protected by 'release/*'` tells you what to edit, `protected` does not.
    """
    return next((pattern for pattern in policy.protected if fnmatch.fnmatch(branch, pattern)), None)


def matching_globs(branch: str, policy: Policy) -> list[str]:
    """Glob selectors in the policy that match `branch`, most-specific first.

    Specificity tie-break is (longer pattern, then alphabetical) so precedence is
    deterministic when several globs match — no ordered-rule ambiguity.
    """
    matches = set()
    for key in policy.rules:
        selector = key.partition(':')[0]
        if selector == '*' or selector in ROLE_SELECTORS or selector == branch:
            continue
        if GLOB_CHARS & set(selector) and fnmatch.fnmatch(branch, selector):
            matches.add(selector)
    return sorted(matches, key=lambda selector: (-len(selector), selector))


def selector_precedence(state: BranchState, policy: Policy):
    """Yield the selectors that apply to `state`, highest precedence first:

    exact-name  >  glob  >  role(default > current)  >  "*"
    """
    yield state.branch
    yield from matching_globs(state.branch, policy)
    if state.is_default:
        yield 'default'
    if state.is_current:
        yield 'current'
    yield '*'


def deciding_selector(state: BranchState, policy: Policy) -> str | None:
    """Which selector's rule decides `state`, or None when nothing matches and the fallback applies.

    Split out of decide() rather than reimplemented beside it: `policy rules` reports where each
    decision came from, and a second copy of the precedence walk is a second thing to keep in step
    with the first.
    """
    for selector in selector_precedence(state, policy):
        if f'{selector}:{state.primary.value}' in policy.rules:
            return selector
    return None


def decide(state: BranchState, policy: Policy) -> Action:
    """Pure: map a classified branch state to an action under the given policy.

    First selector (in precedence order) that has a rule for this primary state wins;
    if none match, the policy fallback applies. Note this depends only on the primary
    state plus the branch's role/name — the dirty/stashed modifiers are execute-time
    gates, never decision inputs, so decide() is invariant to them.
    """
    selector = deciding_selector(state, policy)
    if selector is None:
        return policy.fallback
    return rule_action(policy.rules[f'{selector}:{state.primary.value}'])[0]


def rule_action(value: str) -> tuple[Action, bool]:
    """The action a rule value names, and whether `apply` asks before running it."""
    name = value.removeprefix(ASK_PREFIX)
    return Action(name), name != value


def asks_first(state: BranchState, policy: Policy) -> bool:
    """Pure: whether the rule deciding `state` asks before `apply` runs its action.

    Beside decide() rather than in its return value, so decide() still answers one thing. The
    fallback never asks, because it is a plain Action.
    """
    selector = deciding_selector(state, policy)
    return selector is not None and rule_action(policy.rules[f'{selector}:{state.primary.value}'])[1]


def decision_label(state: BranchState, policy: Policy) -> str:
    """The decision as a rule would spell it: `prompt:push` where the rule asks first, else `push`."""
    action = decide(state, policy).value
    return f'{ASK_PREFIX}{action}' if asks_first(state, policy) else action


# ---------- Built-in policies ---------- #
# These work with no [policies.*] block in config.toml. `standard` reproduces roughly
# today's default-branch behavior; `observe` is report-only; `mirror` is the opt-in,
# always-on-box policy that auto-does everything safe.

STANDARD_POLICY = Policy(
    name='standard',
    scope=Scope.TRACKED,
    prune=True,
    fallback=Action.REPORT,
    rules={
        'default:synced': 'skip',
        'default:ahead': 'push',
        'default:diverged': 'merge_push',
        'default:gone': 'report',
        '*:behind': 'fast_forward',
        '*:ahead': 'report',
        '*:diverged': 'report',
        '*:no_upstream': 'report',
        '*:gone': 'report',
    },
)

OBSERVE_POLICY = Policy(
    name='observe',
    scope=Scope.ALL,
    prune=True,
    fallback=Action.REPORT,
    rules={},
)

MIRROR_POLICY = Policy(
    name='mirror',
    scope=Scope.ALL,
    prune=True,
    fallback=Action.REPORT,
    rules={
        '*:behind': 'fast_forward',
        '*:ahead': 'push',
        '*:diverged': 'merge_push',
        '*:gone': 'delete_local',
    },
)

BUILTIN_POLICIES = {policy.name: policy for policy in (STANDARD_POLICY, OBSERVE_POLICY, MIRROR_POLICY)}
