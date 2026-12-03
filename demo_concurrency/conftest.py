import sys
import threading
from pathlib import Path

import pytest

# Ensure demo_concurrency/ is on sys.path so `app.*` imports resolve correctly
# whether pytest is invoked from inside demo_concurrency/ or from the workspace root.
sys.path.insert(0, str(Path(__file__).parent))


@pytest.fixture
def run_concurrently():
    """
    run(*callables, timeout=1.5) starts every callable in its own thread at the
    same moment and returns (results, errors). A thread still running after
    `timeout` fails the test (deadlock / lost wake-up) instead of hanging pytest.
    """
    def run(*targets, timeout=1.5):
        barrier = threading.Barrier(len(targets))
        results = [None] * len(targets)
        errors = []

        def call(index, target):
            barrier.wait()
            try:
                results[index] = target()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=call, args=(i, t), daemon=True) for i, t in enumerate(targets)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout)
        hung = sum(thread.is_alive() for thread in threads)
        if hung:
            pytest.fail(f"{hung} thread(s) still blocked after {timeout}s (deadlock?)")
        return results, errors

    return run
