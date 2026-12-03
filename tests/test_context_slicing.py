"""(1) AST symbol slicing, (2) read-only failing tests, (3) reverse graph."""
from pathlib import Path

from assembly_line.context.context_builder import build_context
from assembly_line.context.context_firewall import filter_related_files
from assembly_line.context.symbol_slicer import (
    collect_usage,
    enclosing_symbols,
    extract_functions,
    slice_callers,
    slice_dependency,
    slice_target,
)
from assembly_line.graph.project_graph import ProjectGraph, is_test_file
from assembly_line.orchestrator import parse_failing_tests, run_pipeline

DEP = '''\
import math

RATE = 0.01
UNUSED = 5


class Store:
    """Account store."""

    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data[key]

    def unused_method(self, x):
        """Not called by the target."""
        total = 0
        for i in range(x):
            total += i
        return total


def helper(x):
    return x * RATE


def unrelated():
    return math.pi
'''

TARGET = '''\
from dep import Store, helper


def run(store: Store):
    return helper(store.get("a"))
'''


# ── (1) Symbol slicing ───────────────────────────────────────────────────────

def test_slice_dependency_keeps_only_used_symbols():
    names, attrs = collect_usage(TARGET)
    sl = slice_dependency(DEP, names, attrs)
    assert sl.mode == "sliced"
    assert "def helper(x):\n    return x * RATE" in sl.text
    assert "return self.data[key]" in sl.text           # used method: full body
    assert "def unused_method(self, x):" in sl.text     # unused method: signature only
    assert "total += i" not in sl.text
    assert '"""Not called by the target."""' in sl.text  # docstring kept with signature
    assert "def unrelated" not in sl.text
    assert "omitted unrelated symbols: unrelated" in sl.text
    assert "import math" in sl.text


def test_slice_dependency_falls_back_to_skeleton():
    sl = slice_dependency(DEP, set(), set())
    assert sl.mode == "skeleton"
    assert "def unrelated():" in sl.text and "math.pi" not in sl.text


def test_slice_callers_only_referencing_functions():
    caller = "from target import run\n\ndef a():\n    return run(1)\n\ndef b():\n    return 2\n"
    sl = slice_callers(caller, {"run"})
    assert "def a():" in sl.text and "def b():" not in sl.text
    assert slice_callers("def b():\n    return 2\n", {"run"}).mode == "empty"


def test_extract_test_functions_including_class_methods():
    src = (
        "import pytest\n\n"
        "def test_a():\n    assert 1\n\n"
        "def test_b():\n    assert 2\n\n"
        "class TestX:\n    def test_c(self):\n        assert 3\n"
    )
    sl = extract_functions(src, ["test_a", "TestX::test_c", "test_missing[param]"])
    assert "def test_a" in sl.text and "def test_c" in sl.text
    assert "def test_b" not in sl.text
    assert "import pytest" in sl.text


def test_large_target_focus_slice():
    src = "\n".join(f"def f{i}():\n    return {i}\n" for i in range(5))
    assert enclosing_symbols(src, {4}) == {"f1"}
    sl = slice_target(src, {"f1"})
    assert "return 1" in sl.text and "return 3" not in sl.text
    assert "# --- lines 4-5 ---" in sl.text


def test_slicing_reduces_tokens_on_demo(demo_copy: Path):
    graph = ProjectGraph(demo_copy)
    deps = [str(demo_copy / d) for d in graph.dependencies("app/banking/payment_service.py")]
    sliced = build_context(str(demo_copy), "app/banking/payment_service.py", deps, slice_symbols=True)
    full = build_context(str(demo_copy), "app/banking/payment_service.py", deps, slice_symbols=False)
    assert len(sliced["optimized_context"]) < len(full["optimized_context"])
    assert "def snapshot(self) -> dict:\n        ..." in sliced["optimized_context"]
    roles = {d["file"]: d["role"] for d in sliced["details"]}
    assert roles["app/banking/account_store.py"] == "dependency"


def test_cwd_relative_dependency_paths_are_included(demo_copy: Path, monkeypatch):
    monkeypatch.chdir(demo_copy.parent)
    ctx = build_context("demo_project", "app/banking/payment_service.py",
                        ["demo_project/app/banking/fee_calculator.py"])
    assert "app/banking/fee_calculator.py (dependency" in ctx["optimized_context"]


# ── (2) Failing tests are readable but not patchable ─────────────────────────

def test_firewall_allows_tests_when_context_policy_present(demo_copy: Path):
    test_file = str(demo_copy / "tests" / "test_payment_service.py")
    policy = {"context": {"forbidden_files": ["**/.env"]}, "patch": {"forbidden_files": ["tests/*"]}}
    allowed, _ = filter_related_files(str(demo_copy), "app/x.py", [test_file], policy)
    assert allowed == [test_file]
    legacy = {"patch": {"forbidden_files": ["tests/*"]}}
    allowed, blocked = filter_related_files(str(demo_copy), "app/x.py", [test_file], legacy)
    assert allowed == [] and blocked == ["tests/test_payment_service.py"]


def test_parse_failing_tests():
    out = (
        "FAILED tests/test_a.py::test_one - AssertionError: x\n"
        "FAILED tests/test_a.py::TestK::test_two\n"
        "ERROR tests/test_b.py::test_three\n"
        "PASSED tests/test_a.py::test_ok\n"
    )
    assert parse_failing_tests(out, "/sandbox") == {
        "tests/test_a.py": ["test_one", "TestK::test_two"],
        "tests/test_b.py": ["test_three"],
    }


def test_pipeline_sends_failing_test_read_only(demo_copy: Path, tmp_path: Path):
    import json

    result = run_pipeline(str(demo_copy), "app/banking/payment_service.py",
                          "Fix payment transfer when balance cannot cover amount plus fee",
                          output_dir=str(tmp_path / "out"))
    assert result["decision"] == "READY_FOR_HUMAN_REVIEW"
    log = json.loads((tmp_path / "out" / "run_log.json").read_text())
    assert log["failing_tests"] == {
        "tests/test_payment_service.py": ["test_transfer_should_fail_when_balance_cannot_cover_amount_plus_fee"]
    }
    roles = {d["file"]: d["role"] for d in log["context_details"]}
    assert roles["tests/test_payment_service.py"] == "failing test"
    assert log["test_selection"] == "graph"
    assert log["token_stats"]["saving_pct"] > 10


# ── (3) Reverse graph & test selection ───────────────────────────────────────

def test_project_graph_edges(demo_copy: Path):
    g = ProjectGraph(demo_copy)
    assert set(g.dependencies("app/banking/payment_service.py")) == {
        "app/banking/account_store.py", "app/banking/fee_calculator.py"}
    assert g.importers("app/banking/fee_calculator.py") == ["app/banking/payment_service.py"]
    assert "tests/test_payment_service.py" in g.importers("app/banking/fee_calculator.py", depth=2, include_tests=True)
    # Transitive test selection: fee_calculator <- payment_service <- test_payment_service
    assert g.tests_for("app/banking/fee_calculator.py") == ["tests/test_payment_service.py"]
    assert g.tests_for("app/inventory/order_service.py") == ["tests/test_inventory_order_flow.py"]
    assert all(not is_test_file(f) for f in g.source_files())


def test_caller_appears_in_context(demo_copy: Path, tmp_path: Path):
    import json

    run_pipeline(str(demo_copy), "app/banking/fee_calculator.py", "fee rounding",
                 output_dir=str(tmp_path / "out"))
    log = json.loads((tmp_path / "out" / "run_log.json").read_text())
    assert log["callers"] == ["app/banking/payment_service.py"]
    caller = next(d for d in log["context_details"] if d["role"] == "caller")
    assert caller["kept"] == ["PaymentService.transfer"]
    assert log["test_targets"] == ["tests/test_payment_service.py"]


def test_is_test_file():
    assert is_test_file("tests/test_x.py")
    assert is_test_file("pkg/foo_test.py")
    assert is_test_file("conftest.py")
    assert is_test_file("pkg/tests/helpers.py")
    assert not is_test_file("app/testing_utils.py")
