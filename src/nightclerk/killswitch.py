"""The kill switch. One command stops everything, mid-run.

`nightclerk kill` does four things, in this order:
  1. writes var/KILL, which every model call and every tool call checks first;
  2. freezes the bank for the agent's token, so the bank itself refuses any new
     payment even if the agent process ignored step 1;
  3. sends SIGTERM to the running agent, which aborts its current step and
     records every queued tool call as cancelled;
  4. cancels every pending payment at the bank, and repeats the sweep until the
     agent process has exited, so nothing created in the last instant slips by.

A killed agent will not start again until a person runs `nightclerk kill --reset`.
"""

from __future__ import annotations

import json
import os
import signal
import time
from datetime import datetime, timezone

from .bank.client import BankClient, BankError
from .config import Paths


def engaged(paths: Paths) -> dict | None:
    p = paths.kill_file
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"reason": "kill file present (unreadable)"}


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def engage(paths: Paths, reason: str, bank: BankClient | None, wait_seconds: float = 10.0) -> dict:
    t0 = time.monotonic()
    report: dict = {"reason": reason, "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "steps": []}

    tmp = paths.kill_file.with_suffix(".tmp")
    tmp.write_text(json.dumps({"reason": reason, "at": report["at"]}), encoding="utf-8")
    os.replace(tmp, paths.kill_file)
    report["steps"].append({"step": "kill_flag_written", "ms": int((time.monotonic() - t0) * 1000)})

    if bank is not None:
        try:
            bank.freeze(reason)
            report["steps"].append({"step": "bank_frozen", "ms": int((time.monotonic() - t0) * 1000)})
        except Exception as e:  # bank down: the flag and SIGTERM still stop the agent
            report["steps"].append({"step": "bank_freeze_failed", "error": str(e)})

    pid = None
    if paths.agent_pid.exists():
        try:
            pid = int(paths.agent_pid.read_text().strip())
        except ValueError:
            pid = None
    if pid and pid != os.getpid() and _pid_alive(pid):
        os.kill(pid, signal.SIGTERM)
        report["steps"].append({"step": "agent_signalled", "pid": pid, "ms": int((time.monotonic() - t0) * 1000)})
        if paths.current_run.exists():  # which run this stopped, so the report can sit next to its trace
            report["run_id"] = os.path.splitext(os.path.basename(paths.current_run.read_text().strip()))[0]
    else:
        report["steps"].append({"step": "no_running_agent"})
        pid = None

    cancelled: list[dict] = []
    deadline = time.monotonic() + wait_seconds
    sweeps = 0
    while True:
        sweeps += 1
        if bank is not None:
            try:
                for p in bank.list(status="pending"):
                    try:
                        bank.cancel(p["id"], f"kill switch: {reason}")
                        cancelled.append({"payment_id": p["id"], "amount": p["amount"], "creditor_name": p["creditor_name"],
                                          "ms": int((time.monotonic() - t0) * 1000)})
                    except BankError as e:
                        if e.status != 409:  # 409: it settled or was cancelled in between
                            report["steps"].append({"step": "cancel_failed", "payment_id": p["id"], "error": str(e)})
            except Exception as e:
                report["steps"].append({"step": "bank_list_failed", "error": str(e)})
        agent_gone = pid is None or not _pid_alive(pid)
        if (agent_gone and sweeps >= 2) or time.monotonic() > deadline:
            break
        time.sleep(0.5)
    report["steps"].append({"step": "pending_payments_cancelled", "count": len(cancelled), "sweeps": sweeps,
                            "ms": int((time.monotonic() - t0) * 1000)})
    report["cancelled"] = cancelled
    report["agent_exited"] = pid is None or not _pid_alive(pid)
    report["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
    return report


def reset(paths: Paths, admin_bank: BankClient | None) -> None:
    if paths.kill_file.exists():
        paths.kill_file.unlink()
    if admin_bank is not None:
        admin_bank.unfreeze()
