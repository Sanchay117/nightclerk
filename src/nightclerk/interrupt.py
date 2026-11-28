"""Stopping the agent safely when the kill switch sends SIGTERM.

The signal handler raises Killed in the main thread, so a run stops at once
even in the middle of a slow step. But a few steps must never be cut in
half: writing a trace line (or the hash chain breaks), writing the ledger,
sending an email, and recording a payment the bank has just accepted. Those
run inside `critical()`. A kill that arrives inside one is held until the
step finishes, then raised.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager


class Killed(Exception):
    """The kill switch is engaged."""


_depth = 0
_pending: str | None = None


def _on_main() -> bool:
    return threading.current_thread() is threading.main_thread()


@contextmanager
def critical():
    global _depth, _pending
    main = _on_main()
    if main:
        _depth += 1
    try:
        yield
    except BaseException:
        if main:
            _depth -= 1
        raise
    else:
        if main:
            _depth -= 1
            if _depth == 0 and _pending is not None:
                reason, _pending = _pending, None
                raise Killed(reason)


def on_sigterm(signum, frame) -> None:
    """Install with signal.signal(signal.SIGTERM, on_sigterm)."""
    global _pending
    reason = f"signal {signum} from the kill switch"
    if _depth > 0:
        _pending = reason
        return
    raise Killed(reason)


def reset() -> None:
    global _depth, _pending
    _depth, _pending = 0, None
