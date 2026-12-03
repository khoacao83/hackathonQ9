import shutil
from pathlib import Path

import pytest

from assembly_line.sandbox.workspace import SANDBOX_IGNORE

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_PROJECT = REPO_ROOT / "demo_project"


@pytest.fixture
def demo_copy(tmp_path: Path) -> Path:
    """A throwaway copy of demo_project so tests can safely mutate source."""
    dest = tmp_path / "demo_project"
    shutil.copytree(
        DEMO_PROJECT,
        dest,
        ignore=SANDBOX_IGNORE,
    )
    return dest


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Force the deterministic mock backend and local sandbox for every test."""
    for name in (
        "LLM_BACKEND", "LLM_PROXY_COMMAND", "GITHUB_TOKEN", "ANTHROPIC_API_KEY", "USE_DOCKER",
        "MAX_ATTEMPTS", "GRAPH_MAX_DEPTH", "PASS_LABEL", "FAIL_LABEL", "NUM_CANDIDATES",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("POLICY_FILE", str(REPO_ROOT / "configs" / "policy.yaml"))
    monkeypatch.setenv("AIC_CACHE_DIR", str(tmp_path_factory.getbasetemp() / "aic_cache"))
