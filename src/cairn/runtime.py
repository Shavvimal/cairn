"""Resolve and record the environment shared by background sync entry points."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from .config import CairnConfig
from .harnesses.claude import claude_home
from .harnesses.codex_models import codex_home


def _qmd_locations() -> tuple[Path, Path]:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    cache_home = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    config_dir = Path(os.environ.get("QMD_CONFIG_DIR") or config_home / "qmd")
    database = Path(os.environ.get("INDEX_PATH") or cache_home / "qmd/index.sqlite")
    return config_dir, database


def qmd_resources() -> tuple[Path, Path]:
    """Canonical config and database paths for QMD's default index.

    QMD selects its configuration and database independently. In particular,
    QMD_CONFIG_DIR does not relocate the database; XDG_CACHE_HOME/INDEX_PATH do.
    Cairn invokes the default index (it does not pass QMD's --index option).
    """
    config_dir, database = _qmd_locations()
    return (config_dir / "index.yml").resolve(), database.resolve()


def cairn_invocation() -> list[str]:
    """A PATH-independent way to invoke the ``cairn`` CLI from cron or launchd.

    Prefer the installed console script's absolute path; fall back to
    ``<python> -m cairn`` (``sys.executable`` is always absolute).
    """
    found = shutil.which("cairn")
    return [found] if found else [sys.executable, "-m", "cairn"]


def sync_log(config: CairnConfig) -> Path:
    """The sync log path (under the configured ``data_root``)."""
    return config.data_root / "logs" / "context-sync.log"


def background_environment(config: CairnConfig, *, pin_agent_homes: bool = False) -> dict[str, str]:
    """Pin effective defaults as well as overrides, independent of the host's env.

    Absolute paths also keep relative environment overrides stable when a worker
    changes its cwd. Only the runtime settings we need are recorded, never secrets.

    ``CODEX_HOME`` and ``CLAUDE_CONFIG_DIR`` are recorded only when the host sets
    them, unless ``pin_agent_homes`` pins their defaults too. Pinning them changes
    where a peer CLI finds its login: with ``CLAUDE_CONFIG_DIR`` exported, ``claude
    -p`` reads ``<dir>/.claude.json`` instead of ``~/.claude.json`` and reports
    ``Not logged in``. So no caller pins them by default.
    """
    config_dir, database = _qmd_locations()
    # Each agent home comes from its one reader (which expands a leading tilde), so the
    # pinned value names the directory that the adapters use.
    homes: dict[str, Path | None] = {
        "XDG_CONFIG_HOME": Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"),
        "XDG_CACHE_HOME": Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"),
        "CODEX_HOME": codex_home() if pin_agent_homes or os.environ.get("CODEX_HOME") else None,
        "CLAUDE_CONFIG_DIR": (
            claude_home() if pin_agent_homes or os.environ.get("CLAUDE_CONFIG_DIR") else None
        ),
    }
    resolved = {key: str(path.resolve()) for key, path in homes.items() if path is not None}
    return {
        "CAIRN_CONFIG": str(config.config_path.resolve()),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        **resolved,
        # Resolve the directory, not index.yml itself: the file may be a symlink
        # to a differently named YAML file. QMD must still open that same link.
        "QMD_CONFIG_DIR": str(config_dir.resolve()),
        "INDEX_PATH": str(database.resolve()),
    }
