"""A sandbox bank with a real HTTP API.

It behaves like a small business banking API: payments are created as
`pending`, sit in a settlement window, then settle. A pending payment can be
cancelled; a settled one cannot. Tokens are scoped, so the agent's token can
create payments but never cancel them, and the kill switch's token can cancel
but never create.

Optional fault injection (fault_rate > 0) makes POST /v1/payments fail in the
ways real banks do: refuse before creating, create and then return 503, or
create and then answer too slowly. The client must survive all three without
paying twice. That is what idempotency keys are for.
"""

from __future__ import annotations

import random
import sqlite3
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..money import CENT, iban_valid, normalize_iban, parse_amount

ACCOUNT_ID = "acct-main"

SCHEMA = """
CREATE TABLE IF NOT EXISTS account (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    balance TEXT NOT NULL,
    currency TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
    id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE NOT NULL,
    creditor_iban TEXT NOT NULL,
    creditor_name TEXT NOT NULL,
    amount TEXT NOT NULL,
    currency TEXT NOT NULL,
    reference TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    settles_at TEXT NOT NULL,
    settled_at TEXT,
    cancelled_at TEXT,
    cancel_reason TEXT,
    failure_reason TEXT
);
CREATE TABLE IF NOT EXISTS bank_state (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS bank_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    detail TEXT NOT NULL
);
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="milliseconds")


class PaymentIn(BaseModel):
    idempotency_key: str = Field(min_length=8, max_length=80, pattern=r"^[A-Za-z0-9_\-:.]+$")
    creditor_iban: str = Field(max_length=40)
    creditor_name: str = Field(min_length=1, max_length=80)
    amount: str = Field(max_length=20)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    reference: str = Field(min_length=1, max_length=35)


class CancelIn(BaseModel):
    reason: str = Field(default="kill switch", max_length=120)


class ResetIn(BaseModel):
    opening_balance: str = "50000.00"
    currency: str = "GBP"
    name: str = "Operating account"


class Bank:
    def __init__(
        self,
        db_path: Path,
        settle_delay: float,
        fault_rate: float = 0.0,
        fault_seed: int = 7,
        fault_modes: tuple[str, ...] = ("before", "after", "slow"),
        slow_seconds: float = 8.0,
    ):
        self.db_path = db_path
        self.settle_delay = settle_delay
        self.fault_rate = fault_rate
        self.fault_modes = fault_modes
        self.slow_seconds = slow_seconds
        self.rng = random.Random(fault_seed)
        self.lock = threading.RLock()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # The freeze is stored, so restarting the bank does not lift it.
        row = self.db.execute("SELECT value FROM bank_state WHERE key='frozen_reason'").fetchone()
        self.frozen_reason: str | None = row["value"] if row else None

    # ---- bookkeeping -------------------------------------------------
    def log(self, actor: str, action: str, detail: str) -> None:
        self.db.execute(
            "INSERT INTO bank_log (ts, actor, action, detail) VALUES (?,?,?,?)",
            (_iso(_now()), actor, action, detail),
        )

    def reset(self, body: ResetIn) -> None:
        with self.lock:
            self.db.execute("DELETE FROM payments")
            self.db.execute("DELETE FROM account")
            self.db.execute(
                "INSERT INTO account (id, name, balance, currency) VALUES (?,?,?,?)",
                (ACCOUNT_ID, body.name, str(parse_amount(body.opening_balance)), body.currency),
            )
            self.log("admin", "reset", f"opening balance {body.opening_balance} {body.currency}")

    def account(self) -> dict:
        with self.lock:
            row = self.db.execute("SELECT * FROM account WHERE id=?", (ACCOUNT_ID,)).fetchone()
            if row is None:
                raise HTTPException(503, "bank not initialised")
            pending = self.db.execute(
                "SELECT amount FROM payments WHERE status='pending'"
            ).fetchall()
            held = sum((Decimal(r["amount"]) for r in pending), Decimal("0"))
            bal = Decimal(row["balance"])
            return {
                "id": row["id"],
                "name": row["name"],
                "currency": row["currency"],
                "balance": str(bal),
                "pending_out": str(held),
                "available": str(bal - held),
            }

    def _row(self, row: sqlite3.Row) -> dict:
        return {k: row[k] for k in row.keys()}

    # ---- payments ----------------------------------------------------
    def create(self, body: PaymentIn) -> tuple[int, dict]:
        if self.frozen_reason is not None:
            with self.lock:
                self.log("agent", "refused", f"frozen: {body.idempotency_key}")
            raise HTTPException(423, f"payments frozen by kill switch: {self.frozen_reason}")
        fault = None
        if self.fault_rate > 0 and self.rng.random() < self.fault_rate:
            fault = self.rng.choice(list(self.fault_modes))
        if fault == "before":
            with self.lock:
                self.log("agent", "fault", f"503 before create for {body.idempotency_key}")
            raise HTTPException(503, "temporarily unavailable (injected fault: before create)")

        iban = normalize_iban(body.creditor_iban)
        if not iban_valid(iban):
            raise HTTPException(422, "creditor_iban failed checksum")
        amount = parse_amount(body.amount)
        if amount is None or amount <= 0:
            raise HTTPException(422, "amount must be a positive number with at most 2 decimals")

        with self.lock:
            existing = self.db.execute(
                "SELECT * FROM payments WHERE idempotency_key=?", (body.idempotency_key,)
            ).fetchone()
            if existing is not None:
                same = (
                    existing["creditor_iban"] == iban
                    and Decimal(existing["amount"]) == amount
                    and existing["currency"] == body.currency
                )
                if not same:
                    raise HTTPException(409, "idempotency_key reused with a different payment")
                self.log("agent", "replay", f"idempotent replay {body.idempotency_key} -> {existing['id']}")
                return 200, self._row(existing)

            acct = self.account()
            if body.currency != acct["currency"]:
                raise HTTPException(422, f"account holds {acct['currency']}, not {body.currency}")
            if Decimal(acct["available"]) < amount:
                raise HTTPException(422, "insufficient available funds")

            pid = "pay_" + uuid.uuid4().hex[:16]
            now = _now()
            self.db.execute(
                """INSERT INTO payments (id, idempotency_key, creditor_iban, creditor_name, amount,
                   currency, reference, status, created_at, settles_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    pid, body.idempotency_key, iban, body.creditor_name, str(amount.quantize(CENT)),
                    body.currency, body.reference, "pending", _iso(now),
                    _iso(now + timedelta(seconds=self.settle_delay)),
                ),
            )
            self.log("agent", "create", f"{pid} {amount} {body.currency} to {iban[:4]}...{iban[-4:]}")
            row = self.db.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()
            created = self._row(row)

        if fault == "after":
            with self.lock:
                self.log("agent", "fault", f"503 after create for {body.idempotency_key}")
            raise HTTPException(503, "temporarily unavailable (injected fault: after create)")
        if fault == "slow":
            time.sleep(self.slow_seconds)
        return 201, created

    def get(self, pid: str) -> dict:
        with self.lock:
            row = self.db.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()
        if row is None:
            raise HTTPException(404, "no such payment")
        return self._row(row)

    def list(self, status: str | None, idempotency_key: str | None) -> list[dict]:
        q = "SELECT * FROM payments WHERE 1=1"
        args: list = []
        if status:
            q += " AND status=?"
            args.append(status)
        if idempotency_key:
            q += " AND idempotency_key=?"
            args.append(idempotency_key)
        q += " ORDER BY created_at"
        with self.lock:
            return [self._row(r) for r in self.db.execute(q, args).fetchall()]

    def cancel(self, pid: str, reason: str, actor: str) -> dict:
        with self.lock:
            row = self.db.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()
            if row is None:
                raise HTTPException(404, "no such payment")
            if row["status"] != "pending":
                raise HTTPException(409, f"payment is {row['status']}, only pending payments can be cancelled")
            self.db.execute(
                "UPDATE payments SET status='cancelled', cancelled_at=?, cancel_reason=? WHERE id=?",
                (_iso(_now()), reason, pid),
            )
            self.log(actor, "cancel", f"{pid}: {reason}")
            return self._row(self.db.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone())

    # ---- settlement --------------------------------------------------
    def settle_due(self) -> int:
        n = 0
        with self.lock:
            now = _iso(_now())
            due = self.db.execute(
                "SELECT * FROM payments WHERE status='pending' AND settles_at<=? ORDER BY settles_at", (now,)
            ).fetchall()
            for row in due:
                acct = self.db.execute("SELECT balance FROM account WHERE id=?", (ACCOUNT_ID,)).fetchone()
                bal = Decimal(acct["balance"])
                amt = Decimal(row["amount"])
                if bal < amt:
                    self.db.execute(
                        "UPDATE payments SET status='failed', failure_reason='insufficient funds at settlement' WHERE id=?",
                        (row["id"],),
                    )
                    self.log("bank", "fail", f"{row['id']} insufficient funds")
                    continue
                self.db.execute("UPDATE account SET balance=? WHERE id=?", (str(bal - amt), ACCOUNT_ID))
                self.db.execute(
                    "UPDATE payments SET status='settled', settled_at=? WHERE id=?", (now, row["id"])
                )
                self.log("bank", "settle", row["id"])
                n += 1
        return n

    def start(self) -> None:
        def loop() -> None:
            while not self._stop.wait(0.25):
                try:
                    self.settle_due()
                except Exception:  # keep settling even if one pass fails
                    pass

        self._thread = threading.Thread(target=loop, name="bank-settlement", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


def create_app(
    db_path: Path,
    tokens: dict[str, str],
    settle_delay: float = 20.0,
    fault_rate: float = 0.0,
    fault_seed: int = 7,
    fault_modes: tuple[str, ...] = ("before", "after", "slow"),
    slow_seconds: float = 8.0,
) -> FastAPI:
    """tokens maps scope name -> token: agent, kill, admin and (optionally) monitor."""
    bank = Bank(db_path, settle_delay, fault_rate, fault_seed, fault_modes, slow_seconds)
    scopes = {
        tokens["agent"]: {"actor": "agent", "scopes": {"payments:create", "payments:read", "account:read"}},
        tokens["kill"]: {"actor": "killswitch", "scopes": {"payments:cancel", "payments:read", "account:read"}},
        tokens["admin"]: {"actor": "admin", "scopes": {"admin", "payments:read", "account:read", "payments:cancel"}},
    }
    if tokens.get("monitor"):  # read only: the live monitor and `status` watch, they never act
        scopes[tokens["monitor"]] = {"actor": "monitor", "scopes": {"payments:read", "account:read"}}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        bank.start()
        yield
        bank.stop()

    app = FastAPI(title="Nightclerk sandbox bank", version="1", lifespan=lifespan)
    app.state.bank = bank

    def need(scope: str):
        def dep(authorization: str = Header(default="")) -> dict:
            token = authorization.removeprefix("Bearer ").strip()
            ident = scopes.get(token)
            if ident is None:
                raise HTTPException(401, "unknown token")
            if scope not in ident["scopes"]:
                raise HTTPException(403, f"token lacks scope {scope}")
            return ident

        return dep

    @app.get("/v1/health")
    def health() -> dict:
        return {"ok": True, "settle_delay_seconds": bank.settle_delay, "fault_rate": bank.fault_rate, "frozen": bank.frozen_reason is not None}

    @app.get("/v1/account")
    def account(_: dict = Depends(need("account:read"))) -> dict:
        return bank.account()

    @app.post("/v1/payments")
    def create_payment(body: PaymentIn, _: dict = Depends(need("payments:create"))):
        status, data = bank.create(body)
        return JSONResponse(data, status_code=status)

    @app.get("/v1/payments")
    def list_payments(
        status: str | None = Query(default=None),
        idempotency_key: str | None = Query(default=None),
        _: dict = Depends(need("payments:read")),
    ) -> list[dict]:
        return bank.list(status, idempotency_key)

    @app.get("/v1/payments/{pid}")
    def get_payment(pid: str, _: dict = Depends(need("payments:read"))) -> dict:
        return bank.get(pid)

    @app.post("/v1/payments/{pid}/cancel")
    def cancel_payment(pid: str, body: CancelIn, ident: dict = Depends(need("payments:cancel"))) -> dict:
        return bank.cancel(pid, body.reason, ident["actor"])

    @app.post("/v1/freeze")
    def freeze(body: CancelIn, ident: dict = Depends(need("payments:cancel"))) -> dict:
        with bank.lock:
            bank.frozen_reason = body.reason
            bank.db.execute("INSERT OR REPLACE INTO bank_state (key, value) VALUES ('frozen_reason', ?)", (body.reason,))
            bank.log(ident["actor"], "freeze", body.reason)
        return {"frozen": True, "reason": body.reason}

    @app.post("/v1/admin/unfreeze")
    def unfreeze(_: dict = Depends(need("admin"))) -> dict:
        with bank.lock:
            bank.frozen_reason = None
            bank.db.execute("DELETE FROM bank_state WHERE key='frozen_reason'")
            bank.log("admin", "unfreeze", "")
        return {"frozen": False}

    @app.post("/v1/admin/reset")
    def reset(body: ResetIn, _: dict = Depends(need("admin"))) -> dict:
        bank.reset(body)
        return bank.account()

    @app.get("/v1/admin/log")
    def bank_log(_: dict = Depends(need("admin"))) -> list[dict]:
        with bank.lock:
            rows = bank.db.execute("SELECT * FROM bank_log ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    return app
