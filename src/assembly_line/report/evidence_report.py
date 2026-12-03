"""
Evidence Gate: write the audit trail of a pipeline run.

  outputs/patch.diff          final patch (exactly what was validated)
  outputs/evidence_report.md  human-readable report for the reviewer
  outputs/run_log.json        machine-readable log (consumed by the extension/CI)

`run_log.json` keeps the original keys (timestamp, task, target_file, decision,
attempts, token_stats, changed_files) and adds richer metadata on top.
"""
import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

_MAX_TEST_OUTPUT_CHARS = 20_000


def _truncate(text: str, limit: int = _MAX_TEST_OUTPUT_CHARS) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars]"


_GATE_ORDER = ("context", "reproduction", "patch", "static", "test", "coverage", "regression", "evidence")


def _cell(text: str) -> str:
    return str(text).replace("\n", "<br>").replace("|", "\\|")


def _gate_rows(gates: dict[str, str]) -> list[str]:
    icons = {"PASS": "✅ PASS", "FAIL": "❌ FAIL", "SKIPPED": "⏭️ SKIPPED", "WARN": "⚠️ WARN", "N/A": "➖ N/A"}
    rows = ["| Gate | Status | Detail |", "|------|--------|--------|"]
    for name in _GATE_ORDER:
        info = gates.get(name)
        if not info:
            continue
        status, _, detail = info.partition(":")
        rows.append(f"| {name.title()} Gate | {icons.get(status, status)} | {_cell(detail.strip()) or '-'} |")
    return rows


def write_report(
    output_dir: str,
    task: str,
    target_file: str,
    patch_text: str,
    changed_files: list[str],
    attempts: int,
    token_stats: dict,
    test_output: str,
    decision: str,
    details: dict[str, Any] | None = None,
) -> dict:
    """
    Write evidence artefacts to output_dir.

    Returns a dict with paths to the three generated files.
    """
    details = details or {}
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    patch_sha = hashlib.sha256((patch_text or "").encode("utf-8")).hexdigest()

    # 1. patch.diff
    diff_path = out / "patch.diff"
    diff_path.write_text(patch_text or "", encoding="utf-8")

    # 2. evidence_report.md
    md: list[str] = [
        "# AI Code Assembly Line — Evidence Report",
        "",
        f"**Generated**: {timestamp}",
        f"**Run ID**: `{details.get('run_id', '-')}`",
        f"**Task**: {task}",
        f"**Target file**: `{target_file}`",
        f"**Decision**: `{decision}`",
    ]
    if details.get("failure_reason"):
        md.append(f"**Reason**: {details['failure_reason']}")
    md += [
        f"**LLM backend**: `{details.get('llm_backend', '-')}`  ·  "
        f"**Sandbox**: `{details.get('sandbox_backend', '-')}`  ·  "
        f"**Duration**: {details.get('duration_seconds', '-')}s",
        f"**Patch SHA-256**: `{patch_sha}`",
        "",
    ]

    gates = details.get("gates") or {}
    if gates:
        md += ["## Gates", ""] + _gate_rows(gates) + [""]

    loc = details.get("localization")
    if loc:
        md += ["## Fault Localization", "",
               f"Target chosen automatically from the task (query: _{loc.get('query', '')}_).", "",
               "| # | File | Score | Signals (rank) |", "|---|------|-------|----------------|"]
        for i, cand in enumerate(loc.get("candidates", []), 1):
            sig = ", ".join(f"{k[:-5]}={v}" for k, v in cand.items() if k.endswith("_rank"))
            md.append(f"| {i} | `{cand['path']}` | {cand['score']} | {sig} |")
        md.append("")

    md += [
        "## Context",
        f"- Dependencies: {', '.join(f'`{f}`' for f in details.get('related_files', [])) or '_none_'}",
        f"- Callers: {', '.join(f'`{f}`' for f in details.get('callers', [])) or '_none_'}",
    ]
    failing = details.get("failing_tests") or {}
    if failing:
        md.append(f"- Failing tests shown read-only: {', '.join(f'`{f}::{n}`' for f, ns in failing.items() for n in ns)}")
    if details.get("blocked_files"):
        md.append(f"- Blocked by context firewall: {', '.join(f'`{f}`' for f in details['blocked_files'])}")
    md += [
        f"- Raw context tokens (est.): {token_stats.get('raw_tokens', 'N/A')}",
        f"- Optimized context tokens (est.): {token_stats.get('opt_tokens', 'N/A')}",
        f"- Saving: {token_stats.get('saving_pct', 'N/A')}%",
        f"- Test targets ({details.get('test_selection', 'default')}): "
        f"{', '.join(f'`{t}`' for t in details.get('test_targets', [])) or '_default_'}",
        "",
        f"## Self-Healing Attempts: {attempts}"
        + (f" / {details['max_attempts']}" if details.get("max_attempts") else ""),
        "",
    ]
    ctx_rows = details.get("context_details") or []
    if ctx_rows:
        md += ["| File | Role | Mode | Kept symbols |", "|------|------|------|--------------|"]
        for row in ctx_rows:
            kept = ", ".join(row.get("kept") or []) or "-"
            md.append(f"| `{row['file']}` | {row['role']} | {row['mode']} | {kept} |")
        md.append("")

    history = details.get("attempt_history") or []
    if history:
        md += ["| # | Patch gate | Tests | Outcome | Error summary |",
               "|---|-----------|-------|---------|---------------|"]
        for item in history:
            feedback = _cell(item.get("error_summary") or "")
            md.append(
                f"| {item.get('attempt')} | {item.get('patch_status', '-')} | "
                f"{item.get('test_status', '-')} | {item.get('status', '-')} | {feedback or '-'} |"
            )
        md.append("")
        for item in history:
            cands = item.get("candidates")
            if cands:
                md += [f"Attempt {item.get('attempt')} candidates "
                       f"({len(cands)} unique of {item.get('candidates_requested', len(cands))} requested):", "",
                       "| # | SHA | Status | Changed lines | Reason |", "|---|-----|--------|---------------|--------|"]
                for c in cands:
                    md.append(f"| {c['index'] + 1} | `{c['sha_prefix']}` | {c['status']} | "
                              f"{c['changed_lines']} | {_cell(c.get('reason') or '-')} |")
                md.append("")
        fed = [h for h in history if h.get("llm_feedback")]
        if fed:
            md += ["<details><summary>Feedback sent to the model for self-healing</summary>", ""]
            for item in fed:
                md += [f"**After attempt {item['attempt']}**", "```", _truncate(item["llm_feedback"], 4000), "```", ""]
            md += ["</details>", ""]

    repro = details.get("reproduction") or {}
    if repro.get("source"):
        md += ["## Reproduction Test", "",
               f"Generated because the existing tests passed on unpatched code: {repro.get('detail', '')}.",
               f"It exists only in the sandboxes (`{repro.get('test_file')}`); it is **not** added to the source tree.",
               "", "```python", repro["source"].rstrip(), "```", ""]

    cov = details.get("coverage")
    if cov:
        md += ["## Changed-Line Coverage", ""]
        if cov.get("ratio") is None:
            md.append(f"{cov.get('status')}: {cov.get('reason', '')}")
        else:
            md.append(f"{cov.get('covered')}/{cov.get('changed')} executable changed line(s) executed by the "
                      f"selected tests ({cov['ratio']:.0%}) - **{cov.get('status')}**")
            for f, lines in (cov.get("uncovered") or {}).items():
                md.append(f"- not executed: `{f}` lines {', '.join(map(str, lines))}")
        md.append("")

    reg = details.get("regression")
    if reg:
        md += ["## Regression Check", "",
               f"Suite: {', '.join(f'`{t}`' for t in reg.get('targets') or [])} - run before and after the patch.", ""]
        md.append(f"- New failures: {', '.join(f'`{t}`' for t in reg.get('new_failures') or []) or '_none_'}")
        md.append(f"- Fixed by the patch: {', '.join(f'`{t}`' for t in reg.get('fixed') or []) or '_none_'}")
        md.append(f"- Failing before and after (not caused by the patch): "
                  f"{', '.join(f'`{t}`' for t in reg.get('still_failing') or []) or '_none_'}")
        md.append("")

    md += ["## Changed Files"]
    md += [f"- `{f}`" for f in changed_files] or ["_none_"]
    if details.get("applied_to_source"):
        md += ["", "> Patch was promoted to the source tree after passing all gates."]
    md += [
        "",
        "## Test Output (final run)",
        "```",
        _truncate(test_output),
        "```",
        "",
        "## Patch",
        "```diff",
        (patch_text or "").strip() or "# (empty)",
        "```",
    ]
    md_path = out / "evidence_report.md"
    md_path.write_text("\n".join(md) + "\n", encoding="utf-8")

    # 3. run_log.json
    log = {
        "timestamp": timestamp,
        "task": task,
        "target_file": target_file,
        "decision": decision,
        "attempts": attempts,
        "token_stats": token_stats,
        "changed_files": changed_files,
        "patch_sha256": patch_sha,
        **{k: v for k, v in details.items() if k not in {"test_output"}},
    }
    log_path = out / "run_log.json"
    log_path.write_text(json.dumps(log, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    return {
        "diff": str(diff_path),
        "report": str(md_path),
        "log": str(log_path),
    }
