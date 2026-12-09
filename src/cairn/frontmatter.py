"""Frontmatter parsing, preserved-field handling, and shared document assembly.

Two halves of every exported session file are source-agnostic:

1. The **preserved tail** of the frontmatter - ``status``, ``tags``, ``rating``,
   ``comments``, ``projects`` and (only when non-empty) ``links``, ``owner`` and the
   placement keys - which is round-tripped identically across syncs so user edits
   survive. Every adapter emits these the same way.
2. The **My Notes** block and the trailing ``## Conversation`` body.

Each adapter owns only its frontmatter *head* (the per-source fields like
``session_id``/``composer_id``, ``repo``, ``model`` …) and any body sections
between the title and My Notes (Summary/Skills/Artifacts). It delegates the rest
to the helpers here so the shared format stays in one place.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PRESERVED_SECTION = "## My Notes"
# The decisions table: preserved like My Notes, but only directly after it.
DECISIONS_SECTION = "## Decisions"
# A ``(start, end)`` range of line indexes, end exclusive.
Span = tuple[int, int]

_DOCUMENT_RE = re.compile(r"\A(---\n)(.*?)(\n---\n)(.*)\Z", re.DOTALL)
# The fields of the preserved tail of a head, in the order preserved_tail() writes them.
# They survive a re-sync, so manual edits stay. ``title`` is preserved apart from them,
# through resolve_title() in each adapter's head.
# Where the session ran in a terminal multiplexer (``cairn.multiplexers.Placement``): the
# session-end hook sets these keys, and no export can compute them again.
PLACEMENT_FIELDS = (
    "multiplexer",
    "multiplexer_pane",
    "multiplexer_session",
    "multiplexer_session_label",
)
TAIL_FIELDS = (
    "status",
    "tags",
    "rating",
    "comments",
    "projects",
    "links",
    "owner",
    *PLACEMENT_FIELDS,
)
_TAIL_KEYS = tuple(f"{name}:" for name in TAIL_FIELDS)


class FrontmatterParseError(ValueError):
    """A frontmatter block contains YAML this parser cannot faithfully round-trip.

    Raised instead of silently mis-parsing constructs outside the small block-style
    dialect cairn emits (flow sequences, flow mappings, folded scalars, nested
    mappings). Failing loudly here is what protects the round-trip guarantee - a
    silently dropped or mangled field would corrupt a user's preserved edits.
    """


def escape_scalar(value: str) -> str:
    r"""Escape ``"`` as ``\"`` for a double-quoted frontmatter scalar.

    Quote-only (backslashes are left as-is) so it is the exact inverse of
    :func:`_unescape_scalar`: a title round-trips to a fixed point instead of
    accumulating a backslash on every sync, and existing files - which were
    written under this same quote-only scheme - re-export byte-for-byte.
    """
    return value.replace('"', '\\"')


def _unescape_scalar(value: str) -> str:
    r"""Reverse :func:`escape_scalar` - collapse ``\"`` back to ``"``."""
    return value.replace('\\"', '"')


def parse_frontmatter(content: str) -> dict:
    """Parse the leading frontmatter block into a dict.

    Supports exactly the block-style dialect cairn emits: ``key: value`` scalars
    (optionally double-quoted), block sequences (``key:`` followed by ``  - item``
    lines), empty sequences (``key: []``), and block scalars (``key: |``).

    Returns ``{}`` when there is no frontmatter block (so callers scanning a tree
    can treat a non-session file as "no fields"). Raises :class:`FrontmatterParseError`
    on YAML this parser cannot faithfully round-trip - flow sequences/mappings,
    folded scalars, nested mappings - rather than silently mis-parsing them.
    """
    frontmatter: dict = {}
    match = re.match(r"^---\n(.*?)\n---\n", content, re.DOTALL)
    if not match:
        return frontmatter

    fm_text = match.group(1)
    current_key = None
    current_array = None
    multiline_value: list[str] = []
    in_multiline = False

    for lineno, line in enumerate(fm_text.split("\n"), 1):
        # Continuation of a block scalar (``key: |``).
        if in_multiline:
            if line.startswith("  ") or line == "":
                multiline_value.append(line[2:] if line.startswith("  ") else "")
                continue
            frontmatter[current_key] = "\n".join(multiline_value).rstrip()
            in_multiline = False
            multiline_value = []

        # Block sequence item.
        if line.startswith("  - "):
            if current_array is None:
                raise FrontmatterParseError(
                    f"frontmatter line {lineno}: list item without a preceding key: {line!r}"
                )
            if not isinstance(frontmatter.get(current_array), list):
                frontmatter[current_array] = []
            item = line[4:].strip()
            if len(item) >= 2 and item[0] == '"' and item[-1] == '"':
                item = _unescape_scalar(item[1:-1])
            frontmatter[current_array].append(item)
            continue

        if not line.strip():
            continue

        # Any other indentation is a construct we don't model (e.g. a nested mapping).
        if line.startswith(" "):
            raise FrontmatterParseError(
                f"frontmatter line {lineno}: unsupported indented construct: {line!r}"
            )

        if ":" not in line:
            raise FrontmatterParseError(
                f"frontmatter line {lineno}: expected 'key: value', got {line!r}"
            )

        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        current_key = key

        if value == "|":
            in_multiline = True
            multiline_value = []
            current_array = None
        elif value == "" or value == "[]":
            current_array = key
            frontmatter[key] = [] if value == "[]" else value
        elif value[0] in "[{" or value == ">":
            raise FrontmatterParseError(
                f"frontmatter line {lineno}: flow/folded YAML is unsupported; "
                f"use block style: {line!r}"
            )
        else:
            current_array = None
            if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
                value = _unescape_scalar(value[1:-1])
            frontmatter[key] = value

    if in_multiline:
        frontmatter[current_key] = "\n".join(multiline_value).rstrip()

    return frontmatter


# A frontmatter block larger than this is not something cairn ever writes; refuse
# rather than read an arbitrarily large file looking for a closing fence.
MAX_FRONTMATTER_BYTES = 4 * 1024 * 1024


def read_frontmatter_head(path: Path, limit: int = MAX_FRONTMATTER_BYTES) -> dict:
    """Parse a file's frontmatter by reading only up to its closing fence.

    Behaves like ``parse_frontmatter(path.read_text())`` for every file cairn
    writes, without reading the (often multi-megabyte) body. A file without an
    opening fence yields ``{}``; a block that exceeds ``limit`` raises
    :class:`FrontmatterParseError` instead of scanning the whole file.
    """
    with path.open(encoding="utf-8") as handle:
        first = handle.readline()
        if first != "---\n":
            return {}
        parts = [first]
        total = len(first)
        for line in handle:
            parts.append(line)
            total += len(line)
            if line == "---\n":
                break
            if total > limit:
                raise FrontmatterParseError(f"frontmatter block exceeds {limit} bytes")
    return parse_frontmatter("".join(parts))


def extract_annotations(
    content: str, *, conversation_heading: str | None = "## Conversation"
) -> str | None:
    """The preserved annotation block: My Notes, then ``## Decisions`` when it follows.

    Each part is right-stripped and the two are joined by one blank line, so a
    document rendered from this value (through :func:`notes_block`) gives the same
    value again. Without a Decisions section the result is My Notes alone.

    A ``## `` heading inside a fenced code block does not end the section. A fence
    left open to the end of the file is treated as plain text instead: otherwise
    the section would swallow the conversation that follows it, and every export
    would append one more copy of that conversation to the file.

    Chat sources stop before their conversation so transcript text cannot become
    annotations. Meetings pass ``None``: their native notes and summaries precede
    My Notes and may legitimately contain any heading, including Conversation.
    """
    lines = content.splitlines()
    notes, decisions = scan_annotations(lines, conversation_heading=conversation_heading)
    text = _section_text(lines, notes)
    if text is None or decisions is None:
        return text
    return f"{text}\n\n{_section_text(lines, decisions)}"


def _section_text(lines: list[str], span: Span | None) -> str | None:
    return "\n".join(lines[span[0] : span[1]]).rstrip() if span is not None else None


def scan_annotations(
    lines: list[str], *, conversation_heading: str | None = "## Conversation"
) -> tuple[Span | None, Span | None]:
    """The ``(start, end)`` line ranges of My Notes and of the Decisions section.

    ``lines`` may carry their line endings (``splitlines(keepends=True)``) or not.
    My Notes runs from its heading to the next ``## `` line outside a fence. A
    Decisions section counts only when its heading is the line where My Notes ends,
    so a ``## Decisions`` line in a summary, in meeting notes or in a conversation is
    never captured. It runs to the next ``## `` line outside a fence, or to the end.
    Each scan falls back to a scan without fences when a fence is left open.
    """
    bare = [bare_line(line) for line in lines]
    notes = _scan_my_notes(bare, track_fences=True, conversation_heading=conversation_heading)
    if notes == "unclosed":
        notes = _scan_my_notes(bare, track_fences=False, conversation_heading=conversation_heading)
    if not isinstance(notes, tuple):
        return None, None
    end = notes[1]
    if end >= len(bare) or bare[end] != DECISIONS_SECTION:
        return notes, None
    decisions_end = _section_end(bare, end + 1, track_fences=True, anchor=conversation_heading)
    if decisions_end is None:
        decisions_end = _section_end(bare, end + 1, track_fences=False)
    assert decisions_end is not None  # the scan without fences always ends
    return notes, (end, decisions_end)


_TURN_MARKER = "<!-- cairn:turn "
LINE_BREAKS = "\r\n\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"


def bare_line(line: str) -> str:
    """``line`` without the line break that ``splitlines(keepends=True)`` kept."""
    return line.rstrip(LINE_BREAKS)


def _fence_token(line: str) -> str | None:
    match = re.match(r"(`{3,}|~{3,})", line.lstrip())
    return match[1] if match else None


def _scan_my_notes(
    lines: list[str], *, track_fences: bool, conversation_heading: str | None
) -> Span | str | None:
    """My Notes as a line range, ``None`` when absent, or ``"unclosed"`` (fence open)."""
    start = None
    fence = None
    for index, line in enumerate(lines):
        if track_fences:
            token = _fence_token(line)
            if token:
                if fence is None:
                    fence = token
                elif token[0] == fence[0] and len(token) >= len(fence):
                    fence = None
                continue
            if fence is not None:
                continue
        if start is None:
            if line == conversation_heading:
                return None
            if line == PRESERVED_SECTION:
                start = index
        elif line.startswith("## "):
            return start, index
    if start is not None and fence is not None:
        return "unclosed"
    return (start, len(lines)) if start is not None else None


def _section_end(
    lines: list[str], begin: int, *, track_fences: bool, anchor: str | None = None
) -> int | None:
    """The index of the next ``## `` line at or after ``begin`` outside a fence, the
    line count at the end, or ``None`` when a fence is left open to the end.

    An ``anchor`` heading followed by a blank line and a turn marker (the frame anchor)
    ends the section even inside a fence, so a fence left open in the section cannot
    pair with the conversation's fences and pull the conversation in."""
    fence = None
    for index in range(begin, len(lines)):
        line = lines[index]
        if anchor is not None and line == anchor and _turn_follows(lines, index):
            return index
        if track_fences:
            token = _fence_token(line)
            if token:
                if fence is None:
                    fence = token
                elif token[0] == fence[0] and len(token) >= len(fence):
                    fence = None
                continue
            if fence is not None:
                continue
        if line.startswith("## "):
            return index
    return None if fence is not None else len(lines)


def _turn_follows(lines: list[str], index: int) -> bool:
    following = lines[index + 1 : index + 3]
    return len(following) == 2 and following[0] == "" and following[1].startswith(_TURN_MARKER)


def read_prefix(path: Path, heading: str | None) -> str:
    """The text before the frame anchor, read line by line.

    The anchor is the first ``heading`` line outside a fence that is followed by a
    blank line and a turn marker, or that ends the file: the rule of
    :func:`cairn.frames.locate`. The whole file when ``heading`` is ``None`` or no
    anchor is found.
    """
    parts: list[str] = []
    fence: str | None = None
    anchor = -1  # index in ``parts`` of a candidate heading line
    with path.open(encoding="utf-8", newline="") as handle:
        for line in handle:
            if anchor >= 0:
                seen = len(parts) - anchor  # lines read since the heading
                if seen == 1 and line == "\n":
                    parts.append(line)
                    continue
                if seen == 2 and line.startswith(_TURN_MARKER):
                    return "".join(parts[:anchor])
                anchor = -1
            bare = bare_line(line)
            token = _fence_token(bare)
            if token:
                if fence is None:
                    fence = token
                elif token[0] == fence[0] and len(token) >= len(fence):
                    fence = None
            elif fence is None and heading is not None and line == heading + "\n":
                anchor = len(parts)
            parts.append(line)
    if anchor >= 0 and len(parts) - anchor == 1:
        return "".join(parts[:anchor])  # the heading ends the file
    return "".join(parts)


def resolve_title(
    data: Mapping[str, Any], existing_fm: dict | None, fallback: str | None = None
) -> str:
    """Pick the title: preserved frontmatter wins, then parsed, then fallback."""
    title = existing_fm.get("title") if existing_fm else None
    if not title or title == "Untitled Session":
        title = data.get("title") or fallback or "Untitled Session"
    return title


def title_line(title: str) -> str:
    """The ``title: "..."`` frontmatter line, with quotes and backslashes escaped.

    Symmetric with :func:`parse_frontmatter`'s unescaping, so titles round-trip
    instead of accumulating backslashes on every sync. Line breaks are flattened to
    spaces: a title is one frontmatter line, whatever the source put in it.
    """
    flat = " ".join(title.split())  # any line break or whitespace run becomes one space
    return f'title: "{escape_scalar(flat)}"'


_PLAIN_SCALAR = re.compile(r"[A-Za-z0-9._-]+")


def scalar_line(key: str, value: object, *, always_quote: bool = False) -> str:
    """``key: value`` for a head field: double-quoted unless the value is a plain token
    (and ``always_quote`` is false). A line break in the value becomes a space."""
    text = str(value)
    if not always_quote and _PLAIN_SCALAR.fullmatch(text):
        return f"{key}: {text}"
    return f'{key}: "{escape_scalar(text.replace(chr(10), " "))}"'


def head_open(session_type: str, date: str, id_field: str, id_value: str) -> list[str]:
    """The opening frontmatter lines every adapter emits: fence, type, date, id.

    ``id_field`` is the per-source id key (``session_id`` / ``composer_id`` /
    ``meeting_id``). The adapter appends its own fields (repo, model, title …) after.
    """
    return ["---", f"type: {session_type}", f"date: {date}", f"{id_field}: {id_value}"]


def head_close(last_activity: str | None, message_count: int | None = None) -> list[str]:
    """The closing head lines: optional ``messages:`` then ``last_activity:``.

    Centralizes the ``last_activity`` default so every adapter falls back to "now"
    identically. ``message_count`` is omitted for sources without a turn count
    (e.g. meeting transcripts), which then emit only ``last_activity``.
    """
    lines = []
    if message_count is not None:
        lines.append(f"messages: {message_count}")
    lines.append(f"last_activity: {last_activity or datetime.now(UTC).isoformat()}")
    return lines


def _list_item(value: object) -> str:
    """A block-list item as written: bare, unless it starts with a quote, in which case
    it is quoted and escaped so that :func:`parse_frontmatter` reads it back unchanged."""
    text = str(value)
    return f'"{escape_scalar(text)}"' if text.startswith('"') else text


def preserved_tail(existing_fm: dict | None, default_status: str = "active") -> list[str]:
    """The identical frontmatter tail every source emits.

    Order: status, tags, rating, comments, projects, then ``links`` (a block list
    of ``"<role> <source>:<id>"`` entries) only when non-empty, so a document
    without links stays byte-identical to a pre-links export, then ``owner`` (the
    owner label a ``cairn invoke --owner`` round set) only when non-empty, with the
    same guarantee, then each placement key (:data:`PLACEMENT_FIELDS`) that holds
    text, always quoted, with the same guarantee. Values come from the existing
    file's frontmatter (round-tripped) so manual edits survive a sync.
    """
    lines = []

    status = existing_fm.get("status", default_status) if existing_fm else default_status
    lines.append(f"status: {status}")

    tags = existing_fm.get("tags", []) if existing_fm else []
    if isinstance(tags, list) and tags:
        lines.append("tags:")
        for tag in tags:
            lines.append(f"  - {_list_item(tag)}")
    else:
        lines.append("tags: []")

    rating = existing_fm.get("rating") if existing_fm else None
    if rating is not None and rating != "null":
        lines.append(f"rating: {rating}")
    else:
        lines.append("rating: null")

    comments = existing_fm.get("comments", "") if existing_fm else ""
    if comments:
        lines.append("comments: |")
        for comment_line in comments.split("\n"):
            lines.append(f"  {comment_line}")
    else:
        lines.append('comments: ""')

    projects = existing_fm.get("projects", []) if existing_fm else []
    if isinstance(projects, list) and projects:
        lines.append("projects:")
        for proj in projects:
            lines.append(f"  - {_list_item(proj)}")
    else:
        lines.append("projects: []")

    links = existing_fm.get("links") if existing_fm else None
    if isinstance(links, list) and links:
        lines.append("links:")
        for link in links:
            lines.append(f"  - {link}")

    owner = existing_fm.get("owner") if existing_fm else None
    if isinstance(owner, str) and owner.strip() and owner != "null":
        lines.append(f"owner: {owner.strip()}")

    for key in PLACEMENT_FIELDS:
        value = existing_fm.get(key) if existing_fm else None
        if isinstance(value, str) and value.strip():
            lines.append(scalar_line(key, value.strip(), always_quote=True))

    return lines


def rewrite_preserved_tail(content: str, mutate: Callable[[dict], None]) -> str | None:
    """Apply ``mutate`` to the parsed frontmatter, then rewrite ONLY the preserved
    tail in place - head fields and body stay byte-for-byte untouched.

    This is how in-place mutations (note/close/log) edit a synced file. The tail is
    re-emitted via :func:`preserved_tail` - the same function the exporter uses - so
    a mutated file is formatted identically to a freshly exported one, and a stray
    ``status:`` / ``tags:`` in the conversation body can never be clobbered.

    Returns the new content, or ``None`` if ``content`` has no frontmatter block.
    """
    match = _DOCUMENT_RE.match(content)
    if not match:
        return None
    open_fence, inner, close_fence, body = match.groups()

    fm = parse_frontmatter(content)
    mutate(fm)

    lines = inner.split("\n")
    tail_start = next(
        (i for i, line in enumerate(lines) if line.startswith(_TAIL_KEYS)), len(lines)
    )
    new_tail = preserved_tail(fm, default_status=fm.get("status") or "active")
    new_inner = "\n".join(lines[:tail_start] + new_tail)
    return f"{open_fence}{new_inner}{close_fence}{body}"


def notes_block(my_notes: str | None, preserved_note: str = "syncs") -> list[str]:
    """The My Notes section: the preserved block if present, else the placeholder."""
    if my_notes:
        return [my_notes, ""]
    return [
        "## My Notes",
        "",
        f"<!-- Add your notes here. This section is preserved across {preserved_note}. -->",
        "",
    ]


__all__ = [
    "DECISIONS_SECTION",
    "LINE_BREAKS",
    "PLACEMENT_FIELDS",
    "PRESERVED_SECTION",
    "TAIL_FIELDS",
    "FrontmatterParseError",
    "bare_line",
    "escape_scalar",
    "extract_annotations",
    "head_close",
    "head_open",
    "notes_block",
    "parse_frontmatter",
    "preserved_tail",
    "read_prefix",
    "resolve_title",
    "rewrite_preserved_tail",
    "scalar_line",
    "scan_annotations",
    "title_line",
]
