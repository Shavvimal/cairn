"""``cairn invoke deny-secrets``: keep each peer CLI away from SSH keys and dotenv files,
through that CLI's own user settings.

A peer run loads the user settings of its CLI, so what is written there holds for every
``cairn invoke`` round and for every other session of that CLI. Each CLI takes it in its
own form: deny rules in a JSON settings file (Claude Code, agy), permission profiles in
a config block (Codex), an extension file (Pi). None of them is an operating-system
sandbox for the whole process. The command writes only what is missing, so a second
run changes nothing.
"""

from __future__ import annotations

import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..config import CairnConfig
from ..storage import atomic_write, lock_path, locked
from .antigravity import secret_deny_rules
from .antigravity_registration import agy_settings
from .claude import SECRET_DENY_RULES, user_settings_path
from .codex import SECRET_PROFILES, config_path
from .codex_secrets import denied_paths, install_secret_profiles
from .permission_file import ask_note, grant_rules
from .pi import SECRET_EXTENSION, SECRET_EXTENSION_NAME, agent_dir


@dataclass(frozen=True)
class SecretReport:
    """The outcome for one peer: the lines to print, and whether its rules are in place
    (or would be, on a dry run)."""

    peer: str
    covered: bool
    lines: tuple[str, ...]


def _no_directory(peer: str, directory: Path) -> SecretReport:
    line = f"{peer}: not covered. No settings directory at {directory}; nothing written."
    return SecretReport(peer, False, (line,))


def _json_rules(
    peer: str, path: Path, rules: tuple[str, ...], scope: str, dry_run: bool
) -> SecretReport:
    """Add deny rules to the ``permissions.deny`` list of a JSON settings file."""
    if not path.parent.is_dir():
        return _no_directory(peer, path.parent)
    with locked(lock_path(path, "permissions")):
        grant = grant_rules(path, [], list(rules), dry_run=dry_run)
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
    lines.append(f"  scope: {scope}")
    return SecretReport(peer, not skipped, tuple(lines))


def _claude(config: CairnConfig, dry_run: bool) -> SecretReport:
    return _json_rules(
        "claude",
        user_settings_path(),
        SECRET_DENY_RULES,
        "Claude's file tools (Read, Edit, Write, Grep, Glob) in every Claude Code session "
        "of this user. A shell command can still read the files; Claude's sandbox setting "
        "covers that.",
        dry_run,
    )


def _antigravity(config: CairnConfig, dry_run: bool) -> SecretReport:
    return _json_rules(
        "antigravity",
        agy_settings(config),
        tuple(secret_deny_rules()),
        "agy's file tools in the CLI and its ACP clients. A shell command that agy may "
        "run can still read the files.",
        dry_run,
    )


def _codex(config: CairnConfig, dry_run: bool) -> SecretReport:
    """Write the permission profiles that a ``review`` or ``edit`` round then names."""
    path = config_path()
    if not path.parent.is_dir():
        return _no_directory("codex", path.parent)
    with locked(lock_path(path, "permissions")):
        result = install_secret_profiles(path, dry_run=dry_run)
    names = " and ".join(SECRET_PROFILES.values())
    if result["state"] == "unchanged":
        lines = [f"codex: {path} already holds cairn's permission profiles ({names})."]
    else:
        verb = {"written": "wrote", "updated": "replaced"}[result["state"]]
        if dry_run:
            verb = {"written": "would write", "updated": "would replace"}[result["state"]]
        lines = [f"codex: {verb} the permission profiles {names} in {path}:"]
        lines += [f"  + deny {denied}" for denied in denied_paths()]
    default = result["default_permissions"]
    if default is None:
        lines.append(
            "  ! your own Codex sessions do not use these profiles. To use one there, add "
            f'this line at the top of the file: default_permissions = "{SECRET_PROFILES["edit"]}"'
        )
    elif default not in SECRET_PROFILES.values():
        lines.append(
            f'  ! your own Codex sessions run under default_permissions = "{default}", '
            "which cairn does not change or check"
        )
    lines.append(
        "  scope: the sandbox of each shell command in a 'cairn invoke codex' round with "
        "--profile review or edit, which names the profile in place of --sandbox. A round "
        "with --profile full, with --sandbox, or with a config profile that has --add-dir "
        "runs without it."
    )
    return SecretReport("codex", True, tuple(lines))


def _pi(config: CairnConfig, dry_run: bool) -> SecretReport:
    """Copy cairn's extension into Pi's extension directory, which every Pi session loads."""
    home = agent_dir()
    if not home.is_dir():
        return _no_directory("pi", home)
    target = home / "extensions" / SECRET_EXTENSION_NAME
    wanted = SECRET_EXTENSION.read_bytes()
    with locked(lock_path(target, "permissions")):
        before = target.read_bytes() if target.is_file() else None
        if before == wanted:
            lines = [f"pi: {target} already holds cairn's deny-secrets extension."]
        else:
            verb = "replaced" if before is not None else "wrote"
            if dry_run:
                verb = "would replace" if before is not None else "would write"
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                atomic_write(
                    target,
                    wanted.decode("utf-8"),
                    mode=stat.S_IMODE(target.stat().st_mode) if before is not None else 0o644,
                    follow_symlinks=True,
                    check_unchanged=True,
                    expected=before,
                )
            lines = [f"pi: {verb} the extension {target}:"]
            lines += ["  + deny ~/.ssh", "  + deny .env and .env.* files"]
    lines.append(
        "  scope: the tool calls of every Pi session of this user, a 'cairn invoke pi' round "
        "included, that name ~/.ssh or a dotenv file by path or in a shell command. Best "
        "effort: a command that builds the path when it runs is not seen."
    )
    return SecretReport("pi", True, tuple(lines))


# One function per peer. A peer with no row is reported as not covered, and
# tests/test_secret_rules.py fails until a new peer gets its row.
RULES_BY_PEER: dict[str, Callable[[CairnConfig, bool], SecretReport]] = {
    "claude": _claude,
    "codex": _codex,
    "antigravity": _antigravity,
    "pi": _pi,
}


def deny_secrets(
    config: CairnConfig, peers: tuple[str, ...], *, dry_run: bool = False
) -> list[SecretReport]:
    """Put the secret rules into the user settings of each peer in ``peers``; one report
    per peer, in order. Only what is missing is written."""
    reports = []
    for peer in peers:
        rules = RULES_BY_PEER.get(peer)
        if rules is None:
            line = f"{peer}: not covered. cairn defines no secret deny rules for it."
            reports.append(SecretReport(peer, False, (line,)))
        else:
            reports.append(rules(config, dry_run))
    return reports
