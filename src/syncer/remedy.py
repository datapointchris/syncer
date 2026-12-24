"""Turn a state syncer will not resolve into the command that resolves it. Pure: no git, no FS.

The sync report is good at saying what is true and silent on what to do about it. For a row
syncer acts on that silence is right — `apply` clears it. For every other row the reader is left
to reconstruct a command from a branch name, an upstream and a checkout state that are all on
screen but never assembled, and the commonest ones are exactly the ones with a wrinkle: the
upstream is not `origin/<branch>`, or the branch lives in a worktree three directories away.

Kept out of the pipeline and free of I/O for the same reason policy.decide() is: what to suggest
is enumerable over (state x action x refusal), so it is a truth table rather than something to
discover by running git. Nothing here can change what an action does — `decide()` never sees it.

The honesty rules, which are testable statements rather than intentions:

1. **Never invent a remedy.** A combination with no honest answer yields nothing. A confident
   wrong command is worse than silence, because a report that has misled you once about what to
   run is one you stop pasting from — and pasting from it is the whole point.
2. **Never a command that can lose work or change a commit's sha.** No --force, no rebase, no
   `reset --hard`, no `checkout <file>`, no `stash drop`. Invariant 1 governs what syncer runs;
   this governs what it tells you to run, and a tool whose entire claim is that it never forces
   must not hand you the argv that does. Nothing below needs one: a diverged branch is merged,
   which keeps every commit as it is, and a merge descends from what origin holds, so the
   publish that follows is an ordinary push.
3. **Name the directory the fact is actually about.** A branch checked out in a linked worktree is
   not fixed from the main checkout — a merge run in the repo merges into whatever *that* has
   checked out. The inverse holds for anything measured on the repo rather than the branch: the
   dirty tree is the repo's own, and pointing `status` at the worktree printed nothing at all. So
   a remedy opens with the `cd` that puts every command under it somewhere it is true.
4. **Never tell anyone what to do with their uncommitted work.** syncer has no standing to decide
   between committing and stashing, which is why it has no action for either. It says where the
   changes are and stops.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass

from syncer.execute import ACTION_DOCS
from syncer.execute import MUTATING_ACTIONS
from syncer.execute import Refusal
from syncer.policy import MECHANISM_ACTIONS
from syncer.policy import Action
from syncer.policy import BranchState
from syncer.policy import MergePlan
from syncer.policy import PrimaryState
from syncer.policy import merge_plan
from syncer.policy import tracks_own_remote


@dataclass(frozen=True)
class Remedy:
    """What to run, and the fact that makes it make sense.

    Split because they render differently and one is optional: a command is copy-pasteable and
    highlighted, a note is the thing you would otherwise have to work out from three other lines
    of the report. Either may be empty; a Remedy with neither is falsy and never rendered.
    """

    commands: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.commands or self.notes)


def in_directory(directory: str, *commands: str) -> tuple[str, ...]:
    """The directory once, then the commands as you would type them standing in it.

    Honesty rule 3 wants every command anchored somewhere. One `cd` names the directory once, where
    `git -C <dir>` on each line would repeat a path the reader has to look past to see the command.
    """
    return (f'cd {shlex.quote(directory)}', *commands)


def shell_line(*argv: str) -> str:
    """One command line that a shell splits back into exactly `argv`.

    Branch names, upstreams and paths come from the repo, and git allows a branch name to hold
    `$`, `;`, `(` and quotes. Each word is quoted, so a pasted line runs git with that name as
    one argument rather than running whatever the name spells.
    """
    return ' '.join(shlex.quote(word) for word in argv)


# Stands in the merge subject where it names the commit it lands, so merge_message can replace it.
LANDED = '\x00'


def merge_message(plan: MergePlan, branch: str) -> str:
    """The merge subject as one shell word.

    Where the subject names the landed commit, that part is a command substitution reading the
    branch's head when the line runs, because a commit made after the report would otherwise go
    unnamed. The branch inside the substitution is quoted like any other argument, and the rest of
    the subject is quoted around it, so nothing taken from the repo is ever read by the shell.
    """
    before, marker, after = plan.subject(branch, LANDED).partition(LANDED)
    if not marker:
        return shlex.quote(before)
    landed = f'"$(git rev-parse --short=12 {shlex.quote(branch)})"'
    return shlex.quote(before) + landed + (shlex.quote(after) if after else '')


def diverged(state: BranchState, where: str) -> Remedy:
    """The merge `merge_push` makes for a diverged branch, as the commands a person runs.

    git merges into whatever is checked out, so the plan's first parent is checked out first. For a
    merge onto origin that is origin's head, detached, and the push and the fast-forward follow.
    For a base merged in it is the branch itself, switched to where this checkout holds another.
    """
    plan = merge_plan(state)
    branch = state.branch
    merge = f'{shell_line("git", "merge", "--no-ff", "--log", plan.second, "-m")} {merge_message(plan, branch)}'
    if plan.onto_remote:
        return Remedy(
            commands=in_directory(
                where,
                shell_line('git', 'switch', '--detach', plan.first),
                merge,
                shell_line('git', 'push', 'origin', f'HEAD:{branch}'),
                shell_line('git', 'switch', branch),
                shell_line('git', 'merge', '--ff-only', plan.first),
            ),
            notes=(
                f'merges your {state.ahead} commit(s) into {plan.first} with its head first, so no commit on either side changes',
                'and the push needs no force.',
            ),
        )
    switch = (shell_line('git', 'switch', branch),) if not state.is_current and state.worktree is None else ()
    return Remedy(
        commands=in_directory(where, *switch, merge),
        notes=(
            f'{state.branch} tracks {plan.second}, not origin/{state.branch} — so this is your work sitting on a base that moved,',
            f'not two machines disagreeing. Publish it separately with: {shell_line("git", "push", "-u", "origin", state.branch)}',
        ),
    )


def fast_forward_to(upstream: str | None) -> str:
    """`git merge --ff-only` onto the upstream, or onto git's own configured one where none is known."""
    return shell_line('git', 'merge', '--ff-only', *((upstream,) if upstream else ()))


def state_remedy(state: BranchState, where: str) -> Remedy:
    """What to run for a branch state syncer has decided not to act on."""
    if state.primary is PrimaryState.DIVERGED:
        return diverged(state, where)
    if state.primary is PrimaryState.AHEAD:
        if tracks_own_remote(state):
            return Remedy(commands=in_directory(where, shell_line('git', 'push', 'origin', state.branch)))
        return Remedy(
            commands=in_directory(where, shell_line('git', 'push', '-u', 'origin', state.branch)),
            notes=(f'{state.branch} tracks {state.upstream}, so this publishes it under its own name and retargets it there.',),
        )
    if state.primary is PrimaryState.BEHIND:
        return Remedy(commands=in_directory(where, fast_forward_to(state.upstream)))
    if state.primary is PrimaryState.NO_UPSTREAM:
        return Remedy(commands=in_directory(where, shell_line('git', 'push', '-u', 'origin', state.branch)))
    if state.primary is PrimaryState.GONE:
        # -d, never -D. syncer uses -D behind a guard that proves the target holds the work by
        # ancestry or patch equivalence; run by hand there is no such guard, and -d is git's own.
        return Remedy(
            commands=in_directory(where, shell_line('git', 'branch', '-d', state.branch)),
            notes=('-d refuses unless the work is merged, which is the check syncer runs for itself before using -D.',),
        )
    if state.primary is PrimaryState.DETACHED:
        return Remedy(
            commands=in_directory(where, 'git switch -'),
            notes=('a commit made here belongs to no branch — `git switch -` returns to the last one you were on.',),
        )
    return Remedy()


# Refusals with deliberately nothing to suggest, listed rather than left to fall through. Each is
# either syncer describing its own dispatch (the branch was not in the state this action is for)
# or a git read that failed, where the actionable text is git's own stderr and the failure summary
# already carries it. A new Refusal in neither this set nor refusal_remedy fails a test rather
# than silently rendering blank — the direction ACTION_DOCS and PROTECTED_ALLOWED both take.
NO_REMEDY = frozenset(
    {
        Refusal.NOT_CURRENT,
        Refusal.IS_CURRENT,
        Refusal.NO_WORKTREE,
        Refusal.NO_UPSTREAM,
        Refusal.HAS_UPSTREAM,
        Refusal.NOT_STRICTLY_BEHIND,
        Refusal.COUNTS_UNREADABLE,
        Refusal.NOTHING_TO_PUSH,
        Refusal.DIVERGED,
        Refusal.NOT_DIVERGED,
        Refusal.NOT_GONE,
        Refusal.DELETE_CURRENT,
        Refusal.DELETE_DEFAULT,
        Refusal.DELETE_MERGE_TARGET,
    }
)


def worktree_checkout(state: BranchState, action: Action, repo_path: str) -> Remedy:
    """What a linked worktree holding the branch leaves the reader to do, per action.

    The two are opposite errands and one command cannot serve both. Advancing the branch happens
    *inside* the worktree, where the tree moves with the ref. Deleting it happens from the main
    checkout and has to dispose of the worktree first — git will not delete a ref a worktree holds.
    """
    if action is Action.DELETE_LOCAL:
        return Remedy(
            commands=in_directory(
                repo_path,
                shell_line('git', 'worktree', 'remove', *((state.worktree,) if state.worktree else ())),
                shell_line('git', 'branch', '-d', state.branch),
            ),
            notes=(
                f'{state.branch} is merged, but the worktree at {state.worktree} still holds the ref, which git will not delete.',
                'Neither command can lose work: `git worktree remove` refuses a tree with modified or untracked files,',
                'and `git branch -d` refuses a branch whose work is unmerged.',
            ),
        )
    return Remedy(
        commands=in_directory(state.worktree or repo_path, fast_forward_to(state.upstream)),
        notes=(f'{state.branch} is checked out at {state.worktree} — run it there, where the tree moves with the ref.',),
    )


def refusal_remedy(reason: Refusal, state: BranchState, action: Action, repo_path: str) -> Remedy:
    where = state.worktree or repo_path
    if reason is Refusal.DIRTY_TREE:
        # Honesty rule 4: where the changes are, and nothing about what to do with them. Rule 3
        # inverts here — the tree syncer measured is the repo's own, never the worktree's, so
        # naming `where` sent the reader to run `status` somewhere it prints nothing.
        return Remedy(
            commands=in_directory(repo_path, 'git status --short'),
            notes=('syncer refuses every action that touches a dirty tree, and has no action that would clear one.',),
        )
    if reason is Refusal.WORKTREE_CHECKOUT:
        return worktree_checkout(state, action, repo_path)
    if reason is Refusal.WORKTREE_DIRTY:
        # Honesty rule 4 again, and rule 3 the other way from DIRTY_TREE: this tree really is the
        # worktree's, and it is the one thing between the branch and an ordinary fast-forward.
        return Remedy(
            commands=in_directory(state.worktree or repo_path, 'git status --short'),
            notes=(
                f'syncer would fast-forward {state.branch} in {state.worktree}, but will not merge into a tree with changes in it.',
                'Deal with them however you like and the next run clears the branch.',
            ),
        )
    if reason is Refusal.PROTECTED:
        return Remedy(
            notes=(
                f'{state.branch} matches a `protected` pattern in config.toml, which admits nothing that publishes or destroys.',
                'Run the command yourself, or narrow the pattern: syncer config edit config',
            ),
        )
    if reason is Refusal.MOVED_SINCE_ASKED:
        return Remedy(
            notes=(
                f'{state.branch} or what it tracks moved while the question was open, so your answer covered other commits.',
                'Run apply again to be asked about it as it stands.',
            ),
        )
    if reason in (Refusal.UPSTREAM_REWROTE, Refusal.NO_FORK_POINT):
        # No merge: it would publish again whatever origin removed. The log is every candidate.
        why = (
            f'origin once held commits {state.branch} still has, and removed them, so syncer will not publish them again.'
            if reason is Refusal.UPSTREAM_REWROTE
            else f'git keeps no reflog of {state.upstream} here, so syncer cannot tell whether origin removed any of these.'
        )
        return Remedy(
            commands=in_directory(where, shell_line('git', 'log', '--oneline', f'{state.upstream or ""}..{state.branch}')),
            notes=(why, 'The log lists every commit only this branch holds. Which of them belong on origin is yours to decide.'),
        )
    if reason is Refusal.MERGE_CONFLICT:
        # The same merge syncer declined, run where git stops at the conflict for you to resolve.
        rest = ', then the commands after it' if merge_plan(state).onto_remote else ''
        return Remedy(
            commands=diverged(state, where).commands,
            notes=(
                'syncer found the conflict before writing anything, so the tree, the index and every ref are as they were.',
                f'The merge above stops at it: resolve and `git add` each path, run `git commit`{rest}.',
            ),
        )
    if reason is Refusal.NOT_INTEGRATED:
        # No command: the target is the policy's merge_target or the repo's default branch, and
        # naming the wrong one here would be a `git log` whose empty output reads as "nothing to
        # lose". The refusal message carries the target it actually used.
        return Remedy(
            notes=(
                f'the merge target does not provably hold {state.branch}, by ancestry or by patch equivalence.',
                f'in {where}, `git log --oneline <target>..{shlex.quote(state.branch)}` is what deleting it would lose.',
            ),
        )
    if reason is Refusal.NO_MERGE_TARGET:
        return Remedy(notes=('set `merge_target` on the policy in config.toml — the default branch could not be resolved.',))
    return Remedy()


def policy_note(state: BranchState, action: Action) -> tuple[str, ...]:
    """The rule that decided this row, when a safe action exists for the state and was not chosen.

    The other half of "why did syncer not do this": not every unresolved row is a limitation, and
    most are a policy saying report. Naming the rule key turns the report into something editable
    — the alternative is deriving it from `policy rules` by hand, per row.

    Candidates come from ACTION_DOCS.applies_to, which is proven against the mutators themselves,
    so this cannot advertise an action that would only be refused.

    Two notes rather than one sentence, so each fits an 80-column terminal at the remedy's indent.
    Notes print with soft_wrap, and a line past the edge wraps flush left, under the row's icons.
    """
    if action in MUTATING_ACTIONS:
        return ()
    candidates = sorted(
        act.value
        for act, doc in ACTION_DOCS.items()
        if act in MUTATING_ACTIONS and act not in MECHANISM_ACTIONS and state.primary in doc.applies_to
    )
    if not candidates:
        return ()
    selector = 'default' if state.is_default else '*'
    return (
        f'syncer chose `{action.value}` here.',
        f'a policy could do it for you: {selector}:{state.primary.value} = {candidates[0]}',
    )


def remedy_for(state: BranchState, action: Action, repo_path: str, blocked: Refusal | None, refused: Refusal | None) -> Remedy:
    """What the reader can run for one row, or an empty Remedy when syncer has this covered.

    `blocked` is the gate a report-only run already knows about; `refused` is what an executed one
    actually hit. Refusals win — an apply that ran has the more specific answer, and it is the one
    the reader just watched happen.

    Nothing is returned for a row syncer will clear itself. `apply` is the remedy there, and
    printing a git command beside a queued action invites someone to race it.
    """
    where = state.worktree or repo_path
    reason = refused or blocked
    if reason is not None:
        remedy = refusal_remedy(reason, state, action, repo_path)
        if remedy:
            return remedy
    if action in MUTATING_ACTIONS and blocked is None and refused is None:
        return Remedy()
    if state.primary is PrimaryState.SYNCED:
        return Remedy()
    remedy = state_remedy(state, where)
    return Remedy(commands=remedy.commands, notes=remedy.notes + policy_note(state, action))
