from app.ticketing.wallet_ledger import InsufficientFunds, Ledger


def test_transfer_charges_fee_to_sender():
    ledger = Ledger({"alice": 10_000, "bob": 0})
    fee = ledger.transfer("alice", "bob", 5_000)
    assert fee == 50
    assert ledger.balance("alice") == 4_950
    assert ledger.balance("bob") == 5_000
    assert ledger.fees_collected == 50


def test_insufficient_funds_changes_nothing():
    ledger = Ledger({"alice": 100, "bob": 0})
    try:
        ledger.transfer("alice", "bob", 100)
    except InsufficientFunds:
        pass
    assert ledger.balance("alice") == 100
    assert ledger.balance("bob") == 0


def test_opposite_transfers_do_not_deadlock(run_concurrently):
    ledger = Ledger({"alice": 10_000, "bob": 10_000})
    _, errors = run_concurrently(
        lambda: ledger.transfer("alice", "bob", 1_000),
        lambda: ledger.transfer("bob", "alice", 1_000),
    )
    assert errors == []
    assert ledger.balance("alice") + ledger.balance("bob") + ledger.fees_collected == 20_000


def test_concurrent_fees_are_all_collected(run_concurrently):
    buyers = {f"buyer{i}": 10_000 for i in range(10)}
    ledger = Ledger({**buyers, "venue": 0})
    _, errors = run_concurrently(*[
        (lambda name=name: ledger.transfer(name, "venue", 1_000)) for name in buyers
    ])
    assert errors == []
    assert ledger.balance("venue") == 10_000
    assert ledger.fees_collected == 10 * 10
