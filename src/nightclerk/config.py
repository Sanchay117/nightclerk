"""Settings, paths and the payment policy.

Everything that limits what the agent may do lives in data/policy.toml and is
read here into a frozen dataclass. The model never sees or edits these values.
"""

from __future__ import annotations

import json
import os
import secrets
import tomllib
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path


def project_root() -> Path:
    """The folder that holds data/ and scenarios/ (the repo root)."""
    env = os.environ.get("NIGHTCLERK_ROOT")
    if env:
        return Path(env).resolve()
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "data" / "policy.toml").exists():
            return parent
    return Path.cwd()


def load_dotenv(path: Path | None = None) -> None:
    """Minimal .env loader. Existing environment variables always win."""
    path = path or project_root() / ".env"
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class Paths:
    root: Path
    var: Path
    data_dir: Path | None = None  # NIGHTCLERK_DATA: your own company's policy and records

    @property
    def data(self) -> Path:
        return self.data_dir or self.root / "data"

    @property
    def sample_data(self) -> bool:
        """True when running on the fictional company in the repo's data/ (the demo's)."""
        return self.data.resolve() == (self.root / "data").resolve()

    @property
    def mail(self) -> Path:
        return self.var / "mail"

    @property
    def drop(self) -> Path:
        return self.var / "drop"

    @property
    def ledger_db(self) -> Path:
        return self.var / "ledger.sqlite"

    @property
    def bank_db(self) -> Path:
        return self.var / "bank.sqlite"

    @property
    def kill_file(self) -> Path:
        return self.var / "KILL"

    @property
    def agent_pid(self) -> Path:
        return self.var / "agent.pid"

    @property
    def undelivered(self) -> Path:
        """Digests whose email failed, one JSON line each, until a later digest reaches her."""
        return self.var / "undelivered-digests.jsonl"

    @property
    def secrets_file(self) -> Path:
        return self.var / "sandbox-secrets.json"

    @property
    def traces(self) -> Path:
        return self.var / "traces"

    @property
    def current_run(self) -> Path:
        return self.var / "current_run"

    @property
    def digests(self) -> Path:
        return self.var / "digests"

    @property
    def cassettes(self) -> Path:
        return self.var / "cassettes"

    def ensure(self) -> None:
        for p in (self.var, self.mail, self.drop, self.traces, self.digests, self.cassettes):
            p.mkdir(parents=True, exist_ok=True)


def get_paths() -> Paths:
    root = project_root()
    var = Path(os.environ.get("NIGHTCLERK_VAR", root / "var")).resolve()
    data = os.environ.get("NIGHTCLERK_DATA")
    return Paths(root=root, var=var, data_dir=(root / data).resolve() if data else None)


@dataclass(frozen=True)
class Policy:
    company_name: str
    company_domain: str
    ap_mailbox: str
    owner_email: str
    owner_phone: str
    base_currency: str
    per_payment_max: Decimal
    daily_max: Decimal
    amount_tolerance: Decimal
    max_document_chars: int
    max_outbound_per_run: int
    max_owner_alerts_per_run: int
    fraud_signals_pause_threshold: int
    llm_budget_usd: Decimal
    max_clerk_turns: int
    bank_retry_attempts: int
    reconcile_wait_seconds: int
    allowed_currencies: tuple[str, ...] = field(default_factory=tuple)
    approval_valid_days: int = 14  # how long a reply code in a PO request stays usable


def load_policy(path: Path | None = None) -> Policy:
    path = path or get_paths().data / "policy.toml"
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    c, m, lim = raw["company"], raw["money"], raw["limits"]
    return Policy(
        company_name=c["name"],
        company_domain=c["domain"].lower(),
        ap_mailbox=c["ap_mailbox"].lower(),
        owner_email=c["owner_email"].lower(),
        owner_phone=c["owner_phone"],
        base_currency=m["base_currency"],
        per_payment_max=Decimal(str(m["per_payment_max"])),
        daily_max=Decimal(str(m["daily_max"])),
        amount_tolerance=Decimal(str(m["amount_tolerance"])),
        allowed_currencies=tuple(m["allowed_currencies"]),
        max_document_chars=int(lim["max_document_chars"]),
        max_outbound_per_run=int(lim["max_outbound_per_run"]),
        max_owner_alerts_per_run=int(lim["max_owner_alerts_per_run"]),
        fraud_signals_pause_threshold=int(lim["fraud_signals_pause_threshold"]),
        llm_budget_usd=Decimal(str(lim["llm_budget_usd"])),
        max_clerk_turns=int(lim["max_clerk_turns"]),
        bank_retry_attempts=int(lim["bank_retry_attempts"]),
        reconcile_wait_seconds=int(lim["reconcile_wait_seconds"]),
        approval_valid_days=int(lim.get("approval_valid_days", 14)),
    )


@dataclass(frozen=True)
class SandboxSecrets:
    """Tokens for the local sandbox bank, generated per install, never in git.

    agent: may create and read payments. It cannot cancel.
    kill: may cancel and read payments. It cannot create.
    admin: may seed and reset the sandbox. Only `nightclerk init` uses it.
    monitor: may read payments and the account. It cannot create or cancel.
      The live monitor and `status` use it.
    """

    agent: str
    kill: str
    admin: str
    monitor: str


TOKEN_NAMES = ("agent", "kill", "admin", "monitor")


def sandbox_secrets(create: bool = False) -> SandboxSecrets:
    p = get_paths().secrets_file
    if not p.exists():
        if not create:
            raise FileNotFoundError(f"{p} is missing. Run `nightclerk init` first.")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{}", encoding="utf-8")
    data = json.loads(p.read_text(encoding="utf-8"))
    missing = [k for k in TOKEN_NAMES if k not in data]
    if missing:  # a new install, or one from before the monitor had its own token
        data.update({k: secrets.token_urlsafe(24) for k in missing})
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.chmod(p, 0o600)
    return SandboxSecrets(**{k: data[k] for k in TOKEN_NAMES})


def env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(name, default)


BANK_URL_DEFAULT = "http://127.0.0.1:8765"
SMTP_HOST_DEFAULT = "127.0.0.1"
SMTP_PORT_DEFAULT = 2525


def bank_url() -> str:
    return env("NIGHTCLERK_BANK_URL", BANK_URL_DEFAULT) or BANK_URL_DEFAULT


def smtp_addr() -> tuple[str, int]:
    host = env("NIGHTCLERK_SMTP_HOST", SMTP_HOST_DEFAULT) or SMTP_HOST_DEFAULT
    port = int(env("NIGHTCLERK_SMTP_PORT", str(SMTP_PORT_DEFAULT)) or SMTP_PORT_DEFAULT)
    return host, port


@dataclass(frozen=True)
class Relay:
    """A real outgoing mail server, for a deployment on your own mailbox. Without one, every
    email Nightclerk writes goes to the sandbox mail server and stays on this machine.

    to = "staff" (the default): only mail to your own staff goes out for real (the digest,
    alerts, PO requests); notices to vendors still go to the sandbox. "all": vendors too.
    The allowlist does not change either way: only addresses on file, 10 per run."""

    host: str
    port: int
    user: str
    password: str = field(repr=False)
    tls: str = "starttls"  # starttls | ssl (none only for a server on this machine, for tests)
    to: str = "staff"
    timeout: float = 20.0


def relay_settings() -> Relay | None:
    host = env("NIGHTCLERK_RELAY_HOST")
    if not host:
        return None
    user, password = env("NIGHTCLERK_RELAY_USER"), env("NIGHTCLERK_RELAY_PASSWORD")
    if not user or not password:
        raise ValueError("NIGHTCLERK_RELAY_HOST is set, so NIGHTCLERK_RELAY_USER and NIGHTCLERK_RELAY_PASSWORD "
                         "must be set too (see .env.example)")
    tls = (env("NIGHTCLERK_RELAY_TLS", "starttls") or "starttls").lower()
    if tls not in ("starttls", "ssl", "none") or (tls == "none" and host not in ("127.0.0.1", "localhost", "::1")):
        raise ValueError("NIGHTCLERK_RELAY_TLS must be starttls or ssl (none only for a server on this machine)")
    to = (env("NIGHTCLERK_RELAY_TO", "staff") or "staff").lower()
    if to not in ("staff", "all"):
        raise ValueError("NIGHTCLERK_RELAY_TO must be staff or all")
    port = int(env("NIGHTCLERK_RELAY_PORT") or (465 if tls == "ssl" else 587))
    timeout = float(env("NIGHTCLERK_RELAY_TIMEOUT") or 20)
    return Relay(host=host, port=port, user=user, password=password, tls=tls, to=to, timeout=timeout)
