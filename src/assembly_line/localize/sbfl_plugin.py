"""
pytest plugin: record which project source lines each test executes.

Loaded with `pytest -p assembly_line.localize.sbfl_plugin`. Configured via env:
  AIC_SBFL_ROOT  project root (only files under it are traced)
  AIC_SBFL_OUT   JSON output path

Output: {"tests": {nodeid: {"failed": bool, "lines": {rel_path: [line, ...]}, "message"?: str}}}
Test files themselves are not traced. Uses sys.settrace (stdlib only).
"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import pytest

_ROOT = str(Path(os.environ.get("AIC_SBFL_ROOT", ".")).resolve())
_OUT = os.environ.get("AIC_SBFL_OUT", "sbfl_coverage.json")
_SEP = os.sep

_results: dict[str, dict] = {}
_current: dict[str, set[int]] | None = None
_interesting: dict[str, str | None] = {}


def _rel_if_traced(filename: str) -> str | None:
    cached = _interesting.get(filename, "")
    if cached != "":
        return cached
    rel: str | None = None
    try:
        full = str(Path(filename).resolve())
        if full.startswith(_ROOT + _SEP):
            candidate = Path(full).relative_to(_ROOT).as_posix()
            name = candidate.rsplit("/", 1)[-1]
            parts = candidate.split("/")[:-1]
            is_test = (
                name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"
                or "tests" in parts or "test" in parts
            )
            if candidate.endswith(".py") and not is_test:
                rel = candidate
    except (OSError, ValueError):
        rel = None
    _interesting[filename] = rel
    return rel


def _local_tracer(frame, event, arg):  # noqa: ANN001
    if event == "line" and _current is not None:
        rel = _interesting.get(frame.f_code.co_filename)
        if rel:
            _current.setdefault(rel, set()).add(frame.f_lineno)
    return _local_tracer


def _global_tracer(frame, event, arg):  # noqa: ANN001
    if event != "call" or _current is None:
        return None
    rel = _rel_if_traced(frame.f_code.co_filename)
    if rel is None:
        return None
    _current.setdefault(rel, set()).add(frame.f_lineno)
    return _local_tracer


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):  # noqa: ANN001
    global _current
    _current = {}
    _results.setdefault(item.nodeid, {"failed": False, "lines": {}})
    previous = sys.gettrace()
    sys.settrace(_global_tracer)
    threading.settrace(_global_tracer)
    try:
        return (yield)
    finally:
        sys.settrace(previous)
        threading.settrace(None)  # type: ignore[arg-type]
        _results[item.nodeid]["lines"] = {k: sorted(v) for k, v in _current.items()}
        _current = None


def pytest_runtest_logreport(report):  # noqa: ANN001
    if report.failed:
        entry = _results.setdefault(report.nodeid, {"failed": False, "lines": {}})
        entry["failed"] = True
        crash = getattr(getattr(report, "longrepr", None), "reprcrash", None)
        message = getattr(crash, "message", None)
        if message and "message" not in entry:
            entry["message"] = str(message)[:500]


def pytest_sessionfinish(session, exitstatus):  # noqa: ANN001
    Path(_OUT).parent.mkdir(parents=True, exist_ok=True)
    Path(_OUT).write_text(json.dumps({"tests": _results}), encoding="utf-8")
