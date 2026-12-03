"""
Fault localisation: "which file should be fixed?"

Fuses independent rankers with Reciprocal Rank Fusion (tie-aware ranks):
  * retrieval  hybrid BM25 + vector search over AST chunks, query = task/error text
  * sbfl       Ochiai suspiciousness from per-test line spectra (when tests fail)
  * name       test-file name / import heuristic (when failing test files are known)

No single signal is trusted alone: SBFL ties or over-ranks helpers on small
suites, retrieval depends on wording, name matching depends on conventions.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from assembly_line.graph.project_graph import ProjectGraph, is_test_file
from assembly_line.localize.sbfl import SBFLResult, run_sbfl
from assembly_line.retrieval.chunker import chunk_project
from assembly_line.retrieval.search import HybridSearcher

RRF_K = 60
# Weighted RRF. An exact test-name -> module match is a high-precision signal
# when present, so it outranks a tie between the noisier rankers.
DEFAULT_WEIGHTS = {"retrieval": 1.0, "sbfl": 1.0, "name": 1.5}


@dataclass
class Candidate:
    path: str
    score: float
    signals: dict = field(default_factory=dict)


@dataclass
class Localization:
    candidates: list[Candidate]
    sbfl: SBFLResult | None = None
    query: str = ""
    rankers: dict[str, dict[str, int]] = field(default_factory=dict)   # per-signal ranks before fusion

    @property
    def top(self) -> str | None:
        return self.candidates[0].path if self.candidates else None

    def to_dict(self, limit: int = 5) -> dict:
        return {
            "query": self.query,
            "top": self.top,
            "candidates": [
                {"path": c.path, "score": round(c.score, 5), **c.signals} for c in self.candidates[:limit]
            ],
            "sbfl": None if self.sbfl is None else {
                "ran": self.sbfl.ran,
                "error": self.sbfl.error,
                "failing_tests": self.sbfl.failing_tests,
                "top_functions": [
                    {"file": f, "symbol": s, "score": sc} for f, s, sc in self.sbfl.functions[:5]
                ],
            },
        }


def tie_aware_ranks(scored: list[tuple[str, float]]) -> dict[str, int]:
    """Competition ranking: equal scores share a rank (1, 2, 2, 4)."""
    ranks: dict[str, int] = {}
    ordered = sorted(scored, key=lambda kv: -kv[1])
    prev, prev_rank = None, 0
    for idx, (item, score) in enumerate(ordered, start=1):
        rank = prev_rank if score == prev else idx
        ranks[item] = rank
        prev, prev_rank = score, rank
    return ranks


def fuse(rankers: dict[str, dict[str, int]], weights: dict[str, float] | None = None) -> list[Candidate]:
    weights = weights or DEFAULT_WEIGHTS
    total: dict[str, float] = {}
    signals: dict[str, dict] = {}
    for name, ranks in rankers.items():
        w = weights.get(name, 1.0)
        for item, rank in ranks.items():
            total[item] = total.get(item, 0.0) + w / (RRF_K + rank)
            signals.setdefault(item, {})[f"{name}_rank"] = rank
    out = [Candidate(p, s, signals[p]) for p, s in total.items()]
    out.sort(key=lambda c: (-c.score, c.path))
    return out


def name_heuristic_ranks(graph: ProjectGraph, test_files: list[str]) -> dict[str, int]:
    """test_payment_service.py -> payment_service.py first, then modules the test imports."""
    scored: dict[str, float] = {}
    sources = graph.source_files()
    for test in test_files:
        stem = PurePosixPath(test).stem
        hint = stem[5:] if stem.startswith("test_") else stem.removesuffix("_test")
        for src in sources:
            src_stem = PurePosixPath(src).stem
            if src_stem == hint:
                scored[src] = max(scored.get(src, 0), 3.0)
            elif src_stem in hint or hint in src_stem:
                scored[src] = max(scored.get(src, 0), 2.0)
        for dep in graph.dependencies(test, depth=1):
            if not is_test_file(dep):
                scored[dep] = max(scored.get(dep, 0), 1.0)
    return tie_aware_ranks(list(scored.items()))


def locate(
    project_root: str,
    query: str = "",
    use_sbfl: bool = True,
    test_targets: list[str] | None = None,
    failing_tests: set[str] | None = None,
    failing_test_files: list[str] | None = None,
    sbfl_result: SBFLResult | None = None,
    graph: ProjectGraph | None = None,
    searcher: HybridSearcher | None = None,
) -> Localization:
    root = str(Path(project_root).resolve())
    graph = graph or ProjectGraph(root)
    sources = set(graph.source_files())
    rankers: dict[str, dict[str, int]] = {}

    if query.strip():
        searcher = searcher or HybridSearcher(chunk_project(root))
        hits = [(h.path, h.score) for h in searcher.rank_files(query, top_k=20) if h.path in sources]
        if hits:
            rankers["retrieval"] = tie_aware_ranks(hits)

    sbfl = sbfl_result
    if sbfl is None and use_sbfl:
        sbfl = run_sbfl(root, test_targets, failing_subset=failing_tests)
    if sbfl is not None and sbfl.ran and sbfl.files:
        rankers["sbfl"] = tie_aware_ranks([(f, s) for f, s in sbfl.files if f in sources and s > 0])

    if failing_test_files:
        name_ranks = name_heuristic_ranks(graph, failing_test_files)
        if name_ranks:
            rankers["name"] = name_ranks

    return Localization(fuse(rankers), sbfl, query, rankers)
