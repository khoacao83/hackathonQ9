"""
Coverage Gate: did the tests actually execute the lines the patch changed?

A patch can "pass" simply because no test reaches it. Using the per-test line
spectra recorded during the test run (SBFL tracing plugin), this gate measures
the fraction of *executable* added lines that at least one test executed.

Pure deletions and comment-only changes have no executable added lines; the
gate reports them as not applicable instead of guessing.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import CodeType
from typing import Any

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def added_lines(patch_text: str) -> dict[str, set[int]]:
    """New-file line numbers of '+' lines, per target file."""
    result: dict[str, set[int]] = {}
    current: str | None = None
    new_line = 0
    for line in patch_text.splitlines():
        if line.startswith("+++ "):
            path = line[4:].split("\t")[0].strip()
            path = path[2:] if path.startswith(("a/", "b/")) else path
            current = None if path == "/dev/null" else path
            continue
        if line.startswith("--- "):
            continue
        match = _HUNK_RE.match(line)
        if match:
            new_line = int(match.group(1))
            continue
        if current is None or line.startswith("\\"):
            continue
        if line.startswith("+"):
            result.setdefault(current, set()).add(new_line)
            new_line += 1
        elif line.startswith("-"):
            continue
        else:
            new_line += 1
    return result


def executable_lines(source: str, filename: str = "<patched>") -> set[int]:
    """Line numbers that carry bytecode (what a line tracer can ever report)."""
    try:
        code = compile(source, filename, "exec")
    except (SyntaxError, ValueError):
        return set()
    lines: set[int] = set()
    stack: list[CodeType] = [code]
    while stack:
        co = stack.pop()
        lines.update(ln for _s, _e, ln in co.co_lines() if ln is not None)
        stack.extend(c for c in co.co_consts if isinstance(c, CodeType))
    return lines


def covered_lines(spectra: dict[str, Any]) -> dict[str, set[int]]:
    covered: dict[str, set[int]] = {}
    for data in (spectra.get("tests") or {}).values():
        for path, lines in (data.get("lines") or {}).items():
            covered.setdefault(path, set()).update(lines)
    return covered


@dataclass
class CoverageResult:
    status: str                      # PASS | WARN | FAIL | SKIPPED | N/A
    ratio: float | None = None
    changed: int = 0
    covered: int = 0
    uncovered: dict[str, list[int]] = field(default_factory=dict)
    reason: str = ""

    def summary(self) -> str:
        if self.ratio is None:
            return f"{self.status}: {self.reason}"
        detail = f"{self.covered}/{self.changed} changed executable line(s) executed by tests ({self.ratio:.0%})"
        if self.uncovered:
            where = ", ".join(f"{f}:{','.join(map(str, ls[:6]))}" for f, ls in self.uncovered.items())
            detail += f"; not executed: {where}"
        return f"{self.status}: {detail}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status, "ratio": self.ratio, "changed": self.changed,
            "covered": self.covered, "uncovered": self.uncovered, "reason": self.reason,
        }


def coverage_settings(policy: dict[str, Any]) -> tuple[bool, float, str]:
    cfg = policy.get("coverage", {}) if isinstance(policy, dict) else {}
    cfg = cfg if isinstance(cfg, dict) else {}
    enabled = bool(cfg.get("enabled", True))
    try:
        minimum = float(cfg.get("min_changed_line_coverage", 1.0))
    except (TypeError, ValueError):
        minimum = 1.0
    mode = str(cfg.get("mode", "warn")).strip().lower()
    return enabled, minimum, mode if mode in {"warn", "enforce"} else "warn"


def evaluate_coverage(
    patch_text: str,
    patched_root: str,
    trace_file: str | None,
    minimum: float = 1.0,
    mode: str = "warn",
) -> CoverageResult:
    if not trace_file or not Path(trace_file).exists():
        return CoverageResult("SKIPPED", reason="no line trace (Docker sandbox or tracing disabled)")
    try:
        spectra = json.loads(Path(trace_file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return CoverageResult("SKIPPED", reason=f"unreadable line trace ({exc})")

    covered = covered_lines(spectra)
    root = Path(patched_root)
    changed_total = covered_total = 0
    uncovered: dict[str, list[int]] = {}
    for rel, lines in added_lines(patch_text).items():
        if not rel.endswith(".py"):
            continue
        try:
            source = (root / rel).read_text(encoding="utf-8")
        except OSError:
            continue
        relevant = lines & executable_lines(source, rel)
        hit = relevant & covered.get(rel, set())
        changed_total += len(relevant)
        covered_total += len(hit)
        missing = sorted(relevant - hit)
        if missing:
            uncovered[rel] = missing

    if changed_total == 0:
        return CoverageResult("N/A", reason="patch adds no executable lines (deletion or comments only)")
    ratio = covered_total / changed_total
    ok = ratio + 1e-9 >= minimum
    status = "PASS" if ok else ("FAIL" if mode == "enforce" else "WARN")
    return CoverageResult(status, round(ratio, 4), changed_total, covered_total, uncovered)
