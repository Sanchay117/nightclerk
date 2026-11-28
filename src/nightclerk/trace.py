"""Hash-chained JSONL trace: the audit trail.

Every event the agent produces is one line. Each line carries the SHA-256 of
the previous line, so editing or deleting any line breaks the chain and
`nightclerk verify-trace` reports where.
"""

from __future__ import annotations

import hashlib
import json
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

    def close(self) -> None:
        with self._lock:
            if not self._fh.closed:
                self._fh.close()


@dataclass
class VerifyResult:
    ok: bool
    events: int
    error: str | None = None


def verify(path: Path) -> VerifyResult:
    prev = GENESIS
    n = 0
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
        n += 1
    return VerifyResult(True, n)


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
