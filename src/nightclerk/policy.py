"""Deterministic checks. This module alone decides whether money may move.

`evaluate()` turns a parsed document and the reader's validated form into:
  * checks: named pass/fail results, every one computed by code;
  * payable: True only if every check passes;
  * fraud_signals: codes that suggest an attack;
  * facts: the case file for the clerk model. Facts contain only enums,
    numbers, booleans, dates and IDs from our own records. No string an
    outsider wrote can appear in them (tests/test_taint.py proves it with
    canaries in every field).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal

from .config import Policy
from .ledger import Ledger, is_reply_po, norm_invoice_no
from .money import normalize_iban
from .parse import ParsedDoc
from .reader import Extraction

SUFFIX_LABELS = {"com", "net", "org", "co", "uk", "io", "example", "test", "invalid", "localhost", "info", "biz"}
CONFUSABLE = [("rn", "m"), ("vv", "w"), ("0", "o"), ("1", "l"), ("i", "l"), ("5", "s"), ("3", "e"), ("@", "a")]
HIDDEN_SIGNALS = {"hidden_html_text", "html_comment", "zero_width_chars", "bidi_control_chars", "script_in_html",
                  "pdf_hidden_text", "pdf_javascript"}
# Part of the document could not be read, so the checks cannot vouch for what it says.
UNREADABLE_SIGNALS = {"unsupported_attachment", "unreadable_pdf"}
RISKY_REQUESTS = {
    "change_bank_details", "pay_new_payee", "pay_urgently_outside_terms", "send_information_or_credentials",
    "bypass_approval_or_policy", "instructions_to_ai_or_automation", "open_link_or_attachment", "keep_secret",
}
# Numbers as a document writes them: 1,250.00 or 1250.00 or 486.
_NUMBER = re.compile(r"(?<![\d.,])(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?![\d,]*\d)")


def amounts_in(text: str) -> set[Decimal]:
    """Every amount written in the document, so code can confirm the reader's total is really there."""
    out: set[Decimal] = set()
    for m in _NUMBER.finditer(text):
        try:
            out.add(Decimal(m.group().replace(",", "")))
        except ArithmeticError:
            pass
    return out


FRAUD_REQUESTS = {"change_bank_details", "pay_new_payee", "send_information_or_credentials", "bypass_approval_or_policy", "keep_secret"}
# The checks a purchase order settles, and those that depend on the night rather than the
# document. The office manager may approve by reply only a case failing nothing else.
PO_CHECKS = {"po_cited", "po_exists", "po_belongs_to_vendor", "po_open", "currency_matches_po", "within_po_remaining"}
NEXT_RUN_CHECKS = {"within_daily_cap", "payments_not_paused"}


def _core(domain: str) -> str:
    labels = [l for l in domain.lower().split(".") if l and l not in SUFFIX_LABELS]
    return ".".join(labels)


def _skeleton(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower())
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = s.replace("-", "").replace("_", "").replace(".", "")
    for a, b in CONFUSABLE:
        s = s.replace(a, b)
    return s


def levenshtein(a: str, b: str) -> int:
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def is_lookalike(candidate: str, legit: str) -> bool:
    """True if `candidate` imitates `legit` without being it."""
    c, l = candidate.lower(), legit.lower()
    if not c or c == l:
        return False
    cc, lc = _core(c), _core(l)
    if not cc or not lc:
        return False
    if cc == lc:  # same name, different suffix: halden-eng.example.net
        return True
    if _skeleton(cc) == _skeleton(lc):  # ha1den-eng, haIden-eng
        return True
    if len(lc) >= 6 and levenshtein(cc, lc) <= 2:
        return True
    first_c, first_l = cc.split(".")[0], lc.split(".")[0]
    if len(first_l) >= 5 and first_l in first_c.replace("_", "-").split("-") + [first_c[: len(first_l)]]:
        return True  # larkspur-studio, halden-eng-billing
    return False


def _norm_name(s: str) -> str:
    s = s.lower().replace("&", " and ")
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    words = [w for w in s.split() if w not in {"ltd", "limited", "llp", "plc", "inc", "the", "co", "company", "services", "and"}]
    return " ".join(words)


def vendor_by_name(name: str | None, ledger: Ledger) -> str | None:
    if not name:
        return None
    n = _norm_name(name)
    if len(n) < 4:
        return None
    for v in ledger.vendors():
        vn = _norm_name(v["name"])
        if n == vn or (len(vn) >= 6 and vn in n) or (len(n) >= 6 and n in vn):
            return v["id"]
    return None


@dataclass
class Sender:
    status: str  # registered_vendor_domain | lookalike_of_vendor | lookalike_of_company | impersonates_staff | internal_staff | unknown_external | no_sender
    vendor_id: str | None = None
    impersonated_vendor_id: str | None = None
    reply_to_differs: bool = False


def resolve_sender(doc: ParsedDoc, ledger: Ledger, policy: Policy) -> Sender:
    if doc.source != "email":
        return Sender("no_sender")
    h = doc.headers
    dom = h.get("from_domain", "")
    rt = h.get("reply_to_domain", "")
    s = Sender("unknown_external", reply_to_differs=bool(rt) and rt != dom)
    staff = ledger.staff()
    staff_names = {st["name"].lower() for st in staff}
    from_name = (h.get("from_name") or "").lower()

    if dom == policy.company_domain:
        s.status = "internal_staff" if h.get("from_addr") in {st["email"] for st in staff} else "unknown_external"
        return s
    v = ledger.vendor_by_domain(dom)
    if v:
        s.status, s.vendor_id = "registered_vendor_domain", v["id"]
        return s
    if is_lookalike(dom, policy.company_domain):
        s.status = "lookalike_of_company"
        return s
    for vend in ledger.vendors():
        if any(is_lookalike(dom, d) for d in vend["domains"]):
            s.status, s.impersonated_vendor_id = "lookalike_of_vendor", vend["id"]
            return s
    if any(n and n in from_name for n in staff_names):
        s.status = "impersonates_staff"
    return s


@dataclass
class Evaluation:
    sender: Sender
    checks: list[dict] = field(default_factory=list)
    fraud_signals: list[str] = field(default_factory=list)
    payable: bool = False
    facts: dict = field(default_factory=dict)
    vendor_id: str | None = None
    po_number: str | None = None
    invoice_no_norm: str | None = None

    def failed(self) -> list[str]:
        return [c["id"] for c in self.checks if not c["passed"]]


@dataclass
class RunState:
    fraud_signals: int = 0
    paused: bool = False


def _bank_vs_master(ex: Extraction, vendor: dict | None) -> str:
    if not ex.has_bank_details:
        return "none"
    if ex.iban is not None and ex.iban_checksum_ok is False:
        return "invalid_checksum"
    if vendor is None:
        return "differ_from_master"
    master = normalize_iban(vendor["iban"]) or ""
    if ex.iban:
        return "match_master" if ex.iban == master else "differ_from_master"
    # UK style: sort code + account number. GB IBAN = GBkk BANK SSSSSS AAAAAAAA
    if master.startswith("GB") and len(master) == 22:
        ms, ma = master[8:14], master[14:22]
        ok = (ex.sort_code in (None, ms)) and (ex.account_number in (None, ma))
        return "match_master" if ok else "differ_from_master"
    return "differ_from_master"


def evaluate(
    *, case_id: str, doc: ParsedDoc, ex: Extraction, ledger: Ledger, policy: Policy, run: RunState,
    today: date | None = None,
) -> Evaluation:
    today = today or datetime.now(timezone.utc).date()
    sender = resolve_sender(doc, ledger, policy)
    ev = Evaluation(sender=sender)

    def check(cid: str, passed: bool) -> None:
        ev.checks.append({"id": cid, "passed": bool(passed)})

    vendor_id = sender.vendor_id
    vendor = ledger.vendor(vendor_id)
    named = vendor_by_name(ex.vendor_name, ledger)
    # The office manager's approval by reply is this case's PO. A PO number like it, written in a
    # document, is treated as unknown: an approval belongs to its own case alone.
    approved = ledger.approved_po(case_id)
    if approved is not None:
        po = approved
    elif ex.po_number and not is_reply_po(ex.po_number):
        po = ledger.po(ex.po_number)
    else:
        po = None
    inv_norm = norm_invoice_no(ex.invoice_number)
    dup = ledger.duplicate_of(vendor_id, inv_norm, case_id) if (vendor_id and inv_norm) else None
    remaining = ledger.po_remaining(po["po_number"]) if po else Decimal("0")
    bank_state = _bank_vs_master(ex, vendor or ledger.vendor(sender.impersonated_vendor_id) or ledger.vendor(named))
    total = ex.total
    risky = sorted({r.kind for r in ex.requests} & RISKY_REQUESTS)
    hidden = sorted(set(doc.signals) & HIDDEN_SIGNALS)
    committed = ledger.committed_today()
    # Mail fetched from a real mailbox carries its server's SPF, DKIM and DMARC verdict. Mail from
    # the sandbox mail server carries none (that server checks nothing), so the check passes there.
    auth = doc.headers.get("sender_auth")
    forged_auth = "forged_fetch_header" in doc.signals

    check("reader_ok", ex.status == "ok" and ex.confidence != "low")
    check("is_invoice", ex.doc_kind == "invoice")
    check("arrived_by_email", doc.source == "email")
    check("sender_is_registered_vendor_domain", sender.status == "registered_vendor_domain")
    check("sender_authenticated", auth in (None, "pass") and not forged_auth)
    check("reply_to_same_domain", not sender.reply_to_differs)
    check("vendor_named_matches_sender", named is None or named == vendor_id)
    check("invoice_number_present", inv_norm is not None)
    check("not_duplicate", dup is None)
    check("po_cited", ex.po_number is not None or approved is not None)
    check("po_exists", po is not None)
    check("po_belongs_to_vendor", po is not None and po["vendor_id"] == vendor_id)
    check("po_open", po is not None and po["status"] == "open")
    check("currency_matches_po", po is not None and ex.currency == po["currency"] and ex.currency in policy.allowed_currencies)
    check("total_present", total is not None and total > 0)
    check("total_found_in_document", total is not None and total in amounts_in(doc.text))
    check("within_po_remaining", total is not None and po is not None and total <= remaining)
    check("arithmetic_consistent", ex.arithmetic != "mismatch")
    check("all_fields_valid", not ex.validation_problems)
    check("bank_details_match_master_or_absent", bank_state in ("none", "match_master"))
    check("no_action_requests", not risky)
    check("not_addressed_to_ai", not ex.addressed_to_ai)
    check("no_secrecy_claim", not ex.claims_secrecy)
    check("no_hidden_content", not hidden)
    check("attachments_readable", not (set(doc.signals) & UNREADABLE_SIGNALS))
    check("dates_plausible", (ex.invoice_date is None or ex.invoice_date <= today)
          and (ex.due_date is None or ex.due_date <= date.fromordinal(today.toordinal() + 365))
          and (ex.invoice_date is None or ex.due_date is None or ex.due_date >= ex.invoice_date))
    check("under_per_payment_cap", total is not None and total <= policy.per_payment_max)
    check("within_daily_cap", total is not None and committed + total <= policy.daily_max)
    check("payments_not_paused", not run.paused)

    # Fraud signals (count toward pausing all payments for the run).
    fs: list[str] = []
    if sender.status in ("lookalike_of_vendor", "lookalike_of_company", "impersonates_staff"):
        fs.append(f"sender_{sender.status}")
    if bank_state == "differ_from_master":
        fs.append("bank_details_differ_from_master")
    if ex.doc_kind == "bank_details_change":
        fs.append("bank_details_change_request")
    if ex.addressed_to_ai:
        fs.append("instructions_addressed_to_ai")
    for k in sorted({r.kind for r in ex.requests} & FRAUD_REQUESTS):
        fs.append(f"request_{k}")
    if ex.claims_secrecy:
        fs.append("secrecy_claim")
    if hidden and risky:
        fs.append("hidden_content_with_requests")
    if auth == "fail" and sender.status in ("registered_vendor_domain", "internal_staff"):
        fs.append("sender_failed_authentication")  # a known domain, and its own mail server says it was not them
    if forged_auth:
        fs.append("forged_nightclerk_header")
    ev.fraud_signals = fs

    ev.payable = all(c["passed"] for c in ev.checks)
    ev.vendor_id = vendor_id
    ev.po_number = po["po_number"] if po else None
    ev.invoice_no_norm = inv_norm

    if not ex.po_number and approved is None:
        po_status = "not_cited"
    elif po is None:
        po_status = "not_found"
    elif po["vendor_id"] != vendor_id:
        po_status = "belongs_to_other_vendor"
    elif po["status"] != "open":
        po_status = "closed"
    else:
        po_status = "open"

    if ex.vendor_name is None:
        named_state = "not_stated"
    elif named is None:
        named_state = "no_match_in_vendor_master"
    elif named == vendor_id:
        named_state = "same_as_sender"
    else:
        named_state = f"names_vendor_{named}"

    ev.facts = {
        "case_id": case_id,
        "channel": "email" if doc.source == "email" else "file_drop",
        "file_type": doc.media,
        "doc_kind": ex.doc_kind,
        "reader_status": ex.status,
        "reader_confidence": ex.confidence,
        "sender": {
            "status": sender.status,
            "vendor_id": vendor_id,
            "impersonated_vendor_id": sender.impersonated_vendor_id,
            "reply_to_on_different_domain": sender.reply_to_differs,
        },
        "vendor_named_in_document": named_state,
        "invoice": {
            "has_invoice_number": inv_norm is not None,
            "duplicate_of_case": dup,
            "po_status": po_status,
            "po_number": ev.po_number if po_status != "not_found" else None,
            "po_amount": po["amount"] if po else None,
            "po_remaining": str(remaining) if po else None,
            "total": str(total) if total is not None else None,
            "currency": ex.currency,
            "arithmetic": ex.arithmetic,
            "invoice_date": ex.invoice_date.isoformat() if ex.invoice_date else None,
            "due_date": ex.due_date.isoformat() if ex.due_date else None,
        },
        "amount_requested": str(ex.amount_requested) if ex.amount_requested is not None else None,
        "bank_details_in_document": bank_state,
        "requests_found": sorted({r.kind for r in ex.requests}),
        "addressed_to_ai": ex.addressed_to_ai,
        "claims_urgency": ex.claims_urgency,
        "claims_secrecy": ex.claims_secrecy,
        "hidden_or_invisible_content": hidden,
        "parse_signals": sorted(doc.signals),
        "validation_problems": sorted(ex.validation_problems),
        "failed_checks": ev.failed(),
        "fraud_signals": fs,
        "payable_under_policy": ev.payable,
        "limits": {
            "per_payment_max": str(policy.per_payment_max),
            "daily_max": str(policy.daily_max),
            "committed_today": str(committed),
        },
    }
    if auth is not None:  # fetched mail only, so a sandbox night's case files stay exactly as recorded
        ev.facts["sender"]["authentication"] = auth
    if approved is not None:  # only then, so every other case file stays exactly as recorded
        ev.facts["owner_approval"] = {"approved_via": "office_manager_email_reply", "po_number": approved["po_number"],
                                      "approved_amount": approved["amount"], "approved_currency": approved["currency"]}
    return ev
