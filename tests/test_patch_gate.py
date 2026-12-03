from pathlib import Path

import pytest

from assembly_line.llm.factory import extract_unified_diff
from assembly_line.llm.mock_client import _BANKING_PATCH_2, _INVENTORY_PATCH_2
from assembly_line.patch.patch_applier import apply_patch
from assembly_line.patch.patch_validator import extract_patch_targets, normalize_patch, validate_patch

POLICY = {
    "patch": {
        "allowed_target_files": ["app/*.py"],
        "forbidden_files": ["tests/*", "configs/*"],
    }
}


def _diff(path: str, body: str = "@@ -1 +1 @@\n-a\n+b\n") -> str:
    return f"--- a/{path}\n+++ b/{path}\n{body}"


# ── Validator ────────────────────────────────────────────────────────────────

def test_valid_patch_passes():
    ok, reason, targets = validate_patch(
        _BANKING_PATCH_2, ".", ["app/banking/payment_service.py"], POLICY
    )
    assert ok, reason
    assert targets == ["app/banking/payment_service.py"]


@pytest.mark.parametrize("text", ["", "   ", "just some prose", "--- a/x.py\n+++ b/x.py\n"])
def test_malformed_patches_rejected(text):
    ok, _, _ = validate_patch(text, ".", [], POLICY)
    assert not ok


@pytest.mark.parametrize(
    "path",
    ["../outside.py", "app/../../etc/passwd", "/etc/passwd", "C:/Windows/x.py"],
)
def test_path_traversal_rejected(path):
    ok, reason, _ = validate_patch(_diff(path), ".", [], POLICY)
    assert not ok
    assert "Forbidden" in reason


@pytest.mark.parametrize(
    "path",
    [".env", "app/.env", "app/server.pem", "app/id.key", "app/secrets/token.py",
     "tests/test_payment_service.py", "configs/policy.yaml"],
)
def test_forbidden_files_rejected(path):
    ok, reason, _ = validate_patch(_diff(path), ".", [], POLICY)
    assert not ok
    assert "policy" in reason.lower() or "Forbidden" in reason


def test_target_outside_policy_allowlist_rejected():
    ok, reason, _ = validate_patch(_diff("scripts/deploy.py"), ".", [], POLICY)
    assert not ok
    assert "allowed_target_files" in reason


def test_target_outside_run_scope_rejected():
    ok, reason, _ = validate_patch(
        _diff("app/other/module.py"), ".", ["app/banking/payment_service.py"], POLICY
    )
    assert not ok
    assert "outside allowed scope" in reason


def test_extract_targets_handles_multi_file():
    assert extract_patch_targets(_INVENTORY_PATCH_2) == [
        "app/inventory/inventory_store.py",
        "app/inventory/reservation_service.py",
        "app/inventory/order_service.py",
    ]


# ── Diff extraction from model output ────────────────────────────────────────

def test_extract_diff_from_markdown_fence():
    raw = "Here is the fix:\n```diff\n" + _BANKING_PATCH_2 + "```\nHope this helps!"
    assert extract_unified_diff(raw).strip() == _BANKING_PATCH_2.strip()


def test_extract_diff_strips_leading_prose():
    raw = "Sure.\n" + _BANKING_PATCH_2
    assert extract_unified_diff(raw).startswith("--- a/app/banking/payment_service.py")


def test_normalize_patch_strips_trailing_whitespace_and_crlf():
    # Models sometimes end every line with a markdown hard-break ("  ").
    raw = "\r\n".join(line + "  " for line in _BANKING_PATCH_2.splitlines())
    assert normalize_patch(raw).splitlines() == [
        line.rstrip() or " " for line in _BANKING_PATCH_2.splitlines()
    ]


def test_apply_tolerates_trailing_whitespace_on_context_lines(demo_copy: Path):
    noisy = "".join(
        line + ("  \n" if line.startswith(" ") else "\n") for line in _BANKING_PATCH_2.splitlines()
    )
    changed = apply_patch(str(demo_copy), noisy, ["app/banking/payment_service.py"])
    assert changed == ["app/banking/payment_service.py"]
    assert "amount + fee" in (demo_copy / "app/banking/payment_service.py").read_text()


def test_extract_diff_returns_empty_without_headers():
    assert extract_unified_diff("I cannot help with that.") == ""


# ── Applier ──────────────────────────────────────────────────────────────────

def test_apply_real_diff(demo_copy: Path):
    changed = apply_patch(str(demo_copy), _BANKING_PATCH_2, ["app/banking/payment_service.py"])
    assert changed == ["app/banking/payment_service.py"]
    content = (demo_copy / "app/banking/payment_service.py").read_text()
    assert "if sender_balance < amount + fee:" in content
    assert "if sender_balance < amount:" not in content


def test_apply_multi_file_diff(demo_copy: Path):
    allowed = [
        "app/inventory/inventory_store.py",
        "app/inventory/reservation_service.py",
        "app/inventory/order_service.py",
    ]
    changed = apply_patch(str(demo_copy), _INVENTORY_PATCH_2, allowed)
    assert changed == allowed
    assert "self.reservation_service.release" in (demo_copy / allowed[2]).read_text()


def test_apply_rejects_out_of_scope(demo_copy: Path):
    with pytest.raises(RuntimeError, match="outside allowed scope"):
        apply_patch(str(demo_copy), _BANKING_PATCH_2, ["app/inventory/order_service.py"])


def test_apply_python_fallback(demo_copy: Path, monkeypatch: pytest.MonkeyPatch):
    import assembly_line.patch.patch_applier as applier

    monkeypatch.setattr(applier, "_git_available", lambda: False)
    apply_patch(str(demo_copy), _BANKING_PATCH_2, ["app/banking/payment_service.py"])
    assert "amount + fee" in (demo_copy / "app/banking/payment_service.py").read_text()


def test_apply_is_all_or_nothing(demo_copy: Path, monkeypatch: pytest.MonkeyPatch):
    import assembly_line.patch.patch_applier as applier

    monkeypatch.setattr(applier, "_git_available", lambda: False)
    bad = (
        "--- a/app/banking/fee_calculator.py\n"
        "+++ b/app/banking/fee_calculator.py\n"
        "@@ -1,2 +1,2 @@\n"
        " this context line does not exist\n"
        "-neither does this\n"
        "+x = 1\n"
    )
    target = demo_copy / "app/banking/payment_service.py"
    before = target.read_text()
    with pytest.raises(RuntimeError):
        apply_patch(str(demo_copy), _BANKING_PATCH_2 + bad)
    # The first (valid) file must not be written when a later file fails.
    assert target.read_text() == before
