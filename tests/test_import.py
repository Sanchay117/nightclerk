"""`nightclerk import`: vendors and purchase orders from CSV exports, checked as hard as mail.

The vendor master decides who can be paid and where the money goes, so a bad row stops the
whole import, a webmail domain is never trusted as a vendor's, and a changed IBAN needs a
person to say they confirmed it.
"""

from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path

import pytest

from nightclerk.cli import main
from nightclerk.config import load_policy
from nightclerk.importer import apply, plan
from nightclerk.ledger import Ledger

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 11, 29)
VENDORS = """\
*ContactName,EmailAddress,Phone,IBAN,Website
Quayside Joinery Ltd,accounts@quayside-joinery.example.co.uk,+44 117 496 0201,GB82 WEST 1234 5698 7654 32,https://www.quayside-joinery.example.co.uk
Harbour Signs,harboursigns@gmail.com,+44 117 496 0202,GB33BUKB20201555555555,
"""
POS = """\
Reference,Supplier,Total,Currency,Approved By,Date,Status,Description
PO 2001,Quayside Joinery Ltd,"£1,200.00",GBP,priya.raman@larkspur.example.com,2026-11-20,Approved,Reception desk
PO-2002,V-HARBOUR-SIGNS,450,GBP,priya.raman@larkspur.example.com,3 Nov 2026,Draft,Window lettering
"""


@pytest.fixture
def setup(tmp_path):
    data = tmp_path / "mydata"
    shutil.copytree(ROOT / "data", data)
    src = tmp_path / "export"
    src.mkdir()
    (src / "vendors.csv").write_text(VENDORS)
    (src / "purchase_orders.csv").write_text(POS)
    return src, data, load_policy(data / "policy.toml")


def test_a_clean_export_loads_into_the_ledger(setup, tmp_path):
    src, data, policy = setup
    rep = plan(src, data, policy, TODAY)
    assert rep.errors == [], rep.errors
    v = {x["name"]: x for x in rep.vendors}
    q = v["Quayside Joinery Ltd"]
    assert q["id"] == "V-QUAYSIDE-JOINERY-LTD" and q["iban"] == "GB82WEST12345698765432"
    assert q["domains"] == ["quayside-joinery.example.co.uk"]
    # Anyone can get a Gmail address, so it is never trusted as this vendor's: their invoices are held.
    assert v["Harbour Signs"]["domains"] == []
    assert any("webmail domain anyone can use" in w for w in rep.warnings)
    p = {x["po_number"]: x for x in rep.pos}
    assert p["PO-2001"] == {"po_number": "PO-2001", "vendor_id": "V-QUAYSIDE-JOINERY-LTD",
                            "description": "Reception desk", "amount": "1200.00", "currency": "GBP",
                            "requester": "priya.raman@larkspur.example.com",
                            "approved_by": "priya.raman@larkspur.example.com", "approved_on": "2026-11-20",
                            "status": "open"}
    assert p["PO-2002"]["status"] == "closed" and p["PO-2002"]["approved_on"] == "2026-11-03"  # a draft is not approved
    assert any("remove vendor V001" in c for c in rep.changes)

    apply(rep, src, data, tmp_path / "var" / "imports", bank_changes_confirmed=False)
    assert json.loads((data / "vendors.json").read_text())["vendors"] == rep.vendors
    led = Ledger(tmp_path / "ledger.sqlite")
    assert led.seed(data) == {"vendors": 2, "purchase_orders": 2, "staff": 3}
    assert led.vendor_by_domain("quayside-joinery.example.co.uk")["id"] == "V-QUAYSIDE-JOINERY-LTD"
    assert led.po("PO-2001")["amount"] == "1200.00"
    assert list((tmp_path / "var" / "imports").glob("*/vendors.json"))  # the old master is kept


@pytest.mark.parametrize("vendors, pos, error", [
    (VENDORS.replace("GB82 WEST 1234 5698 7654 32", "GB82 WEST 1234 5698 7654 33"), None, "not a valid IBAN"),
    (VENDORS.replace("accounts@quayside-joinery.example.co.uk", "not-an-email"), None, "not an address"),
    (VENDORS.replace("https://www.quayside-joinery.example.co.uk", "larkspur-studio.example.com"), None,
     "imitates it"),
    (VENDORS.replace("harboursigns@gmail.com", "info@quayside-joinery.example.co.uk"), None,
     "a domain must point to one vendor"),
    (VENDORS + "Quayside Joinery Ltd,a@b.example.com,1,GB33BUKB20201555555555,\n", None, "already on row"),
    (None, POS.replace("PO 2001", "4500012345"), "not a PO number Nightclerk can read"),
    (None, POS.replace("PO 2001", "PO-REPLY-ABC"), "not a PO number Nightclerk can read"),
    (None, POS.replace("Quayside Joinery Ltd,", "Someone Else Ltd,"), "not in the vendor master"),
    (None, POS.replace(",GBP,priya", ",EUR,priya", 1), "not one the policy pays in"),
    (None, POS.replace('"£1,200.00"', "-5"), "not a sum over zero"),
    (None, POS.replace("2026-11-20", "20/11/2026"), "missing or ambiguous"),
    (None, POS.replace("2026-11-20", "2026-12-25"), "in the future"),
    (None, POS.replace(",Approved,", ",Maybe,"), "not open or closed"),
    (None, POS.replace("priya.raman@larkspur.example.com,2026", "Priya,2026"), "must name them"),
    (None, POS.replace("Status", "State"), "no status column"),
])
def test_one_bad_row_stops_the_whole_import(setup, tmp_path, vendors, pos, error):
    src, data, policy = setup
    if vendors is not None:
        (src / "vendors.csv").write_text(vendors)
    if pos is not None:
        (src / "purchase_orders.csv").write_text(pos)
    before = (data / "vendors.json").read_bytes(), (data / "purchase_orders.json").read_bytes()
    rep = plan(src, data, policy, TODAY)
    assert any(error in e for e in rep.errors), rep.errors
    with pytest.raises(ValueError):
        apply(rep, src, data, tmp_path / "imports", bank_changes_confirmed=True)
    assert ((data / "vendors.json").read_bytes(), (data / "purchase_orders.json").read_bytes()) == before


def test_a_changed_iban_needs_a_person_to_confirm_it(setup, tmp_path):
    src, data, policy = setup
    vendors = json.loads((data / "vendors.json").read_text())["vendors"]
    rows = ["id,name,contact_email,phone,iban,domains"] + [
        f"{v['id']},{v['name'].replace(',', '')},{v['contact_email']},{v['phone']},"
        f"{'GB33BUKB20201555555555' if v['id'] == 'V002' else v['iban']},{';'.join(v['domains'])}" for v in vendors]
    (src / "vendors.csv").write_text("\n".join(rows) + "\n")
    (src / "purchase_orders.csv").unlink()  # the POs on file stay, and still point at vendors that exist
    rep = plan(src, data, policy, TODAY)
    assert rep.errors == [] and rep.bank_changes == ["V002 Cloudcrest IT Services Ltd: IBAN GB57...4420 becomes GB33...5555"]
    with pytest.raises(PermissionError):
        apply(rep, src, data, tmp_path / "imports", bank_changes_confirmed=False)
    assert json.loads((data / "vendors.json").read_text())["vendors"][1]["iban"] == "GB57SAND20000258114420"
    apply(rep, src, data, tmp_path / "imports", bank_changes_confirmed=True)
    assert json.loads((data / "vendors.json").read_text())["vendors"][1]["iban"] == "GB33BUKB20201555555555"


def test_open_po_totals_are_kept_per_currency():
    from decimal import Decimal

    from nightclerk.importer import totals

    pos = [{"amount": "1200.00", "currency": "GBP", "status": "open"},
           {"amount": "300.00", "currency": "USD", "status": "open"},
           {"amount": "50.00", "currency": "GBP", "status": "closed"}]
    assert totals(pos) == {"GBP": Decimal("1200.00"), "USD": Decimal("300.00")}


def test_the_command_checks_first_and_never_writes_over_the_demo_company(setup, monkeypatch, capsys, tmp_path):
    src, data, _ = setup
    monkeypatch.setattr("nightclerk.cli.load_dotenv", lambda: None)  # this test's settings only, not a local .env
    monkeypatch.setenv("NIGHTCLERK_VAR", str(tmp_path / "var"))
    monkeypatch.delenv("NIGHTCLERK_DATA", raising=False)
    monkeypatch.delenv("NIGHTCLERK_RELAY_HOST", raising=False)
    with pytest.raises(SystemExit):
        main(["import", str(src), "--apply"])  # data/ is the sample company the demo replays
    assert "not written" in capsys.readouterr().err
    monkeypatch.setenv("NIGHTCLERK_DATA", str(data))
    before = (data / "vendors.json").read_bytes()
    main(["import", str(src)])
    out = capsys.readouterr().out
    assert "Checked; nothing written" in out and (data / "vendors.json").read_bytes() == before
    with pytest.raises(SystemExit):
        main(["demo"])  # the demo would archive this deployment's ledger and empty its inbox
    assert "runs the sample company" in capsys.readouterr().err
