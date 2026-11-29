"""Load vendors and purchase orders from CSV exports (an accounting system's, or a spreadsheet's).

The vendor master and the purchase orders are the trusted half of Nightclerk: it pays only
vendors on file, only to the bank details on file, only against an open PO. So an import is
checked as hard as anything a stranger sends, and it is all or nothing: one bad row and
nothing is written.

  vendors.csv          id, name, contact_email, phone, iban, account_name, domains
  purchase_orders.csv  po_number, vendor, amount, currency, approved_by, approved_on, status,
                       description, requester

Column names are matched loosely (case, spaces, underscores and a leading * are ignored), and
common export names work too (ContactName, EmailAddress, Supplier, Reference, Total...).
Without an id column, a vendor's id is made from its name, so it stays the same next import.

Vendors need a unique name, a contact email, and an IBAN that passes its country length and
mod-97 check. Their domains (taken from the contact email when none are given) must be their
own: not a webmail domain anyone can sign up to (a vendor on gmail.com is loaded with no
domain, so its invoices are always held for a person), not ours or a look-alike of ours, and
not shared with another vendor. Purchase orders need a number Nightclerk can read on an
invoice (PO-1042 style), a vendor on file, an amount over zero, a currency the policy pays in,
an approver, an unambiguous date that is not in the future, and a status of open or closed.

Without --apply nothing is written: it prints what would change, bank details first. A
changed IBAN is the commonest invoice fraud, so --apply refuses one unless
--bank-changes-confirmed is given too. With --apply the old files are copied to
var/imports/<time>/ and the new ones written; `nightclerk init` loads them into the ledger.
"""

from __future__ import annotations

import csv
import io
import json
import re
import shutil
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

from .config import Policy
from .money import iban_valid, mask_iban, normalize_iban, parse_amount
from .policy import is_lookalike
from .reader import _PO_RE

WEBMAIL = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "hotmail.co.uk", "live.com", "live.co.uk", "msn.com",
    "yahoo.com", "yahoo.co.uk", "ymail.com", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me",
    "protonmail.com", "pm.me", "gmx.com", "gmx.de", "gmx.net", "web.de", "mail.com", "zoho.com", "yandex.com",
    "yandex.ru", "fastmail.com", "hey.com", "btinternet.com", "sky.com", "virginmedia.com", "talktalk.net",
    "qq.com", "163.com", "126.com", "rediffmail.com", "orange.fr", "free.fr", "libero.it",
}
VENDOR_COLS = {
    "id": {"id", "vendorid", "vendorcode", "supplierid", "suppliercode", "contactid", "code"},
    "name": {"name", "vendor", "vendorname", "supplier", "suppliername", "contactname", "company", "companyname",
             "displayname"},
    "contact_email": {"contactemail", "email", "emailaddress", "billingemail", "accountsemail"},
    "phone": {"phone", "phonenumber", "telephone", "tel"},
    "iban": {"iban", "bankiban", "bankaccountiban", "bankaccountnumber"},
    "account_name": {"accountname", "bankaccountname", "payeename", "beneficiaryname"},
    "domains": {"domains", "domain", "emaildomain", "emaildomains", "website"},
}
PO_COLS = {
    "po_number": {"ponumber", "po", "purchaseorder", "purchaseordernumber", "ordernumber", "pono", "reference"},
    "vendor": {"vendor", "vendorid", "vendorname", "supplier", "suppliername", "contactname", "contact"},
    "amount": {"amount", "total", "pototal", "totalamount", "value"},
    "currency": {"currency", "currencycode", "ccy"},
    "approved_by": {"approvedby", "approver", "authorisedby", "authorizedby"},
    "approved_on": {"approvedon", "approvaldate", "dateapproved", "date", "issuedate", "orderdate"},
    "status": {"status", "postatus"},
    "description": {"description", "memo", "details", "item", "items"},
    "requester": {"requester", "requestedby", "raisedby", "createdby"},
}
OPEN = {"open", "approved", "authorised", "authorized", "issued", "sent"}
CLOSED = {"closed", "billed", "paid", "complete", "completed", "cancelled", "canceled", "void", "voided", "deleted",
          "draft", "submitted", "pending", "awaitingapproval", "pendingapproval"}
_EMAIL = re.compile(r"^[a-z0-9._%+'-]+@([a-z0-9-]+(\.[a-z0-9-]+)+)$")
_DOMAIN = re.compile(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")
_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_DMY = re.compile(r"^(\d{1,2}) ([A-Za-z]{3})[a-z]* (\d{4})$")
MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                      "dec"), 1)}


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    changes: list[str] = field(default_factory=list)
    bank_changes: list[str] = field(default_factory=list)
    vendors: list[dict] | None = None
    pos: list[dict] | None = None
    written: list[str] = field(default_factory=list)


def _norm_col(name: str) -> str:
    return re.sub(r"[\s_.\-]", "", name.strip().lstrip("*").lower())


def _read_csv(path: Path, cols: dict[str, set[str]], rep: Report) -> list[dict[str, str]]:
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252")
        rep.warnings.append(f"{path.name}: not UTF-8, read as Windows-1252; check names with accents")
    reader = csv.DictReader(io.StringIO(text))
    found: dict[str, str] = {}
    for header in reader.fieldnames or []:
        n = _norm_col(header)
        for want, names in cols.items():
            if n in names and want not in found:
                found[want] = header
    rows = []
    for row in reader:
        if not any((v or "").strip() for v in row.values()):
            continue
        rows.append({want: (row.get(header) or "").strip() for want, header in found.items()})
    if not found:
        rep.errors.append(f"{path.name}: no columns Nightclerk recognises (headers: {', '.join(reader.fieldnames or [])})")
    return rows


def _slug(name: str) -> str:
    return "V-" + re.sub(r"[^A-Z0-9]+", "-", name.upper()).strip("-")[:28]


def _domain_of(value: str) -> str:
    v = value.strip().lower()
    if "://" in v or v.startswith("www."):
        v = urlparse(v if "://" in v else "https://" + v).hostname or ""
    return v.removeprefix("www.").rstrip(".")


def parse_vendors(path: Path, policy: Policy, rep: Report) -> list[dict]:
    rows = _read_csv(path, VENDOR_COLS, rep)
    out: list[dict] = []
    ids, names, domains = {}, {}, {}
    for i, r in enumerate(rows, 2):  # row 1 is the header
        where = f"{path.name} row {i}"
        name = r.get("name", "")
        if not name:
            rep.errors.append(f"{where}: no vendor name")
            continue
        vid = r.get("id") or _slug(name)
        if not _ID.fullmatch(vid):
            rep.errors.append(f"{where}: id {vid!r} must be 1 to 32 letters, digits, - or _")
        if vid in ids:
            rep.errors.append(f"{where}: id {vid} is already used on row {ids[vid]}")
        ids[vid] = i
        key = re.sub(r"\W+", " ", name.lower()).strip()
        if key in names:
            rep.errors.append(f"{where}: {name} is already on row {names[key]}")
        names[key] = i
        email = r.get("contact_email", "").lower()
        m = _EMAIL.fullmatch(email)
        if not m:
            rep.errors.append(f"{where} ({name}): contact email {email!r} is missing or not an address")
        iban = normalize_iban(r.get("iban"))
        if not iban_valid(iban):
            rep.errors.append(f"{where} ({name}): {mask_iban(iban) if iban else 'no IBAN'} is not a valid IBAN "
                              "(country length and mod-97 check). Nightclerk pays by IBAN only.")
        doms = sorted({_domain_of(d) for d in re.split(r"[;,\s]+", r.get("domains", "")) if d.strip()})
        if not doms and m:
            doms = [m.group(1)]
        kept = []
        for d in doms:
            if not _DOMAIN.fullmatch(d):
                rep.errors.append(f"{where} ({name}): {d!r} is not a domain")
            elif d in WEBMAIL:
                rep.warnings.append(f"{where} ({name}): {d} is a webmail domain anyone can use, so it is not trusted as "
                                    "this vendor's. Their invoices will always be held for you.")
            elif d == policy.company_domain or is_lookalike(d, policy.company_domain):
                rep.errors.append(f"{where} ({name}): {d} is our own domain or imitates it ({policy.company_domain})")
            elif d in domains:
                rep.errors.append(f"{where} ({name}): {d} is already the domain of the vendor on row {domains[d]}; a "
                                  "domain must point to one vendor")
            else:
                domains[d] = i
                kept.append(d)
        phone = r.get("phone", "")
        if not phone:
            rep.warnings.append(f"{where} ({name}): no phone number, so the digest cannot say whom to call to check "
                                "a change of bank details")
        out.append({"id": vid, "name": name, "domains": kept, "contact_email": email, "phone": phone,
                    "iban": iban or "", "account_name": r.get("account_name") or name})
    for n, v in enumerate(out):  # a domain that imitates another vendor's: both trusted, and one a look-alike
        for w in out[n + 1:]:
            if any(is_lookalike(d, e) or is_lookalike(e, d) for d in v["domains"] for e in w["domains"]):
                rep.warnings.append(f"{v['name']} and {w['name']} have domains that look alike; check both are real")
    return out


def _parse_date(value: str) -> date | None:
    v = value.strip()
    try:
        return date.fromisoformat(v[:10])
    except ValueError:
        pass
    m = _DMY.fullmatch(v)
    if m and m.group(2).lower() in MONTHS:
        try:
            return date(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1)))
        except ValueError:
            return None
    return None


def parse_pos(path: Path, policy: Policy, vendors: list[dict], staff: set[str], rep: Report,
              today: date | None = None) -> list[dict]:
    today = today or date.today()
    rows = _read_csv(path, PO_COLS, rep)
    by_id = {v["id"]: v for v in vendors}
    by_name = {re.sub(r"\W+", " ", v["name"].lower()).strip(): v for v in vendors}
    for need in ("po_number", "vendor", "amount", "approved_by", "approved_on", "status"):
        if rows and need not in rows[0]:
            rep.errors.append(f"{path.name}: no {need.replace('_', ' ')} column")
    out: list[dict] = []
    seen: dict[str, int] = {}
    for i, r in enumerate(rows, 2):
        where = f"{path.name} row {i}"
        raw_no = r.get("po_number", "")
        m = _PO_RE.fullmatch(raw_no)
        if not m:
            rep.errors.append(f"{where}: {raw_no!r} is not a PO number Nightclerk can read on an invoice "
                              "(like PO-1042: PO and 3 to 8 digits)")
            continue
        po = f"PO-{int(m.group(1))}"
        if po in seen:
            rep.errors.append(f"{where}: {po} is already on row {seen[po]}")
        seen[po] = i
        where = f"{where} ({po})"
        ref = r.get("vendor", "")
        v = by_id.get(ref) or by_name.get(re.sub(r"\W+", " ", ref.lower()).strip())
        if not v:
            rep.errors.append(f"{where}: vendor {ref!r} is not in the vendor master")
        currency = (r.get("currency") or policy.base_currency).upper()
        if currency not in policy.allowed_currencies:
            rep.errors.append(f"{where}: currency {currency} is not one the policy pays in "
                              f"({', '.join(policy.allowed_currencies)})")
        cleaned = re.sub(r"[£$€,\s]|[A-Z]{3}", "", r.get("amount", "").upper())
        amount = parse_amount(cleaned)
        if amount is None or amount <= 0:
            rep.errors.append(f"{where}: amount {r.get('amount')!r} is not a sum over zero with at most 2 decimals")
        approver = r.get("approved_by", "").lower()
        if not _EMAIL.fullmatch(approver):
            rep.errors.append(f"{where}: approved by {approver!r} is not an email address; a PO is where a person "
                              "approved the spend, so it must name them")
        elif staff and approver not in staff:
            rep.warnings.append(f"{where}: approver {approver} is not in staff.json")
        when = _parse_date(r.get("approved_on", ""))
        if when is None:
            rep.errors.append(f"{where}: date {r.get('approved_on')!r} is missing or ambiguous; write it as "
                              "2026-11-02 or 2 Nov 2026")
        elif when > today:
            rep.errors.append(f"{where}: approved on {when}, which is in the future")
        status = re.sub(r"\s", "", r.get("status", "").lower())
        if status in OPEN:
            state = "open"
        elif status in CLOSED:
            state = "closed"
            if status not in ("closed", "billed", "paid", "complete", "completed"):
                rep.warnings.append(f"{where}: status {r.get('status')!r} is loaded as closed: nothing is paid against it")
        else:
            rep.errors.append(f"{where}: status {r.get('status')!r} is not open or closed")
            state = "?"
        out.append({"po_number": po, "vendor_id": v["id"] if v else ref, "description": r.get("description", ""),
                    "amount": f"{amount:.2f}" if amount is not None else "", "currency": currency,
                    "requester": (r.get("requester") or approver).lower(), "approved_by": approver,
                    "approved_on": when.isoformat() if when else "", "status": state})
    return out


def _load(path: Path, key: str) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))[key] if path.exists() else []


def plan(src: Path, data_dir: Path, policy: Policy, today: date | None = None) -> Report:
    rep = Report()
    vfile, pfile = src / "vendors.csv", src / "purchase_orders.csv"
    if not vfile.exists() and not pfile.exists():
        rep.errors.append(f"{src} holds neither vendors.csv nor purchase_orders.csv")
        return rep
    old_v = _load(data_dir / "vendors.json", "vendors")
    old_p = _load(data_dir / "purchase_orders.json", "purchase_orders")
    staff = {s["email"].lower() for s in _load(data_dir / "staff.json", "staff")}
    vendors = parse_vendors(vfile, policy, rep) if vfile.exists() else old_v
    pos = parse_pos(pfile, policy, vendors, staff, rep, today) if pfile.exists() else old_p
    ids = {v["id"] for v in vendors}
    if not pfile.exists():
        for p in pos:
            if p["vendor_id"] not in ids:
                rep.errors.append(f"{p['po_number']} in the current purchase_orders.json is for vendor {p['vendor_id']}, "
                                  "who is not in the new vendors.csv")
    if vfile.exists():
        before = {v["id"]: v for v in old_v}
        after = {v["id"]: v for v in vendors}
        for vid in sorted(after.keys() - before.keys()):
            rep.changes.append(f"add vendor {vid} {after[vid]['name']}")
        for vid in sorted(before.keys() - after.keys()):
            rep.changes.append(f"remove vendor {vid} {before[vid]['name']}")
        for vid in sorted(after.keys() & before.keys()):
            a, b = after[vid], before[vid]
            if normalize_iban(a["iban"]) != normalize_iban(b["iban"]):
                rep.bank_changes.append(f"{vid} {a['name']}: IBAN {mask_iban(b['iban'])} becomes {mask_iban(a['iban'])}")
            diff = [k for k in ("name", "domains", "contact_email", "phone", "account_name") if a[k] != b[k]]
            if diff:
                rep.changes.append(f"change vendor {vid}: {', '.join(diff)}")
    if pfile.exists():
        before = {p["po_number"]: p for p in old_p}
        after = {p["po_number"]: p for p in pos}
        rep.changes += [f"add {n} ({after[n]['vendor_id']}, {after[n]['amount']} {after[n]['currency']}, "
                        f"{after[n]['status']})" for n in sorted(after.keys() - before.keys())]
        rep.changes += [f"remove {n}" for n in sorted(before.keys() - after.keys())]
        rep.changes += [f"change {n}: " + ", ".join(k for k in after[n] if after[n][k] != before[n].get(k))
                        for n in sorted(after.keys() & before.keys()) if after[n] != before[n]]
    rep.vendors = vendors if vfile.exists() else None
    rep.pos = pos if pfile.exists() else None
    return rep


def apply(rep: Report, src: Path, data_dir: Path, backup_root: Path, *, bank_changes_confirmed: bool) -> None:
    if rep.errors:
        raise ValueError("an import with errors is never written")
    if rep.bank_changes and not bank_changes_confirmed:
        raise PermissionError("bank details change")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = backup_root / stamp
    day = date.today().isoformat()
    for name, key, rows, csv_name in (("vendors.json", "vendors", rep.vendors, "vendors.csv"),
                                      ("purchase_orders.json", "purchase_orders", rep.pos, "purchase_orders.csv")):
        if rows is None:
            continue
        target = data_dir / name
        if target.exists():
            backup.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, backup / name)
        note = (f"Imported from {csv_name} by `nightclerk import` on {day}. Trusted data: a person checked it. "
                + ("Bank details here are the only ones Nightclerk will ever pay." if key == "vendors" else
                   "Nightclerk only pays invoices that fit an open PO from the same vendor, in its currency, up to "
                   "the amount left on it."))
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps({"_note": note, key: rows}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(target)
        rep.written.append(str(target))
    if backup.exists():
        rep.written.append(f"old files kept in {backup}")


def totals(pos: list[dict]) -> dict[str, Decimal]:
    """What is approved and still open, per currency."""
    out: dict[str, Decimal] = {}
    for p in pos:
        if p["amount"] and p["status"] == "open":
            out[p["currency"]] = out.get(p["currency"], Decimal("0")) + Decimal(p["amount"])
    return out
