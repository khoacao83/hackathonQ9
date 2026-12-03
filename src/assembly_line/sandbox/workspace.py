"""Disposable copies of a project, so tests never run against the real source tree."""
from __future__ import annotations

import os
import shutil
import tempfile

SANDBOX_IGNORE = shutil.ignore_patterns(
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache",
    "outputs", ".tmp", ".sandbox_workdir", "*.pyc",
)


def prepare_sandbox(project_root: str, prefix: str = "aic_sandbox_") -> str:
    """Copy project_root into a fresh temp directory and return its path."""
    sandbox = tempfile.mkdtemp(prefix=prefix)
    shutil.copytree(project_root, sandbox, dirs_exist_ok=True, ignore=SANDBOX_IGNORE)
    return sandbox


def sandbox_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for test runs in a sandbox: no .pyc files written next to the sources."""
    env = dict(os.environ if base is None else base)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env
