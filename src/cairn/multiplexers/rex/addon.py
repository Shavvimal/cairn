"""``cairn rex``: install, check and remove the add-on that Rex loads.

The add-on is one Lua module, ``cairn.lua``, that sits beside the user's ``init.lua``
and adds the action ``cairn_resume`` (a picker over recent sessions). cairn owns that one
file. ``install`` writes the shipped text or replaces an older copy, ``remove`` deletes
it, and neither touches a file that cairn did not write. cairn never edits ``init.lua``:
the user adds the lines that load the module and bind a key, and ``install`` prints them.

So an update of cairn reaches a machine in one step: ``cairn rex status`` says ``stale``,
and ``cairn rex install`` replaces the module. The settings stay in ``init.lua``, which
the update does not touch.

Each write is checked with ``rex config check``, the check Rex itself gives: the shipped
module alone before the write, the user's whole config after it. A change that stops a
config from loading is undone, because a config that does not load takes the user's own
keys and resume rules with it.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from ... import errors
from ...runtime import cairn_invocation
from ...storage import atomic_write
from .environment import CONFIG_ENV, RexError, find_binary, read_json

MODULE = "cairn.lua"
ACTION = "cairn_resume"
# The first line of a module that cairn wrote, with the version of its text.
_OWNED = re.compile(r"-- cairn:rex-addon v(\d+)\b")
NEW_FILE_MODE = 0o644

ABSENT = "absent"  # no module beside init.lua
CURRENT = "current"  # the module is the shipped text
STALE = "stale"  # cairn wrote the module, and the shipped text has moved on
FOREIGN = "foreign"  # a file with that name that cairn did not write


class AddonError(RuntimeError):
    """A refusal of ``cairn rex``. ``code`` names its row in the error registry."""

    code = "REX_UNAVAILABLE"


class ForeignFile(AddonError):
    code = "REX_ADDON_FOREIGN"


class ConfigBroken(AddonError):
    code = "REX_CONFIG_BROKEN"


@dataclass(frozen=True)
class Target:
    """One Rex install: the ``init.lua`` its server loads, and the rex binary, if found."""

    config: Path
    binary: str | None
    env: Mapping[str, str]

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Target:
        """The install that ``env`` names (Rex docs, "Configuration File", "File Location")."""
        explicit = env.get(CONFIG_ENV)
        if explicit:
            config = Path(explicit).expanduser()
        else:
            base = env.get("XDG_CONFIG_HOME")
            config = (Path(base) if base else Path.home() / ".config") / "rex" / "init.lua"
        return cls(config, find_binary(env), env)

    @property
    def module(self) -> Path:
        """Where the add-on goes: ``require`` finds a module only beside the loaded file."""
        return self.config.parent / MODULE


@dataclass(frozen=True)
class View:
    """The add-on as it is on disk. ``loaded`` is whether ``init.lua`` defines the action,
    or ``None`` when rex was not found to ask. ``problems`` are the errors that rex reports
    for ``init.lua``."""

    path: Path
    state: str
    installed_version: int | None
    shipped_version: int
    loaded: bool | None
    problems: tuple[str, ...] = ()

    def as_json(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "state": self.state,
            "installed_version": self.installed_version,
            "shipped_version": self.shipped_version,
            "loaded": self.loaded,
            "problems": list(self.problems),
        }


@dataclass(frozen=True)
class Outcome:
    """What ``install`` or ``remove`` did, or would do with ``--dry-run``."""

    action: str
    before: View
    after: View
    diff: str = ""
    note: str | None = None


def shipped_text() -> str:
    """The module as this cairn ships it."""
    return resources.files(__package__).joinpath(MODULE).read_text(encoding="utf-8")


def _version(text: str) -> int | None:
    match = _OWNED.match(text)
    return int(match[1]) if match else None


def shipped_version() -> int:
    version = _version(shipped_text())
    if version is None:
        raise RuntimeError(f"the shipped {MODULE} does not start with its version line")
    return version


def _read(path: Path) -> str | None:
    """The text of ``path``, or ``None`` when there is no file."""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _classify(path: Path) -> tuple[str, int | None]:
    try:
        text = _read(path)
    except UnicodeDecodeError:
        return FOREIGN, None
    if text is None:
        return ABSENT, None
    version = _version(text)
    if version is None:
        return FOREIGN, None
    return (CURRENT if text == shipped_text() else STALE), version


@dataclass(frozen=True)
class _Check:
    """The answer of ``rex config check`` for one file."""

    actions: frozenset[str]
    problems: tuple[str, ...]


def _check(binary: str, path: Path, env: Mapping[str, str]) -> _Check:
    """Load ``path`` as Rex would, without a server. rex exits 1 when the file has errors."""
    payload = read_json(binary, ["config", "check", str(path), "--json"], env, ok=(0, 1))
    actions = payload.get("actions")
    diagnostics = payload.get("diagnostics")
    if not isinstance(actions, list) or not isinstance(diagnostics, list):
        raise RexError("rex config check printed no actions and diagnostics")
    return _Check(
        frozenset(a["name"] for a in actions if isinstance(a, dict) and "name" in a),
        tuple(
            str(d.get("message"))
            for d in diagnostics
            if isinstance(d, dict) and d.get("severity") == "error"
        ),
    )


def inspect(target: Target) -> View:
    state, version = _classify(target.module)
    problems: tuple[str, ...] = ()
    loaded: bool | None
    if not target.config.is_file():
        loaded = False  # no init.lua, so nothing loads the module
    elif target.binary is None:
        loaded = None
    else:
        checked = _check(target.binary, target.config, target.env)
        loaded, problems = ACTION in checked.actions, checked.problems
    return View(target.module, state, version, shipped_version(), loaded, problems)


def _binary(target: Target) -> str:
    if target.binary is None:
        raise AddonError(
            "rex was not found in REX_BIN_DIR or on PATH, so the change cannot be checked; "
            "run this command in a Rex pane"
        )
    if not target.config.parent.is_dir():
        raise AddonError(f"{target.config.parent} does not exist; is Rex set up on this machine?")
    return target.binary


def _put(path: Path, text: str | None) -> None:
    """Make ``path`` hold ``text``, or remove it for ``None``. A symlink stays a symlink."""
    if text is None:
        path.unlink(missing_ok=True)
        return
    mode = path.stat().st_mode & 0o777 if path.exists() else NEW_FILE_MODE
    atomic_write(path, text, mode=mode, follow_symlinks=True)


def _apply(target: Target, binary: str, old: str | None, new: str | None) -> str | None:
    """Replace the module text ``old`` with ``new``, and undo it if ``init.lua`` stops loading.

    Returns a note when the result could not be compared: an ``init.lua`` that had errors
    before the change says nothing about the change.
    """
    before = _check(binary, target.config, target.env) if target.config.is_file() else None
    _put(target.module, new)
    if before is None:
        return None
    if before.problems:
        return f"{target.config} had errors before this change: {'; '.join(before.problems)}"
    try:
        after = _check(binary, target.config, target.env)
    except RexError:
        _put(target.module, old)  # an unchecked change does not stay
        raise
    if after.problems:
        _put(target.module, old)
        raise ConfigBroken(
            f"{target.config} does not load after the change, so it was undone: "
            f"{'; '.join(after.problems)}"
        )
    return None


def _diff(path: Path, old: str | None, new: str | None) -> str:
    lines = difflib.unified_diff(
        (old or "").splitlines(keepends=True),
        (new or "").splitlines(keepends=True),
        f"a/{path}",
        f"b/{path}",
    )
    return "".join(lines)


def _foreign(view: View) -> ForeignFile:
    return ForeignFile(
        f"{view.path} was not written by cairn (it does not start with the "
        "'-- cairn:rex-addon' line); move it aside, then run the command again"
    )


def install(target: Target, *, dry_run: bool) -> Outcome:
    """Write the shipped module, or replace an older copy of it."""
    before = inspect(target)
    if before.state == FOREIGN:
        raise _foreign(before)
    if before.state == CURRENT:
        return Outcome("unchanged", before, before)
    binary = _binary(target)
    old, new = _read(target.module), shipped_text()
    diff = _diff(target.module, old, new)
    if dry_run:
        return Outcome("would write" if old is None else "would replace", before, before, diff)
    with tempfile.TemporaryDirectory() as scratch:
        draft = Path(scratch) / MODULE
        draft.write_text(new, encoding="utf-8")
        problems = _check(binary, draft, target.env).problems
    if problems:
        raise ConfigBroken(
            f"this rex does not load the shipped {MODULE}, so nothing was written: "
            f"{'; '.join(problems)}"
        )
    note = _apply(target, binary, old, new)
    return Outcome("written" if old is None else "replaced", before, inspect(target), diff, note)


def remove(target: Target, *, dry_run: bool) -> Outcome:
    """Delete the module. ``init.lua`` must not load it any more: the check undoes it if so."""
    before = inspect(target)
    if before.state == FOREIGN:
        raise _foreign(before)
    if before.state == ABSENT:
        return Outcome("absent", before, before)
    binary = _binary(target)
    old = _read(target.module)
    diff = _diff(target.module, old, None)
    if dry_run:
        return Outcome("would remove", before, before, diff)
    note = _apply(target, binary, old, None)
    return Outcome("removed", before, inspect(target), diff, note)


def _lua_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def loader_lines(cairn: Sequence[str]) -> str:
    """The lines for ``init.lua``: load the module with this cairn command, and bind a key."""
    command = (
        _lua_string(cairn[0])
        if len(cairn) == 1
        else "{ " + ", ".join(_lua_string(part) for part in cairn) + " }"
    )
    return f'require("cairn").setup{{ cairn = {command} }}\nrex.bind("ctrl+cmd+r", "{ACTION}")\n'


def _status_line(view: View) -> str:
    version = f"v{view.shipped_version}"
    if view.state == ABSENT:
        text = f"absent: no {view.path}; run 'cairn rex install'"
    elif view.state == FOREIGN:
        text = f"foreign: {view.path} was not written by cairn"
    elif view.state == STALE:
        text = (
            f"stale: v{view.installed_version} in {view.path}, {version} shipped; "
            "run 'cairn rex install'"
        )
    else:
        text = f"current: {version} in {view.path}"
    if view.state in (CURRENT, STALE):
        text += {
            True: "; init.lua loads it",
            False: "; init.lua does not load it ('cairn rex install' prints the lines)",
            None: "; not checked whether init.lua loads it (rex not found)",
        }[view.loaded]
    return f"rex add-on {text}"


def _next_steps(outcome: Outcome, target: Target) -> list[str]:
    """What the user does after ``outcome``, as lines for the terminal."""
    if outcome.action in ("removed", "would remove", "absent"):
        return []
    if outcome.after.loaded:
        return [] if outcome.action == "unchanged" else ["next: rex config reload"]
    lines = [f"add these lines to {target.config}, then run: rex config check && rex config reload"]
    lines.extend(f"  {line}" for line in loader_lines(cairn_invocation()).splitlines())
    return lines


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cairn rex",
        description=(
            "Manage cairn's add-on for the Rex terminal multiplexer: cairn.lua beside "
            "the Rex init.lua, which adds the action cairn_resume."
        ),
    )
    sub = parser.add_subparsers(dest="action", required=True)
    install_p = sub.add_parser("install", help="write the add-on, or replace an older copy")
    install_p.add_argument("--dry-run", action="store_true", help="print a diff; write nothing")
    install_p.add_argument("--json", action="store_true")
    remove_p = sub.add_parser("remove", help="delete the add-on that cairn wrote")
    remove_p.add_argument("--dry-run", action="store_true", help="print a diff; write nothing")
    remove_p.add_argument("--json", action="store_true")
    status_p = sub.add_parser("status", help="print the state of the add-on; always exits 0")
    status_p.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    target = Target.from_env(os.environ)
    try:
        if args.action == "status":
            view = inspect(target)
            print(json.dumps(view.as_json(), indent=2) if args.json else _status_line(view))
            return 0
        act = install if args.action == "install" else remove
        outcome = act(target, dry_run=args.dry_run)
    except AddonError as error:
        return errors.fail(error.code, str(error), exit=1, prefix="Error: ", as_json=args.json)
    except (RexError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    if outcome.note:
        print(f"Note: {outcome.note}", file=sys.stderr)
    steps = _next_steps(outcome, target)
    if args.json:
        payload = {
            "action": outcome.action,
            "dry_run": args.dry_run,
            "state_before": outcome.before.state,
            **outcome.after.as_json(),
            "diff": outcome.diff,
            "next": steps,
        }
        print(json.dumps(payload, indent=2))
        return 0
    if args.dry_run and outcome.diff:
        sys.stdout.write(outcome.diff)
    print(f"{outcome.action} {outcome.after.path}")
    for line in steps:
        print(line)
    return 0
