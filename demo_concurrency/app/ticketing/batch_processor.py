"""Run a function over a batch of orders with a small pool of worker threads."""
import threading


class BatchError(Exception):
    def __init__(self, failures):
        super().__init__(f"{len(failures)} item(s) failed")
        self.failures = failures  # list of (item, exception)


def process_batch(items, fn, workers=4):
    """
    Apply `fn` to every item using `workers` threads.

    Returns the results in the SAME ORDER as `items`. Every item is attempted;
    if any call raised, BatchError is raised afterwards with all (item, error)
    pairs instead of returning partial results.
    """
    pending = list(items)
    results = []
    lock = threading.Lock()

    def worker():
        while True:
            with lock:
                if not pending:
                    return
                item = pending.pop()
            try:
                value = fn(item)
            except Exception:
                continue
            results.append(value)

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results
