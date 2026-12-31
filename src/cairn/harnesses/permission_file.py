"""The ``permissions.allow`` and ``permissions.deny`` lists of a CLI's JSON settings file.

Claude Code (``settings.json`` in its config directory) and agy (``settings.json`` in its
app data) keep their permission rules in the same shape, so one function adds rules to
either file.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path

from ..storage import atomic_write


def ask_note(rule: str) -> str:
    """The line a command prints for a deny rule that is also in ``permissions.ask``."""
    return f"  ! {rule} is also in permissions.ask: deny wins, so the CLI refuses and does not ask"


def grant_rules(path: Path, allow: list[str], deny: list[str], *, dry_run: bool = False) -> dict:
    """Add allow and deny rules to a settings file, keeping every other setting and
    every existing rule. A deny rule whose target the user already allows explicitly
    is skipped, because deny beats allow and the grant must never silently reverse a
    choice the user made. A deny rule that is also in ``permissions.ask`` is written,
    because deny is the stricter of the two, and is named in ``deny_over_ask`` on
    every call so that the caller can say so. Returns ``{"added_allow", "added_deny",
    "skipped_deny", "deny_over_ask"}``.

    Nothing is written when nothing changes, or with ``dry_run``, so a second call is
    a no-op. A write replaces the file in one step, keeps its mode, writes through a
    symlink, and raises :class:`cairn.storage.ConcurrentChangeError` when the file
    changed after it was read (the CLI itself edits this file).
    """
    before = path.read_bytes() if path.is_file() else None
    data: dict = {}
    if before is not None:
        try:
            loaded = json.loads(before)
        except ValueError as exc:
            raise ValueError(f"{path} is not valid JSON: {exc}") from None
        if not isinstance(loaded, dict):
            raise ValueError(f"{path} must hold a JSON object")
        data = loaded
    permissions = data.setdefault("permissions", {})
    if not isinstance(permissions, dict):
        raise ValueError(f"{path}: permissions must be an object")
    current: dict[str, list] = {}
    for key in ("allow", "deny", "ask"):
        value = permissions.get(key, [])
        if not isinstance(value, list):
            raise ValueError(f"{path}: permissions.{key} must be a list")
        current[key] = value
    added_allow = [rule for rule in allow if rule not in current["allow"]]
    skipped_deny = [
        rule for rule in deny if rule in current["allow"] and rule not in current["deny"]
    ]
    added_deny = [rule for rule in deny if rule not in current["deny"] and rule not in skipped_deny]
    if (added_allow or added_deny) and not dry_run:
        # A list is created only when a rule goes into it.
        if added_allow:
            permissions["allow"] = current["allow"] + added_allow
        if added_deny:
            permissions["deny"] = current["deny"] + added_deny
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(
            path,
            json.dumps(data, indent=2, ensure_ascii=False) + "\n",
            mode=stat.S_IMODE(path.stat().st_mode) if before is not None else None,
            follow_symlinks=True,
            check_unchanged=True,
            expected=before,
        )
    return {
        "added_allow": added_allow,
        "added_deny": added_deny,
        "skipped_deny": skipped_deny,
        "deny_over_ask": [
            rule for rule in deny if rule in current["ask"] and rule not in skipped_deny
        ],
    }
