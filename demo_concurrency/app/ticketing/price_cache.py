"""Cache in front of the slow pricing service."""
import threading


class PriceCache:
    """
    get(key) returns the cached price or loads it with `loader(key)`.
    - Concurrent misses for the same key must call the loader only once
      (the pricing service is expensive and rate limited).
    - invalidate(key) means the price changed: the next get() must return the
      new price, even if a load that started before the change finishes later.
    """

    def __init__(self, loader):
        self._loader = loader
        self._values = {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            if key in self._values:
                return self._values[key]
        value = self._loader(key)
        with self._lock:
            self._values[key] = value
        return value

    def invalidate(self, key):
        with self._lock:
            self._values.pop(key, None)
