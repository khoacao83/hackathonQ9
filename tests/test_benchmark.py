import argparse
import importlib.util
import sys
from pathlib import Path

from conftest import REPO_ROOT

_spec = importlib.util.spec_from_file_location("aic_benchmark", REPO_ROOT / "tools" / "benchmark.py")
bench = importlib.util.module_from_spec(_spec)
sys.modules["aic_benchmark"] = bench  # dataclasses resolve their module through sys.modules
_spec.loader.exec_module(bench)


def test_mutants_are_single_token_edits(tmp_path: Path):
    src = 'def f(a, b):\n    """Doc 1."""\n    if a < b and a > 0:\n        return a + 1\n    return not b\n'
    (tmp_path / "m.py").write_text(src)
    mutants = bench.generate_mutants(tmp_path, ["m.py"])
    ops = {m.operator for m in mutants}
    assert {"compare", "boolean", "arith", "constant", "not"} <= ops
    for m in mutants:
        mutated = bench._apply_mutant(src, m)
        assert mutated != src
        compile(mutated, "m.py", "exec")
        assert mutated.count("\n") == src.count("\n")
    assert all('"""Doc 1."""' in bench._apply_mutant(src, m) for m in mutants)


def test_benchmark_smoke(tmp_path: Path):
    args = argparse.Namespace(
        project=str(REPO_ROOT / "demo_project"), prepare_demo=True, max_mutants=4, seed=1,
        timeout=120, tune=True, pipeline=False, localize_in_pipeline=False, output=str(tmp_path),
    )
    result = bench.run(args)
    bench.write_outputs(result, tmp_path)
    s = result["summary"]
    assert s["mutants"] == 4 and s["killed"] + s["survived"] == 4
    assert set(s["localization"]) == {"retrieval", "sbfl", "name", "fused"}
    assert (tmp_path / "benchmark.md").read_text().startswith("# Fault Localisation Benchmark")
