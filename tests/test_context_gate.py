from pathlib import Path

from assembly_line.context.context_builder import _prune_source, build_context
from assembly_line.context.context_firewall import filter_related_files
from assembly_line.context.token_meter import estimate_tokens, token_saving_percent
from assembly_line.graph.import_scanner import scan_related_files

TARGET = "app/banking/payment_service.py"


def test_scanner_finds_direct_imports(demo_copy: Path):
    related = scan_related_files(str(demo_copy), TARGET, max_depth=1)
    names = sorted(Path(p).name for p in related)
    assert names == ["account_store.py", "fee_calculator.py"]


def test_scanner_handles_missing_target(demo_copy: Path):
    assert scan_related_files(str(demo_copy), "app/nope.py") == []


def test_scanner_falls_back_to_regex_on_syntax_error(demo_copy: Path):
    target = demo_copy / TARGET
    target.write_text(target.read_text() + "\n    def broken(:\n")
    related = scan_related_files(str(demo_copy), TARGET)
    assert {Path(p).name for p in related} == {"account_store.py", "fee_calculator.py"}


def test_firewall_blocks_secrets_and_outside_files(demo_copy: Path, tmp_path: Path):
    secret = demo_copy / "app" / ".env"
    secret.write_text("API_KEY=xyz")
    key = demo_copy / "app" / "secrets" / "creds.py"
    key.parent.mkdir()
    key.write_text("TOKEN = 'x'")
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1")
    ok_file = demo_copy / "app/banking/fee_calculator.py"

    allowed, blocked = filter_related_files(
        str(demo_copy), TARGET,
        [str(secret), str(key), str(outside), str(ok_file)],
        {"patch": {"forbidden_files": []}},
    )
    assert allowed == [str(ok_file)]
    assert "app/.env" in blocked
    assert "app/secrets/creds.py" in blocked
    assert str(outside) in blocked


def test_prune_keeps_intent_comments():
    src = "# plain comment\n\nx = 1  # inline stays\n# TODO: keep me\n# NOTE keep too\n"
    pruned = _prune_source(src)
    assert "plain comment" not in pruned
    assert "TODO: keep me" in pruned
    assert "NOTE keep too" in pruned
    assert "x = 1" in pruned


def test_build_context_and_token_saving(demo_copy: Path):
    related = scan_related_files(str(demo_copy), "app/inventory/inventory_store.py")
    ctx = build_context(str(demo_copy), "app/inventory/inventory_store.py", related)
    assert "=== app/inventory/inventory_store.py ===" in ctx["raw_context"]
    assert estimate_tokens(ctx["optimized_context"]) < estimate_tokens(ctx["raw_context"])
    assert token_saving_percent(ctx["raw_context"], ctx["optimized_context"]) > 0


def test_token_meter_edge_cases():
    assert estimate_tokens("") == 0
    assert token_saving_percent("", "") == 0.0
    assert estimate_tokens("abcdefgh") == 2
