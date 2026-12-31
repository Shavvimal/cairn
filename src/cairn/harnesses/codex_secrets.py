"""The permission profiles that keep Codex away from SSH keys and dotenv files.

``cairn invoke deny-secrets`` writes them to Codex's config as one block between two
marker lines, and replaces that block when its text changes. Nothing outside the block
is touched, and ``default_permissions`` is left to the user: a ``cairn invoke codex``
round names the profile itself (:func:`cairn.harnesses.codex.secret_profile`).

Rule shapes checked on codex 0.180.0, macOS (2026-12-31), with ``codex sandbox`` and
``codex exec`` on harmless file names: a glob under ``:workspace_roots`` denies a
match at any depth of the workspace, and a glob from ``/`` denies a match anywhere. On
Linux, Codex expands a glob before the sandbox starts, so a glob from ``/`` is written
on macOS only. No Linux run is on record.
"""

from __future__ import annotations

import stat
import sys
import tomllib
from pathlib import Path

from ..storage import atomic_write
from .codex import SECRET_PROFILE_PARENTS

BLOCK_BEGIN = "# >>> cairn deny-secrets: written by 'cairn invoke deny-secrets', which replaces it"
BLOCK_END = "# <<< cairn deny-secrets"
SECRET_DIRS: tuple[str, ...] = ("~/.ssh",)
SECRET_GLOBS: tuple[str, ...] = (".env", ".env.*")


def _root_globs(root_globs: bool | None) -> bool:
    return sys.platform == "darwin" if root_globs is None else root_globs


def secret_block(
    *,
    root_globs: bool | None = None,
    dirs: tuple[str, ...] = SECRET_DIRS,
    globs: tuple[str, ...] = SECRET_GLOBS,
) -> str:
    """The block of profiles, marker lines included. ``root_globs`` adds the globs from
    ``/`` (default: on macOS only). ``dirs`` and ``globs`` are the denied names."""
    lines = [BLOCK_BEGIN]
    for name, parent in SECRET_PROFILE_PARENTS.items():
        lines += [
            f"[permissions.{name}]",
            f'description = "cairn: {parent[1:]}, with no access to SSH keys or dotenv files"',
            f'extends = "{parent}"',
            "",
            f"[permissions.{name}.filesystem]",
            *[f'"{path}" = "deny"' for path in dirs],
            *[f'"/**/{glob}" = "deny"' for glob in globs if _root_globs(root_globs)],
            "",
            f'[permissions.{name}.filesystem.":workspace_roots"]',
            *[f'"**/{glob}" = "deny"' for glob in globs],
            "",
        ]
    lines[-1] = BLOCK_END
    return "\n".join(lines)


def denied_paths(*, root_globs: bool | None = None) -> list[str]:
    """What each profile of the block denies, for a report."""
    scoped = [f"**/{glob} in the workspace" for glob in SECRET_GLOBS]
    anywhere = [f"/**/{glob}" for glob in SECRET_GLOBS if _root_globs(root_globs)]
    return [*SECRET_DIRS, *scoped, *anywhere]


def _parse(text: str, path: Path, what: str) -> dict:
    try:
        return tomllib.loads(text)
    except ValueError as exc:
        raise ValueError(f"{path} {what}: {exc}") from None


def install_secret_profiles(path: Path, *, dry_run: bool = False) -> dict:
    """Put :func:`secret_block` into the config at ``path``: append it, or replace the
    block that is there. Returns ``{"state": "written" | "updated" | "unchanged",
    "default_permissions": str | None}`` (the user's own default profile, for the report).

    Nothing is written when the block is there as it is, or with ``dry_run``. The new
    text must parse as TOML and must not define a cairn profile outside the block, else
    ``ValueError`` and no write. A write replaces the file in one step, keeps its mode,
    writes through a symlink and stops when the file changed after it was read.
    """
    before = path.read_bytes() if path.is_file() else None
    text = before.decode("utf-8") if before is not None else ""
    current = _parse(text, path, "is not valid TOML")
    block = secret_block()
    start, end = text.find(BLOCK_BEGIN), text.find(BLOCK_END)
    if (start < 0) != (end < 0) or end < start:
        raise ValueError(
            f"{path} holds a damaged cairn deny-secrets block; remove its marker lines"
        )
    if start >= 0:
        tail = text[end + len(BLOCK_END) :]
        rest = text[:start] + tail
        new_text = text[:start] + block + tail
        state = "unchanged" if new_text == text else "updated"
    else:
        rest = text
        gap = "" if not text.strip() else ("\n" if text.endswith("\n") else "\n\n")
        new_text = f"{text}{gap}{block}\n"
        state = "written"
    outside = _parse(rest, path, "is not valid TOML without cairn's block").get("permissions")
    for name in SECRET_PROFILE_PARENTS:
        if isinstance(outside, dict) and name in outside:
            raise ValueError(
                f"{path} defines permissions.{name} outside cairn's block; rename or remove it"
            )
    _parse(new_text, path, "would not be valid TOML with cairn's block")
    if state != "unchanged" and not dry_run:
        atomic_write(
            path,
            new_text,
            mode=stat.S_IMODE(path.stat().st_mode) if before is not None else None,
            follow_symlinks=True,
            check_unchanged=True,
            expected=before,
        )
    default = current.get("default_permissions")
    return {"state": state, "default_permissions": default if isinstance(default, str) else None}
