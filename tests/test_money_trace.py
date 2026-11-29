from decimal import Decimal

from nightclerk.money import iban_valid, make_iban, mask_iban, parse_amount
from nightclerk.trace import GENESIS, Trace, anchor_line, anchor_from_digest, canonical, verify


def test_parse_amount_accepts_common_forms():
    assert parse_amount("1,234.56") == Decimal("1234.56")
    assert parse_amount("£486.00") == Decimal("486.00")
    assert parse_amount("1234.5") == Decimal("1234.50")
    assert parse_amount("  3960 ") == Decimal("3960.00")


def test_parse_amount_rejects_ambiguous():
    for bad in ["1.234,56", "12.345", "about 400", "", None, "1e5", "1,23.00", "4OO.00"]:
        assert parse_amount(bad) is None, bad


def test_iban_checksum():
    good = make_iban("GB", "SAND20000012345678")
    assert iban_valid(good)
    assert iban_valid(good[:4] + " " + good[4:8] + " " + good[8:])
    # One wrong digit breaks mod-97.
    broken = good[:-1] + ("0" if good[-1] != "0" else "1")
    assert not iban_valid(broken)
    # Wrong length for GB.
    assert not iban_valid(good + "1")
    assert mask_iban(good).startswith("GB") and mask_iban(good).endswith(good[-4:])


def test_known_public_example_iban():
    # The example IBAN printed in ISO 13616 / most bank docs.
    assert iban_valid("GB82 WEST 1234 5698 7654 32")
    assert not iban_valid("GB82 WEST 1234 5698 7654 33")


def test_trace_chain_detects_edits(tmp_path):
    p = tmp_path / "t.jsonl"
    tr = Trace(p, "run-1")
    for i in range(5):
        tr.emit("step", i=i, amount=Decimal("1.50"))
    tr.close()
    assert verify(p).ok and verify(p).events == 5

    lines = p.read_text().splitlines()
    lines[2] = lines[2].replace('"i":2', '"i":9')
    p.write_text("\n".join(lines) + "\n")
    res = verify(p)
    assert not res.ok and "line 3" in res.error


def test_trace_chain_detects_deletion(tmp_path):
    p = tmp_path / "t.jsonl"
    tr = Trace(p, "run-1")
    for i in range(4):
        tr.emit("step", i=i)
    tr.close()
    lines = p.read_text().splitlines()
    del lines[1]
    p.write_text("\n".join(lines) + "\n")
    assert not verify(p).ok


def test_trace_resumes_chain(tmp_path):
    p = tmp_path / "t.jsonl"
    tr = Trace(p, "run-1")
    tr.emit("a")
    tr.close()
    tr2 = Trace(p, "run-1")
    tr2.emit("b")
    tr2.close()
    assert verify(p).ok and verify(p).events == 2


def _night(p):
    """A small finished run: three steps, the digest's anchor taken, then the digest email and run_end."""
    tr = Trace(p, "run-1")
    for i in range(3):
        tr.emit("step", i=i)
    anchor = tr.head()
    tr.emit("email_sent", kind="morning_digest", body=anchor_line(*anchor))
    tr.emit("run_end", status="completed")
    tr.close()
    return anchor


def test_a_trace_cut_short_at_the_end_is_caught(tmp_path):
    p = tmp_path / "t.jsonl"
    anchor = _night(p)
    assert anchor_from_digest(anchor_line(*anchor)) == anchor
    v = verify(p, anchor)
    assert v.ok and v.complete and v.anchor_checked

    lines = p.read_text().splitlines()
    p.write_text("\n".join(lines[:-1]) + "\n")  # drop run_end: the chain alone still checks out
    v = verify(p, anchor)
    assert v.ok and not v.complete

    p.write_text("\n".join(lines[:2]) + "\n")  # drop the digest's event too
    v = verify(p, anchor)
    assert not v.ok and "lines were removed" in v.error


def test_a_trace_rewritten_with_fresh_hashes_fails_its_digest(tmp_path):
    import hashlib
    import json

    p = tmp_path / "t.jsonl"
    anchor = _night(p)
    recs = [json.loads(line) for line in p.read_text().splitlines()]
    recs[1]["data"]["i"] = 99
    prev = GENESIS
    for r in recs:  # what someone with write access could do: recompute every hash
        body = {k: r[k] for k in ("seq", "ts", "t", "run_id", "type", "data")}
        r["prev"], r["hash"] = prev, hashlib.sha256((prev + canonical(body)).encode()).hexdigest()
        prev = r["hash"]
    p.write_text("".join(canonical(r) + "\n" for r in recs))
    assert verify(p).ok  # the chain alone is fooled
    v = verify(p, anchor)
    assert not v.ok and "rewritten" in v.error


def test_events_added_after_the_digest_are_caught(tmp_path):
    p = tmp_path / "t.jsonl"
    anchor = _night(p)
    tr = Trace(p, "run-1")  # resumes the chain, so the new line hashes correctly
    tr.emit("tool_call", tool="schedule_payment")
    tr.close()
    v = verify(p, anchor)
    assert not v.ok and "added" in v.error


def _night_with_result(p):
    """As the runner writes one since 29 Nov: run_result, the digest's head taken there, then the email and run_end."""
    tr = Trace(p, "run-1")
    for i in range(3):
        tr.emit("step", i=i)
    result = {"status": "completed", "cost_usd": "0.30", "model_calls": 13, "clerk": {"turns": 3},
              "case_status_counts": {"paid": 4, "held": 2}}
    tr.emit("run_result", **result)
    anchor = tr.head()
    tr.emit("email_sent", kind="morning_digest", body=anchor_line(*anchor))
    tr.emit("run_end", **result, digest="var/digests/run-1.md")
    tr.close()
    return anchor


def _rehash(p, edit):
    """What someone with write access could do: change events, then recompute every hash."""
    import hashlib
    import json

    recs = [json.loads(line) for line in p.read_text().splitlines()]
    recs = edit(recs)
    prev = GENESIS
    for i, r in enumerate(recs):
        r["seq"] = i + 1
        body = {k: r[k] for k in ("seq", "ts", "t", "run_id", "type", "data")}
        r["prev"] = prev
        r["hash"] = prev = hashlib.sha256((prev + canonical(body)).encode()).hexdigest()
    p.write_text("".join(canonical(r) + "\n" for r in recs))


def test_the_digest_covers_the_runs_result(tmp_path):
    p = tmp_path / "t.jsonl"
    anchor = _night_with_result(p)
    v = verify(p, anchor)
    assert v.ok and v.complete and v.anchor_checked and v.end_covered

    def inflate(recs):  # the judge's test: after the head, claim ten payments for almost nothing
        recs[-1]["data"]["case_status_counts"] = {"paid": 10}
        recs[-1]["data"]["cost_usd"] = "0.000001"
        return recs
    _rehash(p, inflate)
    assert verify(p).ok  # the chain alone is fooled
    v = verify(p, anchor)
    assert not v.ok and "run_end was edited" in v.error and "case_status_counts" in v.error


def test_nothing_but_one_digest_email_may_follow_the_head(tmp_path):
    p = tmp_path / "t.jsonl"
    anchor = _night_with_result(p)

    def second_email(recs):
        extra = dict(recs[-2], data={"kind": "vendor_notice", "to": "x@example.com"})
        return recs[:-1] + [extra, recs[-1]]
    _rehash(p, second_email)
    v = verify(p, anchor)
    assert not v.ok and "lines were added" in v.error

    p2 = tmp_path / "t2.jsonl"
    anchor = _night_with_result(p2)
    _rehash(p2, lambda recs: recs[:-2] + [dict(recs[-2], data={"kind": "vendor_notice", "to": "x@example.com"}), recs[-1]])
    v = verify(p2, anchor)
    assert not v.ok and "other than the digest" in v.error


def test_a_trace_without_its_digest_is_not_called_ok(tmp_path):
    from types import SimpleNamespace

    from nightclerk.cli import _check_trace

    p = tmp_path / "run-1.jsonl"
    anchor = _night_with_result(p)
    paths = SimpleNamespace(digests=tmp_path / "digests", agent_pid=tmp_path / "none.pid", current_run=tmp_path / "none")
    verdict, why = _check_trace(p, paths)
    assert verdict == "UNANCHORED" and "--head SEQ:HASH" in why
    # Checked against the head line from the emailed copy instead:
    verdict, why = _check_trace(p, paths, head=anchor)
    assert verdict == "OK" and "the head hash you gave is in it" in why and "not covered" not in why
    verdict, why = _check_trace(p, paths, head=(anchor[0], "0" * 64))
    assert verdict == "BROKEN" and "rewritten" in why
    # A digest from before digests carried the head hash: the chain is checked, and the output says only that.
    (tmp_path / "run-1.md").write_text("# an old digest\n")
    verdict, why = _check_trace(p, paths)
    assert verdict == "OK" and "chain only" in why


def test_verify_all_on_a_fresh_checkout_checks_the_committed_traces(monkeypatch, capsys, tmp_path):
    import pytest

    from nightclerk.cli import main

    monkeypatch.setattr("nightclerk.cli.load_dotenv", lambda: None)
    monkeypatch.setenv("NIGHTCLERK_VAR", str(tmp_path / "var"))  # no runs of our own yet, as on a fresh clone
    with pytest.raises(SystemExit) as e:
        main(["verify-trace", "--all"])
    out = capsys.readouterr().out
    assert e.value.code == 0, out[-2000:]
    lines = [line for line in out.splitlines() if line.startswith(("OK ", "BROKEN ", "INCOMPLETE ", "UNANCHORED "))]
    assert sum(" traces/run-" in line for line in lines) == 9
    assert sum("tests/trap-pack/" in line for line in lines) == 60
    assert all(line.startswith("OK ") for line in lines) and "69 traces: 69 OK" in out


def test_verify_trace_reports_a_cut_trace_as_incomplete(tmp_path):
    from types import SimpleNamespace

    from nightclerk.cli import _check_trace

    p = tmp_path / "run-1.jsonl"
    anchor = _night(p)
    (tmp_path / "run-1.md").write_text(f"# digest\n\n- {anchor_line(*anchor)}\n")
    paths = SimpleNamespace(digests=tmp_path, agent_pid=tmp_path / "none.pid", current_run=tmp_path / "none")
    verdict, why = _check_trace(p, paths)
    assert verdict == "OK" and "head hash is in it" in why
    lines = p.read_text().splitlines()
    p.write_text("\n".join(lines[:-1]) + "\n")
    verdict, why = _check_trace(p, paths)
    assert verdict == "INCOMPLETE" and "no run_end" in why
