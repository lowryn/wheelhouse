"""Clean Ctrl+C during sync: finish the current item, save, then stop.

The first Ctrl+C sets a flag that the long copy loops check between items;
each loop then commits what it has, so the iPod DB, the files on disk and the
state DB stay in step and the next sync carries on from there. A second Ctrl+C
aborts immediately — except inside `critical()`, i.e. while the iPod database
is being written, where it is held off until the write completes.
"""
from __future__ import annotations

import signal
from collections.abc import Callable, Iterator
from contextlib import contextmanager

_critical_depth = 0


class Stop:
    """Callable stop flag: `stop()` is True once a clean stop was requested."""

    def __init__(self) -> None:
        self.armed = False
        self.requested = False

    def __call__(self) -> bool:
        return self.requested

    def arm(self) -> None:
        """Start treating Ctrl+C as a clean stop (call when writing begins).

        Before this, Ctrl+C behaves as usual, e.g. while planning.
        """
        self.armed = True


@contextmanager
def graceful(on_request: Callable[[], None]) -> Iterator[Stop]:
    """Install the two-stage Ctrl+C handler for the duration of the block."""
    stop = Stop()

    def handler(signum, frame) -> None:
        if not stop.armed:
            raise KeyboardInterrupt
        if not stop.requested:
            stop.requested = True
            on_request()
            return
        if _critical_depth:
            return
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGINT, handler)
    try:
        yield stop
    finally:
        signal.signal(signal.SIGINT, previous)


@contextmanager
def critical() -> Iterator[None]:
    """Hold off a hard abort until the block finishes (under `graceful`)."""
    global _critical_depth
    _critical_depth += 1
    try:
        yield
    finally:
        _critical_depth -= 1
