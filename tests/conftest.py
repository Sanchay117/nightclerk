from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from nightclerk.bank.client import BankClient
from nightclerk.bank.server import create_app

TOKENS = {"agent": "agent-token-test", "kill": "kill-token-test", "admin": "admin-token-test"}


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
