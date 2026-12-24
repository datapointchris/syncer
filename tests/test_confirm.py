import threading
from io import StringIO

import pytest
from rich.console import Console

from syncer.confirm import Answer
from syncer.confirm import ConfirmDesk
from syncer.confirm import Question
from syncer.policy import Action
from syncer.progress import RunProgress

QUESTION = Question(repo='~/code/app', branch='old-fix', action=Action.DELETE_LOCAL, detail='gone')
NO_DISPLAY = RunProgress(0, enabled=False)


def desk_reading(*lines: str) -> tuple[ConfirmDesk, list[str]]:
    """A desk that answers from `lines`, and the list of lines it actually read."""
    pending = list(lines)
    read: list[str] = []

    def read_line() -> str:
        line = pending.pop(0) if pending else ''
        read.append(line)
        return line

    return ConfirmDesk(interactive=True, read_line=read_line, console=Console(file=StringIO())), read


def ask_in_threads(desk: ConfirmDesk, count: int) -> list[Answer]:
    """Ask `count` questions from worker threads while this thread answers, as run_pool does."""
    answers: list[Answer] = []
    workers = [threading.Thread(target=lambda: answers.append(desk.ask(QUESTION))) for _ in range(count)]
    for worker in workers:
        worker.start()
    while any(worker.is_alive() for worker in workers):
        desk.answer_waiting(NO_DISPLAY)
        for worker in workers:
            worker.join(timeout=0.01)
    return answers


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
    ],
)
def test_a_reply_reads_as_its_answer(lines, answer):
    """Enter alone is no, end of input is quit, and anything unrecognized is asked again."""
    desk, _ = desk_reading(*lines)
    assert desk.read_answer(QUESTION) is answer


def test_quit_answers_every_later_question_without_reading():
    desk, read = desk_reading('q\n', 'y\n')
    assert ask_in_threads(desk, 2) == [Answer.QUIT, Answer.QUIT]
    assert read == ['q\n']


def test_with_no_terminal_nothing_is_read():
    desk = ConfirmDesk(interactive=False, read_line=lambda: pytest.fail('read'))
    assert desk.ask(QUESTION) is Answer.NO_TERMINAL


def test_release_wakes_a_waiting_worker_with_quit():
    """Ctrl-C ends the run while a worker waits, and shutdown cannot finish until it wakes."""
    desk, read = desk_reading()
    answers: list[Answer] = []
    worker = threading.Thread(target=lambda: answers.append(desk.ask(QUESTION)))
    worker.start()
    while not desk._waiting.qsize():
        worker.join(timeout=0.01)
    desk.release()
    worker.join(timeout=5)
    assert answers == [Answer.QUIT]
    assert read == []
