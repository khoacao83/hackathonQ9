"""
Evaluation of one candidate patch, gate by gate, in its own fresh sandbox:

  Patch Gate       format, path safety, policy scope, size limits
  apply            git apply / pure-Python fallback
  Static Gate      compile + optional ruff / mypy (new findings only)
  Test Gate        selected tests (+ reproduction test), with line tracing
  Coverage Gate    were the changed lines executed by the tests?
  Regression Gate  broader suite: no test may fail that passed before the patch

Candidates are independent, so several can be evaluated in parallel.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from assembly_line.gates.coverage_gate import CoverageResult, evaluate_coverage
from assembly_line.gates.static_gate import StaticResult, run_static_gate
from assembly_line.patch.patch_applier import apply_patch
from assembly_line.patch.patch_validator import count_changed_lines, validate_patch
from assembly_line.sandbox.test_runner import build_feedback, failing_test_ids
from assembly_line.sandbox.workspace import prepare_sandbox

# Order used to pick the most informative failed candidate for feedback.
_STAGE_RANK = {
    "PASSED": 0, "REGRESSION_FAILED": 1, "COVERAGE_FAILED": 2, "TESTS_FAILED": 3,
    "STATIC_FAILED": 4, "REJECTED": 5,
}


@dataclass
class Candidate:
    index: int
    patch: str
    status: str = "PENDING"
    reason: str = ""
    changed_files: list[str] = field(default_factory=list)
    test_result: dict[str, Any] = field(default_factory=lambda: {"passed": False, "output": ""})
    static: StaticResult | None = None
    coverage: CoverageResult | None = None
    regression: dict[str, Any] | None = None
    summary: str = ""          # short error lines (console / report)
    feedback: str = ""         # detailed feedback sent to the model
    extra_allowed: list[str] = field(default_factory=list)

    @property
    def sha(self) -> str:
        return hashlib.sha256(self.patch.encode()).hexdigest()

    @property
    def changed_lines(self) -> int:
        return count_changed_lines(self.patch)

    @property
    def patch_status(self) -> str:
        return "REJECTED" if self.status == "REJECTED" else "APPLIED"

    @property
    def test_status(self) -> str:
        if self.status == "PASSED":
            return "PASSED"
        return "SKIPPED" if self.status in ("REJECTED", "STATIC_FAILED") else "FAILED"

    def to_record(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "sha_prefix": self.sha[:12],
            "status": self.status,
            "changed_lines": self.changed_lines,
            "changed_files": self.changed_files,
            "reason": self.reason,
        }


@dataclass
class EvalEnv:
    project_root: str
    policy: dict[str, Any]
    allowed_files: list[str]
    test_targets: list[str]
    test_timeout: int
    run_pytest: Callable[..., dict[str, Any]]
    extract_short_error: Callable[[str], list[str]]
    trace: bool = True
    coverage_min: float = 1.0
    coverage_mode: str = "warn"
    coverage_enabled: bool = True
    regression_targets: list[str] | None = None
    repro: tuple[str, str] | None = None     # (relative path, source) written into every sandbox
    sandboxes: list[str] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _regression_baseline: dict[str, Any] | None = None

    def track(self, sandbox: str) -> None:
        with self._lock:
            self.sandboxes.append(sandbox)

    def discard(self, sandbox: str) -> None:
        shutil.rmtree(sandbox, ignore_errors=True)
        with self._lock:
            if sandbox in self.sandboxes:
                self.sandboxes.remove(sandbox)

    def fresh_sandbox(self) -> str:
        sandbox = prepare_sandbox(self.project_root)
        self.track(sandbox)
        if self.repro:
            rel, source = self.repro
            dest = Path(sandbox) / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(source, encoding="utf-8")
        return sandbox

    def regression_baseline(self) -> dict[str, Any]:
        """Run the regression suite once on unpatched code (lazily, shared by candidates)."""
        with self._lock:
            if self._regression_baseline is not None:
                return self._regression_baseline
        sandbox = self.fresh_sandbox()
        try:
            res = self.run_pytest(sandbox, self.regression_targets, self.test_timeout)
            baseline = {"returncode": res.get("returncode"), "failing": failing_test_ids(res["output"], sandbox)}
        finally:
            self.discard(sandbox)
        with self._lock:
            if self._regression_baseline is None:
                self._regression_baseline = baseline
            return self._regression_baseline


def traceback_source_files(project_root: str, sandbox: str, test_output: str) -> list[str]:
    """Project source files (never tests) that appear in tracebacks."""
    found: list[str] = []
    for abs_path in re.findall(r'File "([^"]+\.py)"', test_output):
        rel = None
        for root in (sandbox, project_root):
            try:
                rel = Path(abs_path).resolve().relative_to(Path(root).resolve()).as_posix()
                break
            except (ValueError, OSError):
                continue
        if not rel or rel.startswith("tests/") or "/tests/" in f"/{rel}" or rel in found:
            continue
        if (Path(project_root) / rel).exists():
            found.append(rel)
    return found


def _run_regression(env: EvalEnv, sandbox: str) -> dict[str, Any]:
    baseline = env.regression_baseline()
    res = env.run_pytest(sandbox, env.regression_targets, env.test_timeout)
    after = failing_test_ids(res["output"], sandbox)
    new = sorted(after - baseline["failing"])
    fixed = sorted(baseline["failing"] - after)
    broken_run = res.get("returncode") not in (0, 1) and baseline.get("returncode") in (0, 1)
    ok = not new and not broken_run
    return {
        "passed": ok,
        "targets": env.regression_targets,
        "new_failures": new,
        "fixed": fixed,
        "still_failing": sorted(after & baseline["failing"]),
        "returncode": res.get("returncode"),
        "output": res["output"] if not ok else "",
    }


def evaluate_candidate(env: EvalEnv, cand: Candidate) -> Candidate:
    ok, reason, _targets = validate_patch(
        patch_text=cand.patch, project_root=env.project_root,
        allowed_files=env.allowed_files, policy=env.policy,
    )
    if not ok:
        cand.status, cand.reason = "REJECTED", f"Patch validation failed: {reason}"
        cand.summary = cand.feedback = f"Patch rejected: {cand.reason}"
        return cand

    sandbox = env.fresh_sandbox()
    fd, trace_file = tempfile.mkstemp(prefix="aic_trace_", suffix=".json")
    os.close(fd)
    os.unlink(trace_file)  # the plugin creates it; absence means "no trace"
    try:
        try:
            cand.changed_files = apply_patch(sandbox, cand.patch, allowed_files=env.allowed_files)
        except Exception as exc:  # noqa: BLE001
            cand.status, cand.reason = "REJECTED", str(exc)
            cand.summary = cand.feedback = f"Patch rejected: {exc}"
            return cand

        cand.static = run_static_gate(sandbox, env.project_root, cand.changed_files, env.policy)
        if not cand.static.passed:
            cand.status, cand.reason = "STATIC_FAILED", "; ".join(cand.static.problems[:3])
            cand.summary = "Static gate failed: " + cand.reason
            cand.feedback = "Static checks failed on the patched files:\n" + "\n".join(cand.static.problems)
            return cand

        use_trace = env.trace and env.coverage_enabled
        cand.test_result = env.run_pytest(
            sandbox, env.test_targets, env.test_timeout, trace_out=trace_file if use_trace else None,
        )
        output = cand.test_result["output"]
        if not cand.test_result["passed"]:
            cand.status = "TESTS_FAILED"
            cand.summary = "\n".join(env.extract_short_error(output))
            cand.reason = cand.summary.splitlines()[0] if cand.summary else "tests failed"
            cand.feedback = build_feedback(output)
            cand.extra_allowed = traceback_source_files(env.project_root, sandbox, output)
            return cand

        if env.coverage_enabled:
            cand.coverage = evaluate_coverage(
                cand.patch, sandbox, trace_file if use_trace else None, env.coverage_min, env.coverage_mode,
            )
            if cand.coverage.status == "FAIL":
                cand.status, cand.reason = "COVERAGE_FAILED", cand.coverage.summary()
                cand.summary = cand.reason
                cand.feedback = (
                    "The tests pass, but they do not execute some lines your patch changed, so the "
                    "change is unverified (possibly in the wrong place).\n" + cand.coverage.summary()
                )
                return cand

        if env.regression_targets:
            cand.regression = _run_regression(env, sandbox)
            if not cand.regression["passed"]:
                cand.status = "REGRESSION_FAILED"
                new = cand.regression["new_failures"]
                cand.reason = (f"{len(new)} previously passing test(s) now fail" if new
                               else f"regression run exited with code {cand.regression['returncode']}")
                cand.summary = cand.reason + (": " + ", ".join(new[:5]) if new else "")
                cand.feedback = (
                    "The target tests pass, but the patch breaks other tests that passed before it:\n"
                    + build_feedback(cand.regression["output"])
                )
                cand.extra_allowed = traceback_source_files(env.project_root, sandbox, cand.regression["output"])
                return cand

        cand.status = "PASSED"
        return cand
    finally:
        env.discard(sandbox)
        try:
            os.unlink(trace_file)
        except OSError:
            pass


def pick_winner(cands: list[Candidate]) -> Candidate | None:
    passed = [c for c in cands if c.status == "PASSED"]
    return min(passed, key=lambda c: (c.changed_lines, c.index)) if passed else None


def pick_most_informative(cands: list[Candidate]) -> Candidate | None:
    if not cands:
        return None
    return min(cands, key=lambda c: (_STAGE_RANK.get(c.status, 9), len(c.summary.splitlines()), c.index))
