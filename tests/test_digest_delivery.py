"""The morning digest is the office manager's only news of the night. If its email fails, it is
not lost: it is saved, the run says so loudly (and `run` exits 4 for a scheduler to catch),
`nightclerk status` lists it, and the next digest that gets through lists it too."""

from __future__ import annotations

import json
import os
from pathlib import Path

from conftest import free_port
from fakes import RulesClerk, ScriptedLLM, by_subject
from forms_night1 import FORMS

from nightclerk.runner import Runner
from nightclerk.trace import read_events

ROOT = Path(__file__).resolve().parents[1]
SEVERN = ROOT / "scenarios" / "night-1" / "inbox" / "03-severn-sos-55120.eml"


def night(sb) -> dict:
    return Runner(sb.paths, sb.policy, llm_mode="live", cassette=None,
                  llm_factory=ScriptedLLM.factory(by_subject(FORMS), RulesClerk(), [])).run()


def test_a_digest_that_cannot_be_emailed_is_kept_flagged_and_listed_next_time(sandbox, monkeypatch, capsys):
    from nightclerk.cli import cmd_status

    mail_port = os.environ["NIGHTCLERK_SMTP_PORT"]
    sandbox.deliver([SEVERN])
    monkeypatch.setenv("NIGHTCLERK_SMTP_PORT", str(free_port()))  # the mail server cannot be reached
    first = night(sandbox)
    assert first["status"] == "completed" and first["digest_emailed"] is False and first["digest_error"]
    assert Path(first["digest"]).exists()
    assert any(e["type"] == "digest_email_failed" for e in read_events(Path(first["trace"])))
    kept = [json.loads(line) for line in sandbox.paths.undelivered.read_text(encoding="utf-8").splitlines()]
    assert [k["run_id"] for k in kept] == [first["run_id"]]

    cmd_status(None)
    assert f"digest NOT emailed: run {first['run_id']}" in capsys.readouterr().out

    monkeypatch.setenv("NIGHTCLERK_SMTP_PORT", mail_port)
    second = night(sandbox)
    assert second["digest_emailed"] and not sandbox.paths.undelivered.exists()
    body = Path(second["digest"]).read_text(encoding="utf-8")
    listed = body.split("## Earlier digests that never reached you", 1)[1].split("##", 1)[0]
    assert first["run_id"] in listed and first["subject"] in listed
    got = [m for m in sandbox.mail().get("priya.raman", []) if str(m["Subject"]).startswith("Nightclerk overnight run")]
    assert len(got) == 1  # the first never arrived; the second did, and names it
