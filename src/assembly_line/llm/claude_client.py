"""
Claude backend (Anthropic Messages API, official `anthropic` SDK).

Enable with LLM_BACKEND=claude_api, or just set ANTHROPIC_API_KEY (auto-detected
after the proxy and Copilot backends). The SDK also picks up ANTHROPIC_AUTH_TOKEN
or an `ant auth login` profile. Install the optional dependency:

    pip install -e ".[claude]"        # or: pip install anthropic

Environment:
  CLAUDE_MODEL      model id (default claude-opus-5-5)
  CLAUDE_EFFORT     low | medium | high | xhigh | max (default high)
  CLAUDE_FALLBACKS  0 disables server-side refusal fallback (on by default for
                    models that support it)

Prompt layout: the rules + task + optimized context are identical for every
self-healing attempt of a run, so that block carries `cache_control` and later
attempts read it from the prompt cache; only the feedback block changes.
"""
from __future__ import annotations

import os
from typing import Any

from assembly_line.llm.factory import extract_unified_diff
from assembly_line.llm.mock_client import build_objective, build_prompt_parts

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "high"
MAX_TOKENS = 64000  # streaming request, so a large ceiling does not risk HTTP timeouts
_FALLBACK_BETA = "server-side-fallback-2026-07-01"
_FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}

_SYSTEM = (
    "You are the patch generator of an automated code-repair pipeline. Your output is "
    "parsed by a program, validated against a security policy and tested in a sandbox. "
    "Reply with exactly what the user message asks for and nothing else."
)


class ClaudeBackendError(RuntimeError):
    pass


def _client() -> Any:
    try:
        import anthropic  # type: ignore
    except ImportError as exc:
        raise ClaudeBackendError(
            "the 'anthropic' package is not installed; run: pip install anthropic"
        ) from exc
    return anthropic, anthropic.Anthropic()


def _settings() -> tuple[str, str, bool]:
    model = os.environ.get("CLAUDE_MODEL", "").strip() or DEFAULT_MODEL
    effort = os.environ.get("CLAUDE_EFFORT", "").strip().lower() or DEFAULT_EFFORT
    fallbacks = os.environ.get("CLAUDE_FALLBACKS", "1").strip().lower() not in {"0", "false", "no", "off"}
    return model, effort, fallbacks and model in _FALLBACK_MODELS


def _call(stable: str, volatile: str) -> str:
    """One streamed request; returns the concatenated text blocks."""
    anthropic, client = _client()
    model, effort, use_fallbacks = _settings()
    params: dict[str, Any] = {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "system": _SYSTEM,
        "output_config": {"effort": effort},
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": stable, "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": volatile},
            ],
        }],
    }
    if use_fallbacks:
        params["betas"] = [_FALLBACK_BETA]
        params["fallbacks"] = "default"

    try:
        with client.beta.messages.stream(**params) as stream:
            message = stream.get_final_message()
    except anthropic.AuthenticationError as exc:
        raise ClaudeBackendError("authentication failed (check ANTHROPIC_API_KEY)") from exc
    except anthropic.NotFoundError as exc:
        raise ClaudeBackendError(f"model or endpoint not found ({model})") from exc
    except anthropic.RateLimitError as exc:
        raise ClaudeBackendError("rate limited after SDK retries") from exc
    except anthropic.APIStatusError as exc:
        raise ClaudeBackendError(f"API error {exc.status_code}: {exc.message}") from exc
    except anthropic.APIConnectionError as exc:
        raise ClaudeBackendError(f"connection error: {exc}") from exc

    if message.stop_reason == "refusal":
        category = getattr(getattr(message, "stop_details", None), "category", None)
        raise ClaudeBackendError(f"request declined by the model (category: {category})")
    text = "".join(block.text for block in message.content if block.type == "text")
    if message.stop_reason == "max_tokens":
        print("       [claude_client] response hit max_tokens; output may be truncated")
    usage = getattr(message, "usage", None)
    if usage is not None:
        print(f"       [claude_client] tokens in={usage.input_tokens} "
              f"cache_read={getattr(usage, 'cache_read_input_tokens', 0)} out={usage.output_tokens}")
    return text


def generate_patch(
    task: str,
    context: str,
    attempt: int = 1,
    error_feedback: str = "",
    target_file: str = "",
    related_files: list[str] | None = None,
    previous_patch: str = "",
    **_: object,
) -> str:
    stable, volatile = build_prompt_parts(
        task=task,
        target_file=target_file,
        related_files=related_files or [],
        optimized_context=context,
        error_summary=error_feedback,
        objective=build_objective(error_feedback),
        previous_patch=previous_patch,
    )
    model, effort, _fb = _settings()
    print(f"       [claude_client] {model} (effort={effort}) attempt {attempt} …")
    return extract_unified_diff(_call(stable, volatile))


_REPRO_INSTRUCTIONS = """TASK FOR THIS REQUEST:
The existing tests PASS on the current code, so they do not reproduce the bug
described in the user task. Write ONE new pytest test module that reproduces it:

- It must FAIL on the current code (because of the bug) and PASS once the bug is fixed.
- Import the code under test the same way the existing tests do (see the context).
- Keep it small and deterministic: no network, no sleeps, no randomness.
- Test behaviour through the public API; do not monkeypatch the function under test.

EXPECTED OUTPUT:
Return only the Python source of the test module. No prose. A ```python fence is acceptable."""


def generate_repro_test(task: str, context: str, target_file: str = "", **_: object) -> str:
    """Return the source of a pytest module that should fail before the fix."""
    stable, _volatile = build_prompt_parts(
        task=task, target_file=target_file, related_files=[], optimized_context=context,
        error_summary="", objective="Reproduce the bug with a failing test.",
    )
    print("       [claude_client] generating a reproduction test …")
    return extract_python_source(_call(stable, _REPRO_INSTRUCTIONS))


def extract_python_source(text: str) -> str:
    """Strip an optional ```python fence around model output."""
    cleaned = (text or "").replace("\r\n", "\n").strip()
    if "```" in cleaned:
        parts = cleaned.split("```")
        if len(parts) >= 3:
            block = parts[1]
            first, _, rest = block.partition("\n")
            cleaned = rest if first.strip().lower() in {"python", "py", ""} else block
    return cleaned.strip() + "\n" if cleaned.strip() else ""
