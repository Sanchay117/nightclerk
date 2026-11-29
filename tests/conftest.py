from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from nightclerk.bank.client import BankClient
from nightclerk.bank.server import create_app

TOKENS = {"agent": "agent-token-test", "kill": "kill-token-test", "admin": "admin-token-test",
          "monitor": "monitor-token-test"}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class RunningBank:
    def __init__(self, tmp: Path, **kwargs):
        self.port = free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.app = create_app(tmp / "bank.sqlite", TOKENS, **kwargs)
        config = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning")
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> "RunningBank":
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("bank did not start")
            time.sleep(0.02)
        admin = BankClient(self.url, TOKENS["admin"])
        admin.reset("50000.00", "GBP", "Test account")
        admin.close()
        return self

    def __exit__(self, *exc) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)

    def client(self, scope: str = "agent", timeout: float = 5.0) -> BankClient:
        return BankClient(self.url, TOKENS[scope], timeout=timeout)


@pytest.fixture
def bank_factory(tmp_path):
    started: list[RunningBank] = []

    def make(**kwargs) -> RunningBank:
        sub = tmp_path / f"bank{len(started)}"
        sub.mkdir()
        rb = RunningBank(sub, **kwargs).__enter__()
        started.append(rb)
        return rb

    yield make
    for rb in started:
        rb.__exit__(None, None, None)


# ---- a whole sandbox: bank, mail server, seeded ledger, in a temp var/ -------
class Sandbox:
    def __init__(self, paths, policy, bank: RunningBank):
        self.paths = paths
        self.policy = policy
        self.bank = bank

    def deliver(self, files):
        from nightclerk.cli import _deliver

        return _deliver(self.paths, [Path(f) for f in files])

    def mail(self) -> dict[str, list]:
        """Every message the mail server stored, by mailbox folder name."""
        import email
        import email.policy
        import mailbox

        def read(box: Path) -> list:
            md = mailbox.Maildir(box, factory=None, create=False)
            return [email.message_from_bytes(md.get_bytes(k), policy=email.policy.default) for k in md.iterkeys()]

        out: dict[str, list] = {}
        for box in sorted(p for p in self.paths.mail.iterdir() if p.is_dir()):
            if box.name == "_external":  # one Maildir per outside address, all captured, none relayed
                out["_external"] = [m for sub in sorted(box.iterdir()) if sub.is_dir() for m in read(sub)]
            else:
                out[box.name] = read(box)
        return out


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    import json

    from nightclerk.config import get_paths, load_policy
    from nightclerk.ledger import Ledger
    from nightclerk.mail import server as mail_server

    var = tmp_path / "var"
    monkeypatch.setenv("NIGHTCLERK_VAR", str(var))
    bank = RunningBank(tmp_path, settle_delay=0.3).__enter__()
    monkeypatch.setenv("NIGHTCLERK_BANK_URL", bank.url)
    port = free_port()
    monkeypatch.setenv("NIGHTCLERK_SMTP_PORT", str(port))
    paths = get_paths()
    paths.ensure()
    paths.secrets_file.write_text(json.dumps(TOKENS))
    policy = load_policy()
    ctl = mail_server.start(paths.mail, policy.company_domain, "127.0.0.1", port)
    Ledger(paths.ledger_db).seed(paths.data)
    yield Sandbox(paths, policy, bank)
    ctl.stop()
    bank.__exit__(None, None, None)
