"""Ask y/N before `apply` runs the action of a `prompt:` rule.

A worker thread asks, and the main thread answers. The main thread already owns the terminal,
since it renders everything. Python delivers signals to the main thread only, so a worker
waiting on stdin would never see Ctrl-C, and run_pool's shutdown would wait on it forever.

With no terminal on stdin and stderr, as under a timer, nothing is asked and every answer is
NO_TERMINAL, so an unattended run skips the prompted actions rather than hanging.
"""

from __future__ import annotations

import queue
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from dataclasses import field
from enum import StrEnum

from rich.console import Console
from rich.text import Text

from syncer.output import err_console
from syncer.policy import Action
from syncer.progress import RunProgress


class Answer(StrEnum):
    """What a question got, as a key. Outcome.answer carries it, and ANSWER_TEXT words it."""

    YES = 'yes'
    NO = 'no'
    # Declines this question and every later one this run. The run itself goes on.
    QUIT = 'quit'
    NO_TERMINAL = 'no_terminal'


ANSWER_TEXT: dict[Answer, str] = {
    Answer.YES: 'you answered yes',
    Answer.NO: 'you answered no',
    Answer.QUIT: 'you quit the prompts',
    Answer.NO_TERMINAL: 'no terminal to ask on',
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


@dataclass(frozen=True)
class Question:
    repo: str
    branch: str
    action: Action
    detail: str

    def text(self) -> str:
        return f'{self.repo}  {self.action.value} {self.branch} — {self.detail}? {CHOICES} '


@dataclass
class Waiting:
    question: Question
    answered: threading.Event = field(default_factory=threading.Event)
    # QUIT until the main thread reads a reply, so a question the run abandons declines its action.
    answer: Answer = Answer.QUIT


def terminal_can_ask(console: Console = err_console) -> bool:
    """Whether someone can see a question on stderr and answer it on stdin."""
    return sys.stdin is not None and sys.stdin.isatty() and console.is_terminal


class ConfirmDesk:
    """Questions from the workers, answered one at a time on the main thread."""

    def __init__(self, *, interactive: bool, read_line: Callable[[], str] | None = None, console: Console | None = None) -> None:
        self.interactive = interactive
        self._read_line = read_line or sys.stdin.readline
        self._console = console or err_console
        self._lock = threading.Lock()
        self._waiting: queue.SimpleQueue[Waiting] = queue.SimpleQueue()
        self._quit = False

    def ask(self, question: Question) -> Answer:
        """Called by a worker. Blocks until the main thread answers, unless the answer is already known."""
        if not self.interactive:
            return Answer.NO_TERMINAL
        with self._lock:
            if self._quit:
                return Answer.QUIT
            waiting = Waiting(question)
            self._waiting.put(waiting)
        waiting.answered.wait()
        return waiting.answer

    def answer_waiting(self, progress: RunProgress) -> None:
        """Called by the main thread. Answers every question queued so far."""
        while True:
            try:
                waiting = self._waiting.get_nowait()
            except queue.Empty:
                return
            try:
                if not self._quit:
                    with progress.paused():
                        waiting.answer = self.read_answer(waiting.question)
                    if waiting.answer is Answer.QUIT:
                        with self._lock:
                            self._quit = True
            finally:
                # Set even when Ctrl-C lands mid-read, so the worker wakes to QUIT rather than
                # holding the pool's shutdown open.
                waiting.answered.set()

    def release(self) -> None:
        """Called by the main thread as the run ends early. Every waiting and later question gets QUIT."""
        with self._lock:
            self._quit = True
        while True:
            try:
                self._waiting.get_nowait().answered.set()
            except queue.Empty:
                return

    def read_answer(self, question: Question) -> Answer:
        while True:
            self._console.print(Text(question.text()), end='')
            line = self._read_line()
            if not line:
                # End of input: nobody is left to answer this or anything after it.
                self._console.print()
                return Answer.QUIT
            reply = REPLIES.get(line.strip().lower())
            if reply is not None:
                return reply
            self._console.print(Text('answer y, n or q', style='yellow'))
