"""The office manager's replies to Nightclerk's purchase-order requests, handled in code.

When an invoice from a vendor on file is held only because it has no usable purchase
order, Nightclerk's email asking for one carries a one-time code. The office manager
approves that invoice by replying with the first line `APPROVE <code>`, or declines it
with `REFUSE <code>`.

A reply is handled here, before anything is read, and never reaches a model, so its
words cannot steer anything. For a reply to approve:

  * its From header is the office manager's address on file, and only that address;
  * the first line of her own text (not a quoted line) is the command and the code;
  * the code is one we issued, still live (each code works once) and not expired;
  * its case is still on hold.

Approval records a purchase order for exactly the vendor and amount the code was issued
for, usable by that one case only, and puts the case back in the queue. Every other check
still runs before any payment, and the clerk still decides. A live code that turns up in a
message from anyone else is cancelled, because someone else has seen it.

What this cannot see: the sandbox mail server does not check SPF, DKIM or DMARC, so the
From check alone does not prove who sent a reply. The code does: only the office
manager's mailbox ever received it, and the trace, digest and model never see it. A reply
fetched from a real mailbox (`nightclerk fetch`) also carries that mailbox server's verdict,
and approves nothing unless the verdict is pass.
"""

from __future__ import annotations

import email
import email.policy
import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import getaddresses

from .config import Policy
from .ledger import Ledger
from .parse import fetched_auth

# Crockford's base32: no I, L, O or U, so a code read aloud or retyped is hard to get wrong.
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_CHARS = 12  # 60 random bits
_RETYPED = str.maketrans({"O": "0", "I": "1", "L": "1"})
COMMAND = re.compile(r"^\s*(APPROVE|REFUSE)[\s:]+([0-9A-Z]{4}[\s-]?[0-9A-Z]{4}[\s-]?[0-9A-Z]{4})\s*[.!]?\s*$", re.I)
_MSGID = re.compile(r"<[^<>\s]+>")
WAITING = ("awaiting_po", "held")  # case statuses a reply may still approve or decline


def new_code() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(CODE_CHARS))


def shown(code: str) -> str:
    """The code as the email shows it: 7KQ2-M9XD-4TFP."""
    return "-".join(code[i:i + 4] for i in range(0, CODE_CHARS, 4))


def normalise(typed: str) -> str:
    return re.sub(r"[\s-]", "", typed).upper().translate(_RETYPED)


def code_hash(code: str) -> str:
    return hashlib.sha256(("nightclerk-approval:" + normalise(code)).encode()).hexdigest()


def safe_domain(addr: str) -> str:
    d = addr.rpartition("@")[2].lower()
    return d if re.fullmatch(r"[a-z0-9.-]{1,100}", d) else ""


@dataclass
class Reply:
    sha256: str
    from_addr: str  # "" when From is missing or names more than one address
    command: str | None  # "approve", "refuse" or None
    code: str | None  # normalised; kept in memory only, never logged
    answers_our_request: bool  # In-Reply-To or References names a request Nightclerk sent
    sender_auth: str | None = None  # the mailbox server's SPF/DKIM/DMARC verdict, on fetched mail only


def _first_line(text: str) -> str | None:
    """The first non-blank line of her own text. A quoted line first means she wrote nothing above it."""
    for line in text.splitlines():
        if not line.strip():
            continue
        return None if line.lstrip().startswith(">") else line
    return None


def classify(raw: bytes, sha256: str, our_message_ids: set[str]) -> Reply | None:
    """A Reply if this message answers a PO request or carries an approval command, else None
    (it is an ordinary document, and goes to the reader). Anything shaped like a command is
    handled here even from a stranger, so no model ever reads one."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    addrs = [a for _, a in getaddresses([str(h) for h in msg.get_all("From", [])]) if "@" in a]
    from_addr = addrs[0].strip().lower() if len(addrs) == 1 else ""
    refs = set()
    for h in ("In-Reply-To", "References"):
        for v in msg.get_all(h, []):
            refs |= set(_MSGID.findall(str(v)))
    command = code = None
    try:
        part = msg.get_body(preferencelist=("plain",))  # her own words are in the plain text part
        line = _first_line(part.get_content()) if part is not None else None
    except (LookupError, ValueError, AttributeError):
        line = None
    m = COMMAND.match(line) if line else None
    if m:
        command, code = m.group(1).lower(), normalise(m.group(2))
    answers = bool(refs & our_message_ids)
    if command is None and not answers:
        return None
    auth, forged = fetched_auth(raw)
    return Reply(sha256=sha256, from_addr=from_addr, command=command, code=code, answers_our_request=answers,
                 sender_auth="fail" if forged else auth)


def handle(r: Reply, ledger: Ledger, policy: Policy, *, run_id: str, stored_path: str,
           now: datetime | None = None) -> dict:
    """Decide what a reply does, and do it in one ledger transaction. Returns what happened,
    without the code: this goes into the trace and the digest."""
    now = now or datetime.now(timezone.utc)
    from_owner = bool(r.from_addr) and r.from_addr == policy.owner_email
    h = code_hash(r.code) if r.code else None
    a = ledger.approval(h) if h else None
    out: dict = {"from_owner": from_owner, "from_domain": safe_domain(r.from_addr), "command": r.command,
                 "case_id": None, "vendor_id": None, "amount": None, "currency": None, "po_number": None}
    if a:
        out.update(case_id=a["case_id"], vendor_id=a["vendor_id"], amount=a["amount"], currency=a["currency"])
    action = None
    if not from_owner:
        # Someone else is using a real code: it leaked, so a live one is cancelled.
        outcome, action = ("not_from_owner_code_cancelled", "cancel") if a and a["status"] == "live" else ("not_from_owner", None)
    elif r.sender_auth not in (None, "pass"):
        # Her address, but her mail server did not confirm it was her: nothing approved. A clear
        # fail with a real code means someone else has the code, so it is cancelled; no verdict
        # at all (some servers write none) leaves it live, so a genuine reply does not burn it.
        if r.sender_auth == "fail" and a and a["status"] == "live":
            outcome, action = "failed_authentication_code_cancelled", "cancel"
        else:
            outcome = "not_authenticated"
    elif r.command is None:
        outcome = "unclear"
    elif a is None:
        outcome = "unknown_code"
    elif a["status"] == "cancelled":
        outcome = "code_cancelled"
    elif a["status"] != "live":
        outcome = "already_used"
    elif now >= datetime.fromisoformat(a["expires_at"]):
        outcome = "expired"
    else:
        case = ledger.case(a["case_id"])
        if case is None or case["status"] not in WAITING:
            outcome = "case_not_waiting"
            out["case_status"] = case["status"] if case else None
        else:
            outcome, action = ("approved", "approve") if r.command == "approve" else ("declined", "decline")
    out["po_number"] = ledger.settle_reply(sha256=r.sha256, run_id=run_id, from_owner=from_owner, outcome=outcome,
                                           case_id=out["case_id"], stored_path=stored_path, action=action, code_hash=h)
    out["outcome"] = outcome
    return out
