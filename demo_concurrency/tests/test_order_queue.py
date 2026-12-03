import threading
import time

import pytest

from app.ticketing.order_queue import OrderQueue, QueueClosed


def test_fifo_order():
    queue = OrderQueue(maxsize=3)
    for order in ("a", "b", "c"):
        queue.put(order)
    assert [queue.take(), queue.take(), queue.take()] == ["a", "b", "c"]


def test_put_after_close_is_rejected():
    queue = OrderQueue(maxsize=1)
    queue.close()
    with pytest.raises(QueueClosed):
        queue.put("late")


def test_one_order_wakes_exactly_one_of_two_waiting_workers():
    queue = OrderQueue(maxsize=5)
    taken = []
    workers = [threading.Thread(target=lambda: taken.append(queue.take()), daemon=True) for _ in range(2)]
    for w in workers:
        w.start()
    time.sleep(0.1)  # both workers are now blocked in take()

    queue.put("order-1")
    time.sleep(0.1)

    assert taken == ["order-1"], "a worker woke up without an order while the queue is open"
    assert sum(w.is_alive() for w in workers) == 1
    queue.put("order-2")
    for w in workers:
        w.join(1.5)
    assert sorted(taken) == ["order-1", "order-2"]


def test_close_wakes_blocked_workers():
    queue = OrderQueue(maxsize=5)
    taken = []
    worker = threading.Thread(target=lambda: taken.append(queue.take()), daemon=True)
    worker.start()
    time.sleep(0.1)

    queue.close()
    worker.join(1.5)

    assert not worker.is_alive(), "worker still blocked after close()"
    assert taken == [None]
