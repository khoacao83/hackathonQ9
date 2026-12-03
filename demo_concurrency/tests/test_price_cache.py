import threading
import time

from app.ticketing.price_cache import PriceCache


def test_second_get_uses_the_cache():
    calls = []
    cache = PriceCache(lambda key: calls.append(key) or 100)
    assert cache.get("vip") == 100
    assert cache.get("vip") == 100
    assert calls == ["vip"]


def test_concurrent_misses_load_only_once(run_concurrently):
    calls = []

    def slow_loader(key):
        calls.append(key)
        time.sleep(0.05)
        return 250

    cache = PriceCache(slow_loader)
    results, errors = run_concurrently(*[lambda: cache.get("vip")] * 8)

    assert errors == []
    assert results == [250] * 8
    assert calls == ["vip"]


def test_invalidate_during_a_slow_load_keeps_the_new_price():
    prices = {"vip": 100}
    first_load_started = threading.Event()
    release_first_load = threading.Event()

    def loader(key):
        price = prices[key]  # read before the change...
        if not first_load_started.is_set():
            first_load_started.set()
            release_first_load.wait(1.5)  # ...and return after it
        return price

    cache = PriceCache(loader)
    early = threading.Thread(target=lambda: cache.get("vip"), daemon=True)
    early.start()
    assert first_load_started.wait(1.5)

    prices["vip"] = 120
    cache.invalidate("vip")
    release_first_load.set()
    early.join(1.5)

    assert cache.get("vip") == 120
