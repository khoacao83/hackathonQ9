"""(4) SBFL and (5) BM25 + vector retrieval with RRF fusion."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from assembly_line.localize.locate import fuse, locate, tie_aware_ranks
from assembly_line.localize.sbfl import ochiai, run_sbfl
from assembly_line.orchestrator import run_pipeline
from assembly_line.retrieval.chunker import chunk_project, chunk_source
from assembly_line.retrieval.search import BM25, HashingEmbedder, HybridSearcher, rrf, stem, tokenize

from conftest import REPO_ROOT

BANKING_TASK = "Fix payment transfer when balance cannot cover amount plus fee"


# ── Retrieval ────────────────────────────────────────────────────────────────

def test_tokenize_splits_identifiers_and_stems():
    toks = tokenize("def getUserBalance(self): return total_amount_reserved")
    assert "user" in toks and "balanc" in toks and "amount" in toks
    assert "self" not in toks and "return" not in toks
    assert stem("reservation") == stem("reserved") == "reserv"


def test_bm25_prefers_matching_doc():
    bm = BM25([tokenize("transfer balance fee"), tokenize("inventory stock")])
    s = bm.scores(tokenize("balance fee"))
    assert s[0] > s[1] == 0


def test_hashing_embedder_is_similarity_aware():
    emb = HashingEmbedder()
    a, b, c = emb.embed(["reserve stock", "reserved stocks", "transfer money"])
    assert emb.similarity(a, b) > emb.similarity(a, c)
    assert abs(emb.similarity(a, a) - 1.0) < 1e-9


def test_rrf_and_tie_aware_ranks():
    scores = rrf([["a", "b"], ["b", "a"]])
    assert scores["a"] == scores["b"]
    assert tie_aware_ranks([("x", 1.0), ("y", 0.5), ("z", 0.5), ("w", 0.1)]) == {"x": 1, "y": 2, "z": 2, "w": 4}
    fused = fuse({"r1": {"a": 1, "b": 2}, "r2": {"b": 1}})
    assert fused[0].path == "b"


def test_chunker_splits_methods_and_handles_syntax_errors():
    chunks = chunk_source("m.py", "X = 1\n\nclass A:\n    y = 2\n    def f(self):\n        return 1\n\ndef g():\n    pass\n")
    names = {c.name: c.kind for c in chunks}
    assert names == {"A.f": "method", "A": "class", "g": "function", "<module>": "module"}
    broken = chunk_source("b.py", "def (:\n")
    assert len(broken) == 1 and broken[0].kind == "module"


@pytest.mark.parametrize(
    "query,expected",
    [
        (BANKING_TASK, "app/banking/payment_service.py"),
        ("Fix inventory reservation, release and commit bugs", "app/inventory/reservation_service.py"),
        ("release reserved stock", "app/inventory/reservation_service.py"),
    ],
)
def test_hybrid_search_top1_on_demo(query, expected):
    searcher = HybridSearcher(chunk_project(REPO_ROOT / "demo_project"))
    assert searcher.rank_files(query)[0].path == expected


def test_search_excludes_tests_by_default():
    chunks = chunk_project(REPO_ROOT / "demo_project")
    assert all(not c.path.startswith("tests/") for c in chunks)


# ── SBFL ─────────────────────────────────────────────────────────────────────

def test_ochiai_formula(tmp_path: Path):
    (tmp_path / "m.py").write_text("def f():\n    a = 1\n    return a\n")
    spectra = {"tests": {
        "t1": {"failed": True, "lines": {"m.py": [2, 3]}},
        "t2": {"failed": False, "lines": {"m.py": [2]}},
    }}
    r = ochiai(spectra, str(tmp_path))
    scores = {(p, ln): s for p, ln, s in r.lines}
    assert scores[("m.py", 3)] == 1.0
    assert scores[("m.py", 2)] == pytest.approx(0.7071, abs=1e-4)
    assert r.functions[0][:2] == ("m.py", "f")


def test_ochiai_no_failures(tmp_path: Path):
    r = ochiai({"tests": {"t": {"failed": False, "lines": {}}}}, str(tmp_path))
    assert r.ran and r.files == []


def test_run_sbfl_on_demo(demo_copy: Path):
    r = run_sbfl(str(demo_copy), ["tests/test_payment_service.py"])
    assert r.ran, r.error
    assert len(r.failing_tests) == 1 and r.passing_tests == 2
    files = dict(r.files)
    assert set(files) == {"app/banking/payment_service.py", "app/banking/account_store.py",
                          "app/banking/fee_calculator.py"}
    # Test files are never traced.
    assert not any(f.startswith("tests/") for f in files)


def test_run_sbfl_reports_errors(tmp_path: Path):
    r = run_sbfl(str(tmp_path / "missing"))
    assert not r.ran and r.error


# ── Fusion ───────────────────────────────────────────────────────────────────

def test_locate_fuses_signals_banking(demo_copy: Path):
    """SBFL alone over-ranks fee_calculator; fusion picks the real culprit."""
    result = locate(str(demo_copy), query=BANKING_TASK, test_targets=["tests/test_payment_service.py"])
    assert result.sbfl.files[0][0] == "app/banking/fee_calculator.py"
    assert result.top == "app/banking/payment_service.py"
    signals = result.candidates[0].signals
    assert "retrieval_rank" in signals and "sbfl_rank" in signals


def test_locate_with_name_heuristic(demo_copy: Path):
    result = locate(str(demo_copy), query="assert result status declined", use_sbfl=False,
                    failing_test_files=["tests/test_payment_service.py"])
    assert result.top == "app/banking/payment_service.py"


def test_pipeline_without_file_locates_target(demo_copy: Path, tmp_path: Path):
    result = run_pipeline(str(demo_copy), "", BANKING_TASK, output_dir=str(tmp_path / "out"),
                          test_targets=["tests/test_payment_service.py"])
    assert result["target_file"] == "app/banking/payment_service.py"
    assert result["decision"] == "READY_FOR_HUMAN_REVIEW"
    log = json.loads((tmp_path / "out" / "run_log.json").read_text())
    assert log["localization"]["top"] == "app/banking/payment_service.py"
    assert "## Fault Localization" in (tmp_path / "out" / "evidence_report.md").read_text()


def test_localize_cli(demo_copy: Path):
    env = {"PYTHONPATH": str(REPO_ROOT / "src")}
    import os
    out = subprocess.run(
        [sys.executable, "-m", "assembly_line.localize", "--project", str(demo_copy),
         "--query", "release reserved stock", "--no-sbfl", "--json"],
        capture_output=True, text=True, env={**os.environ, **env},
    )
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["top"] == "app/inventory/reservation_service.py"
