"""
Split source files into retrieval units along AST boundaries:
one chunk per top-level function, one per method, one per class header
(name + docstring + class attributes) and one for module-level code.
"""
from __future__ import annotations

import ast
from dataclasses import astuple, dataclass
from pathlib import Path

from assembly_line.cache import FileCache, file_stamp
from assembly_line.graph.project_graph import is_test_file, list_python_files

_DEF_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass(frozen=True)
class Chunk:
    path: str          # project-relative POSIX path
    name: str          # qualified symbol name, or "<module>"
    kind: str          # function | method | class | module
    start: int
    end: int
    text: str

    @property
    def id(self) -> str:
        return f"{self.path}::{self.name}"


def _start(node: ast.AST) -> int:
    decorators = getattr(node, "decorator_list", None) or []
    return min([d.lineno for d in decorators] + [node.lineno])  # type: ignore[attr-defined]


def chunk_source(path: str, source: str) -> list[Chunk]:
    lines = source.splitlines()

    def seg(a: int, b: int) -> str:
        return "\n".join(lines[a - 1:b])

    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return [Chunk(path, "<module>", "module", 1, max(1, len(lines)), source)] if source.strip() else []

    chunks: list[Chunk] = []
    module_lines: list[str] = []
    for node in tree.body:
        if isinstance(node, _DEF_TYPES):
            chunks.append(Chunk(path, node.name, "function", _start(node), node.end_lineno or node.lineno,
                                seg(_start(node), node.end_lineno or node.lineno)))
        elif isinstance(node, ast.ClassDef):
            header: list[str] = [seg(_start(node), node.lineno)]
            for item in node.body:
                if isinstance(item, _DEF_TYPES):
                    end = item.end_lineno or item.lineno
                    chunks.append(Chunk(path, f"{node.name}.{item.name}", "method", _start(item), end,
                                        f"class {node.name}:\n" + seg(_start(item), end)))
                else:
                    header.append(seg(item.lineno, item.end_lineno or item.lineno))
            chunks.append(Chunk(path, node.name, "class", _start(node), node.end_lineno or node.lineno,
                                "\n".join(header)))
        else:
            module_lines.append(seg(node.lineno, node.end_lineno or node.lineno))
    module_text = "\n".join(module_lines).strip()
    if module_text:
        chunks.append(Chunk(path, "<module>", "module", 1, len(lines), module_text))
    return chunks


def chunk_project(project_root: str | Path, include_tests: bool = False) -> list[Chunk]:
    root = Path(project_root).resolve()
    files = list_python_files(root)
    cache = FileCache("chunks", root)
    chunks: list[Chunk] = []
    for rel in files:
        if not include_tests and is_test_file(rel):
            continue
        stamp = file_stamp(root / rel)
        cached = cache.get(rel, stamp)
        if cached is not None:
            chunks.extend(Chunk(*row) for row in cached)
            continue
        try:
            source = (root / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        file_chunks = chunk_source(rel, source)
        cache.put(rel, stamp, [astuple(c) for c in file_chunks])
        chunks.extend(file_chunks)
    cache.prune(set(files))
    cache.save()
    return chunks
