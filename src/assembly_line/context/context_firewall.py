from pathlib import Path
from typing import Any

from assembly_line.patch.patch_validator import glob_match, is_unsafe_path

_DEFAULT_DENY_GLOBS = [
    "**/.env",
    "**/.env.*",
    "**/*.pem",
    "**/*.key",
    "**/secrets/**",
    "**/.git/**",
]


def _normalize_rel(path_value: str, project_root: str) -> str:
    p = Path(path_value)
    if p.is_absolute():
        try:
            p = p.resolve().relative_to(Path(project_root).resolve())
        except Exception:  # noqa: BLE001
            return ""
    rel = p.as_posix()
    while rel.startswith("./"):
        rel = rel[2:]
    return "" if is_unsafe_path(rel) else rel


def _get_deny_globs(policy: dict[str, Any]) -> list[str]:
    """
    Files that must never be sent to the model.

    `context.forbidden_files` is used when present (tests may be READ but not
    patched). Older policies without it fall back to `patch.forbidden_files`.
    """
    policy = policy if isinstance(policy, dict) else {}
    context_cfg = policy.get("context", {})
    if isinstance(context_cfg, dict) and "forbidden_files" in context_cfg:
        forbidden = context_cfg.get("forbidden_files") or []
    else:
        patch_cfg = policy.get("patch", {})
        forbidden = patch_cfg.get("forbidden_files", []) if isinstance(patch_cfg, dict) else []
    globs: list[str] = []
    for item in forbidden:
        if isinstance(item, str) and item.strip():
            globs.append(item.strip())
    globs.extend(_DEFAULT_DENY_GLOBS)
    return globs


def _is_denied(rel_path: str, deny_globs: list[str]) -> bool:
    return any(glob_match(rel_path, pat) for pat in deny_globs)


def filter_related_files(
    project_root: str,
    target_file: str,
    related_files: list[str],
    policy: dict[str, Any],
) -> tuple[list[str], list[str]]:
    """
    Keep only safe related files for context.

    Returns (allowed_related_abs_paths, blocked_related_rel_paths).
    """
    deny_globs = _get_deny_globs(policy)
    target_rel = _normalize_rel(target_file, project_root)

    allowed: list[str] = []
    blocked: list[str] = []

    for path in related_files:
        rel = _normalize_rel(path, project_root)
        if not rel:
            blocked.append(str(path))
            continue
        if rel == target_rel:
            continue
        if _is_denied(rel, deny_globs):
            blocked.append(rel)
            continue
        allowed.append(path)

    return allowed, blocked
