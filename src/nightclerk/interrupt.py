"""Stopping the agent safely when the kill switch sends SIGTERM.

The signal handler raises Killed in the main thread, so a run stops at once
even in the middle of a slow step. But a few steps must never be cut in
half: writing a trace line (or the hash chain breaks), writing the ledger,
sending an email, and recording a payment the bank has just accepted. Those
run inside `critical()`. A kill that arrives inside one is held until the
step finishes, then raised.

Once a run has seen a kill (the flag file or the signal, whichever came
first), it is winding down: recording cancelled tool calls, asking the bank
what became of tonight's payments, writing the digest. The kill switch's
SIGTERM often lands in the middle of that, because the agent noticed the flag
file a moment earlier. A second kill would only cut the report short, so from
the first Killed on, SIGTERM is noted and ignored. The wind-down is bounded
(at most about 8 seconds of bank checks) and the kill switch keeps cancelling
pending payments by itself the whole time.

Killed is a BaseException, like KeyboardInterrupt, so no `except Exception`
can swallow it. That matters most inside the Anthropic SDK: it wraps any
Exception raised while a request is in flight as a connection error and
retries it, so a kill that landed during a model call used to wait for the
retried call to finish (found in a live kill run on 28 Nov 2026).
"""

from __future__ import annotations

import threading
from contextlib import contextmanager


class Killed(BaseException):
    """The kill switch is engaged. Creating one marks the process as stopping."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        global _stopping
        _stopping = True


_depth = 0
_pending: str | None = None
_stopping = False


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
                if not _stopping:
                    raise Killed(reason)


def on_sigterm(signum, frame) -> None:
    """Install with signal.signal(signal.SIGTERM, on_sigterm)."""
    global _pending
    reason = f"signal {signum} from the kill switch"
    if _stopping:
        return  # already winding down; see the module docstring
    if _depth > 0:
        _pending = reason
        return
    raise Killed(reason)


def stopping() -> bool:
    return _stopping


def reset() -> None:
    global _depth, _pending, _stopping
    _depth, _pending, _stopping = 0, None, False
