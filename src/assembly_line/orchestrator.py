"""
Central coordinator of the AI Code Assembly Line pipeline.

Pipeline steps:
  [1/7] Preparing sandbox (+ baseline test run on unpatched code)
  [2/7] Scanning related files              ┐ Context Gate
  [3/7] Building optimized context          ┘ (+ Reproduction check)
  [4/7] Generating patch(es) (LLM)          ┐ Patch Gate, Static Gate
  [5/7] Running tests in a fresh sandbox    ┘ Test, Coverage, Regression Gates
  [6/7] Self-healing (up to max_attempts, with the previous patch as feedback)
  [7/7] Generating evidence report            Evidence Gate

Every candidate is applied to a *fresh* copy of the source, because each patch
the model proposes is a diff against the original files it was shown. With
`pipeline.num_candidates > 1`, several patches are evaluated in parallel and
the smallest one that passes every gate wins.
"""
from __future__ import annotations

import os
import re
import shutil
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from assembly_line.attempt import Candidate, EvalEnv, evaluate_candidate, pick_most_informative, pick_winner
from assembly_line.context.context_builder import build_context
from assembly_line.context.context_firewall import filter_related_files
from assembly_line.context.token_meter import estimate_tokens, token_saving_percent
from assembly_line.graph.import_scanner import scan_related_files
from assembly_line.graph.project_graph import ProjectGraph
from assembly_line.gates.coverage_gate import coverage_settings
from assembly_line.llm.factory import select_backend, select_test_generator
from assembly_line.patch.patch_applier import apply_patch
from assembly_line.patch.patch_validator import normalize_patch
from assembly_line.report.evidence_report import write_report
from assembly_line.sandbox.test_runner import build_feedback, parse_failing_tests  # noqa: F401 (re-export)
from assembly_line.sandbox.workspace import prepare_sandbox

MAX_ATTEMPTS = 3
ENGINE_ROOT = Path(__file__).resolve().parents[2]


# ── Policy helpers ───────────────────────────────────────────────────────────

def _resolve_policy_path() -> Path | None:
    explicit = os.environ.get("POLICY_FILE", "").strip()
    if explicit:
        return Path(explicit)
    for candidate in (Path.cwd() / "configs" / "policy.yaml", ENGINE_ROOT / "configs" / "policy.yaml"):
        if candidate.exists():
            return candidate
    return None


def _read_policy(path: str | Path | None) -> dict[str, Any]:
    """Read YAML policy file; return empty config when unavailable/invalid."""
    if not path:
        return {}
    try:
        import yaml  # type: ignore
    except Exception:  # noqa: BLE001
        return {}

    policy_path = Path(path)
    if not policy_path.exists():
        return {}
    try:
        loaded = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _policy_get(policy: dict[str, Any], keys: tuple[str, ...], default: Any) -> Any:
    current: Any = policy
    for key in keys:
        if not isinstance(current, dict) or key not in current:
            return default
        current = current[key]
    return current


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except Exception:  # noqa: BLE001
        return default


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return default


def _setting(env_name: str, policy: dict[str, Any], keys: tuple[str, ...], default: Any) -> Any:
    env_value = os.environ.get(env_name, "").strip()
    return env_value if env_value else _policy_get(policy, keys, default)


# ── Sandbox / scope helpers ──────────────────────────────────────────────────

def select_test_targets(target_file: str, project_root: str | None = None) -> list[str]:
    """
    Select the narrowest pytest target for the file being fixed.

    Demo slices are mapped explicitly; otherwise look for tests/test_<stem>.py
    and fall back to the whole tests directory.
    """
    normalized = "/" + target_file.replace("\\", "/").lstrip("/")
    if "/banking/" in normalized:
        return ["tests/test_payment_service.py"]
    if "/inventory/" in normalized:
        return ["tests/test_inventory_order_flow.py"]
    if project_root:
        candidate = Path(project_root) / "tests" / f"test_{Path(target_file).stem}.py"
        if candidate.exists():
            return [f"tests/{candidate.name}"]
    return ["tests"]


def _rel(path: str | Path, root: str | Path) -> str | None:
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except (ValueError, OSError):
        return None


def _compute_allowed_files(project_root: str, target_file: str, related: list[str], extra: list[str]) -> list[str]:
    allowed: list[str] = [target_file.replace("\\", "/")]
    allowed += [r for r in (_rel(p, project_root) for p in related) if r]
    parent = Path(target_file).parent
    if parent.as_posix() not in ("", "."):
        sibling_dir = Path(project_root) / parent
        if sibling_dir.is_dir():
            allowed += [r for r in (_rel(p, project_root) for p in sorted(sibling_dir.glob("*.py"))) if r]
    allowed += extra
    return list(dict.fromkeys(allowed))


def _focus_symbols(target_file: str, project_root: str, output: str, failing_ctx: str) -> set[str]:
    """Symbols of the target worth showing in full when it is too large to send whole."""
    from assembly_line.context.symbol_slicer import collect_usage, enclosing_symbols, exported_symbols

    try:
        source = (Path(project_root) / target_file).read_text(encoding="utf-8")
    except OSError:
        return set()
    name = re.escape(Path(target_file).name)
    lines = {int(n) for n in re.findall(rf'{name}"?(?:, line |:)(\d+)', output)}
    focus = enclosing_symbols(source, lines) if lines else set()
    names, attrs = collect_usage(failing_ctx)
    return focus | ((names | attrs) & exported_symbols(source))


def _discard_sandbox(sandbox: str, sandboxes: list[str]) -> None:
    shutil.rmtree(sandbox, ignore_errors=True)
    if sandbox in sandboxes:
        sandboxes.remove(sandbox)


def _select_runner():
    if os.environ.get("USE_DOCKER", "0").strip() not in ("", "0"):
        from assembly_line.sandbox.docker_runner import extract_short_error, run_pytest
        return "docker", run_pytest, extract_short_error
    from assembly_line.sandbox.test_runner import extract_short_error, run_pytest
    return "local", run_pytest, extract_short_error


class _StopPipeline(Exception):
    """A gate decided the run cannot continue (not an engine error)."""


class _Trace:
    """Collects a timed JSON trace of every pipeline step."""

    def __init__(self) -> None:
        self.start = time.perf_counter()
        self.events: list[dict[str, Any]] = []

    def add(self, step: str, status: str, **data: Any) -> None:
        self.events.append({
            "step": step,
            "status": status,
            "t_seconds": round(time.perf_counter() - self.start, 3),
            **data,
        })

    @property
    def elapsed(self) -> float:
        return round(time.perf_counter() - self.start, 2)


# ── Pipeline ─────────────────────────────────────────────────────────────────

REPRO_TEST_PATH = "tests/test_aic_repro.py"


def _list_setting(policy: dict[str, Any], keys: tuple[str, ...], default: list[str]) -> list[str]:
    value = _policy_get(policy, keys, default)
    if isinstance(value, str):
        value = [value]
    return [str(v).strip() for v in value or [] if str(v).strip()] or list(default)


def _regression_targets(policy: dict[str, Any], project_root: str, selected: list[str]) -> tuple[list[str] | None, str]:
    """Broader suite run after a patch passes; None when disabled or not broader."""
    if not _as_bool(_setting("REGRESSION", policy, ("regression", "enabled"), True), True):
        return None, "disabled"
    targets = [t for t in _list_setting(policy, ("regression", "targets"), ["tests"])
               if (Path(project_root) / t).exists()]
    if not targets:
        return None, "no regression targets in project"
    if set(targets) <= set(selected):
        return None, "same as test targets"
    return targets, ""


def _try_reproduction(
    generator: Any, task: str, context: str, target_file: str, project_root: str,
    run_pytest: Any, timeout: int, sandboxes: list[str],
) -> tuple[tuple[str, str] | None, str]:
    """Ask the backend for a test that fails on unpatched code; keep it only if it does."""
    from assembly_line.sandbox.test_runner import failing_test_ids

    try:
        source = generator(task=task, context=context, target_file=target_file) or ""
    except Exception as exc:  # noqa: BLE001
        return None, f"generator error: {exc}"
    if not source.strip():
        return None, "generator returned nothing"
    try:
        compile(source, REPRO_TEST_PATH, "exec")
    except SyntaxError as exc:
        return None, f"generated test is not valid Python ({exc.msg})"
    sandbox = prepare_sandbox(project_root)
    sandboxes.append(sandbox)
    try:
        dest = Path(sandbox) / REPRO_TEST_PATH
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(source, encoding="utf-8")
        res = run_pytest(sandbox, [REPRO_TEST_PATH], timeout)
        failing = {i for i in failing_test_ids(res["output"], sandbox) if not i.endswith("::<collection>")}
    finally:
        _discard_sandbox(sandbox, sandboxes)
    if res["passed"]:
        return None, "generated test passes on unpatched code (does not reproduce the bug)"
    if res.get("returncode") != 1 or not failing:
        return None, f"generated test errored instead of failing (exit code {res.get('returncode')})"
    return (REPRO_TEST_PATH, source), f"{len(failing)} generated test(s) fail on unpatched code"


def run_pipeline(
    project_root: str,
    target_file: str,
    task: str,
    output_dir: str = "outputs",
    apply_to_source: bool = False,
    test_targets: list[str] | None = None,
    llm_mode: str = "auto",
    patch_file: str = "",
) -> dict[str, Any]:
    """Execute the full assembly line pipeline and write evidence."""
    project_root = str(project_root).strip()
    target_file = str(target_file).strip().replace("\\", "/")
    task = task.strip()
    output_dir = output_dir.strip()
    llm_mode = (llm_mode or "auto").strip().lower()
    patch_file = (patch_file or "").strip()

    if not Path(project_root).is_dir():
        raise FileNotFoundError(f"Project directory not found: {project_root}")

    graph = ProjectGraph(project_root)
    localization: dict[str, Any] | None = None
    if not target_file:
        from assembly_line.localize.locate import locate

        if not task:
            raise ValueError("--task is required to locate the target file")
        print("[0/7] Locating target file (BM25 + vector search + SBFL)")
        found = locate(project_root, query=task, use_sbfl=True, test_targets=test_targets, graph=graph)
        localization = found.to_dict()
        if not found.top:
            raise ValueError("Could not locate a target file; pass --file explicitly")
        target_file = found.top
        for i, cand in enumerate(localization["candidates"][:3], 1):
            print(f"       {i}. {cand['path']}  (score={cand['score']})")
    if Path(target_file).is_absolute():
        target_file = _rel(target_file, project_root) or target_file
    if not (Path(project_root) / target_file).is_file():
        raise FileNotFoundError(f"Target file not found in project: {target_file}")

    policy_path = _resolve_policy_path()
    policy = _read_policy(policy_path)

    max_attempts = max(1, _as_int(_setting("MAX_ATTEMPTS", policy, ("pipeline", "max_attempts"), MAX_ATTEMPTS), MAX_ATTEMPTS))
    num_candidates = max(1, _as_int(_setting("NUM_CANDIDATES", policy, ("pipeline", "num_candidates"), 1), 1))
    parallel_workers = max(1, _as_int(_setting("PARALLEL_WORKERS", policy, ("pipeline", "parallel_workers"), 4), 4))
    graph_depth = _as_int(_setting("GRAPH_MAX_DEPTH", policy, ("graph", "max_depth"), 1), 1)
    test_timeout = _as_int(_setting("TEST_TIMEOUT_SECONDS", policy, ("sandbox", "test_timeout_seconds"), 120), 120)
    docker_timeout = _as_int(
        _setting("DOCKER_TEST_TIMEOUT_SECONDS", policy, ("sandbox", "docker_test_timeout_seconds"), test_timeout),
        test_timeout,
    )
    sandbox_strict = _as_bool(_setting("SANDBOX_STRICT", policy, ("sandbox", "strict_mode"), False))
    slice_symbols = _as_bool(_setting("CONTEXT_SLICING", policy, ("context", "symbol_slicing"), True), True)
    full_target_max_lines = _as_int(
        _setting("CONTEXT_FULL_TARGET_MAX_LINES", policy, ("context", "full_target_max_lines"), 300), 300
    )
    include_tests = _as_bool(
        _setting("CONTEXT_INCLUDE_FAILING_TESTS", policy, ("context", "include_failing_tests"), True), True
    )
    repro_mode = str(_setting("REPRODUCTION_MODE", policy, ("reproduction", "mode"), "warn")).strip().lower()
    coverage_enabled, coverage_min, coverage_mode = coverage_settings(policy)
    coverage_enabled = _as_bool(_setting("COVERAGE_GATE", policy, ("coverage", "enabled"), coverage_enabled), True)
    pass_label = str(_setting("PASS_LABEL", policy, ("decisions", "pass_label"), "READY_FOR_HUMAN_REVIEW"))
    fail_label = str(_setting("FAIL_LABEL", policy, ("decisions", "fail_label"), "NEED_DEVELOPER_REVIEW"))

    # Keep sandbox backends in sync with policy-driven values.
    os.environ["DOCKER_TEST_TIMEOUT_SECONDS"] = str(docker_timeout)
    os.environ["SANDBOX_STRICT"] = "1" if sandbox_strict else "0"

    run_id = uuid.uuid4().hex[:12]
    trace = _Trace()
    sandbox_backend, run_pytest, extract_short_error = _select_runner()
    if llm_mode == "external-patch":
        llm_backend, generate_patch = "external_patch", None
        num_candidates = 1
    else:
        llm_backend, generate_patch = select_backend()

    test_selection = "explicit" if test_targets else "graph"
    selected_test_targets = list(test_targets or graph.tests_for(target_file))
    if not selected_test_targets:
        test_selection = "fallback"
        selected_test_targets = select_test_targets(target_file, project_root)
    gates: dict[str, str] = {}
    attempt_history: list[dict[str, Any]] = []
    patch_text = ""
    changed_files: list[str] = []
    promoted_files: list[str] = []
    test_result: dict[str, Any] = {"passed": False, "output": ""}
    failure_reason = ""
    attempt = 0
    related: list[str] = []
    blocked_related: list[str] = []
    token_stats: dict[str, Any] = {"raw_tokens": 0, "opt_tokens": 0, "saving_pct": 0.0}
    baseline: dict[str, Any] = {}
    sandboxes: list[str] = []
    callers: list[str] = []
    context_details: list[dict[str, Any]] = []
    failing_tests: dict[str, list[str]] = {}
    reproduction: dict[str, Any] = {"mode": repro_mode}
    winner: Candidate | None = None
    regression_targets: list[str] | None = None
    regression_note = ""
    env: EvalEnv | None = None

    print(f"AI Code Assembly Line · run {run_id} · llm={llm_backend} · sandbox={sandbox_backend}")

    try:
        # ── [1/7] Prepare sandbox + baseline ──────────────────────────────────
        print("[1/7] Preparing sandbox")
        baseline_sandbox = prepare_sandbox(project_root)
        sandboxes.append(baseline_sandbox)
        baseline_result = run_pytest(baseline_sandbox, selected_test_targets, test_timeout)
        baseline = {"passed": bool(baseline_result["passed"]), "returncode": baseline_result.get("returncode")}
        failing_tests = parse_failing_tests(baseline_result["output"], baseline_sandbox)
        _discard_sandbox(baseline_sandbox, sandboxes)
        print(f"       Test selection ({test_selection}): {selected_test_targets}")
        print(f"       Baseline tests on unpatched code: {'PASSED' if baseline['passed'] else 'FAILED'}"
              + (f" ({sum(len(v) for v in failing_tests.values())} failing)" if failing_tests else ""))
        trace.add("sandbox", "ok", baseline_passed=baseline["passed"], test_targets=selected_test_targets)

        # ── [2/7] Scan related files ──────────────────────────────────────────
        print("[2/7] Scanning related files")
        related_scanned = scan_related_files(project_root, target_file, max_depth=graph_depth)
        related, blocked_related = filter_related_files(project_root, target_file, related_scanned, policy)
        caller_abs = [str(graph.root / c) for c in graph.importers(target_file, depth=1)]
        callers, blocked_callers = filter_related_files(project_root, target_file, caller_abs, policy)
        blocked_related += blocked_callers
        test_abs = [str(Path(project_root).resolve() / t) for t in failing_tests]
        allowed_tests, blocked_tests = filter_related_files(project_root, target_file, test_abs, policy)
        blocked_related += blocked_tests
        allowed_test_rels = {_rel(t, project_root) for t in allowed_tests}
        failing_tests = {k: v for k, v in failing_tests.items() if k in allowed_test_rels}
        print(f"       Graph depth: {max(1, graph_depth)}")
        print(f"       Found {len(related)} related file(s): {[Path(p).name for p in related]}")
        print(f"       Callers: {[Path(p).name for p in callers]}  Failing tests in context: {sum(len(v) for v in failing_tests.values())}")
        if blocked_related:
            print(f"       Blocked by context firewall: {blocked_related}")
        trace.add("scan", "ok", related=[_rel(p, project_root) for p in related],
                  callers=[_rel(p, project_root) for p in callers], blocked=blocked_related)

        # ── [3/7] Build optimized context ─────────────────────────────────────
        print("[3/7] Building optimized context")
        failing_src = ""
        for test_rel in failing_tests:
            try:
                failing_src += (Path(project_root) / test_rel).read_text(encoding="utf-8") + "\n"
            except OSError:
                pass
        focus = _focus_symbols(target_file, project_root, baseline_result["output"], failing_src)
        ctx = build_context(
            project_root, target_file, related,
            callers=callers,
            failing_tests=failing_tests if include_tests else None,
            focus_symbols=focus,
            slice_symbols=slice_symbols,
            full_target_max_lines=full_target_max_lines,
        )
        context_details = ctx.get("details", [])
        raw_tokens = estimate_tokens(ctx["raw_context"])
        opt_tokens = estimate_tokens(ctx["optimized_context"])
        saving = token_saving_percent(ctx["raw_context"], ctx["optimized_context"])
        token_stats = {"raw_tokens": raw_tokens, "opt_tokens": opt_tokens, "saving_pct": saving}
        print(f"       Tokens: raw={raw_tokens}  optimized={opt_tokens}  saving={saving}%")
        gates["context"] = (
            f"PASS: {len(related)} dep(s), {len(callers)} caller(s), "
            f"{sum(len(v) for v in failing_tests.values())} failing test(s), "
            f"{len(blocked_related)} blocked, saving {saving}%"
        )
        trace.add("context", "ok", **token_stats)

        # ── Reproduction: do the tests demonstrate the bug before the fix? ───
        repro: tuple[str, str] | None = None
        if not baseline["passed"]:
            gates["reproduction"] = (
                f"PASS: {sum(len(v) for v in failing_tests.values()) or 'some'} test(s) fail on unpatched code"
            )
        elif repro_mode != "off":
            note = "tests pass on unpatched code, so passing them afterwards does not prove the fix"
            generator = select_test_generator(llm_backend) if repro_mode in ("generate", "require") else None
            if generator is not None:
                print("       Baseline passes: generating a reproduction test")
                repro, detail = _try_reproduction(
                    generator, task, ctx["optimized_context"], target_file, project_root,
                    run_pytest, test_timeout, sandboxes,
                )
                reproduction["detail"] = detail
                if repro:
                    reproduction["test_file"], reproduction["source"] = repro
                    selected_test_targets = selected_test_targets + [repro[0]]
                    gates["reproduction"] = f"PASS: {detail} ({repro[0]}, sandbox only)"
            if repro is None:
                why = reproduction.get("detail")
                if repro_mode == "require":
                    gates["reproduction"] = f"FAIL: {note}" + (f"; {why}" if why else "")
                    raise _StopPipeline(f"Bug not reproduced: {note}")
                gates["reproduction"] = f"WARN: {note}" + (f"; {why}" if why else "")
            print(f"       Reproduction: {gates['reproduction']}")
        trace.add("reproduction", gates.get("reproduction", "SKIPPED").split(":")[0])

        regression_targets, regression_note = _regression_targets(policy, project_root, selected_test_targets)

        # ── [4/7 … 6/7] Generate → gates → self-heal ─────────────────────────
        external_patch = ""
        if llm_mode == "external-patch":
            if not patch_file:
                raise ValueError("--patch-file is required when --llm-mode external-patch")
            patch_path = Path(patch_file)
            if not patch_path.is_absolute():
                cwd_candidate = (Path.cwd() / patch_path).resolve()
                project_candidate = (Path(project_root) / patch_path).resolve()
                patch_path = cwd_candidate if cwd_candidate.exists() else project_candidate
            if not patch_path.exists():
                raise FileNotFoundError(f"Patch file not found: {patch_path}")
            external_patch = patch_path.read_text(encoding="utf-8")
            max_attempts = 1  # A provided patch cannot be regenerated.

        extra_allowed: list[str] = []
        error_feedback = build_feedback(baseline_result["output"]) if not baseline["passed"] else ""
        previous_patch = ""
        allowed_files: list[str] = []
        env = EvalEnv(
            project_root=project_root, policy=policy, allowed_files=[],
            test_targets=selected_test_targets, test_timeout=test_timeout,
            run_pytest=run_pytest, extract_short_error=extract_short_error,
            trace=sandbox_backend == "local", coverage_min=coverage_min, coverage_mode=coverage_mode,
            coverage_enabled=coverage_enabled, regression_targets=regression_targets, repro=repro,
            sandboxes=sandboxes,
        )

        for attempt in range(1, max_attempts + 1):
            if attempt == 1:
                print("[4/7] Generating patch" + (f" ({num_candidates} candidates)" if num_candidates > 1 else ""))
            else:
                print(f"[6/7] Self-healing attempt {attempt - 1}/{max_attempts - 1}")

            allowed_files = _compute_allowed_files(project_root, target_file, related, extra_allowed)
            env.allowed_files = allowed_files

            if llm_mode == "external-patch":
                print("       Using external patch from file")
                patches = [external_patch]
            else:
                def _gen(_i: int) -> str:
                    return generate_patch(
                        task=task,
                        context=ctx["optimized_context"],
                        attempt=attempt,
                        error_feedback=error_feedback,
                        target_file=target_file,
                        related_files=[_rel(p, project_root) or p for p in related],
                        previous_patch=previous_patch,
                    ) or ""
                if num_candidates == 1:
                    patches = [_gen(0)]
                else:
                    with ThreadPoolExecutor(max_workers=min(num_candidates, parallel_workers)) as pool:
                        patches = list(pool.map(_gen, range(num_candidates)))

            # Identical proposals are evaluated once.
            unique: dict[str, Candidate] = {}
            for i, text in enumerate(patches):
                cand = Candidate(index=i, patch=normalize_patch(text))
                unique.setdefault(cand.sha, cand)
            cands = list(unique.values())
            if len(cands) == 1:
                cands = [evaluate_candidate(env, cands[0])]
            else:
                with ThreadPoolExecutor(max_workers=min(len(cands), parallel_workers)) as pool:
                    cands = list(pool.map(lambda c: evaluate_candidate(env, c), cands))

            winner = pick_winner(cands)
            chosen = winner or pick_most_informative(cands)
            assert chosen is not None
            patch_text = chosen.patch
            test_result = chosen.test_result if chosen.status != "REJECTED" else {
                "passed": False, "output": chosen.summary,
            }
            if winner:
                test_result = {**test_result, "passed": True}
            record: dict[str, Any] = {
                "attempt": attempt,
                "patch_sha_prefix": chosen.sha[:12],
                "patch_status": chosen.patch_status,
                "test_status": chosen.test_status,
                "status": chosen.status,
                "error_summary": "" if winner else chosen.summary,
                "llm_feedback": "" if winner else chosen.feedback,
            }
            if len(cands) > 1 or num_candidates > 1:
                record["candidates"] = [c.to_record() for c in cands]
                record["candidates_requested"] = num_candidates
            if chosen.static is not None:
                record["static"] = chosen.static.summary()
            if chosen.coverage is not None:
                record["coverage"] = chosen.coverage.to_dict()
            if chosen.regression is not None:
                record["regression"] = {k: v for k, v in chosen.regression.items() if k != "output"}
            attempt_history.append(record)

            # Gate summary always reflects the latest attempt's chosen candidate.
            if chosen.status == "REJECTED":
                gates["patch"] = f"FAIL: {chosen.reason}"
                print(f"[5/7] Patch Gate -> REJECTED ({chosen.reason})")
            else:
                changed_files = chosen.changed_files
                gates["patch"] = f"PASS: {len(changed_files)} file(s) - {', '.join(changed_files)}"
                if chosen.static is not None:
                    gates["static"] = chosen.static.summary()
            if len(cands) > 1:
                print("       Candidates: " + ", ".join(f"#{c.index + 1} {c.status}" for c in cands))

            if winner:
                print("[5/7] Running tests -> Result: PASSED")
                if winner.coverage is not None:
                    print(f"       Coverage of changed lines: {winner.coverage.summary()}")
                if winner.regression is not None:
                    reg = winner.regression
                    print(f"       Regression ({', '.join(reg['targets'])}): no new failures"
                          + (f", {len(reg['fixed'])} fixed" if reg["fixed"] else "")
                          + (f", {len(reg['still_failing'])} still failing (pre-existing)" if reg["still_failing"] else ""))
                trace.add(f"attempt_{attempt}", "passed", changed_files=changed_files,
                          candidates=len(cands))
                break

            if chosen.status not in ("REJECTED", "STATIC_FAILED"):
                print(f"[5/7] Running tests -> Result: {chosen.status} ({chosen.summary})")
            elif chosen.status == "STATIC_FAILED":
                print(f"[5/7] Static Gate -> FAILED ({chosen.reason})")
            trace.add(f"attempt_{attempt}", chosen.status.lower(), reason=chosen.reason)
            error_feedback = chosen.feedback
            previous_patch = chosen.patch
            for c in cands:
                for rel in c.extra_allowed:
                    if rel not in extra_allowed:
                        extra_allowed.append(rel)

        passed = winner is not None
        last = attempt_history[-1] if attempt_history else {}
        gates["test"] = (
            f"PASS: {', '.join(selected_test_targets)}" if passed
            else ("SKIPPED: patch never reached the tests" if last.get("test_status") == "SKIPPED"
                  else f"FAIL: after {attempt} attempt(s)")
        )
        if winner and winner.coverage is not None:
            gates["coverage"] = winner.coverage.summary()
        elif last.get("coverage"):
            gates["coverage"] = f"{last['coverage']['status']}: see attempt history"
        elif not coverage_enabled:
            gates["coverage"] = "SKIPPED: disabled by policy"
        if winner and winner.regression is not None:
            reg = winner.regression
            gates["regression"] = (
                f"PASS: {', '.join(reg['targets'])} - no new failures"
                + (f"; {len(reg['still_failing'])} pre-existing failure(s) unchanged" if reg["still_failing"] else "")
            )
        elif last.get("status") == "REGRESSION_FAILED":
            gates["regression"] = f"FAIL: {last.get('error_summary', '')}"
        elif regression_targets is None:
            gates["regression"] = f"SKIPPED: {regression_note}"
        if not passed:
            if last.get("patch_status") == "REJECTED":
                failure_reason = last.get("error_summary", "Patch rejected")
            elif last.get("status") in ("STATIC_FAILED", "COVERAGE_FAILED", "REGRESSION_FAILED"):
                failure_reason = f"{last['status'].replace('_', ' ').title()}: {last.get('error_summary', '')}"
            else:
                failure_reason = f"Tests still failing after {attempt} attempt(s)"

        # ── Optional promotion to source (only after all gates passed) ───────
        if passed and apply_to_source:
            try:
                promoted_files = apply_patch(project_root, patch_text, allowed_files=allowed_files)
                print(f"[7/7] Promoted patch to source ({len(promoted_files)} file(s))")
                trace.add("promote", "ok", files=promoted_files)
            except Exception as exc:  # noqa: BLE001
                failure_reason = f"Source apply failed after sandbox pass: {exc}"
                test_result = {"passed": False, "output": failure_reason + "\n\n" + test_result.get("output", "")}
                trace.add("promote", "failed", reason=str(exc))
    except _StopPipeline as stop:
        failure_reason = str(stop)
        test_result = {"passed": False, "output": failure_reason}
        trace.add("pipeline", "stopped", reason=failure_reason)
        print(f"       [stopped] {failure_reason}")
    except Exception as exc:  # noqa: BLE001
        failure_reason = f"Pipeline error: {exc}"
        test_result = {"passed": False, "output": failure_reason}
        trace.add("pipeline", "error", reason=str(exc))
        print(f"       [error] {exc}")
    finally:
        for sb in list(sandboxes):
            shutil.rmtree(sb, ignore_errors=True)

    # ── [7/7] Evidence report ─────────────────────────────────────────────────
    print("[7/7] Generating evidence report")
    decision = pass_label if test_result.get("passed") else fail_label
    gates["evidence"] = "PASS: patch.diff, evidence_report.md, run_log.json"
    trace.add("evidence", "ok", decision=decision)

    details = {
        "run_id": run_id,
        "llm_backend": llm_backend,
        "llm_mode": llm_mode,
        "sandbox_backend": sandbox_backend,
        "policy_file": str(policy_path) if policy_path else None,
        "max_attempts": max_attempts,
        "num_candidates": num_candidates,
        "related_files": [_rel(p, project_root) or p for p in related],
        "callers": [_rel(p, project_root) or p for p in callers],
        "failing_tests": failing_tests,
        "context_details": context_details,
        "test_selection": test_selection,
        "localization": localization,
        "blocked_files": blocked_related,
        "test_targets": selected_test_targets,
        "regression_targets": regression_targets,
        "baseline": baseline,
        "reproduction": reproduction,
        "gates": gates,
        "coverage": winner.coverage.to_dict() if winner and winner.coverage else None,
        "regression": ({k: v for k, v in winner.regression.items() if k != "output"}
                       if winner and winner.regression else None),
        "attempt_history": attempt_history,
        "failure_reason": failure_reason,
        "applied_to_source": bool(promoted_files),
        "duration_seconds": trace.elapsed,
        "trace": trace.events,
    }
    paths = write_report(
        output_dir=output_dir,
        task=task,
        target_file=target_file,
        patch_text=patch_text,
        changed_files=promoted_files or changed_files,
        attempts=attempt,
        token_stats=token_stats,
        test_output=test_result.get("output", ""),
        decision=decision,
        details=details,
    )

    print(f"\nFinal decision: {decision}")
    if failure_reason:
        print(f"  reason           -> {failure_reason}")
    print(f"  patch.diff       -> {paths['diff']}")
    print(f"  evidence_report  -> {paths['report']}")
    print(f"  run_log          -> {paths['log']}")

    return {
        "decision": decision,
        "attempts": attempt,
        "max_attempts": max_attempts,
        "paths": paths,
        "test_passed": bool(test_result.get("passed")),
        "token_stats": token_stats,
        "applied_to_source": bool(promoted_files),
        "run_id": run_id,
        "llm_backend": llm_backend,
        "failure_reason": failure_reason,
        "changed_files": promoted_files or changed_files,
        "target_file": target_file,
        "localization": localization,
        "gates": gates,
    }
