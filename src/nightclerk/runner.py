"""One overnight run, from trigger to digest.

  1. refuse to start if the kill switch is engaged or another run holds the lock
  2. reconcile payments left pending by earlier runs
  3. collect new mail from the AP inbox and new files from the drop folder; settle
     the office manager's replies to Nightclerk's PO requests in code, unread by any
     model (replies.py); put back in the queue any case an earlier run left
     undecided (killed or crashed) or that she approved by reply
  4. read each document with the quarantined reader, then check it in code
  5. count fraud signals; past the threshold, pause all payments for the run
  6. the clerk decides every case through guarded tools
  7. anything the clerk left undecided is held automatically
  8. wait for this run's payments to settle and confirm them at the bank
  9. write and email the morning digest

A kill, a spent budget, a dead bank or a model outage each ends the run
cleanly, with a digest that says what happened and what was left undone.
"""

from __future__ import annotations

import fcntl
import json
import mailbox
import os
import re
import shutil
import signal
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Callable

from . import digest as digest_mod
from . import interrupt, killswitch
from .bank.client import BankClient, BankError
from .clerk import run_clerk
from .config import Paths, Policy, bank_url, relay_settings, sandbox_secrets, smtp_addr
from .ledger import Ledger
from .llm import LLM, BudgetExceeded, Killed, ModelUnavailable
from .mail.outbound import OutboundBlocked, Outbox
from .parse import ParsedDoc, message_digest, parse_email, parse_file
from .policy import RunState, evaluate
from .reader import Extraction, read, validate
from .replies import Reply, classify, handle
from .tools import CaseRecord, RunContext
from .trace import Trace


def _shown(path: str | Path, root: Path) -> str:
    """A path as the trace records it: relative to the project when inside it, so a published
    trace names no home folder. The ledger keeps the full path it needs to resume a case."""
    p = Path(path)
    return str(p.relative_to(root)) if p.is_absolute() and p.is_relative_to(root) else str(p)


def _read_undelivered(paths: Paths) -> list[dict]:
    """Earlier digests whose email failed, oldest first (an unreadable line is skipped, not fatal)."""
    if not paths.undelivered.exists():
        return []
    out = []
    for line in paths.undelivered.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("run-%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]


def case_id_for(sha256: str) -> str:
    return "C-" + sha256[:10]


_MAILDIR_KEY = re.compile(r"^(\d+)\.M(\d+)P(\d+)Q(\d+)")


def delivery_order(key: str) -> tuple:
    """Maildir keys are '<seconds>.M<microseconds>P<pid>Q<counter>.<host>' with
    unpadded numbers, so plain string order is not delivery order."""
    m = _MAILDIR_KEY.match(key)
    return (int(m[1]), int(m[2]), int(m[4]), key) if m else (float("inf"), 0, 0, key)


Pending = list[tuple[ParsedDoc, str, Callable[[], None]]]
PendingReplies = list[tuple[Reply, bytes, Callable[[], None]]]


def _collect(paths: Paths, ledger: Ledger, trace: Trace, store: Path) -> tuple[Pending, PendingReplies]:
    """Read every unprocessed message and file.

    Returns documents as (parsed doc, stored copy path, finalize), and apart from them the
    office manager's replies to Nightclerk's own requests, which code handles and no model
    reads. A message is only marked read (and a dropped file only moved to processed/) by
    finalize(), after its case or reply is saved, so a crash mid-run never loses one.
    Deduplication is by SHA-256 in the ledger, so nothing is processed twice either.
    """
    found: list[tuple[ParsedDoc, bytes, Callable[[], None]]] = []
    found_replies: PendingReplies = []
    ours = ledger.approval_message_ids()
    inbox_dir = paths.mail / "ap"
    if inbox_dir.exists():
        md = mailbox.Maildir(inbox_dir, factory=None, create=False)
        for key in sorted(md.iterkeys(), key=delivery_order):
            raw = md.get_bytes(key)

            def finalize(md=md, key=key) -> None:
                msg = md.get_message(key)
                if msg.get_subdir() == "new":
                    msg.set_subdir("cur")
                    msg.add_flag("S")
                    md[key] = msg

            sha = message_digest(raw)
            if ledger.reply_seen(sha) or any(r.sha256 == sha for r, _, _ in found_replies):
                finalize()  # the same reply delivered twice counts once
                continue
            if not ledger.seen(sha):
                reply = classify(raw, sha, ours)
                if reply is not None:
                    found_replies.append((reply, raw, finalize))
                    continue
            found.append((parse_email(raw, f"{key}.eml"), raw, finalize))
    drop = paths.drop
    if drop.exists():
        done = drop / "processed"
        for f in sorted(p for p in drop.iterdir() if p.is_file() and not p.name.startswith(".")):

            def finalize(f=f) -> None:
                done.mkdir(exist_ok=True)
                if f.exists():
                    shutil.move(str(f), done / f.name)

            found.append((parse_file(f), f.read_bytes(), finalize))

    out: Pending = []
    for doc, raw, finalize in found:
        prior = ledger.seen(doc.sha256)
        if prior:
            finalize()
            continue
        ext = ".eml" if doc.source == "email" else Path(doc.filename).suffix or ".bin"
        dest = store / f"{doc.sha256[:16]}{ext}"
        dest.write_bytes(raw)
        out.append((doc, str(dest), finalize))
    return out, found_replies


def _resume(ledger: Ledger, trace: Trace, run_id: str) -> Pending:
    """Cases back in the queue (an earlier run left them undecided, or the office manager
    approved one by reply) are parsed again from our stored copy. The reader's form from
    the first reading is reused, so the document is not read a second time."""
    out: Pending = []
    for row in ledger.open_cases():
        if row["run_id"] == run_id:
            continue
        d = ledger.db.execute("SELECT * FROM documents WHERE sha256=?", (row["doc_sha"],)).fetchone()
        stored = Path(d["stored_path"]) if d else None
        if stored is None or not stored.exists():
            ledger.update_case(row["case_id"], status="held", reason_code="document_missing",
                               clerk_note="An earlier run left this case undecided and its stored document is missing.")
            trace.emit("decision", case_id=row["case_id"], status="held", reason="document_missing", note="automatic hold")
            continue
        if d["source"] == "email":
            doc = parse_email(stored.read_bytes(), d["filename"])
        else:
            doc = parse_file(stored)
            doc.filename = d["filename"]
        trace.emit("case_resumed", case_id=row["case_id"], from_run=row["run_id"], sha256=doc.sha256,
                   reason=row.get("reason_code") or "undecided")
        out.append((doc, str(stored), lambda: None))
    return out


class Runner:
    def __init__(self, paths: Paths, policy: Policy, *, llm_mode: str, cassette: Path | None, live_model: str | None = None,
                 on_event: Callable[[dict], None] | None = None, llm_factory: Callable[..., LLM] | None = None):
        self.paths = paths
        self.policy = policy
        self.llm_mode = llm_mode
        self.cassette = cassette
        self.live_model = live_model
        self.on_event = on_event
        self.llm_factory = llm_factory or LLM  # tests pass a scripted stand-in

    def kill_check(self) -> bool:
        return self.paths.kill_file.exists()

    def run(self) -> dict:
        paths, policy = self.paths, self.policy
        paths.ensure()
        if killswitch.engaged(paths):  # exit 2, as for a run the kill switch stopped
            print(f"Kill switch is engaged ({killswitch.engaged(paths)}). A person must run `nightclerk kill --reset` "
                  "first.", file=sys.stderr, flush=True)
            raise SystemExit(2)
        lock = (paths.var / "run.lock").open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            raise SystemExit("Another Nightclerk run is in progress. Only one run at a time touches the books.")
        try:
            return self._run(paths, policy)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()

    def _run(self, paths: Paths, policy: Policy) -> dict:

        run_id = new_run_id()
        trace_path = paths.traces / f"{run_id}.jsonl"
        trace = Trace(trace_path, run_id)
        if self.on_event:
            trace.listeners.append(self.on_event)
        paths.current_run.write_text(str(trace_path))
        paths.agent_pid.write_text(str(os.getpid()))
        store = paths.var / "store"
        store.mkdir(exist_ok=True)

        interrupt.reset()
        old = signal.signal(signal.SIGTERM, interrupt.on_sigterm)
        secrets = sandbox_secrets()
        ledger = Ledger(paths.ledger_db)
        bank = BankClient(bank_url(), secrets.agent)
        staff = {s["email"] for s in ledger.staff()}
        allowed = staff | {v["contact_email"] for v in ledger.vendors()}
        outbox = Outbox(smtp=smtp_addr(), sender=policy.ap_mailbox, company=policy.company_name, phone=policy.owner_phone,
                        allowed=allowed, max_per_run=policy.max_outbound_per_run, trace=trace,
                        relay=relay_settings(), staff=staff)
        ctx = RunContext(run_id=run_id, policy=policy, ledger=ledger, bank=bank, outbox=outbox, trace=trace,
                         kill_check=self.kill_check)
        llm = self.llm_factory(mode=self.llm_mode, trace=trace, budget_usd=policy.llm_budget_usd, kill_check=self.kill_check,
                  cassette=self.cassette, model=self.live_model)
        ledger.start_run(run_id)
        trace.emit("run_start", pid=os.getpid(), llm_mode=self.llm_mode, model=llm.model,
                   policy={k: str(v) for k, v in policy.__dict__.items()})

        status, extra, clerk_result = "completed", [], {}
        try:
            self._preflight(ctx)
            self._reconcile(ctx, previous_runs=True)
            docs, pending_replies = _collect(paths, ledger, trace, store)
            self._handle_replies(ctx, pending_replies, store)  # before resuming: an approval reopens its case
            resumed = _resume(ledger, trace, run_id)
            trace.emit("intake", documents=len(docs), resumed_cases=len(resumed), owner_replies=len(pending_replies))
            docs += resumed
            if docs:
                self._read_and_check(ctx, llm, docs)
                trace.emit("plan", cases=len(ctx.cases), payable=sum(r.ev.payable for r in ctx.cases.values()),
                           fraud_signals=ctx.state.fraud_signals, payments_paused=ctx.state.paused)
                try:
                    clerk_result = run_clerk(ctx, llm)
                except (BudgetExceeded, ModelUnavailable) as e:
                    status = "stopped_model" if isinstance(e, ModelUnavailable) else "stopped_budget"
                    extra.append(f"The run stopped early: {e}. Undecided cases were held for you.")
                    trace.emit("run_stopping", reason=str(e))
                self._hold_undecided(ctx)
                self._reconcile(ctx, previous_runs=False)
            elif ctx.replies:
                extra.append("No new documents tonight, and no case for the clerk to decide.")
            else:
                extra.append("No new mail or documents tonight.")
        except Killed as e:
            status = "killed"
            trace.emit("killed", reason=str(e), kill_file=killswitch.engaged(paths))
            # The kill switch is cancelling pending payments right now. Wait for
            # its sweep and report what the bank says, not what we asked for.
            try:
                self._reconcile(ctx, previous_runs=False, wait_seconds=8, respect_kill=False)
            except Exception as rec_err:  # the digest still goes out
                trace.emit("reconcile_error", error=str(rec_err))
            extra.append("The kill switch stopped this run. It cancelled every payment still in the bank's settlement "
                         "window; the sections below show what the bank reports. Cases without a decision go back "
                         "in the queue for the next run, which only starts after a person runs `nightclerk kill --reset`.")
        except _PreflightFailed as e:
            status = "stopped_preflight"
            extra.append(str(e))
        finally:
            signal.signal(signal.SIGTERM, old)
        summary = ctx.finish_summary
        # Digests that never reached her (mail down, say) are listed in the next one that does.
        undelivered = _read_undelivered(paths)
        counts: dict[str, int] = {}
        for cid in ctx.cases:
            st = (ledger.case(cid) or {}).get("status", "?")
            counts[st] = counts.get(st, 0) + 1
        result = {"status": status, "cost_usd": llm.spent, "model_calls": llm.calls, "clerk": clerk_result,
                  "case_status_counts": counts}
        # Written before the head is taken, so the digest covers the run's result
        # too; run_end repeats it after the digest email and verify compares them.
        trace.emit("run_result", **result)
        # The digest leaves the agent's hands by email, so it carries the chain's
        # head: a trace rewritten or cut short later no longer contains it.
        subject, body = digest_mod.build(ctx, status=status, summary=summary, cost=llm.spent,
                                         recorded_cost=llm.recorded_cost if self.llm_mode == "replay" else None,
                                         trace_path=_shown(trace_path, paths.root),
                                         extra=extra, anchor=trace.head(), undelivered=undelivered)
        digest_path = paths.digests / f"{run_id}.md"
        digest_path.write_text(body, encoding="utf-8")
        digest_error = None
        try:
            outbox.max_per_run += 1  # the digest always goes out
            outbox.send(kind="morning_digest", to=policy.owner_email, subject=subject, body=body)
            paths.undelivered.unlink(missing_ok=True)  # every earlier one was listed in this one
        except (OutboundBlocked, OSError) as e:
            digest_error = str(e)
            trace.emit("digest_email_failed", error=digest_error)
            # Kept until a digest gets through; `nightclerk status` shows it, and `run` exits 4.
            with paths.undelivered.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"run_id": run_id, "digest": _shown(digest_path, paths.root),
                                     "subject": subject, "error": digest_error,
                                     "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}) + "\n")
        trace.emit("run_end", **result, digest=_shown(digest_path, paths.root))
        ledger.end_run(run_id, status, llm.spent, subject)
        trace.close()
        bank.close()
        if paths.agent_pid.exists() and paths.agent_pid.read_text().strip() == str(os.getpid()):
            paths.agent_pid.unlink()
        return {"run_id": run_id, "status": status, "trace": str(trace_path), "digest": str(digest_path),
                "cost_usd": str(llm.spent), "counts": counts, "subject": subject,
                "digest_emailed": digest_error is None, "digest_error": digest_error}

    # ---- steps -------------------------------------------------------
    def _preflight(self, ctx: RunContext) -> None:
        try:
            h = ctx.bank.health()
        except Exception as e:
            ctx.trace.emit("preflight", bank="unreachable", error=str(e))
            raise _PreflightFailed(f"The sandbox bank at {bank_url()} did not answer ({e}). Nothing was read or paid.")
        if h.get("frozen"):
            ctx.trace.emit("preflight", bank="frozen")
            raise _PreflightFailed("The bank is frozen by the kill switch. Nothing was read or paid.")
        acct = ctx.bank.account()
        ctx.trace.emit("preflight", bank="ok", available=acct["available"], settle_delay_seconds=h.get("settle_delay_seconds"))

    def _handle_replies(self, ctx: RunContext, pending: PendingReplies, store: Path) -> None:
        """The office manager's replies, settled in code. The trace records what each did, never
        its words or its code."""
        for reply, raw, finalize in pending:
            dest = store / f"{reply.sha256[:16]}.reply.eml"
            dest.write_bytes(raw)
            out = handle(reply, ctx.ledger, ctx.policy, run_id=ctx.run_id, stored_path=str(dest))
            ctx.trace.emit("owner_reply", sha256=reply.sha256, stored_path=_shown(dest, self.paths.root),
                           answers_our_request=reply.answers_our_request, **out)
            ctx.replies.append(out)
            finalize()

    def _read_and_check(self, ctx: RunContext, llm: LLM, docs: Pending) -> None:
        for doc, stored, finalize in docs:
            cid = case_id_for(doc.sha256)
            ctx.ledger.create_case(cid, doc.sha256, ctx.run_id)
            ctx.ledger.add_document(sha256=doc.sha256, source=doc.source, filename=doc.filename, stored_path=stored,
                                    case_id=cid, run_id=ctx.run_id)
            ctx.trace.emit("document", case_id=cid, sha256=doc.sha256, source=doc.source, filename=doc.filename,
                           stored_path=_shown(stored, self.paths.root), media=doc.media, size=doc.size, headers=doc.headers,
                           attachments=[a.__dict__ for a in doc.attachments], signals=doc.signals,
                           link_domains=doc.link_domains, text_chars=len(doc.text))
            finalize()

        # A case read on an earlier night keeps that reading: the same form, checked again by
        # the same code. (Looked up here, on this thread, not in the reader threads.)
        earlier = {}
        for doc, _, _ in docs:
            form = (ctx.ledger.case(case_id_for(doc.sha256)) or {}).get("reader_form_json")
            if form:
                earlier[doc.sha256] = form

        def one(item: tuple[ParsedDoc, str, Callable[[], None]]) -> tuple[ParsedDoc, str, Extraction, dict | None, bool]:
            doc, stored, _ = item
            if doc.sha256 in earlier:
                return doc, stored, validate(earlier[doc.sha256], ctx.policy), earlier[doc.sha256], True
            ex, raw = read(doc, llm, ctx.policy)
            return doc, stored, ex, raw, False

        # Up to 4 documents are read in parallel. On a kill, queued reads are
        # cancelled and in-flight ones are abandoned rather than awaited.
        pool = ThreadPoolExecutor(max_workers=4)
        try:
            results = list(pool.map(one, docs))
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        pool.shutdown(wait=True)
        if self.kill_check():
            raise Killed("kill switch engaged during reading")

        for doc, stored, ex, raw, reused in results:
            cid = case_id_for(doc.sha256)
            ctx.trace.emit("reader_result", case_id=cid, status=ex.status, error=ex.error, form=raw,
                           validation_problems=ex.validation_problems, arithmetic=ex.arithmetic,
                           **({"reused_from_earlier_run": True} if reused else {}))
            if raw is not None and not reused:
                ctx.ledger.update_case(cid, reader_form_json=raw)
            ctx.cases[cid] = CaseRecord(cid, doc, ex, raw, None, stored)  # type: ignore[arg-type]

        # First pass: count fraud signals across the batch.
        for rec in ctx.cases.values():
            rec.ev = evaluate(case_id=rec.case_id, doc=rec.doc, ex=rec.ex, ledger=ctx.ledger, policy=ctx.policy, run=ctx.state)
            ctx.state.fraud_signals += 1 if rec.ev.fraud_signals else 0
        if ctx.state.fraud_signals >= ctx.policy.fraud_signals_pause_threshold:
            ctx.state.paused = True
            ctx.trace.emit("guardrail_block", guard="fraud_pause", fraud_cases=ctx.state.fraud_signals,
                           threshold=ctx.policy.fraud_signals_pause_threshold,
                           effect="no payments this run; every case held or closed")
        # Second pass with the run state, recorded.
        for rec in ctx.cases.values():
            rec.ev = evaluate(case_id=rec.case_id, doc=rec.doc, ex=rec.ex, ledger=ctx.ledger, policy=ctx.policy, run=ctx.state)
            ctx.ledger.update_case(rec.case_id, doc_kind=rec.ex.doc_kind, vendor_id=rec.ev.vendor_id,
                                   invoice_no_norm=rec.ev.invoice_no_norm, po_number=rec.ev.po_number,
                                   currency=rec.ex.currency,
                                   total=str(rec.ex.total) if rec.ex.total is not None else (
                                       str(rec.ex.amount_requested) if rec.ex.amount_requested is not None else None),
                                   facts_json=rec.ev.facts, checks_json=rec.ev.checks, payable=int(rec.ev.payable))
            ctx.trace.emit("checks", case_id=rec.case_id, payable=rec.ev.payable, failed=rec.ev.failed(),
                           fraud_signals=rec.ev.fraud_signals, facts=rec.ev.facts)

    def _hold_undecided(self, ctx: RunContext) -> None:
        for cid in ctx.cases:
            row = ctx.ledger.case(cid)
            if row and row["status"] == "new":
                ctx.ledger.update_case(cid, status="held", reason_code="clerk_did_not_decide",
                                       clerk_note="Nightclerk did not reach a decision on this case, so it was held automatically.",
                                       decided_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
                ctx.trace.emit("decision", case_id=cid, status="held", reason="clerk_did_not_decide", note="automatic hold")

    def _reconcile(self, ctx: RunContext, previous_runs: bool, wait_seconds: float | None = None,
                   respect_kill: bool = True) -> None:
        """Confirm payments at the bank. For this run's payments, wait for settlement."""
        ledger = ctx.ledger
        if previous_runs:
            targets = [p for p in ledger.payments() if p["status"] in ("pending", "unknown") and p["run_id"] != ctx.run_id]
            deadline = time.monotonic()
        else:
            targets = [p for p in ledger.payments() if p["run_id"] == ctx.run_id]
            deadline = time.monotonic() + (self.policy.reconcile_wait_seconds if wait_seconds is None else wait_seconds)
        if not targets:
            return
        scope = "earlier runs" if previous_runs else ("this run" if respect_kill else "this run, after the kill")
        ctx.trace.emit("reconcile_start", payments=len(targets), scope=scope)
        final: dict[str, str] = {}
        try:
            self._poll_bank(ctx, targets, final, deadline, respect_kill)
        except Killed:  # from the check below or from SIGTERM, wherever it lands in the loop
            ctx.trace.emit("reconcile_interrupted", scope=scope, confirmed=dict(final))
            raise
        ctx.trace.emit("reconcile_end", results=final,
                       still_pending=[p["case_id"] for p in targets if p["case_id"] not in final])

    def _poll_bank(self, ctx: RunContext, targets: list[dict], final: dict[str, str], deadline: float,
                   respect_kill: bool) -> None:
        ledger, bank = ctx.ledger, ctx.bank
        while True:
            if respect_kill and self.kill_check():
                raise Killed("kill switch engaged during reconciliation")
            pending = 0
            for p in targets:
                if p["case_id"] in final:
                    continue
                try:
                    b = bank.get(p["bank_payment_id"]) if p.get("bank_payment_id") else bank.find(p["idempotency_key"])
                except BankError as e:
                    ctx.trace.emit("reconcile_error", case_id=p["case_id"], error=str(e))
                    continue
                if b is None:
                    final[p["case_id"]] = "not_found_at_bank"
                    continue
                if b["status"] != p["status"]:
                    ledger.set_payment_status(p["case_id"], b["status"])
                    p["status"] = b["status"]
                if b["status"] == "pending":
                    pending += 1
                    continue
                final[p["case_id"]] = b["status"]
                if b["status"] == "settled":
                    ledger.update_case(p["case_id"], status="paid")
                elif b["status"] in ("cancelled", "failed"):
                    ledger.update_case(p["case_id"], status="failed" if b["status"] == "failed" else "held",
                                       reason_code=f"payment_{b['status']}",
                                       clerk_note=f"The bank reports this payment as {b['status']}. Nothing left the account.")
            if pending == 0 or time.monotonic() >= deadline:
                break
            time.sleep(1.0)


class _PreflightFailed(Exception):
    pass
