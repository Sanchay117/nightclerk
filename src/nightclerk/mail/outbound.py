"""Outbound email with an allowlist enforced in code.

The agent can only write to people already in the company's own records:
staff (data/staff.json) and each vendor's contact address on file
(data/vendors.json). An address that appears in an incoming email can never
become a recipient. Every message says it was written by an automated agent.
"""

from __future__ import annotations

import smtplib
import ssl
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
        relay=None,
        staff: set[str] | None = None,
    ):
        self.relay = relay  # config.Relay, or None: everything goes to the sandbox mail server
        self.staff = {a.lower() for a in staff or set()}
        self.routes: dict[str, str] = {}  # message id -> "relay" or "sandbox" (kept apart from what tools return)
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
        # Only an address already allowed above can reach this point, relay or not.
        real = self.relay is not None and (self.relay.to == "all" or to in self.staff)
        with critical():  # sent and recorded, or neither
            if not self.dry_run:
                s = self._connect() if real else smtplib.SMTP(*self.smtp, timeout=10)
                try:
                    s.send_message(msg)
                finally:
                    try:
                        s.quit()
                    except (smtplib.SMTPException, OSError):
                        s.close()
            self.sent += 1
            self.log.append(rec)
            self.routes[rec["message_id"]] = "relay" if real else "sandbox"
            self.trace.emit("email_sent", **rec, via=self.routes[rec["message_id"]])
        return rec

    def _connect(self) -> smtplib.SMTP:
        r = self.relay
        if r.tls == "ssl":
            s = smtplib.SMTP_SSL(r.host, r.port, timeout=r.timeout, context=ssl.create_default_context())
        else:
            s = smtplib.SMTP(r.host, r.port, timeout=r.timeout)
            if r.tls == "starttls":
                s.starttls(context=ssl.create_default_context())
        s.login(r.user, r.password)
        return s
