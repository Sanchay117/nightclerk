"""Hash-chained JSONL trace: the audit trail.

Every event the agent produces is one line. Each line carries the SHA-256 of
the previous line, so editing or deleting a line breaks the chain and
`nightclerk verify-trace` reports where. Two things a chain alone cannot show:

- Cutting lines off the end leaves a shorter chain that is still valid. So a
  finished trace must end with `run_end`, and verify reports one that does not.
- The hashes are not keyed: someone who can rewrite the file can recompute
  every hash after an edit. So the morning digest, which is emailed out of the
  agent's hands, carries the chain's head hash at the time it was written, and
  verify checks the trace still contains that exact event.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from .interrupt import critical

GENESIS = "0" * 64


def _default(o: Any) -> Any:
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, (datetime,)):
        return o.isoformat()
    if isinstance(o, Path):
        return str(o)
    if isinstance(o, bytes):
        return o.decode("utf-8", errors="replace")
    if hasattr(o, "model_dump"):
        return o.model_dump(mode="json")
    if isinstance(o, (set, frozenset)):
        return sorted(o)
    raise TypeError(f"not JSON serializable: {type(o).__name__}")


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=_default, ensure_ascii=False)


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Trace:
    def __init__(self, path: Path, run_id: str):
        self.path = path
        self.run_id = run_id
        self._lock = threading.Lock()
        self._seq = 0
        self._prev = GENESIS
        self._t0 = time.monotonic()
        self.listeners: list[Callable[[dict], None]] = []
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size:
            *_, last = path.read_text(encoding="utf-8").splitlines()
            rec = json.loads(last)
            self._seq = rec["seq"]
            self._prev = rec["hash"]
        self._fh = path.open("a", encoding="utf-8")

    def emit(self, type: str, **data: Any) -> dict:
        with critical(), self._lock:
            self._seq += 1
            body = {
                "seq": self._seq,
                "ts": utcnow(),
                "t": round(time.monotonic() - self._t0, 3),
                "run_id": self.run_id,
                "type": type,
                "data": json.loads(canonical(data)),
            }
            digest = hashlib.sha256((self._prev + canonical(body)).encode("utf-8")).hexdigest()
            rec = {**body, "prev": self._prev, "hash": digest}
            self._fh.write(canonical(rec) + "\n")
            self._fh.flush()
            self._prev = digest
        for fn in self.listeners:  # display only; a failing listener never breaks the audit trail
            try:
                fn(rec)
            except Exception:
                pass
        return rec

    def head(self) -> tuple[int, str]:
        """The last event written so far: (seq, hash)."""
        with self._lock:
            return self._seq, self._prev

    def close(self) -> None:
        with self._lock:
            if not self._fh.closed:
                self._fh.close()


@dataclass
class VerifyResult:
    ok: bool
    events: int
    error: str | None = None
    complete: bool = False  # the last event is run_end
    anchor_checked: bool = False  # the digest's head hash was found in the trace
    end_covered: bool = False  # run_end matches the run_result the digest's head covers


# What the runner may write after it takes the head hash for the digest, each at
# most once: the digest email itself (or the outbox refusing it) and run_end.
AFTER_ANCHOR = {"email_sent", "guardrail_block", "digest_email_failed", "run_end"}
# run_result is written just before the head is taken, so the digest covers it,
# and run_end must repeat these fields exactly.
RESULT_FIELDS = ("status", "cost_usd", "model_calls", "clerk", "case_status_counts")
_ANCHOR = re.compile(r"event (\d+), hash `([0-9a-f]{64})`")


def anchor_line(seq: int, digest: str) -> str:
    return f"Trace head when this digest was written: event {seq}, hash `{digest}`."


def anchor_from_digest(text: str) -> tuple[int, str] | None:
    m = _ANCHOR.search(text)
    return (int(m.group(1)), m.group(2)) if m else None


def verify(path: Path, anchor: tuple[int, str] | None = None) -> VerifyResult:
    """Check the hash chain, whether the trace is complete, and (given the
    digest's anchor) that the trace still holds the event the digest recorded."""
    prev = GENESIS
    n = 0
    last_type = None
    seen: dict[int, tuple[str, int]] = {}  # seq -> (hash, position)
    types: list[str] = []
    datas: list[dict] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError as e:
            return VerifyResult(False, n, f"line {lineno}: not JSON ({e})")
        if rec.get("prev") != prev:
            return VerifyResult(False, n, f"line {lineno}: prev hash does not match line {lineno - 1}")
        body = {k: rec[k] for k in ("seq", "ts", "t", "run_id", "type", "data")}
        digest = hashlib.sha256((prev + canonical(body)).encode("utf-8")).hexdigest()
        if digest != rec.get("hash"):
            return VerifyResult(False, n, f"line {lineno}: content changed after it was written")
        prev = digest
        seen[rec["seq"]] = (digest, n)
        types.append(rec["type"])
        datas.append(rec.get("data") or {})
        last_type = rec["type"]
        n += 1
    complete = last_type == "run_end"
    if anchor is None:
        return VerifyResult(True, n, complete=complete)
    seq, want = anchor
    if seq not in seen:
        return VerifyResult(False, n, f"the digest records event {seq}, which is not in the trace ({n} events): "
                                      "lines were removed", complete=complete)
    got, pos = seen[seq]
    if got != want:
        return VerifyResult(False, n, f"event {seq} does not match the hash in the digest: the trace was "
                                      "rewritten after the digest was sent", complete=complete)
    tail = types[pos + 1:]
    extra = [t for t in tail if t not in AFTER_ANCHOR]
    if extra:
        return VerifyResult(False, n, f"events after the digest was written ({', '.join(sorted(set(extra)))}): "
                                      "lines were added", complete=complete)
    twice = sorted({t for t in tail if tail.count(t) > 1})
    if twice:
        return VerifyResult(False, n, f"more than one {', '.join(twice)} after the digest was written: "
                                      "lines were added", complete=complete)
    if any(t == "email_sent" and d.get("kind") != "morning_digest" for t, d in zip(tail, datas[pos + 1:])):
        return VerifyResult(False, n, "an email other than the digest after the digest was written: "
                                      "lines were added", complete=complete)
    result = next((datas[i] for i in range(pos, -1, -1) if types[i] == "run_result"), None)
    covered = False
    if complete and result is not None:
        end = datas[-1]
        changed = [f for f in RESULT_FIELDS if end.get(f) != result.get(f)]
        if changed:
            return VerifyResult(False, n, f"run_end does not match the run_result the digest covers "
                                          f"({', '.join(changed)}): run_end was edited", complete=complete)
        covered = True
    return VerifyResult(True, n, complete=complete, anchor_checked=True, end_covered=covered)


def digest_for(trace_path: Path, digests_dir: Path | None = None) -> Path | None:
    """Where a trace's digest is kept: next to it (traces/, Trap Pack runs) or in var/digests."""
    for cand in (trace_path.with_suffix(".md"), trace_path.parent / "digest.md",
                 (digests_dir / f"{trace_path.stem}.md") if digests_dir else None):
        if cand and cand.exists():
            return cand
    return None


def read_events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                break
    return out
