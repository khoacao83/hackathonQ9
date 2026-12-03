"""
Mutation benchmark for fault localisation (and optionally the full pipeline).

1. Start from a project whose tests all pass (`--prepare-demo` builds one from
   demo_project by applying the known fixes).
2. Inject one small bug at a time (mutation operators: comparison swap,
   arithmetic swap, and/or swap, integer constant +-1, `not` removal).
3. Keep the mutants that make at least one test fail ("killed").
4. For each killed mutant, localise from what a developer would have: the
   failing tests and their error messages. Score the rank of the mutated file
   for every signal alone and for the weighted fusion.

Metrics: top-1 / top-3 / top-5 accuracy and mean reciprocal rank (MRR).
`--tune` grid-searches the fusion weights on the collected rankings (offline,
no re-runs). `--pipeline` also runs the whole pipeline per mutant with the
configured LLM backend (the mock only knows the two demo bugs).

    python tools/benchmark.py --project demo_project --prepare-demo --tune
"""
from __future__ import annotations

import argparse
import ast
import copy
import itertools
import json
import os
import random
import shutil
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath

SCRIPT_DIR = Path(__file__).resolve().parent
ENGINE_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(ENGINE_ROOT / "src"))

from assembly_line.graph.project_graph import ProjectGraph  # noqa: E402
from assembly_line.localize.locate import DEFAULT_WEIGHTS, fuse, locate  # noqa: E402
from assembly_line.localize.sbfl import collect_spectra, ochiai  # noqa: E402
from assembly_line.patch.patch_applier import apply_patch  # noqa: E402
from assembly_line.sandbox.workspace import SANDBOX_IGNORE  # noqa: E402

SIGNALS = ("retrieval", "sbfl", "name")

_CMP_SWAP = {
    ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
}
_BIN_SWAP = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.FloorDiv}
_BOOL_SWAP = {ast.And: ast.Or, ast.Or: ast.And}


@dataclass
class Mutant:
    file: str
    line: int
    operator: str
    original: str
    mutated: str
    start: tuple[int, int]
    end: tuple[int, int]


def _mutations(node: ast.AST) -> list[tuple[str, ast.AST]]:
    out: list[tuple[str, ast.AST]] = []
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and type(node.ops[0]) in _CMP_SWAP:
        m = copy.deepcopy(node)
        m.ops = [_CMP_SWAP[type(node.ops[0])]()]
        out.append(("compare", m))
    elif isinstance(node, ast.BinOp) and type(node.op) in _BIN_SWAP:
        m = copy.deepcopy(node)
        m.op = _BIN_SWAP[type(node.op)]()
        out.append(("arith", m))
    elif isinstance(node, ast.BoolOp) and type(node.op) in _BOOL_SWAP:
        m = copy.deepcopy(node)
        m.op = _BOOL_SWAP[type(node.op)]()
        out.append(("boolean", m))
    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        out.append(("not", copy.deepcopy(node.operand)))
    elif (isinstance(node, ast.Constant) and type(node.value) is int):
        for delta in (1, -1):
            out.append(("constant", ast.Constant(node.value + delta)))
    return out


def _skip_docstrings(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def generate_mutants(root: Path, files: list[str]) -> list[Mutant]:
    mutants: list[Mutant] = []
    for rel in files:
        source = (root / rel).read_text(encoding="utf-8")
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        docstrings = _skip_docstrings(tree)
        for node in ast.walk(tree):
            if id(node) in docstrings or not hasattr(node, "end_lineno"):
                continue
            segment = ast.get_source_segment(source, node)
            if not segment or "\n" in segment:
                continue
            for operator, mutated in _mutations(node):
                text = ast.unparse(mutated)
                if text == segment:
                    continue
                mutants.append(Mutant(rel, node.lineno, operator, segment, text,
                                      (node.lineno, node.col_offset), (node.end_lineno, node.end_col_offset)))
    return mutants


def _apply_mutant(source: str, m: Mutant) -> str:
    lines = source.splitlines(keepends=True)
    (sl, sc), (el, ec) = m.start, m.end
    assert sl == el, "single-line mutants only"
    line = lines[sl - 1]
    # AST columns are UTF-8 byte offsets.
    raw = line.encode("utf-8")
    lines[sl - 1] = (raw[:sc] + m.mutated.encode("utf-8") + raw[ec:]).decode("utf-8")
    return "".join(lines)


def _fused_rank(truth: str, rankers: dict[str, dict[str, int]], weights: dict[str, float]) -> int | None:
    order = [c.path for c in fuse(rankers, weights)]
    return order.index(truth) + 1 if truth in order else None


def _metrics(ranks: list[int | None]) -> dict[str, float]:
    n = len(ranks) or 1
    return {
        "top1": round(sum(1 for r in ranks if r is not None and r <= 1) / n, 3),
        "top3": round(sum(1 for r in ranks if r is not None and r <= 3) / n, 3),
        "top5": round(sum(1 for r in ranks if r is not None and r <= 5) / n, 3),
        "mrr": round(sum(1 / r for r in ranks if r) / n, 3),
        "found": round(sum(1 for r in ranks if r is not None) / n, 3),
    }


def prepare_workspace(project: Path, prepare_demo: bool) -> Path:
    work = Path(tempfile.mkdtemp(prefix="aic_bench_")) / "project"
    shutil.copytree(project, work, ignore=SANDBOX_IGNORE)
    if prepare_demo:
        from assembly_line.llm.mock_client import _BANKING_PATCH_2, _INVENTORY_PATCH_2

        for patch in (_BANKING_PATCH_2, _INVENTORY_PATCH_2):
            apply_patch(str(work), patch)
    return work


def run(args: argparse.Namespace) -> dict:
    project = Path(args.project).resolve()
    work = prepare_workspace(project, args.prepare_demo)
    # Mutant workspaces are throwaway: keep their analysis cache next to them.
    os.environ.setdefault("AIC_CACHE_DIR", str(work.parent / "cache"))
    try:
        clean = collect_spectra(str(work), isolate=False, timeout=args.timeout)
        broken = [t for t, d in clean["tests"].items() if d.get("failed")]
        if broken:
            raise SystemExit(f"benchmark needs a passing test suite; failing: {broken[:5]}"
                             + ("" if args.prepare_demo else " (use --prepare-demo for demo_project)"))

        graph = ProjectGraph(work)
        files = [f for f in graph.source_files() if PurePosixPath(f).name != "__init__.py"]
        mutants = generate_mutants(work, files)
        random.Random(args.seed).shuffle(mutants)
        mutants = mutants[: args.max_mutants]
        print(f"[benchmark] {len(mutants)} mutant(s) over {len(files)} source file(s)")

        rows: list[dict] = []
        started = time.perf_counter()
        for i, m in enumerate(mutants, 1):
            path = work / m.file
            original = path.read_text(encoding="utf-8")
            try:
                path.write_text(_apply_mutant(original, m), encoding="utf-8")
                spectra = collect_spectra(str(work), isolate=False, timeout=args.timeout)
                failed = {t: d for t, d in spectra["tests"].items() if d.get("failed")}
                row = {**asdict(m), "killed": bool(failed), "failing_tests": sorted(failed)}
                if failed:
                    messages = [d.get("message", "") for d in failed.values()]
                    names = [t.split("::", 1)[-1].replace("_", " ") for t in failed]
                    query = " ".join(messages + names)
                    test_files = sorted({t.split("::", 1)[0] for t in failed})
                    loc = locate(str(work), query=query, use_sbfl=False, sbfl_result=ochiai(spectra, str(work)),
                                 failing_test_files=test_files, graph=graph)
                    row["rankers"] = loc.rankers
                    # Every signal is ranked like the fusion (ties broken by path), so
                    # single-signal and fused scores are comparable.
                    row["ranks"] = {
                        s: _fused_rank(m.file, {s: loc.rankers[s]}, {s: 1.0}) if s in loc.rankers else None
                        for s in SIGNALS
                    }
                    row["ranks"]["fused"] = _fused_rank(m.file, loc.rankers, DEFAULT_WEIGHTS)
                    row["top3"] = [c.path for c in loc.candidates[:3]]
                    if args.pipeline:
                        row["pipeline"] = _run_pipeline(work, query, m.file, args)
                rows.append(row)
                status = (f"fused rank={row['ranks']['fused']}" if row["killed"] else "survived")
                print(f"  [{i}/{len(mutants)}] {m.file}:{m.line} {m.operator} "
                      f"`{m.original}` -> `{m.mutated}`: {status}")
            finally:
                path.write_text(original, encoding="utf-8")

        killed = [r for r in rows if r["killed"]]
        summary = {
            "project": str(project),
            "mutants": len(rows),
            "killed": len(killed),
            "survived": len(rows) - len(killed),
            "mutation_score": round(len(killed) / (len(rows) or 1), 3),
            "duration_seconds": round(time.perf_counter() - started, 1),
            "weights": DEFAULT_WEIGHTS,
            "localization": {s: _metrics([r["ranks"][s] for r in killed]) for s in (*SIGNALS, "fused")},
        }
        if args.pipeline and killed:
            decisions = [r.get("pipeline", {}).get("decision") for r in killed]
            summary["pipeline"] = {
                "runs": len(decisions),
                "ready_for_review": sum(1 for d in decisions if d == "READY_FOR_HUMAN_REVIEW"),
                "pass_rate": round(sum(1 for d in decisions if d == "READY_FOR_HUMAN_REVIEW") / len(decisions), 3),
            }
        if args.tune and killed:
            summary["tuning"] = tune(killed)
        return {"summary": summary, "mutants": rows}
    finally:
        shutil.rmtree(work.parent, ignore_errors=True)


def _run_pipeline(work: Path, query: str, truth: str, args: argparse.Namespace) -> dict:
    import contextlib
    import io

    from assembly_line.orchestrator import run_pipeline

    out_dir = tempfile.mkdtemp(prefix="aic_bench_out_")
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            res = run_pipeline(str(work), "" if args.localize_in_pipeline else truth, query, output_dir=out_dir)
        return {"decision": res["decision"], "attempts": res["attempts"], "target_file": res["target_file"]}
    except Exception as exc:  # noqa: BLE001
        return {"decision": "ERROR", "error": str(exc)}
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)


def tune(killed: list[dict]) -> dict:
    grid = [0.0, 0.5, 1.0, 1.5, 2.0, 3.0]
    results = []
    for w in itertools.product(grid, repeat=len(SIGNALS)):
        if not any(w):
            continue
        weights = dict(zip(SIGNALS, w))
        ranks = [_fused_rank(r["file"], r["rankers"], weights) for r in killed]
        results.append((_metrics(ranks), weights))
    results.sort(key=lambda x: (-x[0]["top1"], -x[0]["mrr"], -x[0]["top3"], sum(x[1].values())))
    best_metrics, best_weights = results[0]
    default = _metrics([_fused_rank(r["file"], r["rankers"], DEFAULT_WEIGHTS) for r in killed])
    ties = [w for m, w in results if m == best_metrics]
    return {"default": {"weights": DEFAULT_WEIGHTS, **default},
            "best": {"weights": best_weights, **best_metrics},
            "equally_good_settings": len(ties)}


def write_outputs(result: dict, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "benchmark.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    s = result["summary"]
    md = [
        "# Fault Localisation Benchmark (mutation-based)", "",
        f"- Project: `{s['project']}`",
        f"- Mutants: {s['mutants']} · killed by tests: {s['killed']} · survived: {s['survived']} "
        f"(mutation score {s['mutation_score']:.0%})",
        f"- Fusion weights: {s['weights']}", "",
        "| Signal | Top-1 | Top-3 | Top-5 | MRR | Ranked at all |",
        "|--------|-------|-------|-------|-----|---------------|",
    ]
    for name, m in s["localization"].items():
        md.append(f"| {name} | {m['top1']:.0%} | {m['top3']:.0%} | {m['top5']:.0%} | {m['mrr']:.3f} | {m['found']:.0%} |")
    if "tuning" in s:
        t = s["tuning"]
        md += ["", "## Weight tuning (grid search on the same mutants)", "",
               f"- Default {t['default']['weights']}: top-1 {t['default']['top1']:.0%}, MRR {t['default']['mrr']:.3f}",
               f"- Best {t['best']['weights']}: top-1 {t['best']['top1']:.0%}, MRR {t['best']['mrr']:.3f} "
               f"({t['equally_good_settings']} setting(s) tie)",
               "", "_Tuned and evaluated on the same mutants: treat as an upper bound, not a held-out score._"]
    if "pipeline" in s:
        p = s["pipeline"]
        md += ["", "## Pipeline", "", f"- READY_FOR_HUMAN_REVIEW: {p['ready_for_review']}/{p['runs']} ({p['pass_rate']:.0%})"]
    survived = [r for r in result["mutants"] if not r["killed"]]
    if survived:
        md += ["", "## Survived mutants (test-suite gaps)", ""]
        md += [f"- `{r['file']}:{r['line']}` {r['operator']}: `{r['original']}` -> `{r['mutated']}`" for r in survived]
    (out_dir / "benchmark.md").write_text("\n".join(md) + "\n", encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", default="demo_project")
    ap.add_argument("--prepare-demo", action="store_true", help="apply the known demo fixes first")
    ap.add_argument("--max-mutants", type=int, default=60)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--timeout", type=int, default=120)
    ap.add_argument("--tune", action="store_true", help="grid-search fusion weights on the results")
    ap.add_argument("--pipeline", action="store_true", help="also run the full pipeline per mutant")
    ap.add_argument("--localize-in-pipeline", action="store_true",
                    help="with --pipeline: let the pipeline locate the file instead of passing it")
    ap.add_argument("--output", default="outputs/benchmark")
    args = ap.parse_args()
    result = run(args)
    write_outputs(result, Path(args.output))
    s = result["summary"]
    print(f"\n[benchmark] killed {s['killed']}/{s['mutants']} mutants")
    for name, m in s["localization"].items():
        print(f"  {name:<10} top1={m['top1']:.0%} top3={m['top3']:.0%} mrr={m['mrr']:.3f}")
    if "tuning" in s:
        print(f"  best weights {s['tuning']['best']['weights']} -> top1={s['tuning']['best']['top1']:.0%} "
              f"mrr={s['tuning']['best']['mrr']:.3f}")
    print(f"  report -> {Path(args.output) / 'benchmark.md'}")


if __name__ == "__main__":
    main()
