"""In-place frontmatter mutations on already-exported session files.

These operate purely on the synced markdown (comments, status, tags, rating),
so they are source-agnostic. The caller supplies a ``find_file(session_id)``
callable that knows the source's short-id scheme; everything else is shared.

Every mutation goes through :func:`cairn.frontmatter.rewrite_preserved_tail`,
which rewrites only the preserved tail of the frontmatter block via the same
``preserved_tail`` emitter the exporter uses. That means a mutation can never
touch the conversation body (a stray ``status:`` in a transcript is safe) and a
mutated file is byte-for-byte what a fresh export would produce.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Final

from .frontmatter import (
    PLACEMENT_FIELDS,
    FrontmatterParseError,
    rewrite_preserved_tail,
)
from .registry import SOURCES
from .storage import atomic_write, document_lock, locked

# The session lifecycle vocabulary. Declared here, at the mutation boundary, so an
# invalid status is rejected no matter which caller writes it (not only the CLI).
VALID_STATUSES: Final[frozenset[str]] = frozenset({"active", "done", "blocked", "handoff"})

FindFile = Callable[[str], "Path | None"]

# Lineage roles a ``links:`` entry can carry, and the ``<source>:<id>`` reference
# shape it points at. Declared here so every writer validates links identically.
LINK_ROLES: Final[frozenset[str]] = frozenset({"parent", "child", "peer"})
_LINK_SOURCES: Final[tuple[str, ...]] = tuple(s.source for s in SOURCES if s.session_type)
LINK_REF: Final[re.Pattern[str]] = re.compile(rf"^({'|'.join(_LINK_SOURCES)}):\S+$")

# An owner label (``cairn invoke --owner``): safe to emit unquoted in front matter.
OWNER_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
# ``cairn routine run`` invokes its peer with ``--owner routine:<name>``; the digest
# leaves sessions with this owner prefix out of the next day's input.
ROUTINE_OWNER_PREFIX: Final[str] = "routine:"


def valid_owner(owner: str) -> bool:
    """Whether ``owner`` is an owner label: :data:`OWNER_RE`, and never the YAML null
    spellings that ``preserved_tail`` would drop."""
    return bool(OWNER_RE.match(owner)) and owner.lower() not in ("null", "none")


def invalid_owner_message(owner: str) -> str:
    """Canonical error text for an owner label outside :data:`OWNER_RE`."""
    return (
        "--owner must be 1 to 128 characters from A-Z, a-z, 0-9, '.', '_', ':' and '-', "
        f"got {owner!r}"
    )


def is_valid_status(status: str) -> bool:
    """Whether ``status`` is a recognised session lifecycle status (see VALID_STATUSES)."""
    return status in VALID_STATUSES


def invalid_status_message(status: str) -> str:
    """Canonical error text for a status outside VALID_STATUSES.

    Single source for the wording so every caller (the ``log`` CLI pre-check and
    :func:`set_session_status`) rejects an invalid status identically.
    """
    valid = ", ".join(sorted(VALID_STATUSES))
    return f"invalid status {status!r}. Must be one of: {valid}"


def locate(find_file: FindFile, session_id: str) -> Path | None:
    """The session's exported file, or ``None`` with the reason on stderr.

    An ambiguous id (``FileExistsError`` from ``find_file``) and a missing file are
    both refused here, so every in-place writer reports them with the same words.
    """
    try:
        session_file = find_file(session_id)
    except FileExistsError as e:
        print(f"Error: {e}", file=sys.stderr)
        return None
    if not session_file or not session_file.exists():
        print(f"Error: Session file not found for {session_id[:8]}", file=sys.stderr)
        return None
    return session_file


def _mutate_file(find_file: FindFile, session_id: str, mutate: Callable[[dict], None]) -> bool:
    """Locate the session file, apply ``mutate`` to its frontmatter, write it back.

    Returns False (with a message on stderr) if the file is missing, has no
    frontmatter block, has unparseable frontmatter, or its short id is ambiguous -
    we never silently no-op.
    """
    session_file = locate(find_file, session_id)
    if session_file is None:
        return False

    with locked(document_lock(session_file)):
        # Preserve transcript characters exactly: converting CRLF would invalidate
        # length-framed turns even though this mutation only changes frontmatter.
        with session_file.open(encoding="utf-8", newline="") as handle:
            content = handle.read()
        try:
            new_content = rewrite_preserved_tail(content, mutate)
        except FrontmatterParseError as e:
            print(f"Error: cannot parse frontmatter in {session_file.name}: {e}", file=sys.stderr)
            return False
        if new_content is None:
            print(f"Error: No frontmatter block in {session_file.name}", file=sys.stderr)
            return False

        atomic_write(session_file, new_content)

    return True


def add_comment(find_file: FindFile, session_id: str, text: str) -> bool:
    """Append a timestamped comment to a session's frontmatter."""
    entry = f"[{datetime.now().strftime('%Y-%m-%d %H:%M')}] {text}"

    def mutate(fm: dict) -> None:
        existing = fm.get("comments") or ""
        fm["comments"] = f"{existing}\n{entry}" if existing else entry

    if _mutate_file(find_file, session_id, mutate):
        print(f"Added comment: {entry}")
        return True
    return False


def set_session_status(find_file: FindFile, session_id: str, status: str) -> bool:
    """Set the session status in frontmatter (must be one of VALID_STATUSES)."""
    if not is_valid_status(status):
        print(f"Error: {invalid_status_message(status)}", file=sys.stderr)
        return False

    def mutate(fm: dict) -> None:
        fm["status"] = status

    return _mutate_file(find_file, session_id, mutate)


def set_session_rating(find_file: FindFile, session_id: str, rating: int) -> bool:
    """Set the session rating in frontmatter (1-10)."""
    if not 1 <= rating <= 10:
        print(f"Error: Rating must be 1-10, got {rating}", file=sys.stderr)
        return False

    def mutate(fm: dict) -> None:
        fm["rating"] = rating

    return _mutate_file(find_file, session_id, mutate)


def set_session_tags(find_file: FindFile, session_id: str, tags: list[str]) -> bool:
    """Set the session tags in frontmatter.

    Newlines are stripped from each tag so a tag value can never inject a new
    top-level frontmatter key.
    """
    clean = [t.replace("\n", " ").strip() for t in tags]
    clean = [t for t in clean if t]

    def mutate(fm: dict) -> None:
        fm["tags"] = clean

    return _mutate_file(find_file, session_id, mutate)


def bare_link(item: object) -> str:
    """One ``links:`` entry without surrounding quotes or stray whitespace."""
    text = str(item).strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    return text.strip()


def add_link(find_file: FindFile, session_id: str, role: str, ref: str) -> bool:
    """Append a ``"<role> <source>:<id>"`` entry to a session's ``links:`` list.

    ``role`` must be one of LINK_ROLES and ``ref`` must match ``<source>:<id>``
    for a known source. Newlines are stripped so a link can never inject a new
    frontmatter key. Idempotent: an entry that is already present returns True
    without a message.
    """
    role = role.replace("\n", " ").strip()
    ref = ref.replace("\n", "").replace("\r", "").strip()
    if role not in LINK_ROLES:
        valid = ", ".join(sorted(LINK_ROLES))
        print(f"Error: invalid link role {role!r}. Must be one of: {valid}", file=sys.stderr)
        return False
    if not LINK_REF.match(ref):
        print(
            f"Error: invalid link reference {ref!r}. Expected <{'|'.join(_LINK_SOURCES)}>:<id>",
            file=sys.stderr,
        )
        return False
    entry = f"{role} {ref}"
    added = False

    def mutate(fm: dict) -> None:
        nonlocal added
        existing = fm.get("links")
        # A hand-edited quoted entry ("peer claude:x") parses with its quotes; compare
        # and store the bare form so one relationship can never appear twice.
        links = [bare_link(item) for item in existing] if isinstance(existing, list) else []
        if entry not in links:
            links.append(entry)
            added = True
        fm["links"] = links

    if not _mutate_file(find_file, session_id, mutate):
        return False
    if added:
        print(f"Added link: {entry}")
    return True


def set_owner(find_file: FindFile, session_id: str, owner: str) -> bool:
    """Set the owner label (``owner:`` in the preserved tail) of a session document.

    Newlines are stripped and the label must match :data:`OWNER_RE`. Idempotent.
    """
    owner = owner.replace("\n", "").replace("\r", "").strip()
    if not valid_owner(owner):
        print(f"Error: {invalid_owner_message(owner)}", file=sys.stderr)
        return False

    def mutate(fm: dict) -> None:
        fm["owner"] = owner

    return _mutate_file(find_file, session_id, mutate)


def _one_line(value: str) -> bool:
    """Whether ``value`` is text that fits one front-matter line as it is."""
    return bool(value.strip()) and value.isprintable()


def set_placement(find_file: FindFile, session_id: str, fields: Mapping[str, str | None]) -> bool:
    """Replace the placement keys (:data:`cairn.frontmatter.PLACEMENT_FIELDS`) of a session.

    ``fields`` names every placement key. A ``None`` value removes its key, so a
    placement never keeps a part of an older one. There is one exception: a placement
    without a session, in the pane that the document already names, keeps the stored
    session and its label. The pane is where it was and the multiplexer could not be
    asked this time (the pane closes with its agent), so the stored session is the
    last one known. A placement with a session always replaces the label too. A value that is blank or holds a
    character that does not print (a control character, a line break) is refused: it
    could not stay one line.
    """
    if set(fields) != set(PLACEMENT_FIELDS):
        print(f"Error: a placement names exactly {', '.join(PLACEMENT_FIELDS)}", file=sys.stderr)
        return False
    for key, value in fields.items():
        if value is not None and not _one_line(value):
            print(f"Error: invalid {key} {value!r}: must be one line of text", file=sys.stderr)
            return False

    def mutate(fm: dict) -> None:
        multiplexer, pane, session, label = PLACEMENT_FIELDS
        same_pane = all(
            fields[key] is not None and fm.get(key) == fields[key] for key in (multiplexer, pane)
        )
        kept = (session, label) if same_pane and fields[session] is None else ()
        for key, value in fields.items():
            if value is not None:
                fm[key] = value
            elif key not in kept:
                fm.pop(key, None)

    return _mutate_file(find_file, session_id, mutate)


__all__ = [
    "LINK_REF",
    "LINK_ROLES",
    "OWNER_RE",
    "ROUTINE_OWNER_PREFIX",
    "VALID_STATUSES",
    "add_comment",
    "add_link",
    "bare_link",
    "invalid_owner_message",
    "invalid_status_message",
    "is_valid_status",
    "locate",
    "set_owner",
    "set_placement",
    "set_session_rating",
    "set_session_status",
    "set_session_tags",
    "valid_owner",
]
