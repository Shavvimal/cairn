"""``cairn invoke deny-secrets``: deny rules for SSH keys and dotenv files, written to
the settings file that each peer CLI loads.

A peer run reads its CLI's own user settings, so a deny rule there holds for every
``cairn invoke`` round and for every other session of that CLI. The rules are
tool-permission rules, not an operating-system sandbox. The command only adds rules
that are missing, so a second run changes nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..config import CairnConfig
from ..storage import lock_path, locked
from .antigravity import secret_deny_rules
from .antigravity_registration import agy_settings
from .claude import SECRET_DENY_RULES, user_settings_path
from .permission_file import ask_note, grant_rules


@dataclass(frozen=True)
class SecretRules:
    """What keeps one peer CLI away from secrets: the settings file, the deny rules for
    it and one line on what they stop. ``uncovered`` says why cairn writes nothing."""

    path: Path | None = None
    rules: tuple[str, ...] = ()
    scope: str = ""
    uncovered: str | None = None


@dataclass(frozen=True)
class SecretReport:
    """The outcome for one peer: the lines to print, and whether its rules are in place
    (or would be, on a dry run)."""

    peer: str
    covered: bool
    lines: tuple[str, ...]


def _claude(config: CairnConfig) -> SecretRules:
    return SecretRules(
        user_settings_path(),
        SECRET_DENY_RULES,
        "Claude's file tools (Read, Edit, Write, Grep, Glob) in every Claude Code session "
        "of this user. A shell command can still read the files; Claude's sandbox setting "
        "covers that.",
    )


def _antigravity(config: CairnConfig) -> SecretRules:
    return SecretRules(
        agy_settings(config),
        tuple(secret_deny_rules()),
        "agy's file tools in the CLI and its ACP clients. A shell command that agy may "
        "run can still read the files.",
    )


def _codex(config: CairnConfig) -> SecretRules:
    return SecretRules(
        uncovered=(
            "Codex takes a file deny rule only in a permission profile, and a permission "
            "profile does not apply when --sandbox is passed, which cairn invoke does on "
            "every Codex run (developers.openai.com/codex/permissions, read 2026-12-31)"
        )
    )


def _pi(config: CairnConfig) -> SecretRules:
    return SecretRules(
        uncovered=(
            "Pi has no permission settings: a tool call runs with the rights of the account, "
            "and only a Pi extension can refuse a path. cairn installs none"
        )
    )


# One function per peer. A peer with no row is reported as not covered, and
# tests/test_secret_rules.py fails until a new peer gets its row.
RULES_BY_PEER: dict[str, Callable[[CairnConfig], SecretRules]] = {
    "claude": _claude,
    "codex": _codex,
    "antigravity": _antigravity,
    "pi": _pi,
}


def _report(peer: str, target: SecretRules, dry_run: bool) -> SecretReport:
    path = target.path
    if target.uncovered or path is None:
        reason = target.uncovered or "cairn defines no secret deny rules for it"
        return SecretReport(peer, False, (f"{peer}: not covered. {reason}.",))
    if not path.parent.is_dir():
        return SecretReport(
            peer,
            False,
            (f"{peer}: not covered. No settings directory at {path.parent}; nothing written.",),
        )
    with locked(lock_path(path, "permissions")):
        grant = grant_rules(path, [], list(target.rules), dry_run=dry_run)
    added, skipped = grant["added_deny"], grant["skipped_deny"]
    if added:
        verb = "would write" if dry_run else "wrote"
        lines = [f"{peer}: {verb} {len(added)} deny rules to {path} (existing rules untouched):"]
        lines += [f"  + deny {rule}" for rule in added]
    elif skipped:
        lines = [f"{peer}: nothing to write to {path}:"]
    else:
        lines = [f"{peer}: {path} already holds cairn's secret deny rules."]
    lines += [
        f"  - skipped deny {rule}: it is in permissions.allow, which you chose" for rule in skipped
    ]
    lines += [ask_note(rule) for rule in grant["deny_over_ask"]]
    lines.append(f"  scope: {target.scope}")
    return SecretReport(peer, not skipped, tuple(lines))


def deny_secrets(
    config: CairnConfig, peers: tuple[str, ...], *, dry_run: bool = False
) -> list[SecretReport]:
    """Add the secret deny rules to the settings file of each peer in ``peers``; one
    report per peer, in order. Only missing rules are written."""
    reports = []
    for peer in peers:
        rules = RULES_BY_PEER.get(peer)
        target = rules(config) if rules is not None else SecretRules()
        reports.append(_report(peer, target, dry_run))
    return reports
