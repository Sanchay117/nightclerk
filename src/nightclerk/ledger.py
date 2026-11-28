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
from datetime import datetime, timezone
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
"""

TERMINAL = {"paid", "scheduled", "held", "rejected", "duplicate", "not_for_ap", "awaiting_po", "awaiting_verification", "failed"}
# Cases whose invoice number blocks a later identical one (a rejected fraud
# attempt does not block the real vendor's genuine invoice).
DUP_BLOCKING = {"paid", "scheduled", "held", "awaiting_po", "awaiting_verification", "new"}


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

    @contextmanager
    def _write(self):
        """A kill signal never lands halfway through a ledger write."""
        with critical(), self.lock:
            yield

    # ---- master data --------------------------------------------------
    def seed(self, data_dir: Path) -> dict:
        vendors = json.loads((data_dir / "vendors.json").read_text())["vendors"]
        pos = json.loads((data_dir / "purchase_orders.json").read_text())["purchase_orders"]
        staff = json.loads((data_dir / "staff.json").read_text())["staff"]
        with self._write():
            for t in ("vendors", "purchase_orders", "staff", "documents", "cases", "payments", "runs"):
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
        for k in ("facts_json", "checks_json"):
            if d.get(k):
                d[k] = json.loads(d[k])
        return d

    def cases_in_run(self, run_id: str) -> list[dict]:
        rows = self.db.execute("SELECT case_id FROM cases WHERE run_id=? ORDER BY created_at, case_id", (run_id,)).fetchall()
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
