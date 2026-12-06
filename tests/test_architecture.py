"""Architecture rules for ``src/cairn``, checked on the parsed source.

Each test holds one rule that a refactor settled, so the drift it removed fails the
gate when it returns. An allowlist names each known exception with its reason. The
lists only shrink: a test also fails when an entry no longer applies, so a repaired
exception cannot stay listed.
"""

from __future__ import annotations

import ast
import unittest
from collections import defaultdict
from collections.abc import Iterator
from functools import cache
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src"


@cache
def _modules() -> dict[str, ast.Module]:
    """Dotted module name to parsed source, for every module of the package."""
    modules = {}
    for path in sorted((_SRC / "cairn").rglob("*.py")):
        parts = list(path.relative_to(_SRC).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        modules[".".join(parts)] = ast.parse(path.read_text(encoding="utf-8"))
    return modules


def _functions(tree: ast.AST, prefix: str = "") -> Iterator[tuple[str, ast.FunctionDef]]:
    """``(qualified name, node)`` of every function, method and nested function."""
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            name = f"{prefix}{node.name}"
            if not isinstance(node, ast.ClassDef):
                yield name, node  # type: ignore[misc]
            yield from _functions(node, f"{name}.")
        else:
            yield from _functions(node, prefix)


# ---------------------------------------------------------------------------
# One body, one function
# ---------------------------------------------------------------------------

# Bodies with fewer AST nodes than this are one-line accessors (``return self.x``,
# ``return None``) that repeat without being a copy. The count does not depend on the
# Python version, which the length of ``ast.dump`` does.
_MIN_BODY_NODES = 10

# Functions that share a body on purpose: the set of "module:qualified name", and why.
_SAME_BODY_ALLOWED: dict[frozenset[str], str] = {
    frozenset(
        {
            "cairn.claude_memory:MemoryImportError.__init__",
            "cairn.config:ConfigError.__init__",
            "cairn.invoke:UsageError.__init__",
            "cairn.routine_plan:RoutineError.__init__",
        }
    ): "four exception types that carry a registry code; each has its own default code",
    frozenset(
        {"cairn.sync:_run.record", "cairn.sync:_run_embed_command.record"}
    ): "each run collects the names of its failed steps in a closure over its own list",
    frozenset(
        {"cairn.harnesses.claude:Claude.decode", "cairn.harnesses.codex:Codex.decode"}
    ): "each host adapter decodes its SessionEnd payload with the shared decode_event",
    frozenset(
        {"cairn.decisions:today", "cairn.routine_plan:utc_today"}
    ): "known copy, not yet merged",
    frozenset(
        {
            "cairn.harnesses.antigravity:_clip",
            "cairn.harnesses.claude:_clip",
            "cairn.harnesses.codex:_clip",
            "cairn.invoke:_clip",
        }
    ): "known copy, not yet merged",
    frozenset(
        {"cairn.exchange:now_iso", "cairn.routine_state:now_iso"}
    ): "known copy, not yet merged",
    frozenset(
        {"cairn.instructions:_now", "cairn.qmd:_now_iso", "cairn.sources.guards:_now"}
    ): "known copy, not yet merged",
    frozenset({"cairn.routine_run:_as_text", "cairn.sync:_as_text"}): "known copy, not yet merged",
    frozenset({"cairn.frames:read_text", "cairn.verify:_read"}): "known copy, not yet merged",
    frozenset(
        {
            "cairn.registry:Source.session_types",
            "cairn.sources.base:ConversationSource.session_types",
        }
    ): "known copy, not yet merged",
}


def _body(node: ast.FunctionDef) -> list[ast.stmt]:
    body = node.body
    first = body[0]
    if (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    ):
        body = body[1:]  # a docstring does not make two bodies differ
    return body


def _same_body_groups() -> set[frozenset[str]]:
    by_body: dict[str, set[str]] = defaultdict(set)
    for module, tree in _modules().items():
        for name, node in _functions(tree):
            body = _body(node)
            if sum(1 for statement in body for _ in ast.walk(statement)) >= _MIN_BODY_NODES:
                dump = "".join(ast.dump(statement) for statement in body)
                by_body[dump].add(f"{module}:{name}")
    return {frozenset(names) for names in by_body.values() if len(names) > 1}


class TestOneBodyOneFunction(unittest.TestCase):
    def test_no_function_body_is_written_twice(self):
        """Two functions with the same statements are one function written twice."""
        unexpected = _same_body_groups() - set(_SAME_BODY_ALLOWED)
        self.assertFalse(
            unexpected,
            "the same function body is written in more than one place; keep one "
            "definition in the module that owns the concept and import it:\n"
            + "\n".join(
                "  " + ", ".join(sorted(group)) for group in sorted(unexpected, key=sorted)
            ),
        )

    def test_same_body_allowlist_has_no_stale_entry(self):
        stale = set(_SAME_BODY_ALLOWED) - _same_body_groups()
        self.assertFalse(
            stale,
            "remove these entries from _SAME_BODY_ALLOWED, the copies are gone:\n"
            + "\n".join("  " + ", ".join(sorted(group)) for group in sorted(stale, key=sorted)),
        )


# ---------------------------------------------------------------------------
# No import cycle
# ---------------------------------------------------------------------------

# An import inside a function counts: it hides a cycle from the interpreter, not from
# the reader, and the two modules still cannot be understood or changed apart. An
# import under ``if TYPE_CHECKING:`` does not count, because it never runs.
# Each entry is one group of modules that import each other, and why it stays.
_CYCLES_ALLOWED: dict[frozenset[str], str] = {
    frozenset(
        {"cairn", "cairn.cli", "cairn.export_receipt"}
    ): "the package root re-exports cli, and export_receipt reads __version__ from the root",
    frozenset(
        {
            "cairn.config",
            "cairn.harnesses",
            "cairn.harnesses.antigravity",
            "cairn.harnesses.claude",
            "cairn.harnesses.codex",
        }
    ): "config checks a profile's extra_args with the adapter's rules; get_harness "
    "imports the adapters that import the package's event types",
    frozenset({"cairn.claude_memory", "cairn.decisions"}): "known cycle, not yet removed",
    frozenset({"cairn.exchange", "cairn.invoke"}): "known cycle, not yet removed",
}


def _is_type_checking(node: ast.AST) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    name = test.attr if isinstance(test, ast.Attribute) else getattr(test, "id", None)
    return name == "TYPE_CHECKING"


def _runtime_imports(tree: ast.AST) -> Iterator[ast.Import | ast.ImportFrom]:
    """Every import statement that can run, at any depth."""
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            yield node
        elif _is_type_checking(node):
            for statement in node.orelse:  # type: ignore[attr-defined]
                yield from _runtime_imports(ast.Module(body=[statement], type_ignores=[]))
        else:
            yield from _runtime_imports(node)


def _is_package(module: str) -> bool:
    return any(other.startswith(module + ".") for other in _modules())


def _targets(module: str, node: ast.Import | ast.ImportFrom) -> Iterator[tuple[str, str | None]]:
    """``(imported module, name taken from it or None)`` for the package's own modules."""
    modules = _modules()
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name in modules:
                yield alias.name, None
        return
    base = node.module or ""
    if node.level:
        anchor = module.split(".") if _is_package(module) else module.split(".")[:-1]
        anchor = anchor[: len(anchor) - (node.level - 1)]
        base = ".".join([*anchor, base] if base else anchor)
    for alias in node.names:
        if f"{base}.{alias.name}" in modules:
            yield f"{base}.{alias.name}", None
        elif base in modules:
            yield base, alias.name


@cache
def _import_graph() -> dict[str, frozenset[str]]:
    return {
        module: frozenset(
            target
            for node in _runtime_imports(tree)
            for target, _name in _targets(module, node)
            if target != module
        )
        for module, tree in _modules().items()
    }


def _cycles() -> set[frozenset[str]]:
    """The groups of modules that reach each other (strongly connected components)."""
    graph = _import_graph()
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    found: set[frozenset[str]] = set()

    def visit(module: str) -> None:
        index[module] = low[module] = len(index)
        stack.append(module)
        on_stack.add(module)
        for target in sorted(graph[module]):
            if target not in index:
                visit(target)
                low[module] = min(low[module], low[target])
            elif target in on_stack:
                low[module] = min(low[module], index[target])
        if low[module] == index[module]:
            group = set()
            while True:
                member = stack.pop()
                on_stack.discard(member)
                group.add(member)
                if member == module:
                    break
            if len(group) > 1:
                found.add(frozenset(group))

    for module in sorted(graph):
        if module not in index:
            visit(module)
    return found


class TestNoImportCycle(unittest.TestCase):
    def test_no_new_import_cycle(self):
        unexpected = _cycles() - set(_CYCLES_ALLOWED)
        self.assertFalse(
            unexpected,
            "these modules import each other (an import inside a function counts); move "
            "the shared piece to the module that owns it, so the imports go one way:\n"
            + "\n".join(
                "  " + ", ".join(sorted(group)) for group in sorted(unexpected, key=sorted)
            ),
        )

    def test_cycle_allowlist_has_no_stale_entry(self):
        stale = set(_CYCLES_ALLOWED) - _cycles()
        self.assertFalse(
            stale,
            "remove these entries from _CYCLES_ALLOWED, the cycle is gone or has changed:\n"
            + "\n".join("  " + ", ".join(sorted(group)) for group in sorted(stale, key=sorted)),
        )


if __name__ == "__main__":
    unittest.main()
