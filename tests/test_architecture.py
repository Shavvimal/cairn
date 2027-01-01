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
    """Replace each parameter, local variable, handler name and inner function name
    with its order of first use, so a copy with renamed names still compares equal."""

    def __init__(self, function: ast.FunctionDef) -> None:
        self.names: dict[str, str] = {}
        for node in ast.walk(function):
            if isinstance(node, ast.arg):
                self._add(node.arg)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                self._add(node.id)
            elif isinstance(node, ast.ExceptHandler) and node.name is not None:
                self._add(node.name)  # the name after "as"
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node is not function:
                self._add(node.name)  # an inner function

    def _add(self, name: str) -> None:
        self.names.setdefault(name, f"local{len(self.names)}")

    def visit_Name(self, node: ast.Name) -> ast.Name:
        node.id = self.names.get(node.id, node.id)
        return node

    def visit_arg(self, node: ast.arg) -> ast.arg:
        node.arg = self.names.get(node.arg, node.arg)
        return node

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> ast.ExceptHandler:
        if node.name:
            node.name = self.names.get(node.name, node.name)
        self.generic_visit(node)
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        node.name = self.names.get(node.name, node.name)
        self.generic_visit(node)
        return node

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> ast.AsyncFunctionDef:
        node.name = self.names.get(node.name, node.name)
        self.generic_visit(node)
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
_CYCLES_ALLOWED: dict[frozenset[str], str] = {}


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


def _dynamic_targets(module: str, tree: ast.AST) -> Iterator[str]:
    """Modules that an ``import_module(...)`` or ``__import__(...)`` call can load. A
    literal names one module; an f-string names every module under its literal prefix;
    a leading dot is read against the package of ``module``. A call on a variable (the
    dispatch table of ``__main__``) names none."""
    package = module if _is_package(module) else module.rpartition(".")[0]
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        called = (
            function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", "")
        )
        if called not in ("import_module", "__import__"):
            continue
        named = [keyword.value for keyword in node.keywords if keyword.arg == "name"]
        argument: ast.expr | None = node.args[0] if node.args else (named[0] if named else None)
        exact = True
        if isinstance(argument, ast.JoinedStr) and argument.values:
            argument, exact = argument.values[0], False
        if not (isinstance(argument, ast.Constant) and isinstance(argument.value, str)):
            continue
        prefix = argument.value
        if prefix.startswith("."):
            name = prefix.lstrip(".")
            anchor = package.split(".")
            anchor = anchor[: len(anchor) - (len(prefix) - len(name) - 1)]
            prefix = ".".join([*anchor, name] if name else anchor)
        for candidate in _modules():
            if candidate == prefix or (not exact and candidate.startswith(prefix)):
                yield candidate


def _loaded_with(importer: str, target: str) -> Iterator[str]:
    """``target`` and the packages that load before it when ``importer`` imports it. A
    package that also holds the importer is loaded already (the root package always
    is)."""
    yield target
    parts = target.split(".")
    for end in range(1, len(parts)):
        parent = ".".join(parts[:end])
        if not (importer + ".").startswith(parent + "."):
            yield parent


# "cairn.harnesses.claude:Claude": a module and a name in it, loaded by string.
_DISPATCH_TARGET = re.compile(r"^(cairn(?:\.\w+)*):[A-Za-z_]\w*$")


def _dispatch_modules(tree: ast.AST) -> set[str]:
    """The package modules that the "module:name" strings of a module name."""
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            match = _DISPATCH_TARGET.match(node.value)
            if match and match[1] in _modules():
                found.add(match[1])
    return found


def _loads_by_name(tree: ast.AST) -> bool:
    """True when the module calls ``import_module`` on a value that is not a literal: it
    loads the modules that a dispatch table names."""
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and node.args):
            continue
        function = node.func
        called = (
            function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", "")
        )
        if called in ("import_module", "__import__") and not isinstance(
            node.args[0], ast.Constant | ast.JoinedStr
        ):
            return True
    return False


@cache
def _import_graph() -> dict[str, frozenset[str]]:
    graph = {}
    for module, tree in _modules().items():
        direct = {target for node in _runtime_imports(tree) for target, _ in _targets(module, node)}
        direct.update(_dynamic_targets(module, tree))
        if _loads_by_name(tree):
            # The table is in the module itself or in a module it imports (the registry).
            for holder in (module, *sorted(direct)):
                direct.update(_dispatch_modules(_modules()[holder]))
        targets = {loaded for target in direct for loaded in _loaded_with(module, target)}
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

# Names that the package does not use, as "module:name", and why each stays.
_UNUSED_ALLOWED: dict[str, str] = {}


def _is_dunder(name: str) -> bool:
    return name.startswith("__") and name.endswith("__")


# "cairn.sync:embed_main" in a dispatch table, or the ":main" tail of an f-string.
_DISPATCH_NAME = re.compile(r"^[\w.]*:([A-Za-z_]\w*)$")


def _named_in_strings(tree: ast.AST) -> Iterator[str]:
    """Names that code reaches by string: the function of a "module:function" entry,
    and the attribute of a ``getattr``, ``hasattr`` or ``setattr`` call."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            match = _DISPATCH_NAME.match(node.value)
            if match:
                yield match[1]
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("getattr", "hasattr", "setattr")
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            yield node.args[1].value


def _statements(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Module-level statements, with the blocks of ``if``, ``try`` and ``with`` opened."""
    for node in body:
        if isinstance(node, ast.If):
            yield from _statements(node.body)
            yield from _statements(node.orelse)
        elif isinstance(node, ast.Try | ast.TryStar):
            yield from _statements(node.body)
            for handler in node.handlers:
                yield from _statements(handler.body)
            yield from _statements(node.orelse)
            yield from _statements(node.finalbody)
        elif isinstance(node, ast.With):
            yield from _statements(node.body)
        else:
            yield node


def _definitions(tree: ast.Module) -> Iterator[tuple[str, ast.AST]]:
    """``(name, defining node)`` of each module-level function, class and assignment."""
    for node in _statements(tree.body):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            yield node.name, node
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                for name in ast.walk(target):  # a = 1, and a, b = 1, 2; not a[k] = 1
                    if isinstance(name, ast.Name) and isinstance(name.ctx, ast.Store):
                        yield name.id, node
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            yield node.target.id, node


def _name_reads(tree: ast.AST) -> Counter[str]:
    """How often each bare name is read."""
    return Counter(
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
    )


def _attribute_reads(tree: ast.AST) -> Counter[str]:
    """How often each attribute name is read (``x.name``, not ``x.name = ...``)."""
    return Counter(
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)
    )


def _aliases(module: str, tree: ast.AST) -> dict[str, str]:
    """The names under which ``module`` holds other modules of the package:
    ``from . import x`` gives ``x``, ``import cairn.x`` gives ``cairn.x``."""
    alias: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Import | ast.ImportFrom):
            continue
        for target, name in _targets(module, node):
            if name is not None:
                continue
            for imported_name in node.names:
                if isinstance(node, ast.Import) and imported_name.name == target:
                    alias[imported_name.asname or target] = target
                elif target.rsplit(".", 1)[-1] == imported_name.name:
                    alias[imported_name.asname or imported_name.name] = target
    return alias


def _read_through_alias(module: str, tree: ast.AST) -> Iterator[tuple[str, str, str]]:
    """``(owner as written, module it stands for, attribute)`` of each ``alias.name`` read."""
    alias = _aliases(module, tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            owner = ast.unparse(node.value)
            if owner in alias:
                yield owner, alias[owner], node.attr


def _unreferenced() -> set[str]:
    """Module-level names and methods of the package that the package never uses.

    A module-level name is used when its own module reads it outside its own
    definition, when another module imports it or reads it through the module
    (``module.name``), or when code reaches it by string (the dispatch tables and the
    ``getattr`` calls). A method is used when a module reads an attribute of that name
    outside the method itself, or when its class reads the bare name. A listing in
    ``__all__`` is not a use, and neither is a test: code that only its own test reaches
    is dead. Class fields are not checked.
    """
    modules = _modules()
    imported: dict[str, set[str]] = defaultdict(set)  # module -> names others take from it
    attribute_reads: Counter[str] = Counter()
    by_string: set[str] = set()
    for module, tree in modules.items():
        attribute_reads.update(_attribute_reads(tree))
        by_string.update(_named_in_strings(tree))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import | ast.ImportFrom):  # TYPE_CHECKING ones too
                for target, name in _targets(module, node):
                    if name is not None:
                        imported[target].add(name)
        for _owner, target, attribute in _read_through_alias(module, tree):
            imported[target].add(attribute)
    dead = set()
    for module, tree in modules.items():
        name_reads = _name_reads(tree)
        for name, definition in _definitions(tree):
            if _is_dunder(name) or name in imported[module] or name in by_string:
                continue
            if name_reads[name] - _name_reads(definition)[name] > 0:
                continue
            dead.add(f"{module}:{name}")
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            class_reads = _name_reads(node)
            for method in node.body:
                if not isinstance(method, ast.FunctionDef | ast.AsyncFunctionDef):
                    continue
                name = method.name
                if _is_dunder(name) or name in by_string:
                    continue
                if attribute_reads[name] - _attribute_reads(method)[name] > 0:
                    continue
                if class_reads[name] - _name_reads(method)[name] > 0:
                    continue
                dead.add(f"{module}:{node.name}.{name}")
    return dead


class TestNoDeadCode(unittest.TestCase):
    def test_every_name_is_used_by_the_package(self):
        unexpected = _unreferenced() - set(_UNUSED_ALLOWED)
        self.assertFalse(
            unexpected,
            "nothing in src/cairn uses these names (a test and a listing in __all__ do "
            "not count); delete them, or call them from the code that needs them:\n"
            + "\n".join(f"  {name}" for name in sorted(unexpected)),
        )

    def test_unused_allowlist_has_no_stale_entry(self):
        stale = set(_UNUSED_ALLOWED) - _unreferenced()
        self.assertFalse(
            stale,
            "remove these entries from _UNUSED_ALLOWED, the package uses them now "
            "or they are gone:\n" + "\n".join(f"  {name}" for name in sorted(stale)),
        )


# ---------------------------------------------------------------------------
# No use of another module's private name
# ---------------------------------------------------------------------------

# Names with a leading underscore that are not private to the package, and why.
_NOT_PRIVATE: dict[str, str] = {
    "_SubParsersAction": "argparse gives the type of add_subparsers() no public name",
    "_actions": "argparse has no public way to list the actions of a parser",
    "_replace": "a public method of every NamedTuple",
    "_asdict": "a public method of every NamedTuple",
    "_fields": "a public attribute of every NamedTuple",
}


def _is_private(name: str) -> bool:
    return name.startswith("_") and not name.startswith("__") and name not in _NOT_PRIVATE


def _own_private_names(tree: ast.AST) -> set[str]:
    """The private names that the classes of a module define: in a class body, or as
    an attribute set on ``self`` or ``cls``."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for statement in node.body:
                if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                    names.add(statement.name)
                elif isinstance(statement, ast.Assign):
                    names.update(t.id for t in statement.targets if isinstance(t, ast.Name))
                elif isinstance(statement, ast.AnnAssign) and isinstance(
                    statement.target, ast.Name
                ):
                    names.add(statement.target.id)
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Store)
            and isinstance(node.value, ast.Name)
            and node.value.id in ("self", "cls")
        ):
            names.add(node.attr)
    return {name for name in names if _is_private(name)}


def _private_uses() -> set[str]:
    """Where a module takes a ``_name`` from another module (by import, or as
    ``module._name``), or reads or sets a ``_name`` that none of its own classes
    defines (as ``x._name``, or by string through ``getattr``, ``hasattr`` or
    ``setattr``). ``self``, ``cls`` and ``super()`` are the owner. A name that two modules
    need is part of its owner's interface: the owner gives it a public name."""
    found = set()
    for module, tree in _modules().items():
        own = _own_private_names(tree)
        alias = _aliases(module, tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import | ast.ImportFrom):
                for target, name in _targets(module, node):
                    if name is not None and _is_private(name) and target != module:
                        found.add(f"{module}: from {target} import {name}")
            elif isinstance(node, ast.Attribute) and _is_private(node.attr):
                owner = ast.unparse(node.value)
                if owner in alias or (
                    owner not in ("self", "cls", "super()") and node.attr not in own
                ):
                    found.add(f"{module}: {owner}.{node.attr}")
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in ("getattr", "hasattr", "setattr")
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
                and _is_private(node.args[1].value)
                and node.args[1].value not in own
            ):
                found.add(f"{module}: {node.func.id}(..., {node.args[1].value!r})")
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


# ---------------------------------------------------------------------------
# A name is imported from the module that defines it
# ---------------------------------------------------------------------------


def _bound_by_import(tree: ast.Module) -> set[str]:
    """The names that the module-level imports of a module bind."""
    names: set[str] = set()
    for node in _statements(tree.body):
        if isinstance(node, ast.Import | ast.ImportFrom):
            names.update(alias.asname or alias.name.split(".")[0] for alias in node.names)
    return names


def _passed_through() -> set[str]:
    """Where a module takes a name from a module that only imported it (by
    ``from module import name`` or as ``module.name``), and where a module re-exports a
    name with ``import name as name``. A package's ``__init__`` is the one place that
    hands names on: it is the package's interface."""
    modules = _modules()
    defined = {module: {name for name, _ in _definitions(tree)} for module, tree in modules.items()}
    bound = {module: _bound_by_import(tree) for module, tree in modules.items()}
    found = set()
    for module, tree in modules.items():
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            for target, name in _targets(module, node):
                if name is None or _is_dunder(name) or _is_package(target):
                    continue
                if name not in defined[target]:
                    found.add(f"{module}: from {target} import {name}")
        for owner, target, attribute in _read_through_alias(module, tree):
            if _is_package(target) or attribute in defined[target]:
                continue
            if attribute in bound[target]:
                found.add(f"{module}: {owner}.{attribute}")
        if _is_package(module):
            continue
        for node in _statements(tree.body):
            if isinstance(node, ast.Import | ast.ImportFrom):
                for alias in node.names:
                    if alias.asname is not None and alias.asname == alias.name:
                        found.add(f"{module}: import {alias.name} as {alias.name}")
    return found


class TestImportFromTheOwner(unittest.TestCase):
    def test_no_name_is_passed_through_a_module(self):
        passed = _passed_through()
        self.assertFalse(
            passed,
            "these names are taken from a module that does not define them, or are "
            "re-exported; import each from its owner:\n"
            + "\n".join(f"  {use}" for use in sorted(passed)),
        )


# ---------------------------------------------------------------------------
# Harness names come from the registry
# ---------------------------------------------------------------------------


def _harness_names() -> tuple[str, ...]:
    """The names of the ``HarnessSpec`` rows in ``cairn/registry.py``."""
    return tuple(
        node.args[0].value
        for node in ast.walk(_modules()["cairn.registry"])
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "HarnessSpec"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    )


def _own_harness_lists() -> set[str]:
    """Where a module other than the registry writes its own list of harness names: a
    tuple, list or set of them and nothing else (two or more anywhere, one or more as a
    module constant), a dict of plain data keyed by two or more of them, or a
    ``re.compile`` pattern that joins two of them with ``|``. Such a list goes stale
    when a harness is added; derive it from ``HARNESSES``."""
    names = _harness_names()
    joined = re.compile(rf"\b(?:{'|'.join(names)})\|(?:{'|'.join(names)})\b") if names else None

    def only_names(node: ast.AST | None, at_least: int) -> bool:
        return (
            isinstance(node, ast.Tuple | ast.List | ast.Set)
            and len(node.elts) >= at_least
            and all(isinstance(e, ast.Constant) and e.value in names for e in node.elts)
        )

    def is_data(node: ast.AST | None) -> bool:
        if isinstance(node, ast.Tuple | ast.List):
            return all(is_data(element) for element in node.elts)
        return isinstance(node, ast.Constant)

    found = set()
    for module, tree in _modules().items():
        if module == "cairn.registry":
            continue
        for statement in _statements(tree.body):  # a module constant of one name counts too
            value = statement.value if isinstance(statement, ast.Assign | ast.AnnAssign) else None
            if value is not None and only_names(value, 1):
                found.add(f"{module}:{statement.lineno} {ast.unparse(value)}")
        for node in ast.walk(tree):
            if isinstance(node, ast.Tuple | ast.List | ast.Set) and only_names(node, 2):
                found.add(f"{module}:{node.lineno} {ast.unparse(node)}")
            elif (
                isinstance(node, ast.Dict)
                and len(node.keys) >= 2
                and all(isinstance(k, ast.Constant) and k.value in names for k in node.keys)
                and all(is_data(v) for v in node.values)
            ):
                # Data per harness (a label, a skill name). A table of functions per
                # harness is behaviour and stays where it is.
                found.add(f"{module}:{node.lineno} a dict of data per harness")
            elif (
                joined is not None
                and isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "compile"
                and node.args
            ):
                text = "".join(
                    part.value
                    for part in ast.walk(node.args[0])
                    if isinstance(part, ast.Constant) and isinstance(part.value, str)
                )
                if joined.search(text):
                    found.add(f"{module}:{node.lineno} re.compile with harness names")
    return found


class TestHarnessNamesComeFromTheRegistry(unittest.TestCase):
    def test_the_registry_names_the_harnesses(self):
        self.assertGreaterEqual(len(_harness_names()), 3)

    def test_no_module_keeps_its_own_list_of_harness_names(self):
        lists = _own_harness_lists()
        self.assertFalse(
            lists,
            "a list of harness names outside cairn/registry.py goes stale when a harness "
            "is added; derive it from HARNESSES (HARNESS_NAMES, HOST_NAMES, or a field "
            "of the rows):\n" + "\n".join(f"  {use}" for use in sorted(lists)),
        )


# ---------------------------------------------------------------------------
# The config comes through the constructor
# ---------------------------------------------------------------------------


def _config_names(tree: ast.AST) -> set[str]:
    """The names that a module binds to ``get_config``: the name itself and each
    ``import ... as`` alias."""
    names = {"get_config"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(a.asname for a in node.names if a.name == "get_config" and a.asname)
    return names


def _reads_config(node: ast.AST, names: set[str]) -> bool:
    """True for a reference to ``get_config``: a call, and also the bare name, because
    a name that is passed on or stored is a read that happens later."""
    if isinstance(node, ast.Name):
        return node.id in names
    return isinstance(node, ast.Attribute) and node.attr == "get_config"


def _runs_at_import(tree: ast.AST) -> Iterator[ast.AST]:
    """Every node that runs when the module is imported: all but function bodies. The
    defaults and the decorators of a function run when it is defined, so they count."""
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            at_definition: list[ast.expr] = [
                *node.args.defaults,
                *(default for default in node.args.kw_defaults if default is not None),
            ]
            if not isinstance(node, ast.Lambda):
                at_definition += node.decorator_list
            for expression in at_definition:
                yield expression
                yield from _runs_at_import(expression)
            continue
        yield node
        yield from _runs_at_import(node)


def _config_reads_at_import() -> set[str]:
    """Modules that call ``get_config()`` while they are imported. Such a module cannot be
    imported without a valid config, and it keeps the config of its first import."""
    return {
        f"{module}:{node.lineno}"
        for module, tree in _modules().items()
        for node in _runs_at_import(tree)
        if isinstance(node, ast.expr) and _reads_config(node, _config_names(tree))
    }


# The functions other than a command entry point that read the config, each with its
# reason. The list only shrinks: pass the config in before you add an entry.
_CONFIG_ROOTS: dict[str, str] = {
    "cairn.admin:_config_show_path": "a cairn config verb: it reports on a config that may not load",
    "cairn.admin:_config_show": "a cairn config verb: it reports on a config that may not load",
    "cairn.admin:_edit_config": "a cairn config verb: it finds the file to edit, also when it "
    "does not load, and clears the cache after the write",
    "cairn.admin:_config_add_service_doc": "a cairn config verb: it reads the file it has just written",
    "cairn.hooks:_handle_antigravity": "the Antigravity hook entry: it prints {} and exits 0 "
    "when the config does not load",
    "cairn.sync:log": "the log line of the sync script: 50 calls, 17 of them in five "
    "helpers that take no config; a log passed to the helpers is its own change",
}


def _entry_points() -> set[str]:
    """``module:function`` of each command: the dispatch strings of ``cairn/__main__.py``,
    and ``main`` of the module of each ``Source`` row of the registry."""
    commands = {
        node.value
        for node in ast.walk(_modules()["cairn.__main__"])
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _DISPATCH_TARGET.match(node.value)
    }
    for node in ast.walk(_modules()["cairn.registry"]):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "Source" and node.args:
            source = node.args[0]
            if isinstance(source, ast.Constant) and isinstance(source.value, str):
                commands.add(f"cairn.sources.{source.value.replace('-', '_')}:main")
    return commands


def _config_readers(tree: ast.AST) -> set[str]:
    """The innermost function around each reference to ``get_config``, as a qualified
    name. A function or a lambda nested in an entry point is its own function
    (``main.<lambda>``), because it can run later. A default argument and a decorator
    run in the scope around the function. An annotation counts as a read of the
    function. Code that runs at import has its own test."""
    names = _config_names(tree)
    found = set()

    def walk(node: ast.AST, scope: tuple[str, ...], in_function: bool) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            at_definition: list[ast.AST] = [
                *node.args.defaults,
                *(default for default in node.args.kw_defaults if default is not None),
            ]
            body: list[ast.AST]
            if isinstance(node, ast.Lambda):
                name, body = "<lambda>", [node.body]
            else:
                name, body = node.name, list(node.body)
                at_definition += node.decorator_list
                # An annotation runs at the definition or when a caller asks for it. It
                # is counted as a read of the function itself: the strict reading.
                arguments = node.args
                parameters = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
                parameters += [p for p in (arguments.vararg, arguments.kwarg) if p is not None]
                body += [p.annotation for p in parameters if p.annotation is not None]
                body += [node.returns] if node.returns is not None else []
            for expression in at_definition:
                walk(expression, scope, in_function)
            for statement in body:
                walk(statement, (*scope, name), True)
            return
        if isinstance(node, ast.ClassDef):
            scope = (*scope, node.name)
        elif in_function and _reads_config(node, names):
            found.add(".".join(scope))
        for child in ast.iter_child_nodes(node):
            walk(child, scope, in_function)

    walk(tree, (), False)
    return found


def _config_reads_outside_entry_points() -> set[str]:
    """Functions other than a command entry point that read the global config. Such a
    function cannot run with another config, and its signature hides the dependency."""
    return {
        f"{module}:{name}" for module, tree in _modules().items() for name in _config_readers(tree)
    } - _entry_points()


_HOLDS_A_CONFIG = re.compile(r"\b(?:CairnConfig|ConversationSource)\b")


def _config_reads_beside_a_given_config() -> set[str]:
    """Functions that receive a config, or a source adapter (which holds one), and still
    read ``get_config``, in their own code or in a function or lambda nested in them.
    Two configs can then disagree inside one operation."""
    found = set()
    for module, tree in _modules().items():
        readers = _config_readers(tree)
        for name, function in _functions(tree):
            arguments = function.args
            given = any(
                parameter.annotation is not None
                and _HOLDS_A_CONFIG.search(ast.unparse(parameter.annotation))
                for parameter in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)
            )
            if given and any(r == name or r.startswith(f"{name}.") for r in readers):
                found.add(f"{module}:{name}")
    return found


class TestConfigComesThroughTheConstructor(unittest.TestCase):
    def test_a_function_given_a_config_does_not_read_the_global_one(self):
        reads = _config_reads_beside_a_given_config()
        self.assertFalse(
            reads,
            "these functions receive a config (or an adapter that holds one) and call "
            "get_config() too; use the one they receive:\n"
            + "\n".join(f"  {use}" for use in sorted(reads)),
        )

    def test_no_module_reads_the_config_at_import(self):
        reads = _config_reads_at_import()
        self.assertFalse(
            reads,
            "get_config() runs at import here; read the config in an entry point and "
            "pass it in:\n" + "\n".join(f"  {use}" for use in sorted(reads)),
        )

    def test_only_an_entry_point_reads_the_config(self):
        unexpected = _config_reads_outside_entry_points() - set(_CONFIG_ROOTS)
        self.assertFalse(
            unexpected,
            "these functions read get_config and are not a command of cairn/__main__.py; "
            "take the config as a parameter (an adapter has self.config):\n"
            + "\n".join(f"  {use}" for use in sorted(unexpected)),
        )

    def test_config_root_allowlist_has_no_stale_entry(self):
        stale = set(_CONFIG_ROOTS) - _config_reads_outside_entry_points()
        self.assertFalse(
            stale,
            "remove these entries from _CONFIG_ROOTS, they no longer read the config:\n"
            + "\n".join(f"  {name}" for name in sorted(stale)),
        )


# ---------------------------------------------------------------------------
# The package root holds the version only
# ---------------------------------------------------------------------------


def _root_extras() -> list[str]:
    """Statements of ``cairn/__init__.py`` other than the docstring, the ``__future__``
    import and the assignments of ``__version__`` and ``__all__``. An import here loads
    for every command and makes the root a second way to reach a module."""
    extras = []
    for node in _modules()["cairn"].body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            continue
        if isinstance(node, ast.Assign) and all(
            isinstance(target, ast.Name) and target.id in ("__version__", "__all__")
            for target in node.targets
        ):
            continue
        extras.append(f"cairn:{node.lineno} {ast.unparse(node).splitlines()[0]}")
    return extras


class TestPackageRoot(unittest.TestCase):
    def test_the_root_holds_the_version_only(self):
        extras = _root_extras()
        self.assertFalse(
            extras,
            "cairn/__init__.py holds __version__ and nothing else; import a module by "
            "its own name:\n" + "\n".join(f"  {extra}" for extra in extras),
        )


# ---------------------------------------------------------------------------
# One owner of the citation format
# ---------------------------------------------------------------------------

# The mark of a pattern for a frame citation: "f" that does not end a word, an optional
# group opener, a digit class (or a part that an f-string puts in), and later an
# escaped closing bracket. It is a heuristic over the source text: the fixtures in
# TestCitationFormatHasOneOwner state what it must and must not take.
_FRAME_THEN_BRACKET = re.compile(
    r"(?<![A-Za-z0-9_])f(?:\((?:\?(?::|P<\w+>))?)?(?:\[0-9\]|\\d|0\||\{\}).*\\\]", re.DOTALL
)


def _pattern_texts(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """(line, text) of each string of a module that is not a docstring. An f-string is
    one text, with {} where a value goes in, so a pattern built from parts is still one
    pattern."""
    docstrings = {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            parts = (
                part.value
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
                else "{}"
                for part in node.values
            )
            yield node.lineno, "".join(parts)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
        ):
            yield node.lineno, node.value


def _citation_patterns(module: str) -> set[str]:
    return {
        f"{module}:{line}"
        for line, text in _pattern_texts(_modules()[module])
        if _FRAME_THEN_BRACKET.search(text)
    }


def _own_citation_patterns() -> set[str]:
    """Where a module other than cairn.citations writes a regular expression for a
    frame citation. Two such patterns disagreed on the id length, so a command stored
    a citation that the verifier refused."""
    return {
        use
        for module in _modules()
        if module != "cairn.citations"
        for use in _citation_patterns(module)
    }


class TestCitationFormatHasOneOwner(unittest.TestCase):
    def test_the_mark_takes_citation_patterns_and_nothing_else(self):
        citation_patterns = (
            # the two patterns this rule replaced, and the near-miss pattern
            r"\[(?P<source>[a-z][a-z0-9-]*):(?P<id>[A-Za-z0-9][A-Za-z0-9._-]{7,}) f(?P<ordinal>[0-9]+)\](?!\()",
            r"\[(?:{}):[A-Za-z0-9][A-Za-z0-9._-]* f(?:0|[1-9][0-9]*)\]",
            r"\[(?:[a-z][a-z0-9-]*:[^\][\s]*[ \t]+)?f[0-9]+[^\][\r\n]*\](?!\()",
            # a plain group, a digit escape, a frame that an f-string puts in
            r"\[claude:[A-Za-z0-9._-]+ f([0-9]+)\]",
            r"\[\w+:\w+ f\d+\]",
            r"\[(?P<source>{}):(?P<id>{}) f(?P<ordinal>{})\]",
        )
        other_text = (
            r"\[leaf[0-9]+\]",  # a word that ends in f
            r"<!-- f\d+ ",  # the frame marker of a digest has no bracket
            "write [SOURCE:ID fN] like [claude:3f2a9c1e f12]",  # prose, not a pattern
        )
        for text in citation_patterns:
            with self.subTest(pattern=text):
                self.assertIsNotNone(_FRAME_THEN_BRACKET.search(text))
        for text in other_text:
            with self.subTest(text=text):
                self.assertIsNone(_FRAME_THEN_BRACKET.search(text))

    def test_the_guard_reads_the_patterns_of_the_owner(self):
        """Three texts of cairn/citations.py hold the format: the pattern with named
        parts, the one without, and the near-miss pattern. With none found there, the
        check below would pass on any code."""
        self.assertEqual(len(_citation_patterns("cairn.citations")), 3)

    def test_no_module_writes_its_own_citation_pattern(self):
        patterns = _own_citation_patterns()
        self.assertFalse(
            patterns,
            "a regular expression for a frame citation belongs in cairn/citations.py; "
            "use JOURNAL, is_input or STORED from it:\n"
            + "\n".join(f"  {use}" for use in sorted(patterns)),
        )


# ---------------------------------------------------------------------------
# A multiplexer adapter stays behind cairn.multiplexers
# ---------------------------------------------------------------------------

_MULTIPLEXERS = "cairn.multiplexers"
# Modules of the package that belong to no adapter: the placement types.
_MULTIPLEXER_SHARED = frozenset({f"{_MULTIPLEXERS}.base"})
# The one module outside the package that names an adapter: the dispatcher holds a
# "module:function" string for the command of each adapter (``cairn rex``).
_ADAPTER_COMMANDS = "cairn.__main__"


def _adapter_of(module: str) -> str | None:
    """The adapter package that holds ``module`` (``cairn.multiplexers.rex``), or None."""
    parts = module.split(".")
    if len(parts) < 3 or ".".join(parts[:2]) != _MULTIPLEXERS or module in _MULTIPLEXER_SHARED:
        return None
    return ".".join(parts[:3])


def _adapter_imports() -> set[str]:
    """``importer -> module`` for each import of an adapter's module from outside that
    adapter. The package root and the dispatcher are the two that may reach one."""
    return {
        f"{module} -> {target}"
        for module, targets in _import_graph().items()
        if module not in (_MULTIPLEXERS, _ADAPTER_COMMANDS)
        for target in targets
        if (adapter := _adapter_of(target)) is not None and _adapter_of(module) != adapter
    }


def _adapter_env_names(adapter: str) -> set[str]:
    """The environment variables an adapter declares: every string in a ``..._ENV``
    assignment of its ``environment`` module."""
    names: set[str] = set()
    for node in _modules()[f"{adapter}.environment"].body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id.endswith("_ENV") for target in node.targets
        ):
            names.update(
                part.value
                for part in ast.walk(node.value)
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            )
    return names


def _error_codes() -> set[str]:
    """The codes of the error registry: the first argument of each ``ErrorCode(...)``."""
    return {
        node.args[0].value
        for node in ast.walk(_modules()["cairn.errors"])
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "ErrorCode"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    }


def _is_adapter_env_name(adapter: str, text: str) -> bool:
    """Whether ``text`` is a variable of ``adapter``: a name it declares, or any name with
    its prefix (``REX_SERVER`` for ``cairn.multiplexers.rex``), which covers a variable the
    adapter itself never reads. A code of the error registry is not a variable."""
    prefix = adapter.rpartition(".")[2].upper() + "_"
    shaped = re.fullmatch(rf"{prefix}[A-Z0-9_]+", text) is not None
    return text in _adapter_env_names(adapter) or (shaped and text not in _error_codes())


def _adapter_env_names_elsewhere() -> set[str]:
    """Where a module outside an adapter writes one of that adapter's variable names."""
    found = set()
    for adapter in {a for module in _modules() if (a := _adapter_of(module)) is not None}:
        for module, tree in _modules().items():
            if _adapter_of(module) == adapter:
                continue
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and _is_adapter_env_name(adapter, node.value)
                ):
                    found.add(f"{module}:{node.lineno} {node.value}")
    return found


class TestMultiplexerAdaptersStayBehindThePackage(unittest.TestCase):
    """A user who runs no multiplexer must be able to ignore the adapters, and one
    adapter must be removable in one place. So the rest of cairn imports
    ``cairn.multiplexers`` only, and an adapter's variable names stay inside it."""

    def test_the_guard_reads_the_adapter(self):
        self.assertEqual(_adapter_of("cairn.multiplexers.rex.addon"), "cairn.multiplexers.rex")
        self.assertEqual(_adapter_of("cairn.multiplexers.rex"), "cairn.multiplexers.rex")
        self.assertIsNone(_adapter_of("cairn.multiplexers"))
        self.assertIsNone(_adapter_of("cairn.multiplexers.base"))
        self.assertIsNone(_adapter_of("cairn.hooks"))
        # With no name found, the second check below would pass on any code.
        self.assertEqual(
            _adapter_env_names("cairn.multiplexers.rex"),
            {
                "REX_BLOCK",
                "REX_BIN_DIR",
                "REX_SERVER",
                "REX_CONFIG",
                "REX_SESSION",
                "REX_CLIENT",
                "OSC7577_TOKEN",
            },
        )
        # A variable the adapter never reads is caught by its prefix; an error code is not.
        rex = "cairn.multiplexers.rex"
        self.assertTrue(_is_adapter_env_name(rex, "REX_SERVER"))
        self.assertTrue(_is_adapter_env_name(rex, "OSC7577_TOKEN"))
        self.assertFalse(_is_adapter_env_name(rex, "REX_CONFIG_BROKEN"))
        self.assertFalse(_is_adapter_env_name(rex, "rex"))
        self.assertIn("REX_CONFIG_BROKEN", _error_codes())
        # With no import seen, the first check would pass too.
        graph = _import_graph()
        self.assertIn("cairn.multiplexers.rex.placement", graph["cairn.multiplexers"])
        self.assertIn("cairn.multiplexers.rex.addon", graph["cairn.__main__"])

    def test_only_the_package_imports_an_adapter(self):
        imports = _adapter_imports()
        self.assertFalse(
            imports,
            "import cairn.multiplexers, not an adapter below it; a name the rest of cairn "
            "needs is handed on by cairn/multiplexers/__init__.py:\n"
            + "\n".join(f"  {use}" for use in sorted(imports)),
        )

    def test_no_module_outside_an_adapter_names_its_variables(self):
        names = _adapter_env_names_elsewhere()
        self.assertFalse(
            names,
            "an environment variable of a multiplexer belongs in the environment module "
            "of its adapter; read it there and hand on the result:\n"
            + "\n".join(f"  {use}" for use in sorted(names)),
        )


if __name__ == "__main__":
    unittest.main()
