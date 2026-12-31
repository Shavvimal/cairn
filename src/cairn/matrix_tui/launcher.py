"""Start the matrix TUI: the TypeScript app in this directory, run by Node.js.

The app ships in the wheel as source. Node.js (24 or later) runs a TypeScript file as it
is, but it finds the app's package (``tui``) in a ``node_modules`` directory beside
the file, and a wheel has none. So the first run copies the app into the cairn state
directory and installs there what its lockfile names: ``npm ci`` with no install
script, no optional package and no development package. A stamp records what was
copied, so a later run starts at once and a new cairn version copies again. A lock
keeps two first runs from installing into one directory at the same time.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

from ..storage import lock_path, locked

APP_SOURCE = Path(__file__).parent
ENTRY_NAME = "main.ts"
MANIFEST_NAMES = ("package.json", "package-lock.json")
STAMP_NAME = "cairn-stamp.json"
NODE_MAJOR_MIN = 24
# No install script runs, and the optional packages (a native compiler the library can
# use, hundreds of megabytes) and the development packages stay out.
INSTALL_ARGS = (
    "ci",
    "--ignore-scripts",
    "--omit=optional",
    "--omit=dev",
    "--no-audit",
    "--no-fund",
)
INSTALL_TIMEOUT_S = 300
PLAIN_COMMAND = "cairn invoke matrix"


class TuiUnavailable(Exception):
    """The TUI cannot start on this machine. The message names the cause and the next step."""


def app_files(source: Path) -> list[Path]:
    """The files the app runs from: its TypeScript without the tests, and the two
    manifests ``npm ci`` reads."""
    return sorted(
        path
        for path in source.iterdir()
        if path.is_file()
        and (
            path.name in MANIFEST_NAMES
            or (path.suffix == ".ts" and not path.name.endswith(".test.ts"))
        )
    )


def _digest(paths: Sequence[Path]) -> str:
    """One SHA-256 over the name and the bytes of each file, in order."""
    digest = hashlib.sha256()
    for path in paths:
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def node_major(node: str) -> int | None:
    """The major version ``node --version`` prints (``v24.1.0`` is 24), or ``None`` when
    it prints no version."""
    try:
        shown = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10)
        return int(shown.stdout.strip().removeprefix("v").split(".")[0])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _install(target: Path) -> None:
    """Run ``npm ci`` in ``target``. Raises :class:`TuiUnavailable` when npm is missing
    or the install fails."""
    npm = shutil.which("npm")
    if npm is None:
        raise TuiUnavailable(
            f"npm is not on PATH; the first run installs the TUI's packages with it. "
            f"The same data without the TUI: {PLAIN_COMMAND}"
        )
    print(f"cairn: first run of the TUI: npm {' '.join(INSTALL_ARGS)} in {target}", file=sys.stderr)
    try:
        done = subprocess.run(
            [npm, *INSTALL_ARGS],
            cwd=target,
            capture_output=True,
            text=True,
            timeout=INSTALL_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TuiUnavailable(f"npm ci did not finish in {target}: {exc}") from None
    if done.returncode != 0:
        tail = " | ".join((done.stderr or done.stdout).strip().splitlines()[-3:])
        raise TuiUnavailable(f"npm ci failed in {target} (exit {done.returncode}): {tail}")


def prepare(source: Path, target: Path) -> None:
    """Make ``target`` a copy of the app that Node.js can run: the files of
    :func:`app_files` and the packages of the lockfile. It does nothing when the stamp
    in ``target`` matches ``source``, and installs again only when the lockfile changed."""
    files = app_files(source)
    stamp = {
        "files": _digest(files),
        "lock": _digest([path for path in files if path.name in MANIFEST_NAMES]),
    }
    stamp_path = target / STAMP_NAME
    try:
        recorded = json.loads(stamp_path.read_text())
    except (OSError, ValueError):
        recorded = None
    if not isinstance(recorded, dict):
        recorded = {}
    installed = (target / "node_modules").is_dir() and recorded.get("lock") == stamp["lock"]
    if installed and recorded == stamp:
        return
    target.mkdir(parents=True, exist_ok=True)
    # Removed first: from here the directory matches no stamp until the new one is
    # written, so a copy or an install that stops half way is done again.
    stamp_path.unlink(missing_ok=True)
    for stale in target.glob("*.ts"):
        stale.unlink()
    for path in files:
        shutil.copyfile(path, target / path.name)
    if not installed:
        _install(target)
    stamp_path.write_text(json.dumps(stamp))


def start(engine: Sequence[str], state: Path) -> NoReturn:
    """Replace this process with the TUI. ``engine`` is the command that runs this cairn
    (the app calls it for the matrix); ``state`` is the directory the runnable copy is
    kept in. Raises :class:`TuiUnavailable` before anything is installed or replaced."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise TuiUnavailable(
            f"the TUI needs a terminal. The same data without the TUI: {PLAIN_COMMAND}"
        )
    node = shutil.which("node")
    major = node_major(node) if node else None
    if node is None or major is None or major < NODE_MAJOR_MIN:
        found = "no node on PATH" if node is None else f"{node} is version {major}"
        raise TuiUnavailable(
            f"the TUI needs Node.js {NODE_MAJOR_MIN} or later ({found}). "
            f"The same data without the TUI: {PLAIN_COMMAND}"
        )
    if state.is_symlink():
        raise TuiUnavailable(f"{state} is a symlink; the TUI is copied into a real directory")
    try:
        with locked(lock_path(state, "matrix-tui")):
            prepare(APP_SOURCE, state)
    except OSError as exc:
        raise TuiUnavailable(
            f"the TUI cannot be copied into {state}: {exc}. "
            f"The same data without the TUI: {PLAIN_COMMAND}"
        ) from None
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(node, [node, str(state / ENTRY_NAME), *engine])


__all__ = ["TuiUnavailable", "app_files", "node_major", "prepare", "start"]
