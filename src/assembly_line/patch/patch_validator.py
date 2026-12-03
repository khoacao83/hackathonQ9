"""
Patch Gate: validate a unified diff against format and policy rules before it
is allowed anywhere near the sandbox.

Checks (in order):
  1. non-empty, looks like a unified diff with target headers
  2. no absolute paths / path traversal
  3. not a forbidden file (tests, configs, secrets, keys, .env, ...)
  4. inside policy `patch.allowed_target_files` (when configured)
  5. inside the per-run allowed scope (target + related + siblings)
  6. within the policy size limits (`patch.max_files`, `patch.max_changed_lines`)
"""
import fnmatch
from pathlib import PurePosixPath
from typing import Any


_DEFAULT_FORBIDDEN = [
    "**/.env",
    "**/.env.*",
    "**/*.pem",
    "**/*.key",
    "**/secrets/**",
    "**/.git/**",
]


def normalize_rel(path_value: str) -> str:
    """Normalise a diff/target path WITHOUT hiding traversal or dotfiles."""
    rel = path_value.strip().split("\t")[0].strip().replace("\\", "/")
    if rel.startswith("a/") or rel.startswith("b/"):
        rel = rel[2:]
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


# Kept for backwards compatibility with older imports.
_normalize_rel = normalize_rel


def normalize_patch(patch_text: str) -> str:
    """
    Canonical form of a patch from any source (model output, --patch-file, MCP):
    LF line endings and no trailing whitespace. Models often end lines with a
    markdown hard-break ("  "), which makes git look for a file named "x.py  "
    and breaks context matching. A whitespace-only context line stays " ".
    """
    lines = []
    for line in patch_text.replace("\r\n", "\n").split("\n"):
        stripped = line.rstrip()
        lines.append(stripped if stripped or not line.startswith(" ") else " ")
    return "\n".join(lines)


def glob_match(rel: str, pattern: str) -> bool:
    """fnmatch that also lets `**/x` match `x` at the project root."""
    pattern = pattern.strip().replace("\\", "/")
    if fnmatch.fnmatch(rel, pattern):
        return True
    while pattern.startswith("**/"):
        pattern = pattern[3:]
        if fnmatch.fnmatch(rel, pattern):
            return True
    return False


def is_unsafe_path(rel: str) -> bool:
    if not rel:
        return True
    if rel.startswith("/") or (len(rel) > 1 and rel[1] == ":"):
        return True
    return ".." in PurePosixPath(rel).parts


def extract_patch_targets(patch_text: str) -> list[str]:
    targets: list[str] = []
    for line in patch_text.splitlines():
        if line.startswith("+++ "):
            rel = normalize_rel(line[4:])
            if rel and rel != "/dev/null":
                targets.append(rel)
    return list(dict.fromkeys(targets))


def count_changed_lines(patch_text: str) -> int:
    """Added + removed lines, excluding the ---/+++ file headers."""
    return sum(
        1 for line in patch_text.splitlines()
        if (line.startswith("+") and not line.startswith("+++ "))
        or (line.startswith("-") and not line.startswith("--- "))
    )


def _policy_int(policy: dict[str, Any], key: str) -> int:
    patch_cfg = policy.get("patch", {}) if isinstance(policy, dict) else {}
    try:
        return int(patch_cfg.get(key, 0) or 0) if isinstance(patch_cfg, dict) else 0
    except (TypeError, ValueError):
        return 0


def _policy_list(policy: dict[str, Any], key: str) -> list[str]:
    patch_cfg = policy.get("patch", {}) if isinstance(policy, dict) else {}
    values = patch_cfg.get(key, []) if isinstance(patch_cfg, dict) else []
    return [v.strip() for v in values or [] if isinstance(v, str) and v.strip()]


def _build_forbidden_globs(policy: dict[str, Any]) -> list[str]:
    return _policy_list(policy, "forbidden_files") + _DEFAULT_FORBIDDEN


def _is_forbidden(rel: str, globs: list[str]) -> bool:
    return any(glob_match(rel, pat) for pat in globs)


def validate_patch(
    patch_text: str,
    project_root: str,
    allowed_files: list[str],
    policy: dict[str, Any],
) -> tuple[bool, str, list[str]]:
    """
    Validate unified diff format and policy constraints.

    Returns: (ok, reason, patch_targets)
    """
    if not patch_text or not patch_text.strip():
        return False, "Patch is empty", []

    if "--- " not in patch_text or "+++ " not in patch_text:
        return False, "Patch is not a unified diff", []

    targets = extract_patch_targets(patch_text)
    if not targets:
        return False, "Patch does not contain valid target file headers", []

    if "@@" not in patch_text:
        return False, "Patch contains no hunks", targets

    # Also inspect the `---` side so a rename-from-secret cannot slip through.
    source_paths = [
        normalize_rel(line[4:])
        for line in patch_text.splitlines()
        if line.startswith("--- ") and normalize_rel(line[4:]) != "/dev/null"
    ]

    forbidden_globs = _build_forbidden_globs(policy)
    policy_allowed = _policy_list(policy, "allowed_target_files")
    run_allowed = {normalize_rel(f) for f in allowed_files if f and normalize_rel(f)}

    for rel in list(dict.fromkeys(source_paths + targets)):
        if is_unsafe_path(rel):
            return False, f"Forbidden patch target path: {rel}", targets
        if _is_forbidden(rel, forbidden_globs):
            return False, f"Patch target blocked by policy: {rel}", targets

    for rel in targets:
        if policy_allowed and not any(glob_match(rel, pat) for pat in policy_allowed):
            return False, f"Patch target not in policy allowed_target_files: {rel}", targets
        if run_allowed and rel not in run_allowed:
            return False, f"Patch target outside allowed scope: {rel}", targets

    max_files = _policy_int(policy, "max_files")
    if max_files and len(targets) > max_files:
        return False, f"Patch touches {len(targets)} files (policy max_files={max_files})", targets
    max_lines = _policy_int(policy, "max_changed_lines")
    changed = count_changed_lines(patch_text)
    if max_lines and changed > max_lines:
        return False, f"Patch changes {changed} lines (policy max_changed_lines={max_lines})", targets

    return True, "", targets
