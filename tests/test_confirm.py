from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
from io import StringIO

import pytest
from rich.console import Console

from syncer import confirm
from syncer.confirm import Answer
from syncer.confirm import Question
from syncer.confirm import answerer_for
from syncer.confirm import ask_each
from syncer.confirm import read_answer
from syncer.confirm import terminal_answerer
from syncer.policy import Action
from syncer.run_lock import RunLock

QUESTION = Question(repo='~/code/app', branch='old-fix', action=Action.DELETE_LOCAL, detail='gone')
QUIET = Console(file=StringIO())


def reading(*lines: str | BaseException) -> tuple[list[str], Callable[[], str]]:
    """A read_line that returns or raises each of `lines` in turn, and the list of lines it read."""
    pending = list(lines)
    read: list[str] = []

    def read_line() -> str:
        line = pending.pop(0) if pending else ''
        if isinstance(line, BaseException):
            raise line
        read.append(line)
        return line

    return read, read_line


@pytest.mark.parametrize(
    ('lines', 'answer'),
    [
        (['y\n'], Answer.YES),
        (['YES\n'], Answer.YES),
        (['\n'], Answer.NO),
        (['n\n'], Answer.NO),
        (['q\n'], Answer.QUIT),
        ([], Answer.QUIT),
        (['maybe\n', 'y\n'], Answer.YES),
        ([UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'invalid start byte'), 'y\n'], Answer.YES),
        ([OSError('stdin closed')], Answer.QUIT),
    ],
)
def test_a_reply_reads_as_its_answer(lines, answer):
    """Enter alone is no, and end of input is quit. A reply that is not UTF-8 is asked again."""
    _, read_line = reading(*lines)
    assert read_answer(QUESTION, read_line, QUIET) is answer


def test_quit_answers_every_later_question_without_reading():
    read, read_line = reading('q\n', 'y\n')
    assert ask_each([QUESTION, QUESTION], read_line, QUIET) == [Answer.QUIT, Answer.QUIT]
    assert read == ['q\n']


def test_ctrl_c_at_a_question_declines_the_yes_already_given():
    """Nothing prompted has run yet, so an interrupted run can still report without a surprise write."""
    _, read_line = reading('y\n', KeyboardInterrupt())
    assert ask_each([QUESTION, QUESTION], read_line, QUIET) == [Answer.INTERRUPTED, Answer.INTERRUPTED]


@pytest.mark.parametrize(('no_input', 'terminal', 'answer'), [(True, True, Answer.NO_INPUT), (False, False, Answer.NO_TERMINAL)])
def test_no_input_and_a_missing_terminal_answer_without_asking(monkeypatch, no_input, terminal, answer):
    monkeypatch.setattr(confirm, 'terminal_can_ask', lambda: terminal)
    assert answerer_for(no_input=no_input, lock=None)([QUESTION, QUESTION]) == [answer, answer]


def test_the_run_lock_is_released_while_a_question_is_open():
    """Another syncer run must not wait on a person, so every read happens with the lock let go."""

    class RecordingLock(RunLock):
        def __init__(self) -> None:
            self.held = True

        @contextmanager
        def released(self) -> Iterator[None]:
            self.held = False
            yield
            self.held = True

    lock = RecordingLock()
    seen: list[bool] = []

    def read_line() -> str:
        seen.append(lock.held)
        return 'n\n'

    assert terminal_answerer(lock, read_line, QUIET)([QUESTION, QUESTION]) == [Answer.NO, Answer.NO]
    assert seen == [False, False]
    assert lock.held
