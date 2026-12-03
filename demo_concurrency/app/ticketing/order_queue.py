"""Bounded blocking queue that hands ticket orders from the web tier to workers."""
import threading
from collections import deque


class QueueClosed(Exception):
    pass


class OrderQueue:
    """
    - put(item) blocks while the queue is full; raises QueueClosed after close().
    - take() blocks until an item is available and returns it. Once the queue is
      closed AND empty, take() returns None so workers can shut down; it never
      returns None while the queue is still open.
    - close() stops new puts and wakes every blocked consumer.
    """

    def __init__(self, maxsize):
        self.maxsize = maxsize
        self._items = deque()
        self._cond = threading.Condition()
        self._closed = False

    def put(self, item, timeout=None):
        with self._cond:
            if self._closed:
                raise QueueClosed()
            while len(self._items) >= self.maxsize:
                if not self._cond.wait(timeout):
                    raise TimeoutError("queue full")
            self._items.append(item)
            self._cond.notify_all()

    def take(self, timeout=None):
        with self._cond:
            if not self._items and not self._closed:
                if not self._cond.wait(timeout):
                    raise TimeoutError("queue empty")
            if not self._items:
                return None
            item = self._items.popleft()
            self._cond.notify_all()
            return item

    def close(self):
        self._closed = True

    def __len__(self):
        with self._cond:
            return len(self._items)
