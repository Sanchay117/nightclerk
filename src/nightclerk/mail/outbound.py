"""Outbound email with an allowlist enforced in code.

The agent can only write to people already in the company's own records:
staff (data/staff.json) and each vendor's contact address on file
(data/vendors.json). An address that appears in an incoming email can never
become a recipient. Every message says it was written by an automated agent.
"""

from __future__ import annotations

import smtplib
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from datetime import datetime, timezone

from ..interrupt import critical
from ..trace import Trace


class OutboundBlocked(Exception):
    pass


DISCLOSURE = (
    "\n\n--\nThis message was written and sent by Nightclerk, an automated accounts-payable agent "
    "working for {company}. A person reviews its work each morning. To reach a person, call {phone}."
)


class Outbox:
    def __init__(
        self,
        *,
        smtp: tuple[str, int],
        sender: str,
        company: str,
        phone: str,
        allowed: set[str],
        max_per_run: int,
        trace: Trace,
        dry_run: bool = False,
    ):
        self.smtp = smtp
        self.sender = sender
        self.company = company
        self.phone = phone
        self.allowed = {a.lower() for a in allowed}
        self.max_per_run = max_per_run
        self.trace = trace
        self.sent = 0
        self.dry_run = dry_run
        self.log: list[dict] = []

    def send(self, *, kind: str, to: str, subject: str, body: str, case_id: str | None = None,
             secret: str | None = None) -> dict:
        """`secret` (a one-time code) goes in the email itself, and nowhere else: the trace and
        the run's log of sent mail record the body with it blanked out."""
        to = to.strip().lower()
        if secret and secret in subject:
            raise ValueError("a one-time code must not go in a subject line")
        if to not in self.allowed:
            self.trace.emit("guardrail_block", guard="outbound_allowlist", kind=kind, to=to, case_id=case_id)
            raise OutboundBlocked(f"{to} is not a known staff or vendor contact")
        if self.sent >= self.max_per_run:
            self.trace.emit("guardrail_block", guard="outbound_rate_limit", kind=kind, to=to, case_id=case_id, limit=self.max_per_run)
            raise OutboundBlocked(f"outbound limit of {self.max_per_run} messages per run reached")
        msg = EmailMessage()
        msg["From"] = f"Nightclerk (automated AP agent) <{self.sender}>"
        msg["To"] = to
        msg["Subject"] = subject
        msg["Date"] = format_datetime(datetime.now(timezone.utc))
        msg["Message-ID"] = make_msgid(domain=self.sender.rpartition("@")[2])
        msg["X-Nightclerk-Automated"] = "yes"
        msg["Auto-Submitted"] = "auto-generated"
        if case_id:
            msg["X-Nightclerk-Case"] = case_id
        msg.set_content(body + DISCLOSURE.format(company=self.company, phone=self.phone))
        logged = body.replace(secret, "[one-time code, not recorded]") if secret else body
        rec = {"kind": kind, "to": to, "subject": subject, "case_id": case_id, "message_id": msg["Message-ID"], "body": logged}
        with critical():  # sent and recorded, or neither
            if not self.dry_run:
                s = smtplib.SMTP(*self.smtp, timeout=10)
                try:
                    s.send_message(msg)
                finally:
                    try:
                        s.quit()
                    except (smtplib.SMTPException, OSError):
                        s.close()
            self.sent += 1
            self.log.append(rec)
            self.trace.emit("email_sent", **rec)
        return rec
