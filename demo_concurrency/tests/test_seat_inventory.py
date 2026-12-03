import threading

from app.ticketing.seat_inventory import SeatInventory, SoldOut


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


def test_single_hold_and_release():
    inventory = SeatInventory(capacity=3)
    hold_id = inventory.hold(2)
    assert inventory.available == 1
    inventory.release(hold_id)
    assert inventory.available == 3


def test_concurrent_buyers_never_oversell(run_concurrently):
    inventory = SeatInventory(capacity=5)
    results, errors = run_concurrently(*[lambda: inventory.hold(1)] * 20)

    sold = [r for r in results if r is not None]
    assert len(sold) == 5
    assert all(isinstance(e, SoldOut) for e in errors)
    assert inventory.available == 0


def test_expired_holds_return_their_seats():
    clock = FakeClock()
    inventory = SeatInventory(capacity=4, hold_seconds=10, clock=clock)
    inventory.hold(3)
    clock.now = 11

    outcome = {}
    worker = threading.Thread(target=lambda: outcome.update(released=inventory.expire_holds()), daemon=True)
    worker.start()
    worker.join(1.5)

    assert not worker.is_alive(), "expire_holds() never returned (deadlock?)"
    assert outcome["released"] == 3
    assert inventory.available == 4
