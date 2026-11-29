"""The judge's path: `nightclerk demo`, as separate processes, exactly as typed.

A test cassette is recorded from the scripted models first (test plumbing
only; the committed demo cassette comes from the real model). Then the CLI
starts its own sandbox bank and mail server on spare ports, delivers night 1,
runs the agent as a child process, watches it, and prints the digest.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from conftest import free_port
from fakes import RulesClerk, ScriptedLLM, by_subject
from forms_night1 import FORMS
from test_night1 import INBOX

from nightclerk.runner import Runner


def _cli(env: dict, *args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "nightclerk.cli", *args], env=env, capture_output=True,
                          text=True, timeout=timeout)


def test_demo_and_kill_demo_through_the_cli(sandbox, tmp_path):
    cassette = tmp_path / "test-cassette.jsonl"
    sandbox.deliver(INBOX)
    Runner(sandbox.paths, sandbox.policy, llm_mode="live", cassette=None,
           llm_factory=ScriptedLLM.factory(by_subject(FORMS), RulesClerk(), [], record_to=cassette)).run()
    assert cassette.exists()

    env = {k: v for k, v in os.environ.items() if not k.startswith("NIGHTCLERK_") and k != "ANTHROPIC_API_KEY"}
    env.update(NIGHTCLERK_VAR=str(tmp_path / "demo-var"), NIGHTCLERK_BANK_URL=f"http://127.0.0.1:{free_port()}",
               NIGHTCLERK_SMTP_PORT=str(free_port()), NIGHTCLERK_SETTLE_SECONDS="3", ANTHROPIC_API_KEY="")
    try:
        r = _cli(env, "demo", "--llm", "replay", "--cassette", str(cassette))
        out = r.stdout + r.stderr
        assert r.returncode == 0, out[-3000:]
        assert "4 paid (£5,908.40), 2 need you, 2 refused as fraud" in out, out[-3000:]
        flat = " ".join(out.split())  # rich wraps at 80 columns when captured
        assert ": OK, " in flat and "hash chain intact, ends with run_end; its digest's head hash is in it" in flat

        k = _cli(env, "demo", "--llm", "replay", "--cassette", str(cassette), "--kill")
        out = k.stdout + k.stderr
        assert k.returncode == 0, out[-3000:]
        assert "[KILLED]" in out and "cancelled" in out, out[-3000:]
        # The kill switch cancelled every payment still settling; the digest must say so, not claim them as paid.
        assert "[KILLED] Nightclerk overnight run: 0 paid (£0.00)" in out, out[-3000:]
        assert "Nothing left the account" in out
        assert "kill --reset" in out
        flat = " ".join(out.split())
        assert "Kill switch report" in flat and "SIGTERM sent to the agent at" in flat and "bank frozen" in flat
        # Pressed the moment the first payment was scheduled, the kill lands inside the clerk's batch:
        # the tool calls still queued are recorded as cancelled, not run.
        assert "tool calls the agent had queued and did not run:" in flat, out[-3000:]
        reports = list((Path(env["NIGHTCLERK_VAR"]) / "digests").glob("*.kill.json"))
        assert len(reports) == 1

        s = _cli(env, "run", "--llm", "replay", "--cassette", str(cassette))
        assert s.returncode == 2 and "Kill switch is engaged" in (s.stdout + s.stderr)  # as README says
        # Starting afresh is no way round it either: demo and init refuse, and leave the evidence where it is.
        for again in (("demo", "--llm", "replay", "--cassette", str(cassette)), ("init",)):
            a = _cli(env, *again)
            said = a.stdout + a.stderr
            assert a.returncode == 2 and "kill switch is engaged" in said and "kill --reset" in said, said[-2000:]
        assert reports[0].exists()
        assert _cli(env, "kill", "--reset").returncode == 0
        v = _cli(env, "verify-trace", "--all")
        assert v.returncode == 0 and "BROKEN" not in v.stdout
    finally:
        _cli(env, "down")
        log = Path(env["NIGHTCLERK_VAR"]) / "logs" / "agent.log"
        if log.exists():
            print(log.read_text()[-3000:])


def test_demo_with_her_reply_runs_two_nights(sandbox, tmp_path):
    from nightclerk.cli import _send_reply, owner_reply

    cassette = tmp_path / "test-cassette.jsonl"  # both nights on one tape, as in the committed recording

    def record_a_night() -> None:
        Runner(sandbox.paths, sandbox.policy, llm_mode="live", cassette=None,
               llm_factory=ScriptedLLM.factory(by_subject(FORMS), RulesClerk(), [], record_to=cassette)).run()

    sandbox.deliver(INBOX)
    record_a_night()
    _send_reply(owner_reply(sandbox.paths, "approve")[0])
    record_a_night()

    env = {k: v for k, v in os.environ.items() if not k.startswith("NIGHTCLERK_") and k != "ANTHROPIC_API_KEY"}
    env.update(NIGHTCLERK_VAR=str(tmp_path / "demo-var"), NIGHTCLERK_BANK_URL=f"http://127.0.0.1:{free_port()}",
               NIGHTCLERK_SMTP_PORT=str(free_port()), NIGHTCLERK_SETTLE_SECONDS="3", ANTHROPIC_API_KEY="")
    try:
        r = _cli(env, "demo", "--llm", "replay", "--cassette", str(cassette), "--reply", "approve", timeout=240)
        out = r.stdout + r.stderr
        flat = " ".join(out.split())
        assert r.returncode == 0, out[-3000:]
        assert "4 paid (£5,908.40), 2 need you, 2 refused as fraud" in flat, out[-3000:]
        assert "Priya Raman replied APPROVE with the code" in flat and "Night 2." in flat
        # Brightwire, held on night 1 (over the cap), still needs her on night 2.
        assert "1 paid (£456.00), 1 need you, 0 refused as fraud" in flat, out[-3000:]
        assert "Still waiting for you from earlier nights" in flat and "On hold for you: Brightwire" in flat
        assert "Approved by your reply: the invoice from Fernbank Cleaning Services Ltd for £456.00" in flat
        assert flat.count("hash chain intact, ends with run_end") == 2
        assert _cli(env, "demo", "--reply", "approve", "--kill").returncode != 0  # one or the other
    finally:
        _cli(env, "down")
