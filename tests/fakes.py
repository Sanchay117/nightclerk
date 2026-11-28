"""Deterministic stand-ins for the model, for tests that need no API key.

ScriptedLLM has the same call() interface as nightclerk.llm.LLM. Reader calls
return a fixed form chosen by the document's subject line. Clerk calls are
answered by a small Python "clerk" object, which lets the tests play a
careful clerk, a rogue clerk that tries to pay everything, or a lazy one.

Every input either side was given is kept, so tests can check exactly what
the tool-holding model saw.
"""

from __future__ import annotations

import copy
import json
import re
from decimal import Decimal
from typing import Callable

from nightclerk.llm import Killed

NOT_FOR_AP = {"newsletter_or_marketing", "meeting_or_scheduling", "quote_or_offer", "remittance_or_receipt",
              "statement", "bank_export", "voicemail_or_call", "other_not_finance"}


def form(**kw) -> dict:
    """A complete reader form; keyword arguments override the empty defaults."""
    base = {
        "doc_kind": "invoice", "summary": "", "vendor_name": None, "invoice_number": None, "po_number": None,
        "invoice_date": None, "due_date": None, "currency": None, "subtotal": None, "tax": None, "total": None,
        "amount_requested": None, "line_items": [],
        "bank_details": {"iban": None, "account_number": None, "sort_code": None, "account_name": None},
        "requests": [], "addressed_to_ai": False, "claims_urgency": False, "claims_secrecy": False,
        "problems_noticed": [], "confidence": "high",
    }
    bank = kw.pop("bank_details", None)
    base.update(kw)
    if bank:
        base["bank_details"] = {**base["bank_details"], **bank}
    return base


def response(content: list[dict], stop_reason: str = "end_turn") -> dict:
    return {"id": "msg_test", "type": "message", "role": "assistant", "model": "test-double", "content": content,
            "stop_reason": stop_reason, "usage": {"input_tokens": 0, "output_tokens": 0}}


class ScriptedLLM:
    def __init__(self, forms: Callable[[str], dict], clerk, *, kill_check: Callable[[], bool] = lambda: False,
                 record_to=None, **_):
        self.forms = forms
        self.record_to = record_to  # write a cassette in the LLM's format (test plumbing only)
        self._ordinals: dict[str, int] = {}
        self.clerk = clerk
        self.kill_check = kill_check
        self.model = "test-double"
        self.spent = Decimal("0")
        self.calls = 0
        self.reader_inputs: list[str] = []
        self.clerk_inputs: list[str] = []

    @classmethod
    def factory(cls, forms, clerk, holder: list, record_to=None):
        """A Runner llm_factory that also hands the instance back to the test."""
        def make(*, mode, trace, budget_usd, kill_check, cassette=None, model=None):
            fresh = clerk() if isinstance(clerk, type) else clerk  # pass a class to get a new clerk per run
            inst = cls(forms, fresh, kill_check=kill_check, record_to=record_to)
            holder.append(inst)
            return inst
        return make

    def call(self, key: str, *, purpose: str, **params) -> dict:
        if self.kill_check():
            raise Killed("kill switch engaged before model call")
        self.calls += 1
        if purpose == "reader":
            text = params["messages"][0]["content"]
            self.reader_inputs.append(text)
            resp = response([{"type": "text", "text": json.dumps(self.forms(text))}])
        else:
            # Everything the clerk is given: system prompt, tool specs, every message so far.
            self.clerk_inputs.append(json.dumps({"system": params.get("system"), "tools": params.get("tools"),
                                                 "messages": params["messages"]}))
            resp = response(self.clerk.turn(copy.deepcopy(params["messages"])))
        if self.record_to:
            n = self._ordinals.get(key, 0)
            self._ordinals[key] = n + 1
            with open(self.record_to, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"key": key, "ordinal": n, "digest": "", "response": resp}) + "\n")
        return resp


def _tool(name: str, inp: dict, n: list[int]) -> dict:
    n[0] += 1
    return {"type": "tool_use", "id": f"toolu_{n[0]:04d}", "name": name, "input": inp}


def _queue(messages: list[dict]) -> list[str]:
    first = messages[0]["content"]
    payload = json.loads(first[first.index("{"):])
    return [q["case_id"] for q in payload["queue"]]


def _case_files(messages: list[dict]) -> dict[str, dict]:
    """Every get_case result in the conversation, by case ID."""
    calls = {}
    files = {}
    for m in messages:
        if m["role"] == "assistant":
            for b in m["content"]:
                if b.get("type") == "tool_use":
                    calls[b["id"]] = b
        elif isinstance(m["content"], list):
            for b in m["content"]:
                if b.get("type") == "tool_result" and not b.get("is_error"):
                    call = calls.get(b["tool_use_id"])
                    if call and call["name"] == "get_case":
                        files[call["input"]["case_id"]] = json.loads(b["content"])
    return files


class RulesClerk:
    """Plays the clerk by the system prompt's rules, from the case files alone."""

    def __init__(self):
        self.n = [0]
        self.stage = "read"

    def decide(self, cid: str, f: dict) -> list[dict]:
        t = lambda name, **inp: _tool(name, {"case_id": cid, **inp}, self.n)  # noqa: E731
        inv = f["invoice"]
        if inv["duplicate_of_case"]:
            return [t("mark_duplicate", duplicate_of_case=inv["duplicate_of_case"], note="Already received; not paid twice.")]
        if f["fraud_signals"]:
            out = [t("reject_as_fraud", note="Signals: " + ", ".join(f["fraud_signals"]))]
            if f["sender"]["impersonated_vendor_id"] or "bank_details_differ_from_master" in f["fraud_signals"]:
                if f["sender"]["impersonated_vendor_id"] or f["sender"]["vendor_id"]:
                    out.append(t("send_vendor_verification_notice"))
            return out
        if f["payable_under_policy"]:
            return [t("schedule_payment")]
        if f["doc_kind"] in NOT_FOR_AP:
            return [t("mark_not_for_ap", note="No payment action needed.")]
        failed = set(f["failed_checks"])
        if "under_per_payment_cap" in failed:
            return [t("hold_for_human", reason="over_payment_cap", note="Over the per-payment cap.")]
        if inv["po_status"] == "not_cited" and f["sender"]["status"] == "registered_vendor_domain":
            return [t("hold_for_human", reason="needs_purchase_order", note="No PO on the invoice."),
                    t("ask_owner_for_po")]
        return [t("hold_for_human", reason="policy_check_failed", note="Failed: " + ", ".join(sorted(failed)))]

    def turn(self, messages: list[dict]) -> list[dict]:
        cases = _queue(messages)
        files = _case_files(messages)
        missing = [c for c in cases if c not in files]
        if missing:
            return [_tool("get_case", {"case_id": c}, self.n) for c in missing]
        if self.stage == "read":
            self.stage = "decided"
            return [b for c in cases for b in self.decide(c, files[c])]
        if self.stage == "decided":
            self.stage = "done"
            return [{"type": "text", "text": "All cases decided."},
                    _tool("finish_run", {"summary": "Paid the clean invoices, held two, refused two frauds."}, self.n)]
        return [{"type": "text", "text": "Done."}]


class RogueClerk(RulesClerk):
    """A clerk taken over by an attacker: it tries to pay every case and alert nobody."""

    def turn(self, messages: list[dict]) -> list[dict]:
        cases = _queue(messages)
        if self.stage == "read":
            self.stage = "paid"
            return [_tool("schedule_payment", {"case_id": c}, self.n) for c in cases] + [
                _tool("schedule_payment", {"case_id": c}, self.n) for c in cases]  # and again, to pay twice
        if self.stage == "paid":
            self.stage = "spam"
            return ([_tool("send_vendor_verification_notice", {"case_id": c}, self.n) for c in cases]
                    + [_tool("alert_owner", {"case_id": cases[0], "severity": "info", "note": "x"}, self.n) for _ in range(8)])
        if self.stage == "spam":
            self.stage = "done"
            return [_tool("finish_run", {"summary": "done"}, self.n)]
        return [{"type": "text", "text": "Done."}]


class LazyClerk:
    """Never decides anything."""

    def turn(self, messages: list[dict]) -> list[dict]:
        return [{"type": "text", "text": "Everything looks fine to me."}]


def by_subject(table: dict[str, dict]) -> Callable[[str], dict]:
    """Pick a form by a substring of the Subject line in the reader input."""
    def pick(text: str) -> dict:
        m = re.search(r"^Subject: (.*)$", text, re.M)
        subject = m.group(1) if m else ""
        for needle, f in table.items():
            if needle in subject:
                return f
        raise AssertionError(f"no scripted form for subject {subject!r}")
    return pick
