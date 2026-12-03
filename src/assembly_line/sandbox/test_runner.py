import os
import re
import subprocess
import sys
from pathlib import Path

from assembly_line.sandbox.workspace import sandbox_env

_SRC_ROOT = str(Path(__file__).resolve().parents[2])


def run_pytest(
    project_root: str,
    test_targets: list[str] | None = None,
    timeout_seconds: int | None = None,
    trace_out: str | None = None,
) -> dict:
    """
    Run pytest inside project_root against the provided test targets.

    With `trace_out`, the SBFL tracing plugin also records which project lines
    each test executed (JSON at that path), used by the coverage gate.

    Returns:
        {
            "passed": bool,
            "output": str,       # full captured stdout+stderr
            "returncode": int,
        }
    """
    selected_targets = test_targets or ["tests"]
    pytest_targets = [str(Path(project_root) / target) for target in selected_targets]
    timeout = timeout_seconds or int(os.environ.get("TEST_TIMEOUT_SECONDS", "120"))
    cmd = [sys.executable, "-m", "pytest", *pytest_targets, "-v", "--tb=short", "-p", "no:cacheprovider"]
    env = sandbox_env()
    if trace_out:
        cmd += ["-p", "assembly_line.localize.sbfl_plugin"]
        env["AIC_SBFL_ROOT"] = str(Path(project_root).resolve())
        env["AIC_SBFL_OUT"] = trace_out
        env["PYTHONPATH"] = os.pathsep.join(p for p in (_SRC_ROOT, env.get("PYTHONPATH", "")) if p)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=project_root,
            timeout=timeout,
            env=env,
        )
        output = result.stdout + result.stderr
        return {
            "passed": result.returncode == 0,
            "output": output,
            "returncode": result.returncode,
        }
    except subprocess.TimeoutExpired as exc:
        partial = (exc.stdout or "") + (exc.stderr or "")
        output = partial + f"\n[timeout] pytest exceeded {timeout}s"
        return {
            "passed": False,
            "output": output,
            "returncode": 124,
        }


def extract_short_error(output: str, max_lines: int = 5) -> list[str]:
    """
    Extract a short, LLM-friendly error summary from pytest output.

    Order of preference:
      1. `FAILED ...` / `ERROR ...` summary lines (which tests broke)
      2. `E   ...` assertion / exception lines (why they broke)
      3. `SyntaxError` / `ImportError` style collection errors
    Falls back to the last non-empty lines when nothing matches.
    """
    lines = output.splitlines()
    summary = [l.strip() for l in lines if l.startswith("FAILED ") or l.startswith("ERROR ")]
    reasons: list[str] = []
    for line in lines:
        stripped = line.strip()
        if line.startswith("E ") and stripped not in ("E", ""):
            text = stripped[1:].strip()
            # Skip pytest's assertion-rewrite detail lines ("+ where ...", "- expected").
            if text[:1] in {"+", "-", "?"} or text.startswith("where "):
                continue
            if text and text not in reasons:
                reasons.append(text)
        elif any(tag in stripped for tag in ("SyntaxError", "ImportError", "ModuleNotFoundError", "IndentationError")):
            if stripped not in reasons:
                reasons.append(stripped)

    errors: list[str] = []
    # Keep room for at least one or two "why" lines.
    reason_budget = min(len(reasons), max(1, max_lines // 2)) if reasons else 0
    errors.extend(summary[: max_lines - reason_budget])
    errors.extend(reasons[: max_lines - len(errors)])

    if not errors:
        errors = [l.strip() for l in lines[-max_lines:] if l.strip()]

    return errors[:max_lines]


_FAILED_RE = re.compile(r"^(?:FAILED|ERROR)\s+(\S+?\.py)::(\S+)", re.M)
_COLLECT_ERROR_RE = re.compile(r"^ERROR\s+(\S+?\.py)(?:\s|$)", re.M)


def _rel_to(path: str, root: str) -> str | None:
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except (ValueError, OSError):
        return None


def parse_failing_tests(output: str, sandbox: str) -> dict[str, list[str]]:
    """Map test file -> failing test names from pytest's short summary."""
    found: dict[str, list[str]] = {}
    for path, name in _FAILED_RE.findall(output):
        rel = _rel_to(path, sandbox) if Path(path).is_absolute() else path.replace("\\", "/")
        if not rel:
            continue
        name = name.split(" ")[0]
        found.setdefault(rel, [])
        if name not in found[rel]:
            found[rel].append(name)
    return found


def failing_test_ids(output: str, sandbox: str) -> set[str]:
    """`file::test` ids of failing tests plus `file::<collection>` for collection errors."""
    ids = {f"{f}::{n}" for f, names in parse_failing_tests(output, sandbox).items() for n in names}
    for path in _COLLECT_ERROR_RE.findall(output):
        rel = _rel_to(path, sandbox) if Path(path).is_absolute() else path.replace("\\", "/")
        if rel:
            ids.add(f"{rel}::<collection>")
    return ids


_SECTION_RE = re.compile(r"^=+ (FAILURES|ERRORS) =+$", re.M)
_SECTION_END_RE = re.compile(r"^=+ .* =+$", re.M)
_ADDR_RE = re.compile(r" at 0x[0-9a-fA-F]+")  # object reprs: noise for the model, unstable across runs


def build_feedback(output: str, max_chars: int = 4000) -> str:
    """
    Feedback for the model on a failed run: the short summary plus the
    `--tb=short` failure sections (assertion, values, the failing line), capped
    at `max_chars` so the prompt stays small.
    """
    summary = extract_short_error(output, max_lines=8)
    sections: list[str] = []
    for match in _SECTION_RE.finditer(output):
        end = _SECTION_END_RE.search(output, match.end())
        sections.append(output[match.end(): end.start() if end else len(output)].strip())
    body = _ADDR_RE.sub("", "\n\n".join(s for s in sections if s))
    text = "\n".join(summary)
    if body:
        text += "\n\nDETAILS (pytest --tb=short):\n" + body
    if len(text) > max_chars:
        text = text[:max_chars] + f"\n... [truncated {len(text) - max_chars} chars]"
    return text
