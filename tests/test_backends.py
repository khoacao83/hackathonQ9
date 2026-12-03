"""Claude backend (with a fake `anthropic` module, no network) and the analysis cache."""
import sys
import types
from pathlib import Path

import pytest

from assembly_line.llm import claude_client
from assembly_line.llm.factory import select_backend, select_test_generator

DIFF = "--- a/app/x.py\n+++ b/app/x.py\n@@ -1 +1 @@\n-a\n+b\n"


class _FakeStream:
    def __init__(self, message):
        self._message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self._message


def _install_fake_anthropic(monkeypatch, text="", stop_reason="end_turn", category=None):
    calls: list[dict] = []
    mod = types.ModuleType("anthropic")
    for name in ("APIStatusError", "APIConnectionError"):
        setattr(mod, name, type(name, (Exception,), {}))
    for name in ("AuthenticationError", "NotFoundError", "RateLimitError"):
        setattr(mod, name, type(name, (mod.APIStatusError,), {}))

    message = types.SimpleNamespace(
        stop_reason=stop_reason,
        stop_details=types.SimpleNamespace(category=category),
        content=[types.SimpleNamespace(type="thinking", thinking=""), types.SimpleNamespace(type="text", text=text)],
        usage=types.SimpleNamespace(input_tokens=10, cache_read_input_tokens=5, output_tokens=3),
    )

    class _Messages:
        def stream(self, **params):
            calls.append(params)
            return _FakeStream(message)

    class Anthropic:
        def __init__(self, **_kw):
            self.beta = types.SimpleNamespace(messages=_Messages())

    mod.Anthropic = Anthropic
    monkeypatch.setitem(sys.modules, "anthropic", mod)
    return calls


def test_factory_selects_claude_when_key_present(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    name, fn = select_backend()
    assert name == "claude_api" and fn is claude_client.generate_patch
    assert select_test_generator("claude_api") is claude_client.generate_repro_test
    assert select_test_generator("mock") is None


def test_claude_request_shape_and_diff_extraction(monkeypatch):
    calls = _install_fake_anthropic(monkeypatch, text=f"Here is the fix:\n```diff\n{DIFF}```")
    patch = claude_client.generate_patch(
        task="fix x", context="CTX", attempt=2, error_feedback="assert 1 == 2",
        target_file="app/x.py", related_files=[], previous_patch="--- old patch",
    )
    assert patch == DIFF
    params = calls[0]
    assert params["model"] == "claude-opus-5-5"
    assert params["output_config"] == {"effort": "high"}
    assert params["fallbacks"] == "default" and params["betas"] == ["server-side-fallback-2026-07-01"]
    stable, volatile = params["messages"][0]["content"]
    # The context block is cached across attempts; feedback and previous patch are not.
    assert stable["cache_control"] == {"type": "ephemeral"} and "CTX" in stable["text"]
    assert "cache_control" not in volatile
    assert "assert 1 == 2" in volatile["text"] and "--- old patch" in volatile["text"]
    assert "--- old patch" not in stable["text"]


def test_claude_model_override_disables_unsupported_fallbacks(monkeypatch):
    calls = _install_fake_anthropic(monkeypatch, text=DIFF)
    monkeypatch.setenv("CLAUDE_MODEL", "claude-haiku-5-5")
    monkeypatch.setenv("CLAUDE_EFFORT", "low")
    claude_client.generate_patch(task="t", context="c", target_file="app/x.py")
    assert calls[0]["model"] == "claude-haiku-5-5"
    assert "fallbacks" not in calls[0] and "betas" not in calls[0]
    assert calls[0]["output_config"] == {"effort": "low"}


def test_claude_refusal_raises(monkeypatch):
    _install_fake_anthropic(monkeypatch, text="", stop_reason="refusal", category="cyber")
    with pytest.raises(claude_client.ClaudeBackendError, match="declined"):
        claude_client.generate_patch(task="t", context="c", target_file="app/x.py")


def test_claude_missing_sdk_is_reported(monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)
    with pytest.raises(claude_client.ClaudeBackendError, match="pip install anthropic"):
        claude_client.generate_patch(task="t", context="c", target_file="app/x.py")


def test_repro_test_strips_fence(monkeypatch):
    _install_fake_anthropic(monkeypatch, text="```python\ndef test_x():\n    assert False\n```")
    assert claude_client.generate_repro_test(task="t", context="c") == "def test_x():\n    assert False\n"


def test_analysis_cache_reuses_and_invalidates(tmp_path: Path, monkeypatch):
    from assembly_line.graph import project_graph
    from assembly_line.graph.project_graph import ProjectGraph

    root = tmp_path / "p"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "a.py").write_text("import pkg.b\n")
    (root / "pkg" / "b.py").write_text("X = 1\n")

    scans: list[str] = []
    real = project_graph._scan_one_file
    monkeypatch.setattr(project_graph, "_scan_one_file", lambda p, r: scans.append(Path(p).name) or real(p, r))

    assert ProjectGraph(root).dependencies("pkg/a.py") == ["pkg/b.py"]
    assert len(scans) == 3
    scans.clear()
    assert ProjectGraph(root).dependencies("pkg/a.py") == ["pkg/b.py"]
    assert scans == []  # everything served from cache

    (root / "pkg" / "a.py").write_text("import os\n")  # edited file is re-scanned
    assert ProjectGraph(root).dependencies("pkg/a.py") == []
    assert scans == ["a.py"]

    scans.clear()
    (root / "pkg" / "c.py").write_text("")  # new file changes import resolution: full rescan
    ProjectGraph(root)
    assert len(scans) == 4

    monkeypatch.setenv("AIC_CACHE", "0")
    scans.clear()
    ProjectGraph(root)
    assert len(scans) == 4
