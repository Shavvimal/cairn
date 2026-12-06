"""Architecture rules for ``src/cairn``, checked on the parsed source.

Each test holds one rule that a refactor settled, so the drift it removed fails the
gate when it returns. An allowlist names each known exception with its reason. The
lists only shrink: a test also fails when an entry no longer applies, so a repaired
exception cannot stay listed.
"""

from __future__ import annotations

import ast
import copy
import re
import unittest
from collections import Counter, defaultdict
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
    ): "each is the clock that its own module's tests replace",
    frozenset(
        {
            "cairn.registry:Source.session_types",
            "cairn.sources.base:ConversationSource.session_types",
        }
    ): "an adapter class and its registry row both declare the session and subagent types",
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


class _LocalNames(ast.NodeTransformer):
    """Replace each parameter and local variable with its order of first use, so a
    copy with renamed variables still compares equal."""

    def __init__(self, function: ast.FunctionDef) -> None:
        self.names: dict[str, str] = {}
        arguments = function.args
        for argument in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]:
            self._add(argument.arg)
        for extra in (arguments.vararg, arguments.kwarg):
            if extra is not None:
                self._add(extra.arg)
        for node in ast.walk(function):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                self._add(node.id)

    def _add(self, name: str) -> None:
        self.names.setdefault(name, f"local{len(self.names)}")

    def visit_Name(self, node: ast.Name) -> ast.Name:
        node.id = self.names.get(node.id, node.id)
        return node

    def visit_arg(self, node: ast.arg) -> ast.arg:
        node.arg = self.names.get(node.arg, node.arg)
        return node


def _same_body_groups() -> set[frozenset[str]]:
    by_body: dict[str, set[str]] = defaultdict(set)
    for module, tree in _modules().items():
        for name, node in _functions(tree):
            body = _body(node)
            if sum(1 for statement in body for _ in ast.walk(statement)) >= _MIN_BODY_NODES:
                rename = _LocalNames(node)
                dump = "".join(
                    ast.dump(rename.visit(copy.deepcopy(statement))) for statement in body
                )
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
            "cairn.harnesses",
            "cairn.harnesses.antigravity",
            "cairn.harnesses.claude",
            "cairn.harnesses.codex",
        }
    ): "get_harness imports the adapters, and they import the package's event types",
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


def _dynamic_targets(tree: ast.AST) -> Iterator[str]:
    """Modules that an ``import_module("cairn...")`` call can load. A literal names one
    module; an f-string names every module under its literal prefix. A call on a
    variable (the dispatch table of ``__main__``) names none."""
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and node.args):
            continue
        function = node.func
        name = function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", "")
        if name != "import_module":
            continue
        argument = node.args[0]
        if isinstance(argument, ast.JoinedStr) and argument.values:
            argument = argument.values[0]
            exact = False
        else:
            exact = True
        if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
            prefix = argument.value
            for module in _modules():
                if module == prefix or (not exact and module.startswith(prefix)):
                    yield module


@cache
def _import_graph() -> dict[str, frozenset[str]]:
    graph = {}
    for module, tree in _modules().items():
        targets = {
            target for node in _runtime_imports(tree) for target, _ in _targets(module, node)
        }
        targets.update(_dynamic_targets(tree))
        graph[module] = frozenset(targets - {module})
    return graph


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


# ---------------------------------------------------------------------------
# No dead code
# ---------------------------------------------------------------------------

# Names that only tests use, as "module:name", and why each stays.
_TEST_ONLY_ALLOWED: dict[str, str] = {
    "cairn.store:read_record": "the catalog-free parse that tests compare the catalog with",
}


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


def _docstrings(tree: ast.AST) -> set[int]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                found.add(id(first.value))
    return found


def _module_level_names(tree: ast.Module) -> Iterator[str]:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            yield node.name
        elif isinstance(node, ast.Assign):
            yield from (target.id for target in node.targets if isinstance(target, ast.Name))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            yield node.target.id


def _unreferenced() -> set[str]:
    """Module-level names and methods of the package that the package never uses.

    A module-level name is used when its own module reads it, when another module
    imports it or reads it through the module (``module.name``), or when a string
    outside a docstring holds it as a word (the dispatch tables of ``__main__`` and
    ``getattr`` lookups name functions that way). A method is used when any module
    reads an attribute of that name. Tests do not count: code that only its own test
    reaches is dead. Class fields are not checked.
    """
    modules = _modules()
    imported: dict[str, set[str]] = defaultdict(set)  # module -> names others take from it
    read: dict[str, set[str]] = {}  # module -> names it reads itself
    attributes: set[str] = set()
    words: set[str] = set()
    for module, tree in modules.items():
        alias: dict[str, str] = {}
        for statement in _runtime_imports(tree):
            for target, name in _targets(module, statement):
                if name is not None:
                    imported[target].add(name)
                else:
                    for imported_name in statement.names:
                        if target.rsplit(".", 1)[-1] == imported_name.name.rsplit(".", 1)[-1]:
                            alias[imported_name.asname or imported_name.name] = target
        docstrings = _docstrings(tree)
        read[module] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                attributes.add(node.attr)
                if isinstance(node.value, ast.Name) and node.value.id in alias:
                    imported[alias[node.value.id]].add(node.attr)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                read[module].add(node.id)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) not in docstrings:
                    words.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", node.value))
    dead = set()
    for module, tree in modules.items():
        for name in _module_level_names(tree):
            if _is_dunder(name) or name in read[module] | imported[module] | words:
                continue
            dead.add(f"{module}:{name}")
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            for method in node.body:
                if not isinstance(method, ast.FunctionDef | ast.AsyncFunctionDef):
                    continue
                name = method.name
                if _is_dunder(name) or name in attributes | words | read[module]:
                    continue
                dead.add(f"{module}:{node.name}.{name}")
    return dead


class TestNoDeadCode(unittest.TestCase):
    def test_every_name_is_used_by_the_package(self):
        unexpected = _unreferenced() - set(_TEST_ONLY_ALLOWED)
        self.assertFalse(
            unexpected,
            "nothing in src/cairn uses these names (a test of its own does not count); "
            "delete them, or call them from the code that needs them:\n"
            + "\n".join(f"  {name}" for name in sorted(unexpected)),
        )

    def test_test_only_allowlist_has_no_stale_entry(self):
        stale = set(_TEST_ONLY_ALLOWED) - _unreferenced()
        self.assertFalse(
            stale,
            "remove these entries from _TEST_ONLY_ALLOWED, the package uses them now "
            "or they are gone:\n" + "\n".join(f"  {name}" for name in sorted(stale)),
        )


# ---------------------------------------------------------------------------
# No use of another module's private name
# ---------------------------------------------------------------------------

# Private names of the standard library that the package reads, and why.
_STDLIB_PRIVATE: dict[str, str] = {
    "_SubParsersAction": "argparse gives the type of add_subparsers() no public name",
    "_actions": "argparse has no public way to list the actions of a parser",
}


def _is_private(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__")


def _private_uses() -> set[str]:
    """Where a module takes a ``_name`` from another module, or reads ``x._name`` on
    anything but ``self`` and ``cls``. A name that two modules need is part of its
    owner's interface: the owner gives it a public name."""
    found = set()
    for module, tree in _modules().items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Import | ast.ImportFrom):
                for target, name in _targets(module, node):
                    if name is not None and _is_private(name) and target != module:
                        found.add(f"{module}: from {target} import {name}")
            elif isinstance(node, ast.Attribute) and _is_private(node.attr):
                owner = node.value
                if isinstance(owner, ast.Name) and owner.id in ("self", "cls"):
                    continue
                if node.attr not in _STDLIB_PRIVATE:
                    found.add(f"{module}: {ast.unparse(owner)}.{node.attr}")
    return found


class TestNoPrivateNameAcrossModules(unittest.TestCase):
    def test_no_private_name_is_used_from_outside(self):
        uses = _private_uses()
        self.assertFalse(
            uses,
            "a private name is used outside the module or object that owns it; give "
            "it a public name in its owner, or add a method that does the job:\n"
            + "\n".join(f"  {use}" for use in sorted(uses)),
        )


if __name__ == "__main__":
    unittest.main()
