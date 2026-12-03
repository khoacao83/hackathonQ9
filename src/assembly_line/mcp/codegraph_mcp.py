"""
Code Graph MCP — mock adapter
Maps MCP tool calls to import scanner, context builder, and token meter.

Tools: scan_imports, get_related_files, build_context, estimate_tokens,
       find_callers, search_code, localize_fault

Interface:
    {"tool": "get_related_files", "input": {"project_root": "demo_project", "target_file": "app/banking/payment_service.py", "max_depth": 2}}
    {"tool": "build_context",     "input": {"project_root": "...", "target_file": "...", "related_files": [...]}}
    {"tool": "estimate_tokens",   "input": {"text": "..."}}
"""
from assembly_line.graph.import_scanner import scan_related_files
from assembly_line.context.context_builder import build_context as _build_context
from assembly_line.context.token_meter import estimate_tokens as _estimate_tokens, token_saving_percent


def scan_imports(project_root: str, target_file: str, max_depth: int = 1) -> dict:
    related = scan_related_files(project_root, target_file, max_depth=max_depth)
    return {"ok": True, "related_files": related}


def get_related_files(project_root: str, target_file: str, max_depth: int = 1) -> dict:
    related = scan_related_files(project_root, target_file, max_depth=max_depth)
    return {"ok": True, "related_files": related}


def build_context(project_root: str, target_file: str, related_files: list[str]) -> dict:
    ctx = _build_context(project_root, target_file, related_files)
    raw_tokens = _estimate_tokens(ctx["raw_context"])
    opt_tokens = _estimate_tokens(ctx["optimized_context"])
    saving = token_saving_percent(ctx["raw_context"], ctx["optimized_context"])
    return {
        "ok": True,
        "raw_context": ctx["raw_context"],
        "optimized_context": ctx["optimized_context"],
        "files_included": ctx["files_included"],
        "raw_tokens": raw_tokens,
        "optimized_tokens": opt_tokens,
        "saved_percent": saving,
    }


def estimate_tokens(text: str) -> dict:
    return {"ok": True, "tokens": _estimate_tokens(text)}


def find_callers(project_root: str, target_file: str, depth: int = 1) -> dict:
    from assembly_line.graph.project_graph import ProjectGraph

    graph = ProjectGraph(project_root)
    return {
        "ok": True,
        "callers": graph.importers(target_file, depth=depth),
        "tests": graph.tests_for(target_file),
    }


def search_code(project_root: str, query: str, top_k: int = 5) -> dict:
    from assembly_line.retrieval.chunker import chunk_project
    from assembly_line.retrieval.search import HybridSearcher

    searcher = HybridSearcher(chunk_project(project_root))
    hits = searcher.search(query, top_k=top_k)
    return {
        "ok": True,
        "embedder": searcher.embedder.name,
        "hits": [
            {"path": h.chunk.path, "symbol": h.chunk.name, "lines": [h.chunk.start, h.chunk.end],
             "score": h.score, **h.signals}
            for h in hits
        ],
    }


def localize_fault(project_root: str, query: str = "", use_sbfl: bool = True,
                   test_targets: list[str] | None = None) -> dict:
    from assembly_line.localize.locate import locate

    result = locate(project_root, query=query, use_sbfl=use_sbfl, test_targets=test_targets)
    return {"ok": True, **result.to_dict()}


def call(tool: str, input: dict) -> dict:
    """Unified MCP call dispatcher."""
    dispatch = {
        "scan_imports": lambda i: scan_imports(i["project_root"], i["target_file"], i.get("max_depth", 1)),
        "get_related_files": lambda i: get_related_files(i["project_root"], i["target_file"], i.get("max_depth", 1)),
        "build_context": lambda i: build_context(i["project_root"], i["target_file"], i.get("related_files", [])),
        "estimate_tokens": lambda i: estimate_tokens(i["text"]),
        "find_callers": lambda i: find_callers(i["project_root"], i["target_file"], i.get("depth", 1)),
        "search_code": lambda i: search_code(i["project_root"], i["query"], i.get("top_k", 5)),
        "localize_fault": lambda i: localize_fault(
            i["project_root"], i.get("query", ""), i.get("use_sbfl", True), i.get("test_targets")
        ),
    }
    if tool not in dispatch:
        return {"ok": False, "error": f"Unknown tool: {tool}"}
    return dispatch[tool](input)
