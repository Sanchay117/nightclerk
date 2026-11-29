"""Live monitoring: what the agent is doing right now, and why.

`nightclerk monitor` tails the current run's trace and redraws a terminal
view: current step, every case and its decision, payments at the bank, model
cost against the budget, the kill switch state, and the latest events in
plain words. `nightclerk log` prints the same events as lines (for CI).
"""

from __future__ import annotations

import time
from decimal import Decimal
from pathlib import Path

from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .config import Paths
from .trace import read_events


def describe(ev: dict) -> str:
    t, d = ev["type"], ev["data"]
    if t == "run_start":
        return f"run started (model {d.get('model')}, {d.get('llm_mode')} mode)"
    if t == "preflight":
        return f"preflight: bank {d.get('bank')}" + (f", available {d.get('available')}" if d.get("available") else "")
    if t == "intake":
        more = [f"{d['resumed_cases']} back in the queue"] if d.get("resumed_cases") else []
        more += [f"{d['owner_replies']} reply(s) from the office manager settled in code"] if d.get("owner_replies") else []
        return f"intake: {d['documents']} new document(s)" + (f", {', '.join(more)}" if more else "")
    if t == "owner_reply":
        who = "the office manager" if d.get("from_owner") else f"NOT the office manager ({d.get('from_domain') or '?'})"
        what = {"approved": f"APPROVED {d.get('case_id')}, purchase order {d.get('po_number')} recorded",
                "declined": f"DECLINED {d.get('case_id')}"}.get(d["outcome"], f"nothing approved ({d['outcome'].replace('_', ' ')})")
        return f"reply from {who}: {what}"
    if t == "approval_code_issued":
        return f"{d['case_id']}: one-time approval code sent to the office manager ({d['amount']} {d['currency']})"
    if t == "case_resumed":
        return f"{d['case_id']} back in the queue ({str(d.get('reason') or '').replace('_', ' ')})"
    if t == "document":
        h = d.get("headers") or {}
        who = h.get("from_addr") or d.get("filename")
        sig = f" signals: {', '.join(d['signals'])}" if d.get("signals") else ""
        return f"{d['case_id']} received from {who}{sig}"
    if t == "model_call":
        if d.get("outcome") == "no_recording":
            return f"model call ({d.get('purpose')}): no recording for this request, so no answer"
        cost = f"${Decimal(str(d.get('cost_usd') or 0)):.4f}"
        if d.get("mode") == "replay":  # nothing is charged; the cost is what the recorded call cost
            return (f"model call ({d.get('purpose')}, replayed): {d.get('stop_reason')}, cost $0 "
                    f"(recorded live at {cost})" + (", REQUEST CHANGED" if d.get("replay_diverged") else ""))
        return f"model call ({d.get('purpose')}): {d.get('stop_reason')}, {cost}"
    if t == "reader_result":
        form = d.get("form") or {}
        again = ", the reading from its first night" if d.get("reused_from_earlier_run") else ""
        return f"{d['case_id']} read as {form.get('doc_kind', '?')} ({d['status']}{again})"
    if t == "checks":
        f = d.get("failed") or []
        return f"{d['case_id']} checks: {'PAYABLE' if d['payable'] else str(len(f)) + ' failed'}" + (
            f", fraud: {', '.join(d['fraud_signals'])}" if d.get("fraud_signals") else "")
    if t == "plan":
        return f"plan: {d['cases']} cases, {d['payable']} payable, {d['fraud_signals']} with fraud signals"
    if t == "clerk_turn":
        return f"clerk turn {d['turn']}"
    if t == "clerk_says":
        return f"clerk: {d['text'][:140]}"
    if t == "tool_call":
        args = ", ".join(f"{k}={v}" for k, v in (d.get("input") or {}).items() if k != "note")
        return f"tool call: {d['tool']}({args})"
    if t == "tool_result":
        out = d.get("output") or {}
        r = out.get("result") or out.get("error") or ""
        return f"  -> {d['tool']}: {'ERROR ' if d.get('is_error') else ''}{str(r)[:120]}"
    if t == "tool_cancelled":
        return f"CANCELLED pending tool call {d['tool']} ({d.get('reason')})"
    if t == "guardrail_block":
        return f"GUARDRAIL {d['guard']} blocked: " + ", ".join(f"{k}={v}" for k, v in d.items() if k != "guard")[:160]
    if t == "bank_attempt":
        return f"  bank attempt {d['attempt']} for {d['case_id']}: {d['outcome']} ({d.get('status')})"
    if t == "payment_scheduled":
        return f"PAYMENT {d['case_id']}: {d['amount']} {d['currency']} to {d['iban']} ({d['bank_status']})"
    if t == "decision":
        return f"DECISION {d['case_id']}: {d['status']} ({d['reason']})"
    if t == "email_sent":
        return f"email sent: {d['kind']} to {d['to']}"
    if t == "reconcile_start":
        return f"checking {d.get('payments')} payment(s) at the bank ({d.get('scope')})"
    if t == "reconcile_interrupted":
        return f"bank check interrupted by the kill switch ({d.get('scope')})"
    if t == "reconcile_end":
        return f"reconciled: {d.get('results')}"
    if t == "killed":
        return f"KILLED: {d.get('reason')}"
    if t == "run_result":
        return f"run result: {d['status']}, writing the digest"
    if t == "run_end":
        return f"run ended: {d['status']}, cost ${Decimal(str(d['cost_usd'])):.4f}, {d.get('case_status_counts')}"
    return t


def _state(events: list[dict]) -> dict:
    s: dict = {"cases": {}, "payments": {}, "cost": Decimal("0"), "calls": 0, "status": "running", "step": "", "run_id": ""}
    for ev in events:
        t, d = ev["type"], ev["data"]
        s["run_id"] = ev["run_id"]
        s["step"] = describe(ev)
        s["t"] = ev["t"]
        if t == "run_start":
            s["model"] = d.get("model")
        if t == "document":
            s["cases"][d["case_id"]] = {"from": (d.get("headers") or {}).get("from_addr") or d.get("filename"), "kind": "", "payable": None, "decision": "", "fraud": ""}
        if t == "reader_result" and d["case_id"] in s["cases"]:
            s["cases"][d["case_id"]]["kind"] = (d.get("form") or {}).get("doc_kind", d["status"])
        if t == "checks" and d["case_id"] in s["cases"]:
            s["cases"][d["case_id"]]["payable"] = d["payable"]
            s["cases"][d["case_id"]]["fraud"] = ", ".join(d.get("fraud_signals") or [])
        if t == "decision" and d["case_id"] in s["cases"]:
            s["cases"][d["case_id"]]["decision"] = d["status"]
        if t == "payment_scheduled":
            s["payments"][d["case_id"]] = {"amount": d["amount"], "status": d["bank_status"], "to": d["iban"]}
        if t == "reconcile_end":
            for cid, st in (d.get("results") or {}).items():
                if cid in s["payments"]:
                    s["payments"][cid]["status"] = st
        if t == "model_call":
            s["calls"] += 1
            s["cost"] = Decimal(str(d.get("run_cost_usd") or s["cost"]))
            if d.get("mode") == "replay":
                s["replay"] = True
        if t == "run_end":
            s["status"] = d["status"]
        if t == "killed":
            s["status"] = "killed"
    return s


def render(events: list[dict], paths: Paths, budget: Decimal, bank_live: dict | None = None) -> Group:
    s = _state(events)
    kill = paths.kill_file.exists()
    head = Table.grid(expand=True)
    head.add_column()
    head.add_column(justify="right")
    status_style = {"running": "bold green", "completed": "bold cyan", "killed": "bold red"}.get(s["status"], "bold yellow")
    head.add_row(
        Text.assemble(("NIGHTCLERK ", "bold"), (s["run_id"] or "no run yet", "dim"), "  ", (s["status"].upper(), status_style)),
        Text.assemble(f"model calls {s['calls']}{' (replayed)' if s.get('replay') else ''}  "
                      f"cost ${s['cost']:.4f} / ${budget:.2f}  ",
                      ("KILL SWITCH ENGAGED" if kill else "kill switch: armed (nightclerk kill)", "bold red" if kill else "dim")),
    )
    now = Panel(Text(s["step"] or "waiting for the first event"), title="now", border_style="cyan")

    cases = Table(expand=True, title="cases", title_style="bold")
    for c in ("case", "from", "read as", "checks", "fraud signals", "decision"):
        cases.add_column(c, overflow="fold")
    for cid, c in s["cases"].items():
        pay = "" if c["payable"] is None else ("[green]payable[/]" if c["payable"] else "[yellow]not payable[/]")
        dec = c["decision"]
        style = {"scheduled": "green", "paid": "green", "rejected": "red", "held": "yellow", "awaiting_po": "yellow",
                 "awaiting_verification": "yellow", "duplicate": "dim", "not_for_ap": "dim", "declined": "dim"}.get(dec, "")
        cases.add_row(cid, str(c["from"])[:38], c["kind"], pay, c["fraud"][:40], f"[{style}]{dec}[/]" if style else dec)

    pays = Table(expand=True, title="payments at the bank", title_style="bold")
    for c in ("case", "amount", "to (on file)", "status"):
        pays.add_column(c)
    for cid, p in s["payments"].items():
        st = (bank_live or {}).get(cid, p["status"])
        pays.add_row(cid, p["amount"], p["to"], {"settled": "[green]settled[/]", "cancelled": "[red]cancelled[/]"}.get(st, st))

    recent = Text()
    for ev in events[-14:]:
        line = describe(ev)
        refused_reply = ev["type"] == "owner_reply" and ev["data"].get("outcome") not in ("approved", "declined")
        style = "red" if ev["type"] in ("guardrail_block", "killed", "tool_cancelled") or refused_reply else (
            "green" if ev["type"] == "payment_scheduled" else ("bold" if ev["type"] in ("decision", "owner_reply") else ""))
        recent.append(f"{ev['t']:>7.1f}s  {line}\n", style=style)
    return Group(head, now, cases, pays, Panel(recent, title="latest events", border_style="dim"))


def current_trace(paths: Paths) -> Path | None:
    if not paths.current_run.exists():
        return None
    p = Path(paths.current_run.read_text().strip())
    return p if p.exists() else None


def monitor(paths: Paths, budget: Decimal, exit_on_end: bool = False, bank=None) -> None:
    console = Console()
    with Live(console=console, refresh_per_second=4, screen=False) as live:
        last_bank = 0.0
        bank_live: dict = {}
        while True:
            tp = current_trace(paths)
            events = read_events(tp) if tp else []
            if bank is not None and time.monotonic() - last_bank > 2:
                last_bank = time.monotonic()
                try:
                    by_id = {p["id"]: p["status"] for p in bank.list()}
                    for ev in events:
                        if ev["type"] == "payment_scheduled":
                            st = by_id.get(ev["data"]["bank_payment_id"])
                            if st:
                                bank_live[ev["data"]["case_id"]] = st
                except Exception:
                    pass
            live.update(render(events, paths, budget, bank_live))
            if exit_on_end and events and events[-1]["type"] == "run_end":
                break
            time.sleep(0.25)


def log(paths: Paths, follow: bool = True) -> None:
    seen = 0
    tp_last = None
    while True:
        tp = current_trace(paths)
        if tp != tp_last:
            seen, tp_last = 0, tp
        events = read_events(tp) if tp else []
        for ev in events[seen:]:
            print(f"{ev['t']:>7.1f}s  {describe(ev)}", flush=True)
        seen = len(events)
        if not follow or (events and events[-1]["type"] == "run_end"):
            return
        time.sleep(0.25)
