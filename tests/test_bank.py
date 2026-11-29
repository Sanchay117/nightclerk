import time

import pytest

from nightclerk.bank.client import BankError
from nightclerk.money import make_iban

IBAN = make_iban("GB", "SAND20000012345678")


def pay(client, key="nc-case-0001", amount="100.00", **kw):
    return client.create_payment(
        idempotency_key=key, creditor_iban=IBAN, creditor_name="Vendor Ltd",
        amount=amount, currency="GBP", reference="INV-1", **kw,
    )


def test_create_is_idempotent(bank_factory):
    bank = bank_factory(settle_delay=30)
    c = bank.client()
    first, _ = pay(c)
    again, log = pay(c)
    assert first["id"] == again["id"]
    assert log[-1].outcome == "already-existed"
    assert len(c.list()) == 1


def test_same_key_different_payment_conflicts(bank_factory):
    bank = bank_factory(settle_delay=30)
    c = bank.client()
    pay(c)
    with pytest.raises(BankError) as e:
        pay(c, amount="999.00")
    assert e.value.status == 409


def test_scopes_are_enforced(bank_factory):
    bank = bank_factory(settle_delay=30)
    agent, kill = bank.client("agent"), bank.client("kill")
    p, _ = pay(agent)
    with pytest.raises(BankError) as e:
        agent.cancel(p["id"], "agent should not be able to cancel")
    assert e.value.status == 403
    with pytest.raises(BankError) as e:
        pay(kill, key="nc-kill-tries-to-pay")
    assert e.value.status == 403
    assert kill.cancel(p["id"], "kill switch")["status"] == "cancelled"


def test_the_monitor_token_can_only_read(bank_factory):
    bank = bank_factory(settle_delay=30)
    agent, watcher = bank.client("agent"), bank.client("monitor")
    p, _ = pay(agent)
    assert watcher.get(p["id"])["status"] == "pending" and watcher.account()["pending_out"]
    for act in (lambda: watcher.cancel(p["id"], "the monitor should not cancel"),
                lambda: pay(watcher, key="nc-monitor-tries-to-pay"),
                lambda: watcher.freeze("the monitor should not freeze"),
                lambda: watcher.unfreeze()):
        with pytest.raises(BankError) as e:
            act()
        assert e.value.status == 403
    assert agent.get(p["id"])["status"] == "pending"


def test_pending_can_cancel_settled_cannot(bank_factory):
    bank = bank_factory(settle_delay=0.3)
    agent, kill = bank.client("agent"), bank.client("kill")
    p, _ = pay(agent)
    deadline = time.time() + 5
    while agent.get(p["id"])["status"] == "pending" and time.time() < deadline:
        time.sleep(0.1)
    assert agent.get(p["id"])["status"] == "settled"
    with pytest.raises(BankError) as e:
        kill.cancel(p["id"], "too late")
    assert e.value.status == 409
    assert agent.account()["balance"] == "49900.00"


def test_rejects_bad_iban_and_overdraft(bank_factory):
    bank = bank_factory(settle_delay=30)
    c = bank.client()
    with pytest.raises(BankError) as e:
        c.create_payment(idempotency_key="nc-bad-iban-1", creditor_iban=IBAN[:-1] + "0",
                         creditor_name="X", amount="1.00", currency="GBP", reference="r")
    assert e.value.status == 422
    with pytest.raises(BankError) as e:
        pay(c, key="nc-too-much-1", amount="60000.00")
    assert e.value.status == 422


def test_create_then_503_on_every_attempt_still_pays_once(bank_factory):
    # The bank creates the payment, then answers 503, on every attempt
    # (fault_rate=1, idempotent replays included). The client must not create
    # a second payment, and must report the one that exists, not a failure.
    bank = bank_factory(settle_delay=30, fault_rate=1.0, fault_modes=("after",))
    bank = bank_factory(settle_delay=30, fault_rate=1.0, fault_modes=("after",))
    c = bank.client()
    data, log = pay(c, attempts=2)
    assert log[0].outcome == "error" and log[0].status == 503
    # The retry with the same key returns the payment the first call created.
    assert log[-1].outcome in ("already-existed", "found-after-errors")
    assert len(c.list()) == 1
    assert data["status"] == "pending"


def test_find_after_errors_when_every_answer_is_lost(bank_factory):
    # Create succeeds but every response is too slow, so the client never sees
    # an answer. find() must surface the one payment rather than report failure.
    bank = bank_factory(settle_delay=30, fault_rate=1.0, fault_modes=("slow",), slow_seconds=1.0)
    c = bank.client(timeout=0.3)
    data, log = pay(c, attempts=1)
    assert log[0].outcome == "timeout"
    assert log[-1].outcome == "found-after-errors"
    assert len(c.list()) == 1


def test_timeout_then_retry_pays_once(bank_factory):
    bank = bank_factory(settle_delay=30, fault_rate=1.0, fault_modes=("slow",), slow_seconds=1.5)
    c = bank.client(timeout=0.5)
    data, log = pay(c, attempts=3)
    assert len(c.list()) == 1
    assert any(a.outcome == "timeout" for a in log)


def test_refuse_before_create_eventually_reports_failure(bank_factory):
    bank = bank_factory(settle_delay=30, fault_rate=1.0, fault_modes=("before",))
    c = bank.client()
    with pytest.raises(BankError):
        pay(c, attempts=2)
    assert c.list() == []


def test_should_stop_blocks_attempts(bank_factory):
    bank = bank_factory(settle_delay=30)
    c = bank.client()
    with pytest.raises(BankError):
        pay(c, should_stop=lambda: True)
    assert c.list() == []


def test_freeze_blocks_agent_creates_until_admin_unfreezes(bank_factory):
    bank = bank_factory(settle_delay=30)
    agent, kill, admin = bank.client("agent"), bank.client("kill"), bank.client("admin")
    with pytest.raises(BankError) as e:
        agent.freeze("agent cannot freeze")  # agent token lacks the scope
    assert e.value.status == 403
    kill.freeze("kill switch test")
    with pytest.raises(BankError) as e:
        pay(agent, key="nc-after-freeze-1")
    assert e.value.status == 423
    assert agent.list() == []
    with pytest.raises(BankError):
        kill.unfreeze()  # only admin can lift it
    admin.unfreeze()
    p, _ = pay(agent, key="nc-after-unfreeze-1")
    assert p["status"] == "pending"


def test_freeze_survives_a_bank_restart(tmp_path):
    from conftest import RunningBank

    first = RunningBank(tmp_path).__enter__()
    first.client("kill").freeze("kill switch test")
    first.__exit__(None, None, None)
    second = RunningBank(tmp_path).__enter__()
    try:
        assert second.client("agent").health()["frozen"] is True
        second.client("admin").unfreeze()
        assert second.client("agent").health()["frozen"] is False
    finally:
        second.__exit__(None, None, None)
