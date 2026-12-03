"""
Context Gate: build the prompt context for the model.

raw_context        what a naive tool would send: every involved file in full
optimized_context  symbol-sliced + comment-pruned context actually sent:
                     target      full (or focus-sliced when very large)
                     deps        only symbols the target uses
                     callers     only functions referencing the target
                     tests       only the failing test functions (READ-ONLY)
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from assembly_line.context.symbol_slicer import (
    Slice,
    collect_usage,
    exported_symbols,
    extract_functions,
    slice_callers,
    slice_dependency,
    slice_target,
)

# Comments that carry intent — keep them even after pruning
_KEEP_PATTERN = re.compile(r"#.*(TODO|FIXME|NOTE|CHÚ Ý|IMPORTANT)", re.IGNORECASE)
_MARKER_PATTERN = re.compile(r"#\s*(---|\(omitted)")


def _prune_source(source: str) -> str:
    """
    Remove noise from source code:
    - Regular standalone comments (but keep TODO/FIXME/NOTE/IMPORTANT and slice markers)
    - Blank lines
    """
    kept = []
    for line in source.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            if _KEEP_PATTERN.search(line) or _MARKER_PATTERN.match(stripped):
                kept.append(line)
            continue
        kept.append(line)
    return "\n".join(kept)


def _rel(path: str | Path, root: Path) -> str:
    """Project-relative path for an absolute, cwd-relative or root-relative path."""
    p = Path(path)
    candidates = [p] if p.is_absolute() else [Path.cwd() / p, root / p]
    for cand in candidates:
        try:
            resolved = cand.resolve()
            if resolved.exists():
                return resolved.relative_to(root).as_posix()
        except (ValueError, OSError):
            continue
    return p.as_posix()


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def build_context(
    project_root: str,
    target_file: str,
    related_files: list[str],
    callers: list[str] | None = None,
    failing_tests: dict[str, list[str]] | None = None,
    focus_symbols: set[str] | None = None,
    slice_symbols: bool | None = None,
    full_target_max_lines: int | None = None,
) -> dict:
    """
    Build raw and optimized context strings.

    Returns:
        {
            "raw_context": str,
            "optimized_context": str,
            "files_included": list[str],
            "details": list[dict],   # per file: role, mode, kept symbols
        }
    """
    root = Path(project_root).resolve()
    if slice_symbols is None:
        slice_symbols = os.environ.get("CONTEXT_SLICING", "1").strip() not in ("0", "false", "no")
    max_full_target = full_target_max_lines or int(os.environ.get("CONTEXT_FULL_TARGET_MAX_LINES", "300"))

    sections_raw: list[str] = []
    sections_opt: list[str] = []
    files_included: list[str] = []
    details: list[dict] = []

    def add(rel: str, role: str, raw: str, sl: Slice, note: str = "") -> None:
        files_included.append(str(root / rel))
        sections_raw.append(f"# === {rel} ===\n{raw}")
        if sl.mode == "empty":
            details.append({"file": rel, "role": role, "mode": "excluded"})
            return
        header = f"# === {rel} ({role}{', ' + sl.mode if sl.mode != 'full' else ''}{note}) ==="
        sections_opt.append(f"{header}\n{_prune_source(sl.text)}")
        details.append({"file": rel, "role": role, "mode": sl.mode, "kept": sl.kept, "omitted": sl.omitted})

    # Target
    target_rel = target_file.replace("\\", "/")
    target_src = _read(root / target_rel)
    if target_src is None:
        return {"raw_context": "", "optimized_context": "", "files_included": [], "details": []}
    if slice_symbols and focus_symbols and len(target_src.splitlines()) > max_full_target:
        target_slice = slice_target(target_src, focus_symbols)
    else:
        target_slice = Slice(target_src, "full")
    add(target_rel, "target", target_src, target_slice)

    used_names, used_attrs = collect_usage(target_src)
    target_exports = exported_symbols(target_src)

    # Dependencies (forward imports)
    for path in related_files:
        rel = _rel(path, root)
        src = _read(root / rel)
        if src is None:
            continue
        sl = slice_dependency(src, used_names, used_attrs) if slice_symbols else Slice(src, "full")
        add(rel, "dependency", src, sl)

    # Callers (reverse imports)
    for path in callers or []:
        rel = _rel(path, root)
        src = _read(root / rel)
        if src is None:
            continue
        sl = slice_callers(src, target_exports) if slice_symbols else Slice(src, "full")
        add(rel, "caller", src, sl)

    # Failing tests (read-only)
    for test_rel, names in (failing_tests or {}).items():
        src = _read(root / test_rel)
        if src is None:
            continue
        sl = extract_functions(src, names)
        if sl.mode == "empty":
            sl = Slice(src, "full")
        add(test_rel, "failing test", src, sl, note=", READ-ONLY - do not modify")

    return {
        "raw_context": "\n\n".join(sections_raw),
        "optimized_context": "\n\n".join(sections_opt),
        "files_included": files_included,
        "details": details,
    }
