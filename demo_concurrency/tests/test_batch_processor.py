import time

import pytest

from app.ticketing.batch_processor import BatchError, process_batch


def test_empty_batch():
    assert process_batch([], lambda x: x) == []


def test_results_keep_input_order():
    def slow_for_small(n):
        time.sleep(0.01 * (10 - n))  # later items finish first
        return n * n

    items = list(range(10))
    assert process_batch(items, slow_for_small, workers=4) == [n * n for n in items]


def test_failures_are_reported_after_all_items_ran():
    seen = []

    def charge(order):
        seen.append(order)
        if order % 4 == 0:
            raise ValueError(f"card declined for {order}")
        return order

    with pytest.raises(BatchError) as info:
        process_batch(list(range(1, 10)), charge, workers=3)

    assert sorted(seen) == list(range(1, 10))
    assert sorted(item for item, _ in info.value.failures) == [4, 8]
    assert all(isinstance(err, ValueError) for _, err in info.value.failures)
