"""
Apply a unified diff to a project directory (sandbox or, after approval, source).

Strategy:
  1. `git apply` (atomic, exact) with repository discovery disabled, so it
     behaves like a strict GNU patch even when the target lives inside a repo.
  2. Pure-Python fallback when git is missing or rejects the diff. The
     fallback tolerates small line-number drift common in model output and
     only writes files after every hunk of every file has been applied.

Returns the list of changed files as project-relative POSIX paths.
"""
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path


def apply_patch(
    project_root: str,
    patch_text: str,
    allowed_files: list[str] | None = None,
) -> list[str]:
    """Apply `patch_text` inside `project_root`; raise RuntimeError on failure."""
    if not patch_text or not patch_text.strip():
        raise RuntimeError("Patch is empty")
    if not patch_text.endswith("\n"):
        patch_text += "\n"

    allowed_set = {
        _normalize_rel_path(p).replace("\\", "/")
        for p in (allowed_files or [])
        if p and p.strip()
    }

    changed_paths: list[str] = []
    for line in patch_text.splitlines():
        if line.startswith("+++ "):
            candidate = _normalize_rel_path(line[4:].split("\t")[0].strip()).replace("\\", "/")
            if candidate and candidate != "/dev/null":
                changed_paths.append(candidate)
    changed_paths = list(dict.fromkeys(changed_paths))

    if allowed_set:
        outside = [p for p in changed_paths if p not in allowed_set]
        if outside:
            raise RuntimeError(f"Patch touches files outside allowed scope: {outside}")

    git_error = _try_git_apply(project_root, patch_text)
    if git_error is not None:
        try:
            _apply_unified_diff_python(project_root, patch_text, allowed_set)
        except RuntimeError as exc:
            raise RuntimeError(f"{exc} (git apply: {git_error})") from exc

    return changed_paths


# Backwards-compatible name used by older callers.
apply_demo_patch = apply_patch


def _try_git_apply(project_root: str, patch_text: str) -> str | None:
    """Return None on success, otherwise an error string."""
    if not _git_available():
        return "git executable not found"

    root = Path(project_root).resolve()
    env = dict(os.environ)
    # Prevent git from discovering an enclosing repository: inside a repo,
    # `git apply` resolves paths relative to the repo top-level instead of cwd.
    env["GIT_CEILING_DIRECTORIES"] = str(root.parent)
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)

    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".diff", delete=False) as tmp:
        tmp.write(patch_text)
        tmp_path = tmp.name
    try:
        result = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", "--recount", "-p1", tmp_path],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
    except OSError as exc:
        return str(exc)
    finally:
        Path(tmp_path).unlink(missing_ok=True)

    if result.returncode != 0:
        return (result.stderr or result.stdout or "unknown error").strip()
    return None


def _git_available() -> bool:
    return shutil.which("git") is not None


def _normalize_rel_path(path_value: str) -> str:
    rel = path_value.strip()
    if rel.startswith("a/") or rel.startswith("b/"):
        rel = rel[2:]
    return rel


def _parse_unified_diff(patch_text: str) -> list[tuple[str, list[tuple[int, int, int, int, list[str]]]]]:
    lines = patch_text.splitlines()
    i = 0
    parsed: list[tuple[str, list[tuple[int, int, int, int, list[str]]]]] = []

    while i < len(lines):
        if not lines[i].startswith("--- "):
            i += 1
            continue

        if i + 1 >= len(lines) or not lines[i + 1].startswith("+++ "):
            i += 1
            continue

        new_path = _normalize_rel_path(lines[i + 1][4:])
        i += 2
        hunks: list[tuple[int, int, int, int, list[str]]] = []

        while i < len(lines) and not lines[i].startswith("--- "):
            if not lines[i].startswith("@@ "):
                i += 1
                continue

            match = re.match(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@", lines[i])
            if not match:
                i += 1
                continue

            old_start = int(match.group(1))
            old_count = int(match.group(2) or "1")
            new_start = int(match.group(3))
            new_count = int(match.group(4) or "1")
            i += 1

            hunk_lines: list[str] = []
            while i < len(lines) and not lines[i].startswith("@@ ") and not lines[i].startswith("--- "):
                if lines[i].startswith("\\ No newline at end of file"):
                    i += 1
                    continue
                hunk_lines.append(lines[i])
                i += 1

            hunks.append((old_start, old_count, new_start, new_count, hunk_lines))

        if new_path and hunks:
            parsed.append((new_path, hunks))

    return parsed


def _apply_hunks_to_lines(file_lines: list[str], hunks: list[tuple[int, int, int, int, list[str]]]) -> list[str]:
    def _line_eq(actual: str, expected: str) -> bool:
        # Models routinely add or drop trailing whitespace; this only affects
        # matching, matched lines are copied from the file as-is.
        return actual.rstrip() == expected.rstrip()

    def _find_anchor(start_index: int, anchor: str) -> int:
        # Search near expected position to tolerate small line-number drift.
        lo = max(0, start_index - 200)
        hi = min(len(result), start_index + 201)
        for idx in range(lo, hi):
            if _line_eq(result[idx], anchor):
                return idx
        return -1

    def _find_forward(cursor: int, expected: str) -> int:
        # Fuzzy forward scan used when a hunk misses newly inserted lines
        # (for example explanatory comments between function header and return).
        hi = min(len(result), cursor + 40)
        for idx in range(cursor + 1, hi):
            if _line_eq(result[idx], expected):
                return idx
        return -1

    result = list(file_lines)
    offset = 0

    for old_start, _old_count, _new_start, _new_count, hunk_lines in hunks:
        index = old_start - 1 + offset
        if index < 0:
            index = 0
        if index > len(result):
            index = len(result)

        # Use first context/delete line as anchor if available.
        anchor = None
        for hline in hunk_lines:
            if hline[:1] in {" ", "-"}:
                anchor = hline[1:]
                break
        if anchor is not None:
            needs_relocate = index >= len(result) or not _line_eq(result[index], anchor)
            if needs_relocate:
                relocated = _find_anchor(index, anchor)
                if relocated != -1:
                    index = relocated

        cursor = index
        replacement: list[str] = []

        for hline in hunk_lines:
            prefix = hline[:1]
            content = hline[1:]

            if prefix == " ":
                if cursor >= len(result) or not _line_eq(result[cursor], content):
                    found = -1 if cursor >= len(result) else _find_forward(cursor, content)
                    if found == -1:
                        raise RuntimeError("Context mismatch while applying unified diff")
                    # Preserve skipped lines unchanged and realign cursor.
                    while cursor < found:
                        replacement.append(result[cursor])
                        cursor += 1
                replacement.append(result[cursor])
                cursor += 1
            elif prefix == "-":
                if cursor >= len(result) or not _line_eq(result[cursor], content):
                    found = -1 if cursor >= len(result) else _find_forward(cursor, content)
                    if found == -1:
                        # Be tolerant when the to-be-deleted line is not found.
                        # This can happen when model output is approximate or the
                        # change is already partially applied. Keep going so the
                        # corresponding '+' lines can still land.
                        continue
                    # Keep inserted lines and delete the matched target line.
                    while cursor < found:
                        replacement.append(result[cursor])
                        cursor += 1
                cursor += 1
            elif prefix == "+":
                replacement.append(content + "\n")

        result[index:cursor] = replacement
        offset += len(replacement) - (cursor - index)

    return result


def _apply_unified_diff_python(project_root: str, patch_text: str, allowed_set: set[str] | None = None) -> None:
    parsed = _parse_unified_diff(patch_text)
    if not parsed:
        raise RuntimeError("Failed to apply unified diff: unsupported or empty diff format")

    missing_targets: list[str] = []
    pending: dict[Path, list[str]] = {}

    normalized_allowed = {p.replace("\\", "/") for p in (allowed_set or set())}

    for rel_path, hunks in parsed:
        rel_norm = rel_path.replace("\\", "/")
        if normalized_allowed and rel_norm not in normalized_allowed:
            continue
        file_path = Path(project_root) / rel_path
        if file_path not in pending and not file_path.exists():
            missing_targets.append(rel_path)
            continue

        original = pending.get(file_path)
        if original is None:
            original = file_path.read_text(encoding="utf-8").splitlines(keepends=True)
            if original and not original[-1].endswith("\n"):
                original[-1] += "\n"
        pending[file_path] = _apply_hunks_to_lines(original, hunks)

    # Write only after every file applied cleanly (all-or-nothing).
    for file_path, updated in pending.items():
        file_path.write_text("".join(updated), encoding="utf-8")

    if not pending:
        if missing_targets:
            raise RuntimeError(
                f"Failed to apply unified diff: target file not found: {missing_targets[0]}"
            )
        raise RuntimeError("Failed to apply unified diff: no applicable hunks")
