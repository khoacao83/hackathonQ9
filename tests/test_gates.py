"""Static, coverage, regression and reproduction gates; multi-candidate selection; self-healing feedback."""
import json
import threading
from pathlib import Path

import pytest
import yaml

import assembly_line.orchestrator as orch
from assembly_line.gates.coverage_gate import added_lines, evaluate_coverage, executable_lines
from assembly_line.gates.static_gate import run_static_gate
from assembly_line.patch.patch_validator import count_changed_lines, validate_patch
from assembly_line.sandbox.test_runner import build_feedback, failing_test_ids

from conftest import REPO_ROOT

CALC = '''\
def add(a, b):
    return a - b


def sub(a, b):
    return a - b
'''

FIX_ADD = """\
--- a/app/calc.py
+++ b/app/calc.py
@@ -1,5 +1,5 @@
 def add(a, b):
-    return a - b
+    return a + b


 def sub(a, b):
"""

# Fixes add but also "fixes" sub, which breaks tests/test_sub.py.
BREAKS_SUB = """\
--- a/app/calc.py
+++ b/app/calc.py
@@ -1,6 +1,6 @@
 def add(a, b):
-    return a - b
+    return a + b


 def sub(a, b):
-    return a - b
+    return a + b
"""

# Passes the tests too, but with an extra unused helper the tests never execute.
FIX_ADD_WITH_DEAD_CODE = """\
--- a/app/calc.py
+++ b/app/calc.py
@@ -1,5 +1,9 @@
 def add(a, b):
-    return a - b
+    return a + b
+
+
+def unused(x):
+    return x * 42


 def sub(a, b):
"""

SYNTAX_ERROR = """\
--- a/app/calc.py
+++ b/app/calc.py
@@ -1,5 +1,5 @@
 def add(a, b):
-    return a - b
+    return a + (b


 def sub(a, b):
"""


@pytest.fixture
def calc_project(tmp_path: Path) -> Path:
    root = tmp_path / "calc"
    (root / "app").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "conftest.py").write_text("")
    (root / "app" / "__init__.py").write_text("")
    (root / "app" / "calc.py").write_text(CALC)
    (root / "tests" / "test_add.py").write_text(
        "from app.calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    )
    (root / "tests" / "test_sub.py").write_text(
        "from app.calc import sub\n\n\ndef test_sub():\n    assert sub(5, 3) == 2\n"
    )
    return root


def _scripted_backend(monkeypatch, patches_by_attempt, calls=None):
    """Backend returning patches_by_attempt[attempt-1]; records kwargs of every call."""
    calls = calls if calls is not None else []

    def generate_patch(**kwargs):
        calls.append(kwargs)
        return patches_by_attempt[min(kwargs["attempt"], len(patches_by_attempt)) - 1]

    monkeypatch.setattr(orch, "select_backend", lambda: ("scripted", generate_patch))
    return calls


def _policy(tmp_path: Path, monkeypatch, **overrides) -> None:
    policy = yaml.safe_load((REPO_ROOT / "configs" / "policy.yaml").read_text(encoding="utf-8"))
    for dotted, value in overrides.items():
        section, key = dotted.split("__")
        policy.setdefault(section, {})[key] = value
    path = tmp_path / "policy.yaml"
    path.write_text(yaml.safe_dump(policy))
    monkeypatch.setenv("POLICY_FILE", str(path))


def _log(out: Path) -> dict:
    return json.loads((out / "run_log.json").read_text())


# ── unit level ───────────────────────────────────────────────────────────────

def test_added_lines_tracks_new_file_numbers():
    assert added_lines(FIX_ADD_WITH_DEAD_CODE) == {"app/calc.py": {2, 3, 4, 5, 6}}
    assert added_lines(FIX_ADD) == {"app/calc.py": {2}}


def test_executable_lines_skip_blank_and_comment_lines():
    src = "def f(x):\n    # comment\n\n    return x\n"
    lines = executable_lines(src)
    assert 4 in lines and 2 not in lines and 3 not in lines


def test_coverage_flags_unexecuted_added_lines(tmp_path: Path):
    (tmp_path / "app").mkdir()
    patched = CALC.replace("return a - b", "return a + b", 1) + "\n\ndef unused(x):\n    return x * 42\n"
    (tmp_path / "app" / "calc.py").write_text(patched)
    trace = tmp_path / "trace.json"
    trace.write_text(json.dumps({"tests": {"t::a": {"failed": False, "lines": {"app/calc.py": [1, 2]}}}}))
    patch = FIX_ADD_WITH_DEAD_CODE
    warn = evaluate_coverage(patch, str(tmp_path), str(trace), minimum=1.0, mode="warn")
    assert warn.status == "WARN" and warn.covered < warn.changed
    assert evaluate_coverage(patch, str(tmp_path), str(trace), minimum=1.0, mode="enforce").status == "FAIL"
    assert evaluate_coverage(patch, str(tmp_path), None).status == "SKIPPED"


def test_static_gate_catches_syntax_error(tmp_path: Path):
    (tmp_path / "a.py").write_text("def f(:\n    pass\n")
    res = run_static_gate(str(tmp_path), str(tmp_path), ["a.py"], {})
    assert not res.passed and "SyntaxError" in res.problems[0]


def test_patch_size_limits(calc_project: Path):
    policy = {"patch": {"max_changed_lines": 1}}
    ok, reason, _ = validate_patch(BREAKS_SUB, str(calc_project), ["app/calc.py"], policy)
    assert count_changed_lines(BREAKS_SUB) == 4
    assert not ok and "max_changed_lines" in reason
    ok, reason, _ = validate_patch(BREAKS_SUB, str(calc_project), ["app/calc.py"], {"patch": {"max_files": 1}})
    assert ok, reason


def test_feedback_contains_failure_details_without_addresses():
    output = (
        "tests/test_x.py::test_a FAILED\n"
        "=================================== FAILURES ===================================\n"
        "____ test_a ____\n"
        "tests/test_x.py:3: in test_a\n"
        "    assert f() == 1\n"
        "E   assert 2 == 1\n"
        "E    +  where 2 = <function f at 0x7f00deadbeef>()\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/test_x.py::test_a - assert 2 == 1\n"
    )
    fb = build_feedback(output)
    assert "DETAILS" in fb and "tests/test_x.py:3" in fb and "0x7f00" not in fb
    assert failing_test_ids(output, "/nowhere") == {"tests/test_x.py::test_a"}


# ── pipeline level ───────────────────────────────────────────────────────────

def test_regression_gate_rejects_patch_that_breaks_other_tests(calc_project, tmp_path, monkeypatch):
    calls = _scripted_backend(monkeypatch, [BREAKS_SUB, FIX_ADD])
    out = tmp_path / "out"
    result = orch.run_pipeline(str(calc_project), "app/calc.py", "fix add", output_dir=str(out),
                               test_targets=["tests/test_add.py"])
    assert result["decision"] == "READY_FOR_HUMAN_REVIEW"
    log = _log(out)
    first, second = log["attempt_history"]
    assert first["status"] == "REGRESSION_FAILED"
    assert first["regression"]["new_failures"] == ["tests/test_sub.py::test_sub"]
    assert second["status"] == "PASSED"
    # Self-healing sees its own failed patch and why it failed.
    assert calls[1]["previous_patch"] == BREAKS_SUB
    assert "previously passing" in calls[1]["error_feedback"] or "breaks other tests" in calls[1]["error_feedback"]
    assert log["gates"]["regression"].startswith("PASS")
    assert "## Regression Check" in (out / "evidence_report.md").read_text()


def test_static_gate_stops_syntax_errors_before_tests(calc_project, tmp_path, monkeypatch):
    _scripted_backend(monkeypatch, [SYNTAX_ERROR, FIX_ADD])
    out = tmp_path / "out"
    result = orch.run_pipeline(str(calc_project), "app/calc.py", "fix add", output_dir=str(out),
                               test_targets=["tests/test_add.py"])
    assert result["decision"] == "READY_FOR_HUMAN_REVIEW"
    first = _log(out)["attempt_history"][0]
    assert first["status"] == "STATIC_FAILED" and first["test_status"] == "SKIPPED"


def test_coverage_enforce_rejects_untested_changes(calc_project, tmp_path, monkeypatch):
    _policy(tmp_path, monkeypatch, coverage__mode="enforce", pipeline__max_attempts=2)
    _scripted_backend(monkeypatch, [FIX_ADD_WITH_DEAD_CODE, FIX_ADD])
    out = tmp_path / "out"
    result = orch.run_pipeline(str(calc_project), "app/calc.py", "fix add", output_dir=str(out),
                               test_targets=["tests/test_add.py"])
    assert result["decision"] == "READY_FOR_HUMAN_REVIEW"
    log = _log(out)
    assert log["attempt_history"][0]["status"] == "COVERAGE_FAILED"
    assert log["coverage"]["status"] == "PASS"


def test_multiple_candidates_smallest_passing_wins(calc_project, tmp_path, monkeypatch):
    monkeypatch.setenv("NUM_CANDIDATES", "3")
    pool = [FIX_ADD_WITH_DEAD_CODE, FIX_ADD, SYNTAX_ERROR]
    lock = threading.Lock()

    def generate_patch(**_kwargs):
        with lock:
            return pool.pop()

    monkeypatch.setattr(orch, "select_backend", lambda: ("scripted", generate_patch))
    out = tmp_path / "out"
    result = orch.run_pipeline(str(calc_project), "app/calc.py", "fix add", output_dir=str(out),
                               test_targets=["tests/test_add.py"])
    assert result["decision"] == "READY_FOR_HUMAN_REVIEW" and result["attempts"] == 1
    assert (out / "patch.diff").read_text() == FIX_ADD
    statuses = sorted(c["status"] for c in _log(out)["attempt_history"][0]["candidates"])
    assert statuses == ["PASSED", "PASSED", "STATIC_FAILED"]


REPRO_TEST = "from app.calc import add\n\n\ndef test_add_reproduces_bug():\n    assert add(2, 3) == 5\n"


def _calc_without_add_test(calc_project: Path) -> Path:
    (calc_project / "tests" / "test_add.py").unlink()
    return calc_project


def test_reproduction_test_generated_when_baseline_passes(calc_project, tmp_path, monkeypatch):
    root = _calc_without_add_test(calc_project)
    monkeypatch.setenv("REPRODUCTION_MODE", "generate")
    _scripted_backend(monkeypatch, [FIX_ADD])
    monkeypatch.setattr(orch, "select_test_generator", lambda _name: lambda **_kw: REPRO_TEST)
    out = tmp_path / "out"
    result = orch.run_pipeline(str(root), "app/calc.py", "add returns the difference", output_dir=str(out))
    assert result["decision"] == "READY_FOR_HUMAN_REVIEW"
    log = _log(out)
    assert log["gates"]["reproduction"].startswith("PASS")
    assert orch.REPRO_TEST_PATH in log["test_targets"]
    assert not (root / orch.REPRO_TEST_PATH).exists()  # sandbox only
    assert "## Reproduction Test" in (out / "evidence_report.md").read_text()


def test_require_mode_stops_when_bug_not_reproduced(calc_project, tmp_path, monkeypatch):
    root = _calc_without_add_test(calc_project)
    monkeypatch.setenv("REPRODUCTION_MODE", "require")
    calls = _scripted_backend(monkeypatch, [FIX_ADD])
    passing_test = "def test_nothing():\n    assert True\n"
    monkeypatch.setattr(orch, "select_test_generator", lambda _name: lambda **_kw: passing_test)
    out = tmp_path / "out"
    result = orch.run_pipeline(str(root), "app/calc.py", "add returns the difference", output_dir=str(out))
    assert result["decision"] == "NEED_DEVELOPER_REVIEW"
    assert "not reproduced" in result["failure_reason"]
    assert calls == []  # never reached patch generation
    assert _log(out)["gates"]["reproduction"].startswith("FAIL")


def test_warn_mode_flags_passing_baseline(calc_project, tmp_path, monkeypatch):
    root = _calc_without_add_test(calc_project)
    _scripted_backend(monkeypatch, [FIX_ADD])
    out = tmp_path / "out"
    orch.run_pipeline(str(root), "app/calc.py", "add returns the difference", output_dir=str(out))
    assert _log(out)["gates"]["reproduction"].startswith("WARN")
