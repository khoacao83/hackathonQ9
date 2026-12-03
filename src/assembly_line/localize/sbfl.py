"""
Spectrum-Based Fault Localisation (SBFL) with the Ochiai formula.

    suspiciousness(line) = ef / sqrt(F * (ef + ep))

ef = failing tests that execute the line, ep = passing tests that execute it,
F = total failing tests. Line scores are aggregated to functions (max) and
files (max over functions).

Known limitation: with few tests, SBFL often ties or favours helper code that
only the failing input reaches. That is why `locate.py` fuses it with text
retrieval and test-name heuristics instead of trusting it alone.
"""
from __future__ import annotations

import ast
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from assembly_line.sandbox.workspace import prepare_sandbox, sandbox_env

_SRC_ROOT = str(Path(__file__).resolve().parents[2])


@dataclass
class SBFLResult:
    ran: bool
    failing_tests: list[str] = field(default_factory=list)
    passing_tests: int = 0
    lines: list[tuple[str, int, float]] = field(default_factory=list)       # (file, line, score)
    functions: list[tuple[str, str, float]] = field(default_factory=list)   # (file, symbol, score)
    files: list[tuple[str, float]] = field(default_factory=list)            # (file, score)
    error: str = ""

    def file_ranking(self) -> list[str]:
        return [f for f, s in self.files if s > 0]


def collect_spectra(
    project_root: str,
    test_targets: list[str] | None = None,
    timeout: int = 300,
    isolate: bool = True,
) -> dict:
    """
    Run pytest with the tracing plugin in a throwaway copy of the project and
    return the raw per-test spectra. File paths are relative to the project
    root, so they are valid for the original tree as well.

    `isolate=False` runs in place; only for directories that are already
    disposable copies (e.g. the benchmark's mutant workspace).
    """
    root = Path(project_root).resolve()
    if not root.is_dir():
        raise RuntimeError(f"project directory not found: {root}")
    with tempfile.TemporaryDirectory(prefix="aic_sbfl_") as tmp:
        out = Path(tmp) / "spectra.json"
        sandbox = prepare_sandbox(str(root), prefix="aic_sbfl_src_") if isolate else str(root)
        try:
            env = sandbox_env()
            env["AIC_SBFL_ROOT"] = sandbox
            env["AIC_SBFL_OUT"] = str(out)
            env["PYTHONPATH"] = os.pathsep.join(p for p in (_SRC_ROOT, env.get("PYTHONPATH", "")) if p)
            cmd = [sys.executable, "-m", "pytest", *(test_targets or ["tests"]), "-q",
                   "-p", "assembly_line.localize.sbfl_plugin", "-p", "no:cacheprovider", "--tb=no"]
            proc = subprocess.run(cmd, cwd=sandbox, env=env, capture_output=True, text=True, timeout=timeout)
        finally:
            if isolate:
                shutil.rmtree(sandbox, ignore_errors=True)
        if not out.exists():
            raise RuntimeError((proc.stdout + proc.stderr).strip()[-800:] or "no spectra produced")
        return json.loads(out.read_text(encoding="utf-8"))


def _function_map(root: Path, rel: str) -> list[tuple[int, int, str]]:
    try:
        tree = ast.parse((root / rel).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return []
    spans: list[tuple[int, int, str]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            spans.append((node.lineno, node.end_lineno or node.lineno, node.name))
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    spans.append((item.lineno, item.end_lineno or item.lineno, f"{node.name}.{item.name}"))
    return spans


def ochiai(spectra: dict, project_root: str, failing_subset: set[str] | None = None) -> SBFLResult:
    tests = spectra.get("tests", {})
    failed = [t for t, d in tests.items() if d.get("failed") and (failing_subset is None or t in failing_subset)]
    passed = [t for t, d in tests.items() if not d.get("failed")]
    result = SBFLResult(ran=True, failing_tests=failed, passing_tests=len(passed))
    if not failed:
        return result

    ef: dict[tuple[str, int], int] = defaultdict(int)
    ep: dict[tuple[str, int], int] = defaultdict(int)
    for name in failed:
        for path, lines in tests[name]["lines"].items():
            for ln in lines:
                ef[(path, ln)] += 1
    for name in passed:
        for path, lines in tests[name]["lines"].items():
            for ln in lines:
                ep[(path, ln)] += 1

    total_failed = len(failed)
    scores = {
        key: e / math.sqrt(total_failed * (e + ep.get(key, 0)))
        for key, e in ef.items()
    }
    result.lines = sorted(((p, ln, round(s, 4)) for (p, ln), s in scores.items()), key=lambda x: (-x[2], x[0], x[1]))

    root = Path(project_root).resolve()
    by_file: dict[str, list[tuple[int, float]]] = defaultdict(list)
    for (path, ln), s in scores.items():
        by_file[path].append((ln, s))

    func_scores: dict[tuple[str, str], float] = {}
    for path, line_scores in by_file.items():
        spans = sorted(_function_map(root, path))
        starts = [a for a, _b, _n in spans]
        for ln, s in line_scores:
            # Spans (top-level functions and methods) never overlap, so bisect finds the only candidate.
            idx = bisect_right(starts, ln) - 1
            symbol = spans[idx][2] if idx >= 0 and ln <= spans[idx][1] else "<module>"
            # Constructors / module-level code run in nearly every test: down-weight them.
            if symbol == "<module>" or symbol.rsplit(".", 1)[-1].startswith("__"):
                s *= 0.5
            key = (path, symbol)
            func_scores[key] = max(func_scores.get(key, 0.0), s)
    result.functions = sorted(((p, f, round(s, 4)) for (p, f), s in func_scores.items()), key=lambda x: (-x[2], x[0]))

    file_scores: dict[str, float] = {}
    for p, _f, s in result.functions:
        file_scores[p] = max(file_scores.get(p, 0.0), s)
    result.files = sorted(file_scores.items(), key=lambda x: (-x[1], x[0]))
    return result


def run_sbfl(
    project_root: str,
    test_targets: list[str] | None = None,
    failing_subset: set[str] | None = None,
    timeout: int = 300,
) -> SBFLResult:
    try:
        spectra = collect_spectra(project_root, test_targets, timeout)
    except Exception as exc:  # noqa: BLE001
        return SBFLResult(ran=False, error=str(exc))
    return ochiai(spectra, project_root, failing_subset)
