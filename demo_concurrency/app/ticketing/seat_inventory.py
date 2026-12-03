"""Seat inventory for an event: customers place temporary holds that expire."""
import threading
import time


class SoldOut(Exception):
    pass


class SeatInventory:
    """
    Thread-safe seat counter.

    - hold(qty) reserves seats and returns a hold id; it must never hand out
      more seats than `capacity`, even when many buyers click at once.
    - release(hold_id) gives the seats of a hold back.
    - expire_holds() releases every hold whose time is up and returns how many
      seats came back.
    """

    def __init__(self, capacity, hold_seconds=60.0, audit_delay=0.005, clock=time.monotonic):
        self.capacity = capacity
        self.available = capacity
        self.hold_seconds = hold_seconds
        self._audit_delay = audit_delay
        self._clock = clock
        self._holds = {}  # hold_id -> (qty, expires_at)
        self._next_id = 0
        self._lock = threading.Lock()

    def _audit(self, event, **data):
        """Write to the external audit log (simulated network call)."""
        time.sleep(self._audit_delay)

    def hold(self, qty):
        if qty <= 0:
            raise ValueError("qty must be positive")
        if self.available < qty:
            raise SoldOut(f"only {self.available} seat(s) left")
        self._audit("hold_requested", qty=qty)
        with self._lock:
            self.available -= qty
            self._next_id += 1
            hold_id = self._next_id
            self._holds[hold_id] = (qty, self._clock() + self.hold_seconds)
        return hold_id

    def release(self, hold_id):
        with self._lock:
            qty, _ = self._holds.pop(hold_id)
            self.available += qty

    def expire_holds(self):
        now = self._clock()
        released = 0
        with self._lock:
            for hold_id, (qty, expires_at) in list(self._holds.items()):
                if expires_at <= now:
                    self.release(hold_id)
                    released += qty
        return released
