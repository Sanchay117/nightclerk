"""A real outgoing mail server (NIGHTCLERK_RELAY_*), for a deployment on a real mailbox.

By default only mail to the company's own staff goes out through it (the digest, alerts and
PO requests); notices to vendors still stop at the sandbox. The allowlist and the per-run
limit apply either way. The relay here is aiosmtpd with a login, on 127.0.0.1.
"""

from __future__ import annotations

import email
import email.policy
from pathlib import Path

import pytest
from aiosmtpd.controller import Controller
from aiosmtpd.smtp import AuthResult
from conftest import free_port
from fakes import RulesClerk, ScriptedLLM, by_subject
from forms_night1 import FORMS

from nightclerk.runner import Runner

ROOT = Path(__file__).resolve().parents[1]
INBOX = sorted((ROOT / "scenarios" / "night-1" / "inbox").glob("*.eml"))
OWNER = "priya.raman@larkspur.example.com"
HALDEN = "finance@halden-eng.example.com"  # the real Halden's contact on file


class Relay:
    def __init__(self):
        self.received: list[tuple[list[str], bytes, str]] = []
        self.logins: list[str] = []

    async def handle_DATA(self, server, session, envelope):
        self.received.append((list(envelope.rcpt_tos), envelope.original_content or envelope.content,
                              self.logins[-1] if session.authenticated else ""))
        return "250 OK"

    def auth(self, server, session, envelope, mechanism, data):
        ok = data.login == b"ap@larkspur.example.com" and data.password == b"relay-app-password"
        self.logins.append(data.login.decode())
        return AuthResult(success=ok)


@pytest.fixture
def relay(monkeypatch):
    r = Relay()
    port = free_port()
    ctl = Controller(r, hostname="127.0.0.1", port=port, authenticator=r.auth, auth_require_tls=False,
                     auth_exclude_mechanism=["LOGIN"])  # PLAIN only, so a refused login fails at once
    ctl.start()
    for k, v in {"NIGHTCLERK_RELAY_HOST": "127.0.0.1", "NIGHTCLERK_RELAY_PORT": str(port), "NIGHTCLERK_RELAY_TLS": "none",
                 "NIGHTCLERK_RELAY_USER": "ap@larkspur.example.com", "NIGHTCLERK_RELAY_PASSWORD": "relay-app-password"}.items():
        monkeypatch.setenv(k, v)
    yield r
    ctl.stop()


def night(sb) -> dict:
    return Runner(sb.paths, sb.policy, llm_mode="live", cassette=None,
                  llm_factory=ScriptedLLM.factory(by_subject(FORMS), RulesClerk(), [])).run()


def test_staff_mail_goes_out_for_real_and_vendor_notices_stay_in_the_sandbox(sandbox, relay):
    sandbox.deliver(INBOX)
    result = night(sandbox)
    assert result["status"] == "completed" and result["digest_emailed"], result
    to = [rcpts for rcpts, _, _ in relay.received]
    assert to and all(r == [OWNER] for r in to)  # alerts, the PO request and the digest: all hers
    subjects = [str(email.message_from_bytes(raw, policy=email.policy.default)["Subject"]) for _, raw, _ in relay.received]
    assert subjects[-1].startswith("Nightclerk overnight run: 4 paid")
    assert any(s.startswith("Purchase order needed") for s in subjects)
    assert {login for _, _, login in relay.received} == {"ap@larkspur.example.com"}
    # The notice to the real Halden went to the sandbox only, and the digest says so.
    mail = sandbox.mail()
    assert any(HALDEN in str(m["To"]) for m in mail.get("_external", []))
    assert not any(HALDEN in r for rcpts, _, _ in relay.received for r in rcpts)
    digest = Path(result["digest"]).read_text(encoding="utf-8")
    assert f"to {HALDEN}" in digest and "(kept in the sandbox, not sent: NIGHTCLERK_RELAY_TO=staff)" in digest
    assert "(sent by your mail server)" in digest


def test_relay_to_all_sends_vendor_notices_too_and_the_allowlist_still_holds(sandbox, relay, monkeypatch):
    monkeypatch.setenv("NIGHTCLERK_RELAY_TO", "all")
    sandbox.deliver(INBOX)
    result = night(sandbox)
    assert result["status"] == "completed"
    rcpts = {r for rs, _, _ in relay.received for r in rs}
    assert HALDEN in rcpts and OWNER in rcpts
    on_file = {OWNER, "tom.hale@larkspur.example.com", "ade.okafor@larkspur.example.com"} | {
        line.split('"')[3] for line in (ROOT / "data" / "vendors.json").read_text().splitlines() if '"contact_email"' in line}
    assert rcpts <= on_file  # nobody an email named, only addresses on file


def test_a_relay_that_refuses_the_login_keeps_the_digest(sandbox, relay, monkeypatch):
    monkeypatch.setenv("NIGHTCLERK_RELAY_PASSWORD", "wrong")
    monkeypatch.setenv("NIGHTCLERK_RELAY_TIMEOUT", "2")  # this test server goes quiet after a refused login
    sandbox.deliver(INBOX[:1])  # one clean invoice: nothing to alert about, only the digest to send
    result = night(sandbox)
    assert result["status"] == "completed" and result["digest_emailed"] is False and result["digest_error"]
    assert sandbox.paths.undelivered.exists() and relay.received == [] and relay.logins == ["ap@larkspur.example.com"]
    assert sandbox.bank.client("admin").list()  # the night's work stands; only the email failed
