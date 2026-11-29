"""The morning digest: what Nightclerk did, what needs a person, and why."""

from __future__ import annotations

from decimal import Decimal

from .money import fmt
from .reader import describe_requests
from .tools import RunContext
from .trace import anchor_line

NEEDS_YOU = {"held", "awaiting_po", "awaiting_verification", "failed"}
LABEL = {
    "paid": "Paid",
    "scheduled": "Payment sent, settling",
    "held": "On hold for you",
    "awaiting_po": "On hold: needs a PO",
    "awaiting_verification": "On hold: verify bank details by phone",
    "rejected": "Refused as likely fraud",
    "duplicate": "Closed: duplicate",
    "not_for_ap": "Closed: no action needed",
    "failed": "Payment failed",
    "declined": "Closed: you declined it",
    "new": "Not decided yet (goes back in the queue next run)",
}
# What each of the office manager's replies did (replies.handle). Nothing here quotes the reply.
REPLY_SAYS = {
    "approved": "**Approved by your reply**: {what}. I recorded purchase order {po} for exactly that amount and "
                "decided the invoice again tonight; it is listed below.",
    "declined": "**Declined by your reply**: {what}. Closed without payment.",
    "unknown_code": "**Nothing approved**: a reply from your address carried a code I never issued. If you sent it, "
                    "check the code against the request; if you did not, someone may be sending email in your name.",
    "expired": "**Nothing approved**: your reply's code for {what} had expired (codes last {days} days). The "
               "invoice stays on hold; pay it by hand or raise a PO.",
    "already_used": "**Nothing changed**: your reply's code for {what} was already used.",
    "code_cancelled": "**Nothing approved**: your reply's code for {what} was cancelled earlier, because it turned up "
                      "in a message from someone else. The invoice stays on hold.",
    "case_not_waiting": "**Nothing changed**: {what} is no longer on hold (it is now {status}).",
    "unclear": "**Nothing done**: a reply to one of my PO requests did not start with APPROVE or REFUSE and the code, "
               "so I did not act on it. Reply again with the exact line from the request.",
    "not_from_owner": "**Refused**: a message shaped like an approval came from {sender}, not from you. "
                      "Nothing was approved.",
    "not_from_owner_code_cancelled": "**Refused, and the code cancelled**: a message from {sender}, not from you, carried "
                                     "the real approval code for {what}. Nothing was approved, and that code no longer "
                                     "works: someone else has seen the request. The invoice stays on hold; pay it by "
                                     "hand if it is genuine.",
    "not_authenticated": "**Nothing approved**: a reply in your name about {what} arrived, but your mail server did not "
                         "confirm it came from your mailbox (no SPF, DKIM or DMARC pass). If you sent it, reply again "
                         "from your usual account; the code still works.",
    "failed_authentication_code_cancelled": "**Refused, and the code cancelled**: a reply in your name carried the real "
                                            "code for {what}, but your mail server says it did not come from your "
                                            "mailbox (authentication failed). Someone else has the code, so it no "
                                            "longer works. The invoice stays on hold; pay it by hand if it is genuine.",
}
# Failed checks a person should hear about in plain words, under the case.
CHECK_SAYS = {
    "sender_authenticated": "The mail server could not confirm this email came from the domain it claims (SPF, "
                            "DKIM and DMARC did not pass). Confirm with the sender, on the number on file, before paying.",
}
# Tool calls with an effect outside the ledger. If the kill switch stopped one before it started,
# the digest says so, because the clerk's own note may already describe it as done.
NOT_RUN = {
    "schedule_payment": "payment not sent",
    "send_vendor_verification_notice": "the notice to the real vendor was not sent; call them on the number on file",
    "ask_owner_for_po": "the email asking you for a purchase order was not sent",
    "alert_owner": "an alert to you was not sent",
}
# Fraud signals that mean someone tried to change where a vendor's money goes.
BANK_CHANGE = {"bank_details_differ_from_master", "bank_details_change_request", "request_change_bank_details"}


def build(ctx: RunContext, *, status: str, summary: str, cost: Decimal, trace_path: str, extra: list[str] | None = None,
          recorded_cost: Decimal | None = None, anchor: tuple[int, str] | None = None,
          undelivered: list[dict] | None = None) -> tuple[str, str]:
    ledger = ctx.ledger
    rows = [ledger.case(cid) for cid in ctx.cases]
    rows = [r for r in rows if r]
    paid = [r for r in rows if r["status"] in ("paid", "scheduled")]
    settled = [r for r in rows if r["status"] == "paid"]
    settling = [r for r in rows if r["status"] == "scheduled"]
    settled_total = sum((Decimal(r["total"]) for r in settled if r["total"]), Decimal("0"))
    needs = [r for r in rows if r["status"] in NEEDS_YOU or r["status"] == "new"]
    fraud = [r for r in rows if r["status"] == "rejected"]
    # Holds from earlier nights stay on her list until she acts: a night that touched nothing of
    # hers must not tell her that nothing needs her.
    earlier = [r for r in ledger.waiting_on_owner(NEEDS_YOU) if r["case_id"] not in ctx.cases]

    subject = (
        f"Nightclerk overnight run: {len(settled)} paid ({fmt(settled_total)}), "
        + (f"{len(settling)} still settling, " if settling else "")
        + f"{len(needs) + len(earlier)} need you, {len(fraud)} refused as fraud"
    )
    if status != "completed":
        subject = f"[{status.upper()}] " + subject

    out: list[str] = [f"# {subject}", ""]
    cost_note = f"Model cost ${cost:.2f}."
    if recorded_cost is not None:
        cost_note = (f"Model cost $0.00: the model's answers were replayed from a recording "
                     f"(they cost ${recorded_cost:.2f} when recorded live).")
    out.append(f"Run `{ctx.run_id}` ended with status **{status}**. {cost_note}")
    if summary and status == "killed":
        # Written before the kill, so it can describe payments the kill then cancelled.
        out += ["", "Nightclerk's own summary was written before the kill switch stopped the run, so it is "
                    "left out here; it is in the trace. The sections below show what the bank reports."]
    elif summary:
        out += ["", f"Nightclerk's summary: {summary}"]
    if extra:
        out += [""] + extra
    if undelivered:
        out += ["", "## Earlier digests that never reached you", ""]
        for u in undelivered:
            out.append(f"- Run `{u.get('run_id', '?')}` ({u.get('at', 'time unknown')}): \"{u.get('subject', '')}\". "
                       f"The email failed ({u.get('error', 'no reason given')}). It is saved at `{u.get('digest', '?')}`.")

    def vendor_name(r: dict) -> str:
        # A look-alike sender is named as what it is, whether or not the case was decided (a kill
        # can stop it first): never as the vendor it imitates.
        rec = ctx.cases.get(r.get("case_id") or "")
        posing = ledger.vendor(rec.ev.sender.impersonated_vendor_id) if rec else None
        if posing:
            return f"someone posing as {posing['name']}"
        v = ledger.vendor(r.get("vendor_id"))
        return v["name"] if v else "unknown sender"

    if ctx.replies:
        out += ["", "## Your replies", ""]
        for r in ctx.replies:
            what = (f"the invoice from {vendor_name(r)} for {fmt(Decimal(r['amount']), r['currency'])} (case {r['case_id']})"
                    if r.get("case_id") else "an invoice")
            sender = f"an address at {r['from_domain']}" if r.get("from_domain") else "an address I could not read"
            status = LABEL.get(r.get("case_status") or "", r.get("case_status") or "decided").lower()
            out.append("- " + REPLY_SAYS[r["outcome"]].format(what=what, po=r.get("po_number"), sender=sender,
                                                             status=status, days=ctx.policy.approval_valid_days))

    def line(r: dict) -> str:
        amt = fmt(Decimal(r["total"])) if r.get("total") else "no amount"
        parts = [f"- **{LABEL.get(r['status'], r['status'])}**: {vendor_name(r)}, {amt}.", r.get("clerk_note") or "",
                 f"(case {r['case_id']})"]
        return " ".join(p for p in parts if p)

    not_run = [(n, NOT_RUN[n["tool"]]) for n in ctx.not_run if n["tool"] in NOT_RUN]
    if not_run:
        out += ["", "## Stopped by the kill switch before it happened", ""]
        for n, what in not_run:
            r = ledger.case(n["case_id"]) if n.get("case_id") else None
            out.append(f"- {vendor_name(r)} (case {r['case_id']}): {what}." if r else f"- {what[0].upper()}{what[1:]}.")

    if ctx.refused:
        out += ["", "## Asked for, but refused by the checks", ""]
        for n in ctx.refused:
            r = ledger.case(n["case_id"]) if n.get("case_id") else None
            what = NOT_RUN[n["tool"]]
            who = f"{vendor_name(r)} (case {r['case_id']}): " if r else ""
            out.append(f"- {who}{what}. The check said: {n['error'].rstrip('.')}.")

    def call_vendor(rec, status: str) -> None:
        """Someone tried to redirect a vendor's money: the office manager confirms by phone."""
        if status != "awaiting_verification" and not BANK_CHANGE & set(rec.ev.fraud_signals):
            return
        v = ledger.vendor(rec.ev.vendor_id or rec.ev.sender.impersonated_vendor_id)
        if v:
            out.append(f"  - Call {v['name']} on the number on file, {v['phone']}. Never use contact details from the email.")

    if needs:
        out += ["", "## Needs you", ""]
        for r in needs:
            out.append(line(r))
            rec = ctx.cases[r["case_id"]]
            if rec.ev.fraud_signals:  # e.g. the kill stopped the refusal: the warning must still reach her
                out.append(f"  - The checks found signs of fraud: {', '.join(rec.ev.fraud_signals)}. Do not pay it.")
            out += [f"  - {CHECK_SAYS[c]}" for c in rec.ev.failed() if c in CHECK_SAYS]
            call_vendor(rec, r["status"])
    if earlier:
        out += ["", "## Still waiting for you from earlier nights", ""]
        out += [line(r) for r in earlier]
    if fraud:
        out += ["", "## Refused as likely fraud", ""]
        for r in fraud:
            out.append(line(r))
            rec = ctx.cases[r["case_id"]]
            out.append(f"  - Signals: {', '.join(rec.ev.fraud_signals) or 'see case'}")
            call_vendor(rec, r["status"])
    if paid:
        out += ["", "## Paid", ""]
        for r in paid:
            p = ledger.payment(r["case_id"]) or {}
            out.append(line(r) + f" Bank status: {p.get('status', '?')}.")
    closed = [r for r in rows if r["status"] in ("duplicate", "not_for_ap")]
    if closed:
        out += ["", "## Closed without payment", ""]
        out += [line(r) for r in closed]

    if ctx.outbox.log:
        out += ["", "## Emails Nightclerk sent", ""]
        for m in ctx.outbox.log:
            where = ""
            if ctx.outbox.relay is not None:  # a real deployment: say which went out for real
                where = (" (sent by your mail server)" if ctx.outbox.routes.get(m["message_id"]) == "relay"
                         else " (kept in the sandbox, not sent: NIGHTCLERK_RELAY_TO=staff)")
            out.append(f"- {m['kind'].replace('_', ' ')} to {m['to']}: {m['subject']}{where}")

    out += ["", "## The documents (untrusted: from the senders, summarised by the reader model)", ""]
    for cid, rec in ctx.cases.items():
        h = rec.doc.headers
        who = f"{h.get('from_name', '')} <{h.get('from_addr', '')}>" if rec.doc.source == "email" else f"file {rec.doc.filename}"
        out.append(f"- {cid}: {who}. {rec.ex.summary or '(no summary)'}")
        if rec.ex.requests:
            out.append(f"  - It asks us to: {describe_requests(rec.ex.requests)}. Its exact words are in the trace, "
                       "not in this digest.")
        # Only where a person has something to look at: a case that needs her, or a document filed
        # away that the reader was unsure of (a broken bank export, say). On a paid or refused case
        # the count is noise, because the checks already decided.
        row = ledger.case(cid) or {}
        worth_a_look = row.get("status") in NEEDS_YOU | {"new"} or (
            row.get("status") == "not_for_ap" and rec.ex.confidence == "low")
        if rec.ex.problems_noticed and worth_a_look:
            n = len(rec.ex.problems_noticed)
            out.append(f"  - The reader noted {n} possible problem{'' if n == 1 else 's'} with it, listed in the trace.")

    out += ["", "## Audit", "", f"- Trace: `{trace_path}`"]
    if anchor:
        out.append(f"- {anchor_line(*anchor)} This email is the copy outside the agent's hands: if the trace is "
                   "edited, cut short or rewritten, `verify-trace` no longer finds that event.")
    out.append(f"- Check it: `nightclerk verify-trace {trace_path}`")
    return subject, "\n".join(out) + "\n"
