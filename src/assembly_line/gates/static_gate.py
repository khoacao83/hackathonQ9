"""
Static Gate: cheap checks on the patched files before any test runs.

  1. compile()  every changed .py file must still be valid Python (always on)
  2. ruff       optional; only critical rules (syntax, undefined names) by default
  3. mypy       optional; slower, off by default

Linters only fail the gate for diagnostics the patch *introduced*: the same
check is run on the original files and pre-existing findings are subtracted
(compared without line numbers, since the patch shifts lines).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_RUFF_SELECT = "E9,F63,F7,F82"


@dataclass
class StaticResult:
    passed: bool
    checks: list[str] = field(default_factory=list)     # which checks ran
    skipped: list[str] = field(default_factory=list)    # which were enabled but unavailable
    problems: list[str] = field(default_factory=list)   # new findings

    def summary(self) -> str:
        if self.passed:
            ran = ", ".join(self.checks) or "none"
            extra = f" (unavailable: {', '.join(self.skipped)})" if self.skipped else ""
            return f"PASS: {ran}{extra}"
        return "FAIL: " + "; ".join(self.problems[:5])


def _cfg(policy: dict[str, Any]) -> dict[str, Any]:
    cfg = policy.get("static", {}) if isinstance(policy, dict) else {}
    return cfg if isinstance(cfg, dict) else {}


def _compile_errors(root: Path, files: list[str]) -> list[str]:
    problems: list[str] = []
    for rel in files:
        path = root / rel
        if not path.is_file():
            continue  # deleted by the patch
        try:
            compile(path.read_text(encoding="utf-8"), rel, "exec")
        except SyntaxError as exc:
            problems.append(f"{rel}:{exc.lineno}: SyntaxError: {exc.msg}")
        except (UnicodeDecodeError, ValueError) as exc:
            problems.append(f"{rel}: cannot compile ({exc})")
    return problems


_LOC_RE = re.compile(r":\d+(?::\d+)?:")


def _strip_location(line: str) -> str:
    return _LOC_RE.sub(":", line, count=1).strip()


def _run_tool(cmd: list[str], cwd: Path, timeout: int) -> list[str]:
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [f"[tool error] {exc}"]
    return [ln for ln in (proc.stdout + proc.stderr).splitlines() if _LOC_RE.search(ln)]


def _new_findings(after: list[str], before: list[str]) -> list[str]:
    remaining = Counter(_strip_location(x) for x in before)
    new: list[str] = []
    for line in after:
        key = _strip_location(line)
        if remaining[key] > 0:
            remaining[key] -= 1
        else:
            new.append(line)
    return new


def _ruff_cmd(files: list[str], select: str) -> list[str] | None:
    exe = shutil.which("ruff")
    if not exe:
        return None
    return [exe, "check", "--no-cache", "--quiet", "--output-format", "concise", "--select", select, *files]


def _mypy_cmd(files: list[str]) -> list[str] | None:
    exe = shutil.which("mypy")
    if exe:
        base = [exe]
    else:
        try:
            import mypy  # type: ignore  # noqa: F401
        except ImportError:
            return None
        base = [sys.executable, "-m", "mypy"]
    # No cache dir: mypy is also run (read-only) against the real source tree.
    return [*base, "--ignore-missing-imports", "--no-error-summary", "--no-incremental",
            "--cache-dir", os.devnull, "--follow-imports", "silent", *files]


def run_static_gate(
    sandbox: str,
    original_root: str,
    changed_files: list[str],
    policy: dict[str, Any] | None = None,
    timeout: int = 120,
) -> StaticResult:
    cfg = _cfg(policy or {})
    py_files = [f for f in changed_files if f.endswith(".py")]
    result = StaticResult(passed=True, checks=["compile"])
    if not py_files:
        return result

    patched, original = Path(sandbox), Path(original_root)
    result.problems += _compile_errors(patched, py_files)
    if result.problems:
        result.passed = False
        return result  # linters on a file that doesn't parse only add noise

    existing = [f for f in py_files if (patched / f).is_file()]
    for name, enabled, make_cmd in (
        ("ruff", cfg.get("ruff", True), lambda fs: _ruff_cmd(fs, str(cfg.get("ruff_select") or DEFAULT_RUFF_SELECT))),
        ("mypy", cfg.get("mypy", False), _mypy_cmd),
    ):
        if not enabled or not existing:
            continue
        cmd = make_cmd(existing)
        if cmd is None:
            result.skipped.append(name)
            continue
        after = _run_tool(cmd, patched, timeout)
        before_files = [f for f in existing if (original / f).is_file()]
        before = _run_tool(make_cmd(before_files), original, timeout) if before_files else []
        new = _new_findings(after, before)
        result.checks.append(name)
        if new:
            result.problems += [f"{name}: {x}" for x in new]

    result.passed = not result.problems
    return result
