"""One syncer run per user at a time.

A scheduled `fetch`, a scheduled `apply` and a person's `check` can start in the same second.
Each runs `git fetch` in the same clones, and git refuses a ref update when another process moved
the ref first: "cannot lock ref ... is at X but expected Y". The thread locks elsewhere cover one
run's workers only. So every verb that fetches takes this file lock first, and waits for it.
"""

from __future__ import annotations

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager

from syncer.config import STATE_DIR
from syncer.output import err_console
from syncer.output import hint

RUN_LOCK_PATH = STATE_DIR / 'run.lock'


@contextmanager
def hold_run_lock() -> Iterator[None]:
    """Hold the per-user run lock, waiting while another syncer run holds it.

    The kernel drops the lock when the process exits, even after a crash. So nothing is left to
    clear. The wait is announced only on a terminal, because every line an unattended run prints lands
    in a log.
    """
    RUN_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with RUN_LOCK_PATH.open('a') as handle:
        try:
            fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if err_console.is_terminal:
                hint('waiting for another syncer run to finish')
            fcntl.lockf(handle, fcntl.LOCK_EX)
        yield
