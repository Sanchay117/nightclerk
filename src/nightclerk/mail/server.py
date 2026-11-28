"""Sandbox mail server: real SMTP in, Maildir out, nothing ever relayed.

Mail for the company domain lands in var/mail/<local part>/ (so the AP inbox
is var/mail/ap/). Mail for any other domain is captured in
var/mail/_external/<address>/ and stays there. That is how the agent can send
a verification notice to a vendor in the demo without emailing anyone real.
"""

from __future__ import annotations

import mailbox
import re
import threading
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

from aiosmtpd.controller import Controller

_SAFE = re.compile(r"[^a-z0-9._@+-]")


def mailbox_dir(mail_root: Path, address: str, company_domain: str) -> Path:
    addr = address.strip().lower()
    local, _, domain = addr.partition("@")
    if domain == company_domain:
        return mail_root / _SAFE.sub("_", local or "unknown")
    return mail_root / "_external" / _SAFE.sub("_", addr or "unknown")


class RoutingHandler:
    def __init__(self, mail_root: Path, company_domain: str):
        self.mail_root = mail_root
        self.company_domain = company_domain.lower()
        self.lock = threading.Lock()

    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server, session, envelope):
        raw: bytes = envelope.original_content or envelope.content
        stamp = format_datetime(datetime.now(timezone.utc))
        peer = session.peer[0] if session.peer else "unknown"
        for rcpt in envelope.rcpt_tos:
            trace_headers = (
                f"Received: from {peer} by sandbox-mx.nightclerk.invalid with SMTP; {stamp}\r\n"
                f"X-Sandbox-Envelope-From: {envelope.mail_from}\r\n"
                f"Delivered-To: {rcpt}\r\n"
            ).encode()
            target = mailbox_dir(self.mail_root, rcpt, self.company_domain)
            with self.lock:
                # Maildir(create=True) skips tmp/new/cur when the folder already exists.
                for sub in ("tmp", "new", "cur"):
                    (target / sub).mkdir(parents=True, exist_ok=True)
                mailbox.Maildir(target, create=False).add(trace_headers + raw)
        return "250 Message accepted for delivery"


def start(mail_root: Path, company_domain: str, host: str, port: int) -> Controller:
    controller = Controller(RoutingHandler(mail_root, company_domain), hostname=host, port=port)
    controller.start()
    return controller
