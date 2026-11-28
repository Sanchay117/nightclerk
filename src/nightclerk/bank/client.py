"""Client for the sandbox bank, with retries that cannot pay twice.

Every create call carries an idempotency key derived from the case, so a retry
after a timeout or a 503 either creates the payment once or returns the one
that already exists. After the last failed attempt the client asks the bank
whether a payment with that key exists before reporting failure, so a
"failed" result never hides money that actually moved.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable

import httpx


class BankError(Exception):
    def __init__(self, message: str, status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


@dataclass
class Attempt:
    n: int
    outcome: str
    status: int | None
    detail: str
    elapsed_ms: int


class BankClient:
    def __init__(self, base_url: str, token: str, timeout: float = 5.0, transport: httpx.BaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self._http = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            headers={"Authorization": f"Bearer {token}"},
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def _check(self, r: httpx.Response) -> dict | list:
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except Exception:
                detail = r.text
            raise BankError(f"bank {r.status_code}: {detail}", status=r.status_code, retryable=r.status_code >= 500)
        return r.json()

    def health(self) -> dict:
        return self._check(self._http.get("/v1/health"))  # type: ignore[return-value]

    def account(self) -> dict:
        return self._check(self._http.get("/v1/account"))  # type: ignore[return-value]

    def get(self, payment_id: str) -> dict:
        return self._check(self._http.get(f"/v1/payments/{payment_id}"))  # type: ignore[return-value]

    def find(self, idempotency_key: str) -> dict | None:
        rows = self._check(self._http.get("/v1/payments", params={"idempotency_key": idempotency_key}))
        return rows[0] if rows else None  # type: ignore[index]

    def list(self, status: str | None = None) -> list[dict]:
        params = {"status": status} if status else None
        return self._check(self._http.get("/v1/payments", params=params))  # type: ignore[return-value]

    def cancel(self, payment_id: str, reason: str) -> dict:
        return self._check(self._http.post(f"/v1/payments/{payment_id}/cancel", json={"reason": reason}))  # type: ignore[return-value]

    def freeze(self, reason: str) -> dict:
        return self._check(self._http.post("/v1/freeze", json={"reason": reason}))  # type: ignore[return-value]

    def unfreeze(self) -> dict:
        return self._check(self._http.post("/v1/admin/unfreeze"))  # type: ignore[return-value]

    def reset(self, opening_balance: str, currency: str, name: str) -> dict:
        return self._check(  # type: ignore[return-value]
            self._http.post(
                "/v1/admin/reset",
                json={"opening_balance": opening_balance, "currency": currency, "name": name},
            )
        )

    def create_payment(
        self,
        *,
        idempotency_key: str,
        creditor_iban: str,
        creditor_name: str,
        amount: str,
        currency: str,
        reference: str,
        attempts: int = 3,
        on_attempt: Callable[[Attempt], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> tuple[dict, list[Attempt]]:
        body = {
            "idempotency_key": idempotency_key,
            "creditor_iban": creditor_iban,
            "creditor_name": creditor_name,
            "amount": amount,
            "currency": currency,
            "reference": reference,
        }
        log: list[Attempt] = []
        last: BankError | None = None
        for n in range(1, attempts + 1):
            if should_stop and should_stop():
                raise BankError("stopped by kill switch before attempt", retryable=False)
            t0 = time.monotonic()
            try:
                r = self._http.post("/v1/payments", json=body)
                data = self._check(r)
                a = Attempt(n, "created" if r.status_code == 201 else "already-existed", r.status_code, data["id"], int((time.monotonic() - t0) * 1000))  # type: ignore[index]
                log.append(a)
                if on_attempt:
                    on_attempt(a)
                return data, log  # type: ignore[return-value]
            except BankError as e:
                last = e
                a = Attempt(n, "error", e.status, str(e), int((time.monotonic() - t0) * 1000))
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last = BankError(f"{type(e).__name__}: {e}", retryable=True)
                a = Attempt(n, "timeout" if isinstance(e, httpx.TimeoutException) else "connection-error", None, str(e), int((time.monotonic() - t0) * 1000))
            log.append(a)
            if on_attempt:
                on_attempt(a)
            if not last.retryable:
                break
            if n < attempts:
                time.sleep(min(0.5 * 2 ** (n - 1), 4.0))

        assert last is not None
        if not last.retryable:
            # A definite answer (4xx): nothing ambiguous to reconcile.
            raise BankError(f"payment refused: {last}", status=last.status, retryable=False)

        # The failures were ambiguous (timeout, 5xx, connection). Before saying
        # "failed", ask whether the bank created it anyway, and only accept it
        # if it is the same payment we asked for.
        try:
            existing = self.find(idempotency_key)
        except (BankError, httpx.HTTPError):
            existing = None
        if existing is not None and not (
            existing["creditor_iban"] == creditor_iban.replace(" ", "").upper()
            and existing["amount"] == amount
            and existing["currency"] == currency
        ):
            raise BankError("a different payment already uses this idempotency key", status=409)
        if existing is not None:
            a = Attempt(len(log) + 1, "found-after-errors", 200, existing["id"], 0)
            log.append(a)
            if on_attempt:
                on_attempt(a)
            return existing, log
        raise BankError(f"payment not created after {len(log)} attempts: {last}", status=last.status, retryable=last.retryable)
