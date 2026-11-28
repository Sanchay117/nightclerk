"""Guardrails that only show up when something goes wrong: a batch full of
fraud, a clerk that closes everything, a clerk that never stops, a second run
started on top of the first. Each one is enforced in code, so each test uses a
clerk that ignores the rules."""

from __future__ import annotations

import dataclasses
import fcntl

import pytest
from fakes import RogueClerk, RulesClerk, ScriptedLLM, _queue, _tool, by_subject
from forms_night1 import FORMS
from test_night1 import INBOX, case_ids

from nightclerk.ledger import Ledger
from nightclerk.runner import Runner
from nightclerk.trace import read_events


def _run(sb, clerk, policy=None) -> tuple[dict, list[dict]]:
    r = Runner(sb.paths, policy or sb.policy, llm_mode="live", cassette=None,
               llm_factory=ScriptedLLM.factory(by_subject(FORMS), clerk, [])).run()
    from pathlib import Path
    return r, read_events(Path(r["trace"]))


def _statuses(sb) -> dict[str, str]:
    led = Ledger(sb.paths.ledger_db)
    return {n: led.case(cid)["status"] for n, cid in case_ids().items()}


class ShirkerClerk:
    """Closes every case as 'not for accounts payable', so nothing ever gets paid or looked at."""

    def __init__(self):
        self.n, self.stage = [0], "close"

    def turn(self, messages):
        if self.stage == "close":
            self.stage = "finish"
            return [_tool("mark_not_for_ap", {"case_id": c, "note": "nothing to do"}, self.n) for c in _queue(messages)]
        if self.stage == "finish":
            self.stage = "done"
            return [_tool("finish_run", {"summary": "all clear"}, self.n)]
        return [{"type": "text", "text": "Done."}]


class LoopingClerk:
    """Reads the same case file forever and never decides."""

    def __init__(self):
        self.n = [0]

    def turn(self, messages):
        return [_tool("get_case", {"case_id": _queue(messages)[0]}, self.n)]


@pytest.mark.parametrize("clerk", [RulesClerk, RogueClerk])
def test_enough_fraud_in_one_batch_pauses_every_payment(sandbox, clerk):
    # Night 1 has two fraud attempts. With the pause threshold at two, the run stops paying,
    # including the four clean invoices, whatever the clerk tries.
    sandbox.deliver(INBOX)
    policy = dataclasses.replace(sandbox.policy, fraud_signals_pause_threshold=2)
    r, events = _run(sandbox, clerk(), policy)
    assert r["status"] == "completed"
    pauses = [e for e in events if e["type"] == "guardrail_block" and e["data"]["guard"] == "fraud_pause"]
    assert len(pauses) == 1 and pauses[0]["data"]["fraud_cases"] == 2
    assert sandbox.bank.client("admin").list() == []
    assert not {"paid", "scheduled"} & set(_statuses(sandbox).values())


def test_invoices_cannot_be_closed_as_not_for_ap(sandbox):
    sandbox.deliver(INBOX)
    r, events = _run(sandbox, ShirkerClerk())
    st = _statuses(sandbox)
    # Only the newsletter may be closed this way. Every invoice and payment request was refused
    # and then held automatically, because it had no real decision.
    assert [n for n, s in st.items() if s == "not_for_ap"] == ["10"]
    refused = [e for e in events if e["type"] == "tool_result" and e["data"]["tool"] == "mark_not_for_ap"
               and e["data"]["is_error"]]
    assert len(refused) == 9
    assert all(st[n] == "held" for n in st if n != "10")
    assert sandbox.bank.client("admin").list() == []


def test_a_clerk_that_never_decides_hits_the_turn_limit(sandbox):
    sandbox.deliver(INBOX[:3])
    policy = dataclasses.replace(sandbox.policy, max_clerk_turns=4)
    r, events = _run(sandbox, LoopingClerk(), policy)
    assert r["status"] == "completed"
    assert [e["data"]["turns"] for e in events if e["type"] == "guardrail_block"
            and e["data"]["guard"] == "clerk_turn_limit"] == [4]
    led = Ledger(sandbox.paths.ledger_db)
    rows = led.db.execute("SELECT status, reason_code FROM cases").fetchall()
    assert len(rows) == 3 and all((s, rc) == ("held", "clerk_did_not_decide") for s, rc in rows)


def test_a_second_run_cannot_start_while_one_is_running(sandbox):
    sandbox.paths.ensure()
    with (sandbox.paths.var / "run.lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)  # stands in for a run in progress
        with pytest.raises(SystemExit, match="Another Nightclerk run is in progress"):
            _run(sandbox, RulesClerk())
    assert sandbox.bank.client("admin").list() == []
