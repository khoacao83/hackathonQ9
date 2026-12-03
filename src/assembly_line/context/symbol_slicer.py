"""
AST symbol slicing: send the model only the code it needs.

  * dependency files -> only the functions/classes the target uses; inside a
    used class, full bodies only for methods the target calls (others become
    signatures + docstring), unrelated symbols are listed by name only.
  * caller files     -> only the functions/methods that reference the
    target's symbols.
  * test files       -> only the failing test functions (read-only).
  * large targets    -> focus symbols in full, the rest as signatures.

Every slice is copied verbatim from the source (original indentation and
text), so context lines the model quotes in its diff still match the file.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field

_DEF_TYPES = (ast.FunctionDef, ast.AsyncFunctionDef)


@dataclass
class Slice:
    text: str
    mode: str                      # full | sliced | skeleton | empty
    kept: list[str] = field(default_factory=list)
    omitted: list[str] = field(default_factory=list)


def _parse(source: str) -> ast.Module | None:
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError):
        return None


def _start(node: ast.AST) -> int:
    decorators = getattr(node, "decorator_list", None) or []
    return min([d.lineno for d in decorators] + [node.lineno])  # type: ignore[attr-defined]


def _segment(lines: list[str], start: int, end: int) -> str:
    return "\n".join(lines[start - 1:end])


def _docstring_node(node: ast.AST) -> ast.Expr | None:
    body = getattr(node, "body", None) or []
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], "value", None), ast.Constant) \
            and isinstance(body[0].value.value, str):
        return body[0]
    return None


def _signature(lines: list[str], node: ast.AST) -> str:
    """Header (+ docstring) of a def/class followed by `...`."""
    body0 = node.body[0]  # type: ignore[attr-defined]
    start = _start(node)
    if body0.lineno == node.lineno:  # type: ignore[attr-defined]  # one-liner
        return _segment(lines, start, node.end_lineno)  # type: ignore[attr-defined]
    parts = [_segment(lines, start, body0.lineno - 1)]
    doc = _docstring_node(node)
    if doc is not None:
        parts.append(_segment(lines, doc.lineno, doc.end_lineno))  # type: ignore[arg-type]
    parts.append(" " * body0.col_offset + "...")
    return "\n".join(parts)


def _full(lines: list[str], node: ast.AST) -> str:
    return _segment(lines, _start(node), node.end_lineno)  # type: ignore[attr-defined]


def _assigned_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
    for t in targets:
        for sub in ast.walk(t) if t is not None else ():
            if isinstance(sub, ast.Name):
                names.add(sub.id)
    return names


def collect_usage(source: str) -> tuple[set[str], set[str]]:
    """Names and attribute names referenced by `source`."""
    tree = _parse(source)
    names: set[str] = set()
    attrs: set[str] = set()
    if tree is None:
        return names, attrs
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            attrs.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.add(alias.name)
                if alias.asname:
                    names.add(alias.asname)
    return names, attrs


def exported_symbols(source: str) -> set[str]:
    """Top-level defs/classes plus public method names of classes."""
    tree = _parse(source)
    out: set[str] = set()
    if tree is None:
        return out
    for node in tree.body:
        if isinstance(node, (*_DEF_TYPES, ast.ClassDef)):
            out.add(node.name)
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, _DEF_TYPES) and not item.name.startswith("_"):
                    out.add(item.name)
    return out


def _references(node: ast.AST, symbols: set[str]) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id in symbols:
            return True
        if isinstance(sub, ast.Attribute) and sub.attr in symbols:
            return True
    return False


def _class_slice(lines: list[str], node: ast.ClassDef, keep_method) -> tuple[str, list[str]]:
    body0 = node.body[0]
    parts = [_segment(lines, _start(node), body0.lineno - 1)] if body0.lineno != node.lineno else []
    kept: list[str] = []
    for item in node.body:
        if isinstance(item, _DEF_TYPES):
            if keep_method(item):
                parts.append(_full(lines, item))
                kept.append(f"{node.name}.{item.name}")
            else:
                parts.append(_signature(lines, item))
        else:
            parts.append(_segment(lines, _start(item), item.end_lineno))  # type: ignore[arg-type]
    return "\n".join(parts), kept


def skeleton(source: str) -> Slice:
    """Signatures of every top-level symbol (used when nothing else applies)."""
    tree = _parse(source)
    if tree is None:
        return Slice(source, "full")
    lines = source.splitlines()
    parts: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            parts.append(_full(lines, node))
        elif isinstance(node, _DEF_TYPES):
            parts.append(_signature(lines, node))
        elif isinstance(node, ast.ClassDef):
            text, _ = _class_slice(lines, node, lambda item: False)
            parts.append(text)
    return Slice("\n".join(parts), "skeleton")


def slice_dependency(source: str, used_names: set[str], used_attrs: set[str]) -> Slice:
    tree = _parse(source)
    if tree is None:
        return Slice(source, "full")
    lines = source.splitlines()
    wanted = used_names | used_attrs
    parts: list[str] = []
    kept: list[str] = []
    omitted: list[str] = []

    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            parts.append(_full(lines, node))
        elif isinstance(node, _DEF_TYPES):
            if node.name in wanted:
                parts.append(_full(lines, node))
                kept.append(node.name)
            else:
                omitted.append(node.name)
        elif isinstance(node, ast.ClassDef):
            if node.name in wanted:
                text, methods = _class_slice(
                    lines, node,
                    lambda item: item.name in used_attrs or item.name in ("__init__", "__post_init__"),
                )
                parts.append(text)
                kept += [node.name] + methods
            else:
                omitted.append(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            if _assigned_names(node) & wanted:
                parts.append(_full(lines, node))

    if not kept:
        return skeleton(source)
    if omitted:
        parts.append(f"# (omitted unrelated symbols: {', '.join(omitted)})")
    return Slice("\n".join(parts), "sliced", kept, omitted)


def slice_callers(source: str, target_symbols: set[str]) -> Slice:
    tree = _parse(source)
    if tree is None or not target_symbols:
        return Slice("", "empty")
    lines = source.splitlines()
    imports: list[str] = []
    parts: list[str] = []
    kept: list[str] = []

    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(_full(lines, node))
        elif isinstance(node, _DEF_TYPES) and _references(node, target_symbols):
            parts.append(_full(lines, node))
            kept.append(node.name)
        elif isinstance(node, ast.ClassDef) and _references(node, target_symbols):
            methods = [m for m in node.body if isinstance(m, _DEF_TYPES) and _references(m, target_symbols)]
            header_end = node.body[0].lineno - 1
            block = [_segment(lines, _start(node), header_end)] if header_end >= node.lineno else []
            block += [_full(lines, m) for m in methods]
            parts.append("\n".join(block))
            kept += [f"{node.name}.{m.name}" for m in methods] or [node.name]

    if not parts:
        return Slice("", "empty")
    return Slice("\n".join(imports + parts), "sliced", kept)


def extract_functions(source: str, names: list[str]) -> Slice:
    """Extract functions by name; `Class::method` and `Class.method` are supported."""
    tree = _parse(source)
    if tree is None:
        return Slice("", "empty")
    lines = source.splitlines()
    wanted = {n.replace("::", ".").split("[")[0] for n in names}
    imports: list[str] = []
    parts: list[str] = []
    kept: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(_full(lines, node))
        elif isinstance(node, _DEF_TYPES) and node.name in wanted:
            parts.append(_full(lines, node))
            kept.append(node.name)
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, _DEF_TYPES) and f"{node.name}.{item.name}" in wanted:
                    parts.append(_full(lines, item))
                    kept.append(f"{node.name}.{item.name}")
    if not parts:
        return Slice("", "empty")
    return Slice("\n".join(imports + parts), "sliced", kept)


def enclosing_symbols(source: str, line_numbers: set[int]) -> set[str]:
    """Names of top-level defs/methods that contain any of `line_numbers`."""
    tree = _parse(source)
    found: set[str] = set()
    if tree is None:
        return found
    for node in tree.body:
        nodes = [node] + (list(node.body) if isinstance(node, ast.ClassDef) else [])
        for item in nodes:
            if isinstance(item, (*_DEF_TYPES, ast.ClassDef)):
                if any(_start(item) <= ln <= item.end_lineno for ln in line_numbers):  # type: ignore[operator]
                    found.add(item.name)
    return found


def slice_target(source: str, focus: set[str]) -> Slice:
    """Large target: focus symbols in full (with line markers), the rest as signatures."""
    tree = _parse(source)
    if tree is None or not focus:
        return Slice(source, "full")
    lines = source.splitlines()
    parts: list[str] = []
    kept: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.Assign, ast.AnnAssign)):
            parts.append(_full(lines, node))
        elif isinstance(node, _DEF_TYPES):
            if node.name in focus:
                parts.append(f"# --- lines {_start(node)}-{node.end_lineno} ---\n{_full(lines, node)}")
                kept.append(node.name)
            else:
                parts.append(_signature(lines, node))
        elif isinstance(node, ast.ClassDef):
            def keep(item, _focus=focus):
                return item.name in _focus or item.name == "__init__"
            if node.name in focus:
                parts.append(f"# --- lines {_start(node)}-{node.end_lineno} ---\n{_full(lines, node)}")
                kept.append(node.name)
            else:
                text, methods = _class_slice(lines, node, keep)
                parts.append(text)
                kept += methods
    if not kept:
        return Slice(source, "full")
    return Slice("\n".join(parts), "sliced", kept)
