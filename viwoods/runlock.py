"""
One sync at a time.

The background daemon, `sync` run by hand, a scheduled job and the dashboard can all start a
sync. Two running together would transcribe the same pages twice and race to rewrite the same
daily note, so a sync takes this lock for its whole run and a second one waits its turn.

It is a lock on a file, so it works across processes and is released by the system if the
holder dies. It is also re-entrant on a thread, because a full sync calls the Daily app sync.
"""

import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional

try:  # POSIX
    import fcntl
except ImportError:  # Windows
    fcntl = None

try:  # Windows
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None

_held = threading.local()


def _try_lock(handle) -> bool:
    """Takes the lock if it is free right now; says whether it did."""
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif msvcrt is not None:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def _unlock(handle) -> None:
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        elif msvcrt is not None:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


@contextmanager
def sync_run_lock(
    path: Path,
    on_wait: Optional[Callable[[], None]] = None,
    poll_seconds: float = 0.5,
) -> Iterator[bool]:
    """
    Holds the sync lock at `path` for the length of the block, waiting if another sync has it
    (`on_wait` is called once, when the wait begins). Yields True when this is the outermost
    hold on this thread, False for a nested one.
    """
    if getattr(_held, "depth", 0) > 0:
        _held.depth += 1
        try:
            yield False
        finally:
            _held.depth -= 1
        return

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+") as handle:
        announced = False
        while not _try_lock(handle):
            if not announced and on_wait is not None:
                on_wait()
            announced = True
            time.sleep(poll_seconds)
        _held.depth = 1
        try:
            yield True
        finally:
            _held.depth = 0
            _unlock(handle)
