"""
LLM backend selection.

Resolved at call time (not import time) so env changes made by the CLI,
tests, or the VS Code extension are always honoured.

Priority:
  1. LLM_BACKEND=proxy_command or LLM_PROXY_COMMAND set -> local bridge command
  2. LLM_BACKEND=copilot_api   or GITHUB_TOKEN set      -> Copilot API
  3. LLM_BACKEND=claude_api    or ANTHROPIC_API_KEY set -> Claude (Anthropic SDK)
  4. LLM_BACKEND=mock / fallback                          -> deterministic mock
"""
from __future__ import annotations

import os
import re
from typing import Callable

PatchGenerator = Callable[..., str]

_FENCE_RE = re.compile(r"```(?:diff|patch)?[ \t]*\n(.*?)```", re.S)


def select_backend() -> tuple[str, PatchGenerator]:
    backend = os.environ.get("LLM_BACKEND", "").strip().lower()
    proxy_command = os.environ.get("LLM_PROXY_COMMAND", "").strip()

    if backend == "mock":
        from assembly_line.llm.mock_client import generate_patch
        return "mock", generate_patch
    if backend == "proxy_command" or (not backend and proxy_command):
        from assembly_line.llm.proxy_client import generate_patch
        return "proxy_command", generate_patch
    if backend == "copilot_api" or (not backend and os.environ.get("GITHUB_TOKEN", "").strip()):
        from assembly_line.llm.copilot_client import generate_patch
        return "copilot_api", generate_patch
    if backend == "claude_api" or (not backend and os.environ.get("ANTHROPIC_API_KEY", "").strip()):
        from assembly_line.llm.claude_client import generate_patch
        return "claude_api", generate_patch

    from assembly_line.llm.mock_client import generate_patch
    return "mock", generate_patch


def select_test_generator(backend_name: str) -> Callable[..., str] | None:
    """Reproduction-test generator for backends that support it (else None)."""
    if backend_name == "claude_api":
        from assembly_line.llm.claude_client import generate_repro_test
        return generate_repro_test
    return None


def extract_unified_diff(text: str) -> str:
    """
    Normalise raw model output into a unified diff.

    Real models often wrap the diff in markdown fences or add a sentence of
    prose. Strip both; return "" when no diff headers are present.
    """
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n")

    fenced = [block for block in _FENCE_RE.findall(cleaned) if "+++ " in block]
    if fenced:
        cleaned = "\n".join(block.rstrip("\n") for block in fenced) + "\n"

    lines = cleaned.split("\n")
    for idx, line in enumerate(lines):
        if line.startswith("--- ") or line.startswith("diff --git "):
            body = "\n".join(lines[idx:]).rstrip() + "\n"
            return body if "+++ " in body else ""
    return ""
