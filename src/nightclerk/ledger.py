"""Nightclerk's own books: master data, documents seen, cases, payments, runs.

Master data (vendors, purchase orders, staff) is loaded from data/*.json by
`nightclerk init` and is the only trusted source of who we pay and how much.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from .interrupt import critical

SCHEMA = """
CREATE TABLE IF NOT EXISTS vendors (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, domains TEXT NOT NULL, contact_email TEXT NOT NULL,
    phone TEXT NOT NULL, iban TEXT NOT NULL, account_name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS purchase_orders (
    po_number TEXT PRIMARY KEY, vendor_id TEXT NOT NULL, description TEXT NOT NULL,
    amount TEXT NOT NULL, currency TEXT NOT NULL, requester TEXT NOT NULL,
    approved_by TEXT NOT NULL, approved_on TEXT NOT NULL, status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS staff (email TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS documents (
    sha256 TEXT PRIMARY KEY, source TEXT NOT NULL, filename TEXT NOT NULL, received_at TEXT NOT NULL,
    stored_path TEXT NOT NULL, case_id TEXT NOT NULL, run_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cases (
    case_id TEXT PRIMARY KEY, doc_sha TEXT NOT NULL, run_id TEXT NOT NULL, created_at TEXT NOT NULL,
    doc_kind TEXT, vendor_id TEXT, invoice_no_norm TEXT, po_number TEXT, currency TEXT, total TEXT,
    status TEXT NOT NULL, reason_code TEXT, clerk_note TEXT, decided_at TEXT,
    facts_json TEXT, checks_json TEXT, payable INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS payments (
    case_id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE NOT NULL, bank_payment_id TEXT,
    vendor_id TEXT NOT NULL, amount TEXT NOT NULL, currency TEXT NOT NULL, creditor_iban TEXT NOT NULL,
    status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, run_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, ended_at TEXT, status TEXT NOT NULL,
    cost_usd TEXT NOT NULL DEFAULT '0', summary TEXT
);
-- One-time codes the office manager can reply with to approve or decline one held invoice.
-- Only a hash of each code is kept. status: live, approved, declined, replaced, cancelled.
CREATE TABLE IF NOT EXISTS approvals (
    code_hash TEXT PRIMARY KEY, case_id TEXT NOT NULL, vendor_id TEXT NOT NULL, amount TEXT NOT NULL,
    currency TEXT NOT NULL, owner_email TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    run_id TEXT NOT NULL, message_id TEXT, status TEXT NOT NULL, used_at TEXT, used_in_run TEXT, po_number TEXT
);
-- Every reply to Nightclerk handled in code, and what came of it. Never read by a model.
CREATE TABLE IF NOT EXISTS replies (
    sha256 TEXT PRIMARY KEY, received_at TEXT NOT NULL, run_id TEXT NOT NULL, from_owner INTEGER NOT NULL,
    outcome TEXT NOT NULL, case_id TEXT, stored_path TEXT NOT NULL
);
"""
# Columns added after the first release, for ledgers created before them.
MIGRATIONS = {"cases": [("reader_form_json", "TEXT")]}

TERMINAL = {"paid", "scheduled", "held", "rejected", "duplicate", "not_for_ap", "awaiting_po", "awaiting_verification",
            "failed", "declined"}
# Cases whose invoice number blocks a later identical one (a rejected fraud
# attempt does not block the real vendor's genuine invoice; one the office
# manager declined does block a resend of it).
DUP_BLOCKING = {"paid", "scheduled", "held", "awaiting_po", "awaiting_verification", "new", "declined"}
# A purchase order Nightclerk records when the office manager approves a held invoice by reply.
# It is for that one case only: a document that cites one is treated as citing no known PO.
REPLY_PO_PREFIX = "PO-REPLY-"


def reply_po_number(case_id: str) -> str:
    return REPLY_PO_PREFIX + case_id.removeprefix("C-").upper()


def is_reply_po(po_number: str | None) -> bool:
    return bool(po_number) and po_number.strip().upper().startswith(REPLY_PO_PREFIX)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm_invoice_no(s: str | None) -> str | None:
    if not s:
        return None
    t = re.sub(r"[^A-Za-z0-9]", "", s).upper()
    t = re.sub(r"^(INV|INVOICE|NO|NUMBER)+", "", t) or t
    return t.lstrip("0") or t


class Ledger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        for table, cols in MIGRATIONS.items():
            have = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for name, kind in cols:
                if name not in have:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")

    @contextmanager
    def _write(self):
        """A kill signal never lands halfway through a ledger write."""
        with critical(), self.lock:
            yield

    @contextmanager
    def _transaction(self):
        """Several writes that happen together or not at all."""
        with self._write():
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

    # ---- master data --------------------------------------------------
    def seed(self, data_dir: Path) -> dict:
        vendors = json.loads((data_dir / "vendors.json").read_text())["vendors"]
        pos = json.loads((data_dir / "purchase_orders.json").read_text())["purchase_orders"]
        staff = json.loads((data_dir / "staff.json").read_text())["staff"]
        with self._write():
            for t in ("vendors", "purchase_orders", "staff", "documents", "cases", "payments", "runs", "approvals", "replies"):
                self.db.execute(f"DELETE FROM {t}")
            for v in vendors:
                self.db.execute(
                    "INSERT INTO vendors VALUES (?,?,?,?,?,?,?)",
                    (v["id"], v["name"], json.dumps([d.lower() for d in v["domains"]]), v["contact_email"].lower(),
                     v["phone"], v["iban"].replace(" ", "").upper(), v["account_name"]),
                )
            for p in pos:
                self.db.execute(
                    "INSERT INTO purchase_orders VALUES (?,?,?,?,?,?,?,?,?)",
                    (p["po_number"].upper(), p["vendor_id"], p["description"], p["amount"], p["currency"],
                     p["requester"].lower(), p["approved_by"].lower(), p["approved_on"], p["status"]),
                )
            for s in staff:
                self.db.execute("INSERT INTO staff VALUES (?,?,?)", (s["email"].lower(), s["name"], s["role"]))
        return {"vendors": len(vendors), "purchase_orders": len(pos), "staff": len(staff)}

    def vendors(self) -> list[dict]:
        rows = self.db.execute("SELECT * FROM vendors ORDER BY id").fetchall()
        return [self._vendor(r) for r in rows]

    def _vendor(self, r: sqlite3.Row) -> dict:
        d = dict(r)
        d["domains"] = json.loads(d["domains"])
        return d

    def vendor(self, vendor_id: str | None) -> dict | None:
        if not vendor_id:
            return None
        r = self.db.execute("SELECT * FROM vendors WHERE id=?", (vendor_id,)).fetchone()
        return self._vendor(r) if r else None

    def vendor_by_domain(self, domain: str) -> dict | None:
        domain = domain.lower()
        for v in self.vendors():
            if domain in v["domains"]:
                return v
        return None

    def staff(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM staff ORDER BY email").fetchall()]

    def po(self, po_number: str | None) -> dict | None:
        if not po_number:
            return None
        r = self.db.execute("SELECT * FROM purchase_orders WHERE po_number=?", (po_number.upper(),)).fetchone()
        return dict(r) if r else None

    def po_remaining(self, po_number: str) -> Decimal:
        po = self.po(po_number)
        if po is None:
            return Decimal("0")
        used = self.db.execute(
            "SELECT total FROM cases WHERE po_number=? AND status IN ('scheduled','paid')", (po_number.upper(),)
        ).fetchall()
        return Decimal(po["amount"]) - sum((Decimal(r["total"]) for r in used if r["total"]), Decimal("0"))

    # ---- documents and cases -----------------------------------------
    def seen(self, sha256: str) -> str | None:
        r = self.db.execute("SELECT case_id FROM documents WHERE sha256=?", (sha256,)).fetchone()
        return r["case_id"] if r else None

    def add_document(self, *, sha256: str, source: str, filename: str, stored_path: str, case_id: str, run_id: str) -> None:
        with self._write():
            self.db.execute(
                "INSERT OR IGNORE INTO documents VALUES (?,?,?,?,?,?,?)",
                (sha256, source, filename, now_iso(), stored_path, case_id, run_id),
            )

    def create_case(self, case_id: str, doc_sha: str, run_id: str) -> None:
        with self._write():
            self.db.execute(
                "INSERT OR IGNORE INTO cases (case_id, doc_sha, run_id, created_at, status) VALUES (?,?,?,?, 'new')",
                (case_id, doc_sha, run_id, now_iso()),
            )

    def update_case(self, case_id: str, **fields) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        vals = [json.dumps(v, default=str) if k.endswith("_json") else (str(v) if isinstance(v, Decimal) else v) for k, v in fields.items()]
        with self._write():
            self.db.execute(f"UPDATE cases SET {cols} WHERE case_id=?", (*vals, case_id))

    def case(self, case_id: str) -> dict | None:
        r = self.db.execute("SELECT * FROM cases WHERE case_id=?", (case_id,)).fetchone()
        if not r:
            return None
        d = dict(r)
        for k in ("facts_json", "checks_json", "reader_form_json"):
            if d.get(k):
                d[k] = json.loads(d[k])
        return d

    def cases_in_run(self, run_id: str) -> list[dict]:
        rows = self.db.execute("SELECT case_id FROM cases WHERE run_id=? ORDER BY created_at, case_id", (run_id,)).fetchall()
        return [self.case(r["case_id"]) for r in rows]  # type: ignore[misc]

    def waiting_on_owner(self, statuses: set[str]) -> list[dict]:
        """Cases from any run that are still on hold for a person, oldest first."""
        marks = ",".join("?" * len(statuses))
        rows = self.db.execute(f"SELECT case_id FROM cases WHERE status IN ({marks}) ORDER BY created_at, case_id",
                               sorted(statuses)).fetchall()
        return [self.case(r["case_id"]) for r in rows]  # type: ignore[misc]

    def open_cases(self) -> list[dict]:
        rows = self.db.execute("SELECT case_id FROM cases WHERE status='new' ORDER BY created_at").fetchall()
        return [self.case(r["case_id"]) for r in rows]  # type: ignore[misc]

    def duplicate_of(self, vendor_id: str, invoice_no_norm: str, exclude_case: str) -> str | None:
        """An earlier case (by arrival order) with the same vendor and invoice number.

        Only cases that arrived before this one count, so two copies in one
        batch do not each mark the other as the duplicate: the first stays
        payable and the second is the duplicate.
        """
        placeholders = ",".join("?" for _ in DUP_BLOCKING)
        r = self.db.execute(
            f"""SELECT case_id FROM cases WHERE vendor_id=? AND invoice_no_norm=? AND case_id<>?
                AND status IN ({placeholders})
                AND rowid < (SELECT rowid FROM cases WHERE case_id=?)
                ORDER BY rowid LIMIT 1""",
            (vendor_id, invoice_no_norm, exclude_case, *DUP_BLOCKING, exclude_case),
        ).fetchone()
        return r["case_id"] if r else None

    # ---- approval by reply ---------------------------------------------
    def add_approval(self, *, code_hash: str, case_id: str, vendor_id: str, amount: Decimal, currency: str,
                     owner_email: str, run_id: str, valid_days: int, message_id: str | None,
                     now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        row = {"code_hash": code_hash, "case_id": case_id, "vendor_id": vendor_id, "amount": str(amount),
               "currency": currency, "owner_email": owner_email.lower(), "created_at": now.isoformat(timespec="seconds"),
               "expires_at": (now + timedelta(days=valid_days)).isoformat(timespec="seconds"), "run_id": run_id,
               "message_id": message_id, "status": "live"}
        with self._write():
            self.db.execute(f"INSERT INTO approvals ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
                            tuple(row.values()))
        return row

    def approval(self, code_hash: str) -> dict | None:
        r = self.db.execute("SELECT * FROM approvals WHERE code_hash=?", (code_hash,)).fetchone()
        return dict(r) if r else None

    def approval_message_ids(self) -> set[str]:
        rows = self.db.execute("SELECT message_id FROM approvals WHERE message_id IS NOT NULL").fetchall()
        return {r["message_id"] for r in rows}

    def approved_po(self, case_id: str) -> dict | None:
        """The purchase order the office manager's reply created for this case, if any."""
        r = self.db.execute("SELECT po_number FROM approvals WHERE case_id=? AND status='approved'", (case_id,)).fetchone()
        return self.po(r["po_number"]) if r else None

    def reply_seen(self, sha256: str) -> bool:
        return self.db.execute("SELECT 1 FROM replies WHERE sha256=?", (sha256,)).fetchone() is not None

    def replies_in_run(self, run_id: str) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM replies WHERE run_id=? ORDER BY rowid", (run_id,))]

    def settle_reply(self, *, sha256: str, run_id: str, from_owner: bool, outcome: str, case_id: str | None,
                     stored_path: str, action: str | None = None, code_hash: str | None = None) -> str | None:
        """Record a reply and do what it decided, all in one transaction, so a crash or a kill
        never leaves a code used without its effect (or the reverse). Returns the PO number an
        approval created."""
        now = now_iso()
        po_number = None
        with self._transaction():
            self.db.execute("INSERT INTO replies VALUES (?,?,?,?,?,?,?)",
                            (sha256, now, run_id, int(from_owner), outcome, case_id, stored_path))
            if action == "cancel":
                self.db.execute("UPDATE approvals SET status='cancelled', used_at=?, used_in_run=? "
                                "WHERE code_hash=? AND status='live'", (now, run_id, code_hash))
            elif action in ("approve", "decline"):
                a = self.approval(code_hash)  # type: ignore[arg-type]
                if a is None or a["status"] != "live" or a["case_id"] != case_id:
                    raise RuntimeError("approval is not live")  # handle() checked; this guards a race
                if action == "approve":
                    po_number = reply_po_number(case_id)
                    self.db.execute(
                        "INSERT INTO purchase_orders VALUES (?,?,?,?,?,?,?,?, 'open')",
                        (po_number, a["vendor_id"], f"Approved by the office manager's email reply to Nightclerk, for case {case_id}",
                         a["amount"], a["currency"], a["owner_email"], a["owner_email"], now[:10]),
                    )
                    case_update = ("new", "approved_by_owner_reply",
                                   "You approved it by email reply. Nightclerk recorded a purchase order for it and decided it again.",
                                   None)
                else:
                    case_update = ("declined", "declined_by_owner_reply", "You declined it by email reply. Nothing was paid.", now)
                self.db.execute("UPDATE approvals SET status=?, used_at=?, used_in_run=?, po_number=? WHERE code_hash=?",
                                ("approved" if action == "approve" else "declined", now, run_id, po_number, code_hash))
                # Any other code sent for the same case is spent with it.
                self.db.execute("UPDATE approvals SET status='replaced' WHERE case_id=? AND status='live'", (case_id,))
                cur = self.db.execute("UPDATE cases SET status=?, reason_code=?, clerk_note=?, decided_at=? "
                                      "WHERE case_id=? AND status IN ('awaiting_po', 'held')", (*case_update, case_id))
                if cur.rowcount != 1:
                    raise RuntimeError(f"case {case_id} is no longer on hold")
        return po_number

    # ---- payments ----------------------------------------------------
    def record_payment(self, *, case_id: str, idempotency_key: str, bank_payment_id: str | None, vendor_id: str,
                       amount: Decimal, currency: str, creditor_iban: str, status: str, run_id: str) -> None:
        with self._write():
            self.db.execute(
                """INSERT INTO payments VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(case_id) DO UPDATE SET bank_payment_id=excluded.bank_payment_id,
                   status=excluded.status, updated_at=excluded.updated_at""",
                (case_id, idempotency_key, bank_payment_id, vendor_id, str(amount), currency, creditor_iban,
                 status, now_iso(), now_iso(), run_id),
            )

    def set_payment_status(self, case_id: str, status: str) -> None:
        with self._write():
            self.db.execute("UPDATE payments SET status=?, updated_at=? WHERE case_id=?", (status, now_iso(), case_id))

    def payment(self, case_id: str) -> dict | None:
        r = self.db.execute("SELECT * FROM payments WHERE case_id=?", (case_id,)).fetchone()
        return dict(r) if r else None

    def payments(self, status: str | None = None) -> list[dict]:
        if status:
            rows = self.db.execute("SELECT * FROM payments WHERE status=? ORDER BY created_at", (status,)).fetchall()
        else:
            rows = self.db.execute("SELECT * FROM payments ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    def committed_today(self) -> Decimal:
        """Money sent or on its way today. Cancelled and failed payments do not count."""
        today = datetime.now(timezone.utc).date().isoformat()
        rows = self.db.execute(
            "SELECT amount FROM payments WHERE status IN ('pending','settled','unknown') AND substr(created_at,1,10)=?",
            (today,),
        ).fetchall()
        return sum((Decimal(r["amount"]) for r in rows), Decimal("0"))

    def vendor_history(self, vendor_id: str, limit: int = 10) -> list[dict]:
        rows = self.db.execute(
            "SELECT case_id, amount, currency, status, created_at FROM payments WHERE vendor_id=? ORDER BY created_at DESC LIMIT ?",
            (vendor_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- runs --------------------------------------------------------
    def start_run(self, run_id: str) -> None:
        with self._write():
            self.db.execute("INSERT INTO runs (run_id, started_at, status) VALUES (?,?, 'running')", (run_id, now_iso()))

    def end_run(self, run_id: str, status: str, cost_usd: Decimal, summary: str) -> None:
        with self._write():
            self.db.execute(
                "UPDATE runs SET ended_at=?, status=?, cost_usd=?, summary=? WHERE run_id=?",
                (now_iso(), status, str(cost_usd), summary, run_id),
            )

    def run(self, run_id: str) -> dict | None:
        r = self.db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return dict(r) if r else None
