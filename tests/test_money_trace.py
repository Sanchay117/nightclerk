from decimal import Decimal

from nightclerk.money import iban_valid, make_iban, mask_iban, parse_amount
from nightclerk.trace import Trace, verify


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
