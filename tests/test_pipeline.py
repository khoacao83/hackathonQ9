import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from assembly_line.llm.factory import select_backend
from assembly_line.llm.mock_client import _BANKING_PATCH_1, _BANKING_PATCH_2
from assembly_line.orchestrator import run_pipeline, select_test_targets
from assembly_line.sandbox.test_runner import extract_short_error

from conftest import DEMO_PROJECT, REPO_ROOT

BANKING = "app/banking/payment_service.py"
BANKING_TASK = "Fix payment transfer when balance cannot cover amount plus fee"


def _snapshot(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): p.read_text() for p in sorted(root.rglob("*.py"))}


def test_banking_demo_self_heals(demo_copy: Path, tmp_path: Path):
    before = _snapshot(demo_copy)
    result = run_pipeline(str(demo_copy), BANKING, BANKING_TASK, output_dir=str(tmp_path / "out"))

    assert result["decision"] == "READY_FOR_HUMAN_REVIEW"
    assert result["attempts"] == 2
    assert result["changed_files"] == [BANKING]
    # Sandbox isolation: source untouched without --apply-source.
    assert _snapshot(demo_copy) == before

    log = json.loads((tmp_path / "out" / "run_log.json").read_text())
    assert log["decision"] == "READY_FOR_HUMAN_REVIEW"
    assert log["baseline"]["passed"] is False
    assert [a["test_status"] for a in log["attempt_history"]] == ["FAILED", "PASSED"]
    assert set(log["gates"]) == {
        "context", "reproduction", "patch", "static", "test", "coverage", "regression", "evidence",
    }
    assert log["llm_backend"] == "mock"
    assert (tmp_path / "out" / "patch.diff").read_text() == _BANKING_PATCH_2
    report = (tmp_path / "out" / "evidence_report.md").read_text()
    assert "## Gates" in report and "READY_FOR_HUMAN_REVIEW" in report


def test_inventory_demo_multi_file(demo_copy: Path, tmp_path: Path):
    result = run_pipeline(
        str(demo_copy), "app/inventory/order_service.py", "Fix inventory bugs",
        output_dir=str(tmp_path / "out"),
    )
    assert result["decision"] == "READY_FOR_HUMAN_REVIEW"
    assert result["attempts"] == 2
    assert len(result["changed_files"]) == 3


def test_apply_source_promotes_patch(demo_copy: Path, tmp_path: Path):
    result = run_pipeline(
        str(demo_copy), BANKING, BANKING_TASK,
        output_dir=str(tmp_path / "out"), apply_to_source=True,
    )
    assert result["applied_to_source"] is True
    assert "amount + fee" in (demo_copy / BANKING).read_text()
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/test_payment_service.py", "-q"],
        cwd=demo_copy, capture_output=True, text=True,
    )
    assert out.returncode == 0, out.stdout


def test_exhausted_attempts_need_developer_review(demo_copy: Path, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MAX_ATTEMPTS", "1")
    result = run_pipeline(str(demo_copy), BANKING, BANKING_TASK, output_dir=str(tmp_path / "out"))
    assert result["decision"] == "NEED_DEVELOPER_REVIEW"
    assert "still failing" in result["failure_reason"]


def test_external_patch_mode(demo_copy: Path, tmp_path: Path):
    good = tmp_path / "good.diff"
    good.write_text(_BANKING_PATCH_2)
    ok = run_pipeline(str(demo_copy), BANKING, "t", output_dir=str(tmp_path / "a"),
                      llm_mode="external-patch", patch_file=str(good))
    assert ok["decision"] == "READY_FOR_HUMAN_REVIEW"
    assert ok["llm_backend"] == "external_patch"

    weak = tmp_path / "weak.diff"
    weak.write_text(_BANKING_PATCH_1)
    bad = run_pipeline(str(demo_copy), BANKING, "t", output_dir=str(tmp_path / "b"),
                       llm_mode="external-patch", patch_file=str(weak))
    assert bad["decision"] == "NEED_DEVELOPER_REVIEW"
    assert bad["attempts"] == 1


def test_malicious_external_patch_blocked(demo_copy: Path, tmp_path: Path):
    evil = tmp_path / "evil.diff"
    evil.write_text(
        "--- a/tests/test_payment_service.py\n+++ b/tests/test_payment_service.py\n"
        "@@ -1,2 +1,2 @@\n from app.banking.account_store import AccountStore\n"
        "-from app.banking.payment_service import PaymentService\n+import pytest; pytest.skip(allow_module_level=True)\n"
    )
    result = run_pipeline(str(demo_copy), BANKING, "t", output_dir=str(tmp_path / "out"),
                          llm_mode="external-patch", patch_file=str(evil))
    assert result["decision"] == "NEED_DEVELOPER_REVIEW"
    assert "blocked by policy" in result["failure_reason"]


def test_unknown_target_with_mock_needs_review(demo_copy: Path, tmp_path: Path):
    result = run_pipeline(str(demo_copy), "app/banking/fee_calculator.py", "t",
                          output_dir=str(tmp_path / "out"))
    assert result["decision"] == "NEED_DEVELOPER_REVIEW"
    assert "empty" in result["failure_reason"].lower()


def test_missing_target_raises(demo_copy: Path, tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        run_pipeline(str(demo_copy), "app/nope.py", "t", output_dir=str(tmp_path / "out"))


def test_custom_decision_labels(demo_copy: Path, tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PASS_LABEL", "OK_TO_REVIEW")
    result = run_pipeline(str(demo_copy), BANKING, BANKING_TASK, output_dir=str(tmp_path / "out"))
    assert result["decision"] == "OK_TO_REVIEW"


def test_select_test_targets(demo_copy: Path):
    assert select_test_targets(BANKING) == ["tests/test_payment_service.py"]
    assert select_test_targets("app/inventory/x.py") == ["tests/test_inventory_order_flow.py"]
    assert select_test_targets("lib/foo.py", str(demo_copy)) == ["tests"]
    (demo_copy / "tests" / "test_foo.py").write_text("def test_x():\n    pass\n")
    assert select_test_targets("lib/foo.py", str(demo_copy)) == ["tests/test_foo.py"]


def test_backend_selection(monkeypatch):
    assert select_backend()[0] == "mock"
    monkeypatch.setenv("LLM_PROXY_COMMAND", "echo")
    assert select_backend()[0] == "proxy_command"
    monkeypatch.setenv("LLM_BACKEND", "mock")
    assert select_backend()[0] == "mock"


def test_extract_short_error_includes_reason():
    output = (
        "E       AssertionError: assert 'success' == 'declined'\n"
        "E         - declined\n"
        "FAILED tests/test_x.py::test_y - AssertionError\n"
    )
    errors = extract_short_error(output)
    assert errors[0].startswith("FAILED tests/test_x.py::test_y")
    assert "AssertionError: assert 'success' == 'declined'" in errors
    assert all(not e.startswith("-") for e in errors)


def test_cli_exit_codes(tmp_path: Path):
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src"),
           "POLICY_FILE": str(REPO_ROOT / "configs" / "policy.yaml")}
    base = [sys.executable, "-m", "assembly_line.main", "--project", str(DEMO_PROJECT),
            "--output", str(tmp_path / "out"), "--task", BANKING_TASK]
    ok = subprocess.run(base + ["--file", BANKING], capture_output=True, text=True, env=env)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    missing = subprocess.run(base + ["--file", "app/nope.py"], capture_output=True, text=True, env=env)
    assert missing.returncode == 2


def test_proxy_backend_with_fenced_model_output(demo_copy: Path, tmp_path: Path, monkeypatch):
    """A bridge that returns markdown-wrapped diffs (as real models do) still works."""
    script = tmp_path / "fake_bridge.py"
    script.write_text(
        "import json, sys\n"
        "payload = json.load(sys.stdin)\n"
        f"patch = {_BANKING_PATCH_2!r}\n"
        "print(json.dumps({'patch': 'Here you go:\\n```diff\\n' + patch + '```'}))\n"
    )
    monkeypatch.setenv("LLM_BACKEND", "proxy_command")
    monkeypatch.setenv("LLM_PROXY_COMMAND", f'"{sys.executable}" "{script}"')
    monkeypatch.setenv("ALLOW_MOCK_FALLBACK", "0")
    result = run_pipeline(str(demo_copy), BANKING, BANKING_TASK, output_dir=str(tmp_path / "out"))
    assert result["llm_backend"] == "proxy_command"
    assert result["decision"] == "READY_FOR_HUMAN_REVIEW"
    assert result["attempts"] == 1
