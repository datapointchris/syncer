"""Ask y/N before `apply` runs the action of a `prompt:` rule.

The questions wait until every repo has been swept, and the run lock is released while they are
open. A question can stay open for as long as nobody answers it, so nothing may wait on it: no
worker, and no other syncer run.

Under `--yes` no rule asks, and `--no-input` skips every prompted action unasked. With no terminal
on stdin and stderr, as under a timer, nothing is asked either. So an unattended run skips the
prompted actions rather than hanging.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from enum import StrEnum

from rich.console import Console
from rich.text import Text

from syncer.output import err_console
from syncer.policy import Action
from syncer.run_lock import RunLock


class Answer(StrEnum):
    """What a question got, as a key. Outcome.answer carries it, and ANSWER_TEXT words it."""

    YES = 'yes'
    NO = 'no'
    # Declines this question and every later one this run. The run itself goes on.
    QUIT = 'quit'
    # Ctrl-C at a question declines every question, the ones already answered yes included.
    INTERRUPTED = 'interrupted'
    NO_TERMINAL = 'no_terminal'
    NO_INPUT = 'no_input'


ANSWER_TEXT: dict[Answer, str] = {
    Answer.YES: 'you answered yes',
    Answer.NO: 'you answered no',
    Answer.QUIT: 'you quit the prompts',
    Answer.INTERRUPTED: 'interrupted before it ran',
    Answer.NO_TERMINAL: 'no terminal to ask on; --yes runs it',
    Answer.NO_INPUT: 'not asked under --no-input; --yes runs it',
}

# Enter alone is no, as the capital N in CHOICES says.
REPLIES: dict[str, Answer] = {
    'y': Answer.YES,
    'yes': Answer.YES,
    '': Answer.NO,
    'n': Answer.NO,
    'no': Answer.NO,
    'q': Answer.QUIT,
    'quit': Answer.QUIT,
}
CHOICES = '(y, N, q)'

# Answers every question of one run at once, in order.
Answerer = Callable[[list['Question']], list[Answer]]


@dataclass(frozen=True)
class Question:
    repo: str
    branch: str
    action: Action
    detail: str

    def text(self) -> str:
        return f'{self.repo}  {self.action.value} {self.branch} — {self.detail}? {CHOICES} '


def terminal_can_ask() -> bool:
    """Whether someone can see a question on stderr and answer it on stdin.

    The streams themselves are tested, so a color setting such as FORCE_COLOR cannot send a
    question into a log file and wait on it.
    """
    return sys.stdin is not None and sys.stdin.isatty() and sys.stderr is not None and sys.stderr.isatty()


def fixed_answer(answer: Answer) -> Answerer:
    return lambda questions: [answer] * len(questions)


def answerer_for(*, no_input: bool, lock: RunLock | None) -> Answerer:
    """How this run answers its questions: from the flag, or from whoever is at the terminal.

    `--yes` needs no answerer, because under it no rule asks.
    """
    if no_input:
        return fixed_answer(Answer.NO_INPUT)
    if not terminal_can_ask():
        return fixed_answer(Answer.NO_TERMINAL)
    return terminal_answerer(lock)


def terminal_answerer(lock: RunLock | None, read_line: Callable[[], str] | None = None, console: Console | None = None) -> Answerer:
    def answer(questions: list[Question]) -> list[Answer]:
        with lock.released() if lock is not None else nullcontext():
            return ask_each(questions, read_line or sys.stdin.readline, console or err_console)

    return answer


def ask_each(questions: list[Question], read_line: Callable[[], str], console: Console) -> list[Answer]:
    """Ask each question in turn. QUIT answers the rest unasked, and Ctrl-C declines them all."""
    answers: list[Answer] = []
    try:
        for question in questions:
            if answers and answers[-1] is Answer.QUIT:
                answers.append(Answer.QUIT)
            else:
                answers.append(read_answer(question, read_line, console))
    except KeyboardInterrupt:
        # Nothing prompted has run yet, and the sweep is finished, so the run still reports what
        # it measured and what it did unasked.
        console.print()
        return [Answer.INTERRUPTED] * len(questions)
    return answers


def read_answer(question: Question, read_line: Callable[[], str], console: Console) -> Answer:
    while True:
        console.print(Text(question.text()), end='')
        try:
            line = read_line()
        except UnicodeDecodeError:
            line = '?\n'
        except OSError:
            line = ''
        if not line:
            # End of input, or a stdin that cannot be read: nobody is left to answer.
            console.print()
            return Answer.QUIT
        reply = REPLIES.get(line.strip().lower())
        if reply is not None:
            return reply
        console.print(Text('answer y, n or q', style='yellow'))
