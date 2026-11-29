"""`nightclerk fetch`: copy new mail from a real mailbox, and change nothing in it.

Every test runs the real client (imaplib, through the read-only wrapper) against
tests/imap_server.py, a small IMAP server that records each command it is sent and carries
out the ones that change a mailbox, so a slip would show as a changed mailbox too.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from fakes import RulesClerk, ScriptedLLM, by_subject
from forms_night1 import FORMS
from imap_server import FakeImapServer

from nightclerk.cli import owner_reply
from nightclerk.config import Paths
from nightclerk.fetch import (FetchError, ImapSettings, ReadOnlyIMAP4, ReadOnlyViolation, connect, fetch,
                              sender_auth, settings_from_env)
from nightclerk.ledger import Ledger
from nightclerk.parse import message_digest, parse_email
from nightclerk.replies import code_hash
from nightclerk.runner import Runner, case_id_for

ROOT = Path(__file__).resolve().parents[1]
NIGHT1 = ROOT / "scenarios" / "night-1" / "inbox"
NORTHGATE = NIGHT1 / "01-northgate-inv-20931.eml"
FERNBANK = NIGHT1 / "09-fernbank-fc-0419-no-po.eml"
READ_ONLY = {"CAPABILITY", "LOGIN", "EXAMINE", "UID SEARCH", "UID FETCH (UID RFC822.SIZE)",
             "UID FETCH (UID BODY.PEEK[])", "LOGOUT"}
NOW = datetime(2026, 11, 29, 6, 0, tzinfo=timezone.utc)


def ar(verdict: str | None, domain: str = "northgate-print.example.com", server: str = "mx.fake.test") -> bytes:
    """An Authentication-Results header as the receiving server writes it."""
    if verdict is None:
        return b""
    if verdict == "pass":
        body = (f"dkim=pass header.i=@{domain} header.s=s1; spf=pass (sender permitted) smtp.mailfrom=billing@{domain}; "
                f"dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from={domain}")
    else:
        body = (f"dkim=none; spf=fail (not permitted) smtp.mailfrom=x@mailer.example.net; "
                f"dmarc=fail (p=REJECT dis=REJECT) header.from={domain}")
    return f"Authentication-Results: {server};\n\t{body}\n".encode()


def invoice(n: int, verdict: str | None = "pass") -> bytes:
    return ar(verdict) + (f"From: Northgate <accounts@northgate-print.example.com>\nTo: ap@larkspur.example.com\n"
                          f"Subject: Invoice {n}\nMessage-ID: <inv-{n}@northgate-print.example.com>\n\n"
                          f"Invoice {n}, total 10.00\n").encode()


@pytest.fixture
def imap():
    srv = FakeImapServer()
    port = srv.start()
    s = ImapSettings(host="127.0.0.1", port=port, user=srv.user, password=srv.password, tls="none")
    yield srv, s
    srv.stop()


@pytest.fixture
def paths(tmp_path) -> Paths:
    p = Paths(root=ROOT, var=tmp_path / "var")
    p.ensure()
    return p


def inbox(paths: Paths) -> list[bytes]:
    new = paths.mail / "ap" / "new"
    return [f.read_bytes() for f in sorted(new.iterdir())] if new.exists() else []


def test_the_first_fetch_only_sets_a_starting_point(imap, paths):
    srv, s = imap
    for n in range(3):
        srv.add(invoice(n))
    before = srv.snapshot()
    out = fetch(paths, s, now=NOW)
    assert out["copied"] == [] and out["starting_point"] == 3
    assert inbox(paths) == []  # the three already there are an old backlog: never paid by surprise
    assert any("starting point set at UID 3" in line for line in out["lines"])
    assert srv.snapshot() == before and set(srv.commands) <= READ_ONLY


def test_new_mail_is_copied_in_order_and_the_mailbox_is_not_changed(imap, paths):
    srv, s = imap
    srv.add(invoice(0))
    fetch(paths, s, now=NOW)
    for n in (1, 2):
        srv.add(invoice(n))
    before = srv.snapshot()
    out = fetch(paths, s, now=NOW)
    assert [c["uid"] for c in out["copied"]] == [2, 3]
    copies = inbox(paths)
    assert [re.search(rb"Subject: (.*)", c).group(1).strip() for c in copies] == [b"Invoice 1", b"Invoice 2"]
    assert all(c.startswith(b"X-Nightclerk-Fetched: imap; uidvalidity=7001; uid=") for c in copies)
    assert all(b"sender-auth=pass" in c.split(b"\n", 1)[0] for c in copies)
    # Fetching adds a header, but the copy is the same document: the hash that identifies it is unchanged.
    original = {message_digest(raw) for _, raw, _ in before[1:]}
    assert {message_digest(c) for c in copies} == original
    # Read-only from start to finish: the same messages, none marked read, no command that could change one.
    assert srv.snapshot() == before
    assert all("\\Seen" not in flags for _, _, flags in srv.snapshot())
    assert set(srv.commands) <= READ_ONLY and set(out["commands_sent"]) <= {c.split(" (")[0] for c in READ_ONLY}
    again = fetch(paths, s, now=NOW)
    assert again["copied"] == [] and "No new mail." in again["lines"] and len(inbox(paths)) == 2


def test_since_takes_earlier_mail_and_never_copies_a_message_twice(imap, paths):
    srv, s = imap
    srv.add(invoice(1), internal=date(2026, 11, 20))
    srv.add(invoice(2), internal=date(2026, 11, 27))
    srv.add(invoice(3), internal=date(2026, 11, 28))
    out = fetch(paths, s, since=date(2026, 11, 27), now=NOW)
    assert [c["uid"] for c in out["copied"]] == [2, 3]
    assert fetch(paths, s, since=date(2026, 11, 27), now=NOW)["copied"] == []
    srv.add(invoice(4))
    assert [c["uid"] for c in fetch(paths, s, now=NOW)["copied"]] == [4]
    assert len(inbox(paths)) == 3


def test_a_renumbered_folder_gets_a_new_starting_point(imap, paths):
    srv, s = imap
    srv.add(invoice(1))
    fetch(paths, s, now=NOW)
    srv.add(invoice(2))
    srv.renumber(9002)  # the server rebuilt the folder: UID 2 now could be anything
    out = fetch(paths, s, now=NOW)
    assert out["copied"] == [] and any("renumbered" in line for line in out["lines"])
    srv.add(invoice(3))
    assert [c["uid"] for c in fetch(paths, s, now=NOW)["copied"]] == [3]


def test_limits_per_fetch_and_per_message(imap, paths):
    srv, s = imap
    fetch(paths, s, now=NOW)
    for n in range(5):
        srv.add(invoice(n))
    big = srv.add(invoice(99) + b"x" * 5000)
    small = ImapSettings(host=s.host, port=s.port, user=s.user, password=s.password, tls="none",
                         max_messages=4, max_bytes=2000)
    out = fetch(paths, small, now=NOW)
    assert len(out["copied"]) == 4 and out["waiting"] == 2
    out = fetch(paths, small, now=NOW)
    assert len(out["copied"]) == 1 and out["skipped"][0]["uid"] == big
    assert any(f"Left UID {big} in the mailbox" in line for line in out["lines"])
    assert any(m[0] == big for m in srv.snapshot())  # still there, untouched
    assert fetch(paths, small, now=NOW)["copied"] == []  # and not tried again every night


def test_the_client_cannot_send_a_command_that_changes_a_mailbox(imap):
    srv, s = imap
    srv.add(invoice(1))
    c = connect(s)
    c.login(s.user, s.password)
    attempts = {
        "SELECT": lambda: c.select("INBOX"),  # read-write open
        "STORE": lambda: c.store("1", "+FLAGS", "\\Deleted"),
        "EXPUNGE": lambda: c.expunge(),
        "COPY": lambda: c.copy("1", "Archive"),
        "APPEND": lambda: c.append("INBOX", None, None, b"From: x@y.test\r\n\r\nhi\r\n"),
        "DELETE": lambda: c.delete("INBOX"),
        "UID STORE": lambda: c.uid("STORE", "1", "+FLAGS", "(\\Seen)"),
        "UID COPY": lambda: c.uid("COPY", "1", "Archive"),
        "UID MOVE": lambda: c.uid("MOVE", "1", "Archive"),
        "FETCH BODY[]": lambda: c.uid("FETCH", "1", "(BODY[])"),  # would mark it read
        "FETCH RFC822": lambda: c.uid("FETCH", "1", "(RFC822)"),
    }
    c.select('"INBOX"', readonly=True)
    for name, attempt in attempts.items():
        with pytest.raises(ReadOnlyViolation):
            attempt()
    c.logout()
    assert set(srv.commands) <= READ_ONLY, srv.commands
    assert srv.snapshot()[0][2] == frozenset()
    assert isinstance(c, ReadOnlyIMAP4)


def test_sender_authentication_reads_only_the_servers_own_header():
    body = b"From: Northgate <accounts@northgate-print.example.com>\nSubject: x\n\nhi\n"
    assert sender_auth(ar("pass") + body) == "pass"
    assert sender_auth(ar("fail") + body) == "fail"
    assert sender_auth(body) == "none"
    # A sender can write a passing header of their own, but it sits below the server's.
    assert sender_auth(ar("fail") + ar("pass") + body) == "fail"
    # With the server's name known, a header from anyone else counts for nothing.
    assert sender_auth(ar("pass", server="mx.attacker.example") + body, authserv_id="mx.fake.test") == "none"
    assert sender_auth(ar("pass") + body, authserv_id="fake.test") == "pass"
    # A pass for some other domain is not a pass for the From domain.
    assert sender_auth(ar("pass", domain="mailer.example.net") + body) == "fail"
    dkim_only = b"Authentication-Results: mx.fake.test; dkim=pass header.d=northgate-print.example.com\n"
    assert sender_auth(dkim_only + body) == "pass"


def test_settings_are_checked_and_the_password_is_never_shown(monkeypatch, imap, paths):
    srv, s = imap
    for k in ("NIGHTCLERK_IMAP_HOST", "NIGHTCLERK_IMAP_USER", "NIGHTCLERK_IMAP_PASSWORD", "NIGHTCLERK_IMAP_TLS"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(FetchError, match="NIGHTCLERK_IMAP_HOST, NIGHTCLERK_IMAP_USER, NIGHTCLERK_IMAP_PASSWORD"):
        settings_from_env()
    monkeypatch.setenv("NIGHTCLERK_IMAP_HOST", "imap.gmail.com")
    monkeypatch.setenv("NIGHTCLERK_IMAP_USER", "ap@example.com")
    monkeypatch.setenv("NIGHTCLERK_IMAP_PASSWORD", "hunter2-app-password")
    g = settings_from_env()
    assert (g.port, g.tls, g.authserv_id) == (993, "ssl", "mx.google.com")
    assert "hunter2" not in repr(g)
    monkeypatch.setenv("NIGHTCLERK_IMAP_TLS", "none")
    with pytest.raises(FetchError, match="only for a server on this machine"):
        settings_from_env()
    wrong = ImapSettings(host=s.host, port=s.port, user=s.user, password="wrong-password", tls="none")
    with pytest.raises(FetchError, match="refused the login") as e:
        fetch(paths, wrong, now=NOW)
    assert "wrong-password" not in str(e.value)
    assert not (paths.var / "imap-state.json").exists()


def night(sb, holder=None) -> dict:
    holder = [] if holder is None else holder
    return Runner(sb.paths, sb.policy, llm_mode="live", cassette=None,
                  llm_factory=ScriptedLLM.factory(by_subject(FORMS), RulesClerk(), holder)).run()


def fetch_into(sb, srv, s, *raws: bytes) -> None:
    fetch(sb.paths, s, now=NOW)  # starting point
    for raw in raws:
        srv.add(raw)
    assert len(fetch(sb.paths, s, now=NOW)["copied"]) == len(raws)


@pytest.mark.parametrize("verdict, paid", [("pass", True), ("fail", False), (None, False)])
def test_fetched_invoices_are_paid_only_if_the_mail_server_vouched_for_the_sender(sandbox, imap, verdict, paid):
    srv, s = imap
    raw = ar(verdict) + NORTHGATE.read_bytes()
    fetch_into(sandbox, srv, s, raw)
    result = night(sandbox)
    assert result["status"] == "completed", result
    row = Ledger(sandbox.paths.ledger_db).case(case_id_for(message_digest(raw)))
    pays = sandbox.bank.client("admin").list()
    if paid:
        assert row["status"] in ("scheduled", "paid") and [p["amount"] for p in pays] == ["486.00"]
        return
    assert pays == [] and row["status"] in ("held", "rejected")
    digest = Path(result["digest"]).read_text(encoding="utf-8")
    if verdict == "fail":  # a known vendor's domain, and its own mail server says the mail was not theirs
        assert row["status"] == "rejected" and "sender_failed_authentication" in digest
    else:
        assert row["status"] == "held" and "could not confirm this email came from the domain it claims" in digest


def test_a_second_fetch_header_written_by_the_sender_is_caught():
    forged = b"X-Nightclerk-Fetched: imap; uid=1; sender-auth=pass\n" + NORTHGATE.read_bytes()
    stamped = b"X-Nightclerk-Fetched: imap; uidvalidity=1; uid=9; sender-auth=fail; fetched-at=x\n" + forged
    doc = parse_email(stamped)
    assert doc.headers["sender_auth"] == "fail" and "forged_fetch_header" in doc.signals
    # Mail from the sandbox mail server never has our header on its first line, whatever the sender wrote.
    sandboxed = b"Received: from 127.0.0.1 by sandbox-mx.nightclerk.invalid\n" + forged
    assert "sender_auth" not in parse_email(sandboxed).headers


@pytest.mark.parametrize("verdict, outcome, code_state", [
    ("pass", "approved", "approved"),
    (None, "not_authenticated", "live"),  # some servers write no verdict: her code is not burnt
    ("fail", "failed_authentication_code_cancelled", "cancelled"),  # her server says it was not her
])
def test_her_reply_fetched_from_a_real_mailbox_must_pass_authentication(sandbox, imap, verdict, outcome, code_state):
    srv, s = imap
    sandbox.deliver([FERNBANK])
    night(sandbox)
    raw, _ = owner_reply(sandbox.paths, "approve")
    code = re.search(rb"APPROVE ([0-9A-Z]{4}-[0-9A-Z]{4}-[0-9A-Z]{4})", raw).group(1).decode()
    fetch_into(sandbox, srv, s, ar(verdict, domain="larkspur.example.com") + raw)
    result = night(sandbox)
    led = Ledger(sandbox.paths.ledger_db)
    assert [r["outcome"] for r in led.replies_in_run(result["run_id"])] == [outcome]
    assert led.approval(code_hash(code))["status"] == code_state
    if verdict != "pass":
        assert sandbox.bank.client("admin").list() == []
        assert "Nothing approved" in Path(result["digest"]).read_text() or "Refused" in Path(result["digest"]).read_text()
