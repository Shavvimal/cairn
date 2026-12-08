"""The ``## Decisions`` table of a session document: grammar, parser, writer and reader.

A session document can hold one markdown table of claims directly after ``## My
Notes``::

    ## Decisions

    | # | claim | kind | confidence | since | revisit_by | source |
    |---|-------|------|------------|-------|------------|--------|
    | 1 | One PR per layer | decision | high | 2026-10-28 |  | [claude:3f2a9c1e f12] |

A row's ``#`` is its stable local id: cairn never renumbers a row and never reuses a
number. Its global id is ``<source>:<native_id>#<n>``. A corrected row is kept and
struck in place, ``~~<claim>~~[ <marker>]``. This module writes two markers:
``superseded by #M`` (``supersede``) and ``withdrawn: <reason>`` (``forget``, appended
as ``, withdrawn: <reason>`` to a marker the row already has). The reader keeps any
other marker exactly as written and classifies such a row as ``struck``. Readers hide
struck rows by default, and also an unstruck row whose claim the withdrawal ledger
(:mod:`cairn.withdrawals`) lists as withdrawn.

Writes go through :func:`apply`: under the document lock it parses the table,
applies an edit to the rows, rewrites only the lines of changed rows, inserts new rows
after the last one, and leaves every other byte of the file as it was. The bytes from
the conversation anchor to the end of the file never change, so frame offsets and
digest sidecars stay valid. Re-export keeps the section through
:func:`cairn.frontmatter.extract_annotations`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final, NamedTuple

from . import errors, frames, withdrawals
from .citations import MIN_ID, STORED, is_input
from .frontmatter import (
    DECISIONS_SECTION,
    LINE_BREAKS,
    FrontmatterParseError,
    bare_line,
    parse_frontmatter,
    read_prefix,
    scan_annotations,
)
from .harnesses.claude import claude_project_dir_name
from .mutations import FindFile, locate
from .projects import project_root, repo_name_from_dir
from .storage import ConcurrentChangeError, atomic_write, document_lock, locked

if TYPE_CHECKING:
    from .config import CairnConfig
    from .sources.base import ConversationSource
    from .store import SessionRecord, SessionStore

# --------------------------------------------------------------------------
# Grammar
# --------------------------------------------------------------------------

HEADING: Final = DECISIONS_SECTION
HEADER: Final = "| # | claim | kind | confidence | since | revisit_by | source |"
SEPARATOR: Final = "|---|-------|------|------------|-------|------------|--------|"
SEPARATOR_RE: Final = re.compile(r"^\|(?:\s*:?-+:?\s*\|){7}$")
CELL_RE: Final = re.compile(r"\s*((?:[^|\\]|\\.)*?)\s*\|")
# The struck claim is any text without ``~~``; it may start or end with one ``~``
# (``Store files in ~`` renders as ``~~Store files in ~~~``, a claim of exactly ``~``
# as ``~~~~~``).
STRUCK_RE: Final = re.compile(r"^~~(?P<claim>~?(?:[^~]~?)*)~~(?: (?P<marker>\S.*))?$")
# Row numbers have at most nine digits, so ``int()`` never meets an oversized string.
SUPERSEDED_RE: Final = re.compile(r"^superseded by #(?P<by>[1-9][0-9]{0,8})$")
# ``withdrawn: <reason>`` as the whole marker or after ``, `` at its end.
# Only the closed vocabulary: ``withdrawn: wrong`` written by hand is an ordinary marker.
WITHDRAWN_RE: Final = re.compile(
    rf"(?:^|, )withdrawn: (?P<reason>{'|'.join(withdrawals.REASONS)})$"
)
SOURCE_RE: Final = re.compile(
    r"^(?:supersedes #(?P<supersedes>[1-9][0-9]{0,8})(?![0-9]))?\s*(?P<rest>.*)$"
)
# The source cell holds frame citations, ``[<source>:<id> f<N>]``. Their format is in
# :mod:`cairn.citations`: ``decide --source`` checks its input with ``is_input``, and a
# row on disk is read with ``STORED``.
# The source cell of a row that ``cairn claude memory import`` wrote:
# ``memory:<label>/<stem>``. Only the importer writes it; ``decide --source`` keeps its
# frame-citation rule, so a typed marker is refused there. It is not a citation.
MEMORY_SOURCE_RE: Final = re.compile(
    r"^memory:(?P<label>[A-Za-z0-9][A-Za-z0-9._-]*)/(?P<stem>[A-Za-z0-9][A-Za-z0-9._-]*)$"
)
# Project decisions documents: ``<data_root>/decisions/<label>.md``. Their records in
# ``recall decisions`` carry this source name, and their native id is ``memory:<label>``.
MEMORY_SOURCE: Final = "memory"
MEMORY_COLLECTION: Final = "decisions"
MEMORY_DOC_TYPE: Final = "claude-memory-decisions"
MEMORY_LABEL_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_DATE_RE: Final = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_NUMBER_RE: Final = re.compile(r"^[1-9][0-9]{0,8}$")
MAX_ROW_NUMBER: Final = 999_999_999
# Every character str.splitlines() breaks a line at; a claim turns each into a space.
_LINE_BREAKS_RE: Final = re.compile(f"[{re.escape(LINE_BREAKS)}]")

KINDS: Final = ("decision", "fact", "commitment", "hunch")
CONFIDENCES: Final = ("high", "medium", "low")
DEFAULT_KIND: Final = "decision"
DEFAULT_CONFIDENCE: Final = "medium"
MAX_CLAIM_CHARS: Final = 500
# The conversation heading each source's reader stops at; meetings read to the end.
_HEADINGS: Final[dict[str, str | None]] = {"granola": None, MEMORY_SOURCE: None}
_CONVERSATION: Final = "## Conversation"


class DecisionError(ValueError):
    """A refused table write; the message is printed after ``Error: ``."""


class TableProblem(DecisionError):
    """The table does not parse; ``line`` is 1-based in the file."""

    def __init__(self, line: int, reason: str):
        super().__init__(f"line {line}: {reason}")
        self.line = line
        self.reason = reason


class MissingNotes(DecisionError):
    """The document has no ``## My Notes`` section to hold the table."""


class MissingRow(DecisionError):
    """The row number an edit names is not in the table."""

    def __init__(self, number: int):
        super().__init__(f"no row #{number}")
        self.number = number


@dataclass(frozen=True)
class Problem:
    line: int
    reason: str


@dataclass(frozen=True)
class DecisionRow:
    """One table row. ``claim`` and ``source`` are unescaped; ``claim`` holds neither
    the ``~~`` strike nor the marker. ``suffix`` is the marker text after the closing
    ``~~`` (empty when there is none). ``line`` is the 1-based file line the row was
    read from, 0 for a new row, and takes no part in equality."""

    number: int
    claim: str
    kind: str = DEFAULT_KIND
    confidence: str = DEFAULT_CONFIDENCE
    since: str = ""
    revisit_by: str = ""
    source: str = ""
    struck: bool = False
    suffix: str = ""
    line: int = field(default=0, compare=False)

    @property
    def marker(self) -> str | None:
        return (self.suffix or None) if self.struck else None

    @property
    def superseded_by(self) -> int | None:
        match = SUPERSEDED_RE.match(self.suffix) if self.struck else None
        return int(match["by"]) if match else None

    @property
    def state(self) -> str:
        """``active``, ``superseded`` (struck by a supersede), or ``struck`` (any other
        marker, or none)."""
        if not self.struck:
            return "active"
        return "superseded" if self.superseded_by is not None else "struck"

    @property
    def withdrawn_reason(self) -> str | None:
        """The reason of a ``withdrawn: <reason>`` marker, or ``None``."""
        match = WITHDRAWN_RE.search(self.suffix) if self.struck else None
        return match["reason"] if match else None

    @property
    def supersedes(self) -> int | None:
        match = SOURCE_RE.match(self.source)
        return int(match["supersedes"]) if match and match["supersedes"] else None

    @property
    def citations(self) -> list[str]:
        return [match[0] for match in STORED.finditer(self.source)]

    @property
    def memory(self) -> str | None:
        """``<label>/<stem>`` when the source cell is an import marker, else ``None``."""
        match = MEMORY_SOURCE_RE.match(self.source)
        return f"{match['label']}/{match['stem']}" if match else None

    def overdue(self, as_of: date) -> bool:
        """An active row whose ``revisit_by`` is strictly before ``as_of``."""
        return (
            self.state == "active"
            and bool(self.revisit_by)
            and date.fromisoformat(self.revisit_by) < as_of
        )

    def claim_cell(self) -> str:
        if not self.struck:
            return escape_cell(self.claim)
        marker = f" {escape_cell(self.suffix)}" if self.suffix else ""
        return f"~~{escape_cell(self.claim)}~~{marker}"

    def cells(self) -> list[str]:
        return [
            str(self.number),
            self.claim_cell(),
            self.kind,
            self.confidence,
            self.since,
            self.revisit_by,
            escape_cell(self.source),
        ]


def escape_cell(text: str) -> str:
    return text.replace("\\", "\\\\").replace("|", "\\|")


def unescape_cell(text: str) -> str:
    return re.sub(r"\\(.)", r"\1", text)


def strike_withdrawn(row: DecisionRow, reason: str) -> DecisionRow:
    """``row`` struck as withdrawn. A marker the row already has is kept in front:
    ``superseded by #4, withdrawn: stale``."""
    marker = f"withdrawn: {reason}"
    suffix = f"{row.suffix}, {marker}" if row.struck and row.suffix else marker
    return replace(row, struck=True, suffix=suffix)


def render_row(row: DecisionRow) -> str:
    """The canonical line of one row, without a line break."""
    return "| " + " | ".join(row.cells()) + " |"


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


def _cell_spans(text: str) -> list[tuple[int, int]] | None:
    """The span of each cell's text in one stripped table line, or ``None`` when the
    line is not a table row."""
    if len(text) < 2 or not text.startswith("|") or not text.endswith("|"):
        return None
    spans, pos = [], 1
    while pos < len(text):
        match = CELL_RE.match(text, pos)
        if match is None:
            return None
        spans.append(match.span(1))
        pos = match.end()
    return spans


def _cells(text: str) -> list[str] | None:
    spans = _cell_spans(text)
    return None if spans is None else [text[start:end] for start, end in spans]


def _real_date(value: str) -> bool:
    if not _DATE_RE.match(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def parse_row(text: str, line: int = 0) -> DecisionRow | Problem:
    """One table line (outer whitespace ignored) as a row, or the problem with it."""
    cells = _cells(text.strip())
    if cells is None:
        return Problem(line, "expected a table row")
    if len(cells) != 7:
        return Problem(line, f"expected 7 cells, got {len(cells)}")
    number, claim_cell, kind, confidence, since, revisit_by, source = cells
    if not _NUMBER_RE.match(number):
        if number.isdigit() and len(number) > 9:
            return Problem(line, f"row number must be at most {MAX_ROW_NUMBER}")
        return Problem(line, f"row number must be a positive integer, got {number!r}")
    claim_text = unescape_cell(claim_cell)
    struck_match = STRUCK_RE.match(claim_text)
    if struck_match:
        claim, struck, suffix = struck_match["claim"], True, struck_match["marker"] or ""
    elif "~~" in claim_text:
        return Problem(line, "claim holds '~~' outside a strike")
    else:
        claim, struck, suffix = claim_text, False, ""
    if not claim.strip():
        return Problem(line, "claim is empty")
    if kind not in KINDS:
        return Problem(line, f"unknown kind {kind!r}; use one of {', '.join(KINDS)}")
    if confidence not in CONFIDENCES:
        return Problem(
            line, f"unknown confidence {confidence!r}; use one of {', '.join(CONFIDENCES)}"
        )
    if not _real_date(since):
        return Problem(line, f"since must be a date YYYY-MM-DD, got {since!r}")
    if revisit_by and not _real_date(revisit_by):
        return Problem(line, f"revisit_by must be a date YYYY-MM-DD, got {revisit_by!r}")
    return DecisionRow(
        int(number),
        claim,
        kind,
        confidence,
        since,
        revisit_by,
        unescape_cell(source),
        struck,
        suffix,
        line,
    )


def parse_table(lines: list[str], span: tuple[int, int]) -> tuple[list[DecisionRow], list[Problem]]:
    """The rows of the section ``lines[span[0]:span[1]]`` (``span[0]`` is the heading).

    ``lines`` may keep their line breaks. Lenient about whitespace, strict about values:
    a bad header or separator makes the whole table a problem; a bad row is a problem
    and is left out, the other rows are kept. Line numbers are 1-based.
    """
    start, end = span
    rows: list[DecisionRow] = []
    problems: list[Problem] = []
    numbered: set[int] = set()
    expect = "header"
    for index in range(start + 1, end):
        text = bare_line(lines[index]).strip()
        if not text:
            continue
        number = index + 1
        if expect == "header":
            if text != HEADER:
                return [], [Problem(number, "expected the table header")]
            expect = "separator"
            continue
        if expect == "separator":
            if not SEPARATOR_RE.match(text):
                return [], [Problem(number, "expected the table separator")]
            expect = "rows"
            continue
        parsed = parse_row(text, number)
        if isinstance(parsed, Problem):
            problems.append(parsed)
            cells = _cells(text)
            if cells and _NUMBER_RE.match(cells[0]):
                numbered.add(int(cells[0]))  # a row with a bad cell still holds its number
        elif any(row.number == parsed.number for row in rows):
            problems.append(Problem(number, f"duplicate row #{parsed.number}"))
        else:
            rows.append(parsed)
    if expect != "rows":
        return [], [Problem(start + 1, "the section has no table header and separator")]
    numbers = {row.number for row in rows} | numbered
    kept = []
    for row in rows:
        target = row.superseded_by
        if target is not None and target not in numbers:
            problems.append(
                Problem(
                    row.line, f"row #{row.number} is superseded by #{target}, which does not exist"
                )
            )
        else:
            kept.append(row)
    problems.sort(key=lambda problem: problem.line)
    return kept, problems


# --------------------------------------------------------------------------
# Writing
# --------------------------------------------------------------------------

Edit = Callable[[list[DecisionRow]], list[DecisionRow]]


def _ending(line: str) -> str:
    return line[len(bare_line(line)) :]


def rewrite(
    text: str, edit: Edit, *, conversation_heading: str | None = _CONVERSATION
) -> tuple[str, list[DecisionRow]]:
    """Apply ``edit`` to the table of ``text``; return the new text and the new rows.

    ``edit`` gets the parsed rows and returns the full new list. A row whose number is
    already in the table replaces that row's line only when it changed; a row with a
    new number goes after the last row. Rows cannot be removed or share a number. When
    the document has no section yet, one is inserted at the end of My Notes, with the
    line break of the ``## My Notes`` line. Every other line keeps its exact bytes.
    """
    lines = text.splitlines(keepends=True)
    notes, section = scan_annotations(lines, conversation_heading=conversation_heading)
    if notes is None:
        raise MissingNotes("no ## My Notes section")
    rows: list[DecisionRow] = []
    if section is not None:
        rows, problems = parse_table(lines, section)
        if problems:
            raise TableProblem(problems[0].line, problems[0].reason)
    new_rows = edit(list(rows))
    numbers = [row.number for row in new_rows]
    if len(set(numbers)) != len(numbers):
        raise DecisionError("an edit of ## Decisions must keep row numbers unique")
    old = {row.number: row for row in rows}
    if old.keys() - set(numbers):
        raise DecisionError("an edit of ## Decisions cannot remove a row")
    for row in new_rows:
        if row.number not in old or row != old[row.number]:
            _check_reads_back(row)
    newline = _ending(lines[notes[0]]) or "\n"
    for row in new_rows:
        before = old.get(row.number)
        if before is not None and row != before:
            index = before.line - 1
            lines[index] = render_row(row) + (_ending(lines[index]) or newline)
    added = [render_row(row) + newline for row in new_rows if row.number not in old]
    if not added:
        return "".join(lines), new_rows
    if section is not None:
        start, end = section
        last = max(i for i in range(start, end) if bare_line(lines[i]).strip())
        if not _ending(lines[last]):
            lines[last] += newline
        lines[last + 1 : last + 1] = added
        return "".join(lines), new_rows
    start, end = notes
    position = end
    while position > start + 1 and not bare_line(lines[position - 1]).strip():
        position -= 1
    if not _ending(lines[position - 1]):
        lines[position - 1] += newline
    block = [newline, HEADING + newline, newline, HEADER + newline, SEPARATOR + newline, *added]
    if position == end and end < len(lines):
        block.append(newline)  # a blank line before the heading that follows
    lines[position:position] = block
    return "".join(lines), new_rows


def _check_reads_back(row: DecisionRow) -> None:
    """Refuse a row whose written line would not parse back to the same row."""
    back = parse_row(render_row(row))
    if isinstance(back, Problem):
        raise DecisionError(f"row #{row.number} would not read back: {back.reason}")
    if back != row:
        raise DecisionError(f"row #{row.number} would not read back as written")


@dataclass(frozen=True)
class Written:
    """The outcome of a table write."""

    path: Path
    native_id: str
    title: str | None
    project: str | None
    rows: list[DecisionRow]


def apply(
    find_file: FindFile,
    session_id: str,
    edit: Edit,
    *,
    source: str,
    conversation_heading: str | None = _CONVERSATION,
    id_field: str = "session_id",
    on_read: Callable[[str], None] | None = None,
) -> Written | None:
    """Locate the session file and rewrite its table under the document lock.

    Returns ``None`` (with the reason on stderr) when the file is missing or
    ambiguous, has no My Notes, has a table that does not parse, or ``edit`` refuses.
    Nothing is written in those cases. ``on_read``, when given, gets the document's
    native id under the lock, before ``edit`` runs. Any exception that is not a
    :class:`DecisionError` propagates, and nothing is written.
    """
    path = locate(find_file, session_id)
    if path is None:
        return None
    with locked(document_lock(path)):
        # Keep CRLF and every other byte exactly: frame lengths count them.
        with path.open(encoding="utf-8", newline="") as handle:
            text = handle.read()
        native_id, title, project = _identity(text, id_field, session_id)
        if on_read is not None:
            on_read(native_id)
        try:
            new_text, rows = rewrite(text, edit, conversation_heading=conversation_heading)
        except MissingNotes:
            print(
                f"Error: {path.name} has no ## My Notes section; "
                f"re-export it with cairn {source} export --all",
                file=sys.stderr,
            )
            return None
        except TableProblem as exc:
            print(f"Error: cannot parse ## Decisions in {path.name}: {exc}", file=sys.stderr)
            return None
        except MissingRow as exc:
            print(f"Error: no row #{exc.number} in ## Decisions of {path.name}", file=sys.stderr)
            return None
        except DecisionError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return None
        if new_text != text:
            atomic_write(path, new_text)
    return Written(path, native_id, title, project, rows)


def _identity(text: str, id_field: str, session_id: str) -> tuple[str, str | None, str | None]:
    """The native id, title and project from the document's front matter."""
    try:
        fm = parse_frontmatter(text)
    except FrontmatterParseError:
        fm = {}
    native_id = fm.get("native_id") or fm.get(id_field) or session_id.split(":", 1)[-1]
    return str(native_id), fm.get("title") or None, fm.get("project") or None


# --------------------------------------------------------------------------
# The decide and supersede verbs
# --------------------------------------------------------------------------


def today() -> date:
    """The UTC date: ``since`` of a new row and the default ``--as-of``."""
    return datetime.now(UTC).date()


def normalise_claim(words: list[str]) -> str:
    """Words joined by one space; every line break ``str.splitlines`` knows (CR, LF,
    VT, FF, U+001C-U+001E, U+0085, U+2028, U+2029) becomes a space; runs collapse."""
    text = _LINE_BREAKS_RE.sub(" ", " ".join(words))
    return re.sub(r" {2,}", " ", text).strip()


def claim_error(claim: str) -> str | None:
    if not claim:
        return "claim is empty"
    if "~~" in claim:
        return "claim must not contain '~~' (it marks a struck row)"
    if len(claim) > MAX_CLAIM_CHARS:
        return f"claim is longer than {MAX_CLAIM_CHARS} characters (got {len(claim)})"
    return None


def revisit_error(value: str, since: date) -> str | None:
    if not value:
        return None
    if _real_date(value) and date.fromisoformat(value) >= since:
        return None
    return f"--revisit-by must be YYYY-MM-DD on or after {since.isoformat()}, got '{value}'"


def citations_error(value: str) -> str | None:
    if not value or is_input(value):
        return None
    return (
        "--source must be frame citations like [claude:3f2a9c1e f12], with an id of at "
        f"least {MIN_ID} characters, separated by spaces, got '{value}'"
    )


def shown_ref(source: str, native_id: str) -> str:
    """The short reference a verb prints: ``<source>:<first 8>``, or the whole
    ``memory:<label>`` of a project decisions document."""
    if native_id.startswith(f"{MEMORY_SOURCE}:"):
        return native_id
    return f"{source}:{native_id[:8]}"


def full_ref(source: str, native_id: str) -> str:
    """The global document reference: ``<source>:<native_id>``, or ``memory:<label>``."""
    if native_id.startswith(f"{MEMORY_SOURCE}:"):
        return native_id
    return f"{source}:{native_id}"


class ClaimWithdrawn(Exception):
    """The withdrawal guard refused the claim; the refusal is already on stderr."""


def cmd_decide(source: ConversationSource, session_id: str, args: argparse.Namespace) -> int:
    """``decide`` (``args.number`` absent) and ``supersede N``; the session is resolved.

    The new claim passes the withdrawal guard under the document lock, before the
    write: a withdrawn claim exits 3 unless ``--force``. A forced claim keeps the
    ledger lock through the write and records ``unwithdrawn`` only once the row is
    written, so a failed write leaves the claim withdrawn.
    """
    target: int | None = getattr(args, "number", None)
    claim = normalise_claim(args.claim)
    since = today()
    revisit_by = (args.revisit_by or "").strip()
    cites = (args.source or "").strip()
    error = claim_error(claim) or revisit_error(revisit_by, since) or citations_error(cites)
    if error:
        print(f"Error: {error}", file=sys.stderr)
        return 2
    struck_number: list[int] = []
    native: list[str] = []
    owed: list[withdrawals.Unwithdrawal] = []
    hold = ExitStack()
    guarded = bool(withdrawals.normalise_claim(claim))  # no fingerprint for "!!!"
    config = source.config if guarded else None

    def check(number: int) -> None:
        if config is None:
            return
        allowed, unwithdrawal = withdrawals.guard(
            config,
            claim,
            force=bool(getattr(args, "force", False)),
            source=source.source_name,
            session_id=native[0],
            row=number,
            hold=hold,
        )
        if not allowed:
            raise ClaimWithdrawn
        if unwithdrawal is not None:
            owed.append(unwithdrawal)

    def edit(rows: list[DecisionRow]) -> list[DecisionRow]:
        number = max((row.number for row in rows), default=0) + 1
        if number > MAX_ROW_NUMBER:
            raise DecisionError(f"no row number is left after #{MAX_ROW_NUMBER}")
        if target is None:
            check(number)
            new = DecisionRow(
                number,
                claim,
                args.kind or DEFAULT_KIND,
                args.confidence,
                since.isoformat(),
                revisit_by,
                cites,
            )
            return [*rows, new]
        old = next((row for row in rows if row.number == target), None)
        if old is None:
            raise MissingRow(target)
        if old.struck:
            raise DecisionError(f"row #{target} is already struck ({old.marker or 'no marker'})")
        struck = replace(old, struck=True, suffix=f"superseded by #{number}")
        if parse_row(render_row(struck), old.line) != struck:
            raise DecisionError(
                f"row #{target} cannot be struck in a form that reads back; edit it by hand"
            )
        check(number)
        struck_number.append(target)
        cell = f"supersedes #{target}" + (f" {cites}" if cites else "")
        new = DecisionRow(
            number,
            claim,
            args.kind or old.kind,
            args.confidence,
            since.isoformat(),
            revisit_by,
            cell,
        )
        return [struck if row.number == target else row for row in rows] + [new]

    with hold:  # the ledger lock of a forced claim, released after the commit
        try:
            written = apply(
                source.find_file,
                session_id,
                edit,
                source=source.source_name,
                conversation_heading=source.conversation_heading,
                id_field=source.id_field,
                on_read=native.append,
            )
        except ClaimWithdrawn:
            # withdrawals.guard printed the refusal line; the code line follows it.
            errors.emit("DECISION_CLAIM_WITHDRAWN")
            return 3
        except (withdrawals.LedgerError, OSError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        if written is None:
            return 1
        try:
            for unwithdrawal in owed:
                unwithdrawal.commit()
        except OSError as exc:
            done = f"added #{written.rows[-1].number}"
            if struck_number:
                done = f"struck #{struck_number[0]} and {done}"
            print(
                f"Error: {done} but could not record it as unwithdrawn: {exc}; "
                "the claim stays withdrawn",
                file=sys.stderr,
            )
            return 1
    row = written.rows[-1]
    session = full_ref(source.source_name, written.native_id)
    if getattr(args, "json", False):
        data = row_json(
            row,
            session=session,
            as_of=since,
            title=written.title,
            project=written.project,
            path=written.path,
        )
        print(json.dumps({"ref": data["ref"], "path": str(written.path), "row": data}, indent=2))
    elif not getattr(args, "quiet", False):
        short = shown_ref(source.source_name, written.native_id)
        prefix = f"Struck #{struck_number[0]}; added" if struck_number else "Added"
        print(f"{prefix} #{row.number} to {short}: {row.claim}")
    return 0


def _numbers(rows: list[DecisionRow]) -> str:
    """The row numbers: ``1-5`` when contiguous, else ``1, 3, 7``; ``1`` for one row."""
    numbers = sorted(row.number for row in rows)
    if len(numbers) == 1:
        return str(numbers[0])
    if numbers[-1] - numbers[0] == len(numbers) - 1:
        return f"{numbers[0]}-{numbers[-1]}"
    return ", ".join(map(str, numbers))


def cmd_forget(source: ConversationSource, session_id: str, args: argparse.Namespace) -> int:
    """``forget N --reason R``: withdraw row N; the session is resolved, N >= 1.

    Under the document lock: find row N, append a ``withdrawn`` record of its
    fingerprint to the ledger (unless the fingerprint is already withdrawn), then
    strike the row as ``withdrawn: R``. The ledger goes first, so a crash between the
    two leaves the claim withdrawn and a second run strikes the row with no second
    record. A row already struck as withdrawn is reported and left alone (exit 0).
    """
    number: int = args.number
    reason: str = args.reason
    config = source.config
    ledger = withdrawals.ledger_path(config)
    native: list[str] = []
    outcome: dict = {}

    def short() -> str:
        return shown_ref(source.source_name, native[0])

    def edit(rows: list[DecisionRow]) -> list[DecisionRow]:
        if not rows:
            raise DecisionError(f"no decisions table in {short()}")
        row = next((r for r in rows if r.number == number), None)
        if row is None:
            raise DecisionError(f"no decision row #{number} in {short()} (rows: {_numbers(rows)})")
        try:
            fp: str | None = withdrawals.fingerprint(row.claim)
        except withdrawals.EmptyClaim:
            fp = None
        outcome["fingerprint"] = fp
        if row.withdrawn_reason is not None:
            # The strike is there; make sure the ledger agrees (it can have been
            # deleted, or lifted by a forced decide elsewhere).
            appended = fp is not None and withdrawals.withdraw(
                ledger,
                fp,
                source=source.source_name,
                session_id=native[0],
                row=number,
                reason=row.withdrawn_reason,
            )
            outcome.update(already=True, appended=appended, reason=row.withdrawn_reason)
            return rows
        if fp is None:
            raise DecisionError(
                f"row #{number} has an empty claim after normalisation; edit it by hand"
            )
        struck = strike_withdrawn(row, reason)
        # Check before the ledger append: a strike the parser cannot read back would
        # leave the table unreadable for every later command.
        if parse_row(render_row(struck), row.line) != struck:
            raise DecisionError(
                f"row #{number} cannot be struck in a form that reads back; edit it by hand"
            )
        appended = withdrawals.withdraw(
            ledger, fp, source=source.source_name, session_id=native[0], row=number, reason=reason
        )
        outcome.update(already=False, appended=appended, reason=reason)
        return [struck if r.number == number else r for r in rows]

    try:
        written = apply(
            source.find_file,
            session_id,
            edit,
            source=source.source_name,
            conversation_heading=source.conversation_heading,
            id_field=source.id_field,
            on_read=native.append,
        )
    except (withdrawals.LedgerError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if written is None:
        return 1
    ref = full_ref(source.source_name, written.native_id)
    shown = shown_ref(source.source_name, written.native_id)
    if outcome["reason"] == "private" and not outcome["already"]:
        print(
            f"Note: withdrawn, not erased: the claim text stays in {written.path} "
            "and in the QMD index until you edit the file.",
            file=sys.stderr,
        )
    if getattr(args, "json", False):
        data = {
            "ref": ref,
            "row": number,
            "reason": outcome["reason"],
            "fingerprint": outcome["fingerprint"],
            "path": str(written.path),
            "ledger": str(ledger),
            "already_withdrawn": outcome["already"],
            "appended": outcome["appended"],
        }
        print(json.dumps(data, indent=2))
    elif not getattr(args, "quiet", False):
        if outcome["already"]:
            print(f"Row #{number} in {shown} is already withdrawn (reason: {outcome['reason']})")
        else:
            print(f"Withdrew row #{number} in {shown} (reason: {reason})")
    return 0


# --------------------------------------------------------------------------
# Reading: recall decisions and the digest overdue list
# --------------------------------------------------------------------------


def read_table(path: Path, heading: str | None) -> tuple[list[DecisionRow], list[Problem]]:
    """The rows of the document at ``path``, read only up to its frame anchor."""
    lines = read_prefix(path, heading).splitlines(keepends=True)
    _notes, section = scan_annotations(lines, conversation_heading=heading)
    if section is None:
        return [], []
    return parse_table(lines, section)


def withdrawal(
    row: DecisionRow, state: dict[str, withdrawals.Withdrawal]
) -> tuple[str | None, str] | None:
    """``(reason, via)`` when the row counts as withdrawn, else ``None``.

    ``via`` is ``row`` when the claim cell is struck with a ``withdrawn: <reason>``
    marker, and ``ledger`` when the row is not struck but the ledger ``state`` lists
    its claim's fingerprint as withdrawn (the claim was written elsewhere, or the
    strike was edited away by hand). A superseded or otherwise struck row is never
    withdrawn through the ledger.
    """
    if row.withdrawn_reason is not None:
        return row.withdrawn_reason, "row"
    if row.struck or not state:
        return None
    try:
        entry = withdrawals.is_withdrawn(state, withdrawals.fingerprint(row.claim))
    except withdrawals.EmptyClaim:
        return None
    return (entry.reason, "ledger") if entry is not None else None


def row_json(
    row: DecisionRow,
    *,
    session: str,
    as_of: date,
    title: str | None,
    project: str | None,
    path: Path,
    withdrawn: tuple[str | None, str] | None = None,
) -> dict:
    return {
        "ref": f"{session}#{row.number}",
        "session": session,
        "number": row.number,
        "claim": row.claim,
        "kind": row.kind,
        "confidence": row.confidence,
        "since": row.since,
        "revisit_by": row.revisit_by or None,
        "source": row.source,
        "citations": row.citations,
        "memory": row.memory,
        "supersedes": row.supersedes,
        "state": row.state,
        "marker": row.marker,
        "superseded_by": row.superseded_by,
        "overdue": row.overdue(as_of) and withdrawn is None,
        "withdrawn": withdrawn is not None,
        "withdrawn_reason": withdrawn[0] if withdrawn else None,
        "withdrawn_via": withdrawn[1] if withdrawn else None,
        "title": title,
        "project": project,
        "path": str(path),
    }


def collect(
    records: list[SessionRecord],
) -> tuple[list[tuple[SessionRecord, DecisionRow]], list[dict]]:
    """Every parsed row of ``records`` and every problem, warned on stderr."""
    found: list[tuple[SessionRecord, DecisionRow]] = []
    problems: list[dict] = []
    for record in records:
        try:
            rows, issues = read_table(record.path, _HEADINGS.get(record.source, _CONVERSATION))
        except (OSError, UnicodeDecodeError) as exc:
            print(f"Warning: {record.path}: {exc}", file=sys.stderr)
            problems.append({"path": str(record.path), "line": None, "reason": str(exc)})
            continue
        for issue in issues:
            print(f"Warning: {record.path}: line {issue.line}: {issue.reason}", file=sys.stderr)
            problems.append({"path": str(record.path), "line": issue.line, "reason": issue.reason})
        found.extend((record, row) for row in rows)
    found.sort(key=lambda item: (item[1].since, item[0].reference, item[1].number))
    return found, problems


def _json(
    record: SessionRecord,
    row: DecisionRow,
    as_of: date,
    withdrawn: tuple[str | None, str] | None = None,
) -> dict:
    return row_json(
        row,
        session=record.reference,
        as_of=as_of,
        title=record.title,
        project=record.project,
        path=record.path,
        withdrawn=withdrawn,
    )


def overdue_rows(
    records: list[SessionRecord],
    as_of: date,
    state: dict[str, withdrawals.Withdrawal] | None = None,
) -> list[dict]:
    """The JSON rows of every active row whose ``revisit_by`` is before ``as_of``.

    A row withdrawn through the ledger ``state`` is left out, as a struck row is.
    """
    found, _problems = collect(records)
    return [
        _json(record, row, as_of)
        for record, row in found
        if row.overdue(as_of) and withdrawal(row, state or {}) is None
    ]


def _as_of(value: str | None) -> date:
    if value is None:
        return today()
    if not _real_date(value):
        raise ValueError(f"--as-of must be YYYY-MM-DD, got '{value}'")
    return date.fromisoformat(value)


def memory_directory(config: CairnConfig) -> Path:
    """``<data_root>/decisions``: the project decisions documents."""
    return config.data_root / MEMORY_COLLECTION


def memory_document(config: CairnConfig, label: str) -> Path:
    """The project decisions document of ``label``."""
    return memory_directory(config) / f"{label}.md"


def memory_records(config: CairnConfig) -> list[SessionRecord]:
    """One record per project decisions document, ``source`` :data:`MEMORY_SOURCE`.

    A file whose ``type`` is not :data:`MEMORY_DOC_TYPE`, or whose ``native_id`` is not
    ``memory:<label>``, is not a project document and is left out. A file that cannot
    be read is warned on stderr and left out.
    """
    from .frontmatter import read_frontmatter_head
    from .store import SessionRecord

    directory = memory_directory(config)
    if not directory.is_dir():
        return []
    records = []
    for path in sorted(directory.glob("*.md")):
        try:
            fm = read_frontmatter_head(path)
        except (OSError, UnicodeDecodeError, FrontmatterParseError) as exc:
            print(f"Warning: skipping {path}: {exc}", file=sys.stderr)
            continue
        native_id = fm.get("native_id")
        if fm.get("type") != MEMORY_DOC_TYPE or not isinstance(native_id, str):
            continue
        label = native_id.removeprefix(f"{MEMORY_SOURCE}:")
        if label == native_id or not MEMORY_LABEL_RE.fullmatch(label):
            continue
        records.append(
            SessionRecord(
                MEMORY_SOURCE,
                label,
                path,
                str(fm.get("title") or label),
                fm.get("project") or None,
                fm.get("cwd") or None,
                None,
                (),
                "unknown",
                None,
                None,
                fm,
                MEMORY_DOC_TYPE,
            )
        )
    return records


def add_recall_parser(sub: argparse._SubParsersAction, session_sources: list[str]) -> None:
    """Register ``cairn recall decisions`` on the recall subparsers."""
    cmd = sub.add_parser(
        "decisions",
        help="list ## Decisions rows across sessions; --overdue for rows due for review",
        description=(
            "List the rows of every session's ## Decisions table. DATE filters on the "
            "row's since date. Struck rows, and rows whose claim was withdrawn with "
            "forget, are hidden unless --include-struck."
        ),
    )
    cmd.add_argument("date_expr", nargs="*", metavar="DATE")
    cmd.add_argument(
        "--overdue", action="store_true", help="only active rows with revisit_by before --as-of"
    )
    cmd.add_argument(
        "--include-struck",
        action="store_true",
        help="also list struck rows and rows whose claim is withdrawn",
    )
    cmd.add_argument("--as-of", metavar="YYYY-MM-DD", help="the date --overdue uses (UTC today)")
    projects = cmd.add_mutually_exclusive_group()
    projects.add_argument("--project", help="exact project/repo label or working directory")
    projects.add_argument("--all-projects", action="store_true")
    cmd.add_argument(
        "--source",
        action="append",
        choices=[*session_sources, MEMORY_SOURCE],
        help=f"only these sources; '{MEMORY_SOURCE}' is the project decisions documents",
    )
    cmd.add_argument("--json", action="store_true")
    upgrade = sub.add_parser(
        "upgrade-citations",
        help=f"give stored citations with an id under {MIN_ID} characters the full session id",
        description=(
            f"A ## Decisions row written before decide --source required {MIN_ID} characters "
            "can cite a session by a shorter id. This rewrites each such citation to the "
            "full session id when it names exactly one session of the store and that "
            "session holds the cited frame. Only the characters of the id change. A "
            "citation that names no session, several, or a frame that the session does "
            "not hold is listed and left as it is. A row that does not parse is not "
            "checked: a warning names it (--json: problems). Exit 0, or 1 when a document "
            "that holds an upgradable citation could not be upgraded; --dry-run exits the same."
        ),
    )
    upgrade.add_argument("--dry-run", action="store_true", help="list the changes; write nothing")
    upgrade.add_argument("--json", action="store_true")


def memory_label(config: CairnConfig, encoded: str) -> str | None:
    """The label of the project decisions document for a Claude project directory
    name, or ``None`` when the name gives no valid label."""
    label = repo_name_from_dir(config, encoded).lstrip("-")
    return label if MEMORY_LABEL_RE.fullmatch(label) else None


def _memory_here(config: CairnConfig, cwd: str) -> tuple[Path, str | None]:
    """The git main checkout of ``cwd`` and the memory label `memory import` derives
    for it (``None`` when no label can be derived)."""
    root = project_root(Path(cwd)).resolve()
    return root, memory_label(config, claude_project_dir_name(root))


def _memory_match(
    record: SessionRecord, project: str, here: tuple[Path, str | None] | None
) -> bool:
    """A project decisions document matches ``--project`` by its label, and the
    current directory by the main checkout it recorded or, without ``cwd`` (an
    ``--all-projects`` or ``--memory-dir`` import), by the label of that checkout."""
    if record.session_id == project:
        return True
    if here is None:
        return False
    root, label = here
    if record.cwd:
        return Path(record.cwd).expanduser().resolve() == root
    return label is not None and record.session_id == label


def run_recall(args: argparse.Namespace, store: SessionStore) -> int:
    """``cairn recall decisions``. ValueError (exit 1 in the caller) on a bad date."""
    from .timeutil import parse_date_range

    as_of = _as_of(args.as_of)
    window = parse_date_range(" ".join(args.date_expr)) if args.date_expr else None
    records = store.records(args.source)
    if not args.source or MEMORY_SOURCE in args.source:
        records.extend(memory_records(store.config))
    project = args.project or (None if args.all_projects else os.getcwd())
    if project:
        memory = any(r.source == MEMORY_SOURCE for r in records)
        here = _memory_here(store.config, project) if memory and not args.project else None
        records = [
            r
            for r in records
            if r.matches_project(project)
            or (r.source == MEMORY_SOURCE and _memory_match(r, project, here))
        ]
    state = withdrawals.load(withdrawals.ledger_path(store.config))  # fail fast on a bad ledger
    found, problems = collect(records)
    selected = []
    for record, row in found:
        withdrawn = withdrawal(row, state)
        if not args.include_struck and (row.struck or withdrawn is not None):
            continue
        if args.overdue and (withdrawn is not None or not row.overdue(as_of)):
            continue
        if window is not None:
            since = datetime.fromisoformat(row.since).replace(tzinfo=UTC)
            if not window[0] <= since < window[1]:
                continue
        selected.append((record, row, withdrawn))
    if args.json:
        data = {
            "as_of": as_of.isoformat(),
            "decisions": [_json(record, row, as_of, w) for record, row, w in selected],
            "problems": problems,
        }
        print(json.dumps(data, indent=2))
        return 0
    for record, row, withdrawn in selected:
        shown = record.session_id if record.source == MEMORY_SOURCE else record.session_id[:8]
        ref = f"{record.source}:{shown}#{row.number}"
        revisit = f"revisit {row.revisit_by}" if row.revisit_by else "revisit -"
        claim = row.claim if not row.struck else f"~~{row.claim}~~ [{row.marker or 'struck'}]"
        line = f"{ref}  {row.kind}  {row.confidence}  {row.since}  {revisit}  {claim}"
        if withdrawn is not None and withdrawn[1] == "ledger":
            line += f"  [withdrawn: {withdrawn[0]}]"
        if row.memory is not None:
            line += "  [memory]"
        print(line + ("  OVERDUE" if withdrawn is None and row.overdue(as_of) else ""))
    print(f"{len(selected)} decisions")
    return 0


# --------------------------------------------------------------------------
# Upgrade of stored citations
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class CitationUpgrade:
    """One stored citation whose id is under ``MIN_ID`` characters. ``new`` is the text
    that replaces it, or ``None`` with the ``reason`` it stays as it is."""

    record: SessionRecord
    number: int
    old: str
    new: str | None
    reason: str = ""


class Outcome(NamedTuple):
    """What the upgrade does with one short citation of a row."""

    number: int  # the row
    old: str  # the citation as the reader shows it
    new: str | None  # its text with the full id, or None when it stays
    reason: str = ""  # why it stays


# (source, short id, frame number) -> the one session that the citation names.
# A ValueError says why there is none: no session, several, or no such frame.
Cited = Callable[[str, str, str], "SessionRecord"]


def _decoded_cell(raw: str) -> tuple[str, list[int]]:
    """The text that :func:``unescape_cell`` gives for a raw cell, and for each of its
    characters the index in ``raw`` just after that character."""
    text: list[str] = []
    ends: list[int] = []
    index = 0
    while index < len(raw):
        if raw[index] == "\\" and index + 1 < len(raw):
            index += 1  # the backslash of an escape is not in the text
        text.append(raw[index])
        index += 1
        ends.append(index)
    return "".join(text), ends


def _with_full_ids(raw: str, number: int, cited: Cited) -> tuple[str, list[Outcome]]:
    """The raw source cell of row ``number`` with each short id that names exactly one
    session made full, and the outcome of each short citation.

    A citation is found in the unescaped text, as :attr:``DecisionRow.citations`` finds
    it, so one that is written with an escape (``\\[claude:3f2a f1\\]``) is not missed.
    The session id starts with the short id, so the change is an insert of the rest of
    the id after its last character, and every escape in the cell stays.

    The full id, not a longer start of it: a start that names one session today can
    name two when the store grows, and the full id cannot."""
    text, ends = _decoded_cell(raw)
    outcomes: list[Outcome] = []
    inserts: list[tuple[int, str]] = []
    for match in STORED.finditer(text):
        source, short = match["source"], match["id"]
        if len(short) >= MIN_ID:
            continue
        old, new, reason = match[0], None, ""
        try:
            session = cited(source, short, match["ordinal"])
        except ValueError as exc:
            reason = str(exc)
        else:
            rest = session.session_id[len(short) :]
            end = match.end("id") - match.start()
            new = old[:end] + rest + old[end:]
            fits = session.source == source and session.session_id.startswith(short)
            if fits and is_input(new):
                inserts.append((ends[match.end("id") - 1], rest))
            else:  # a native id that is too short, or that the format cannot hold
                new, reason = None, f"the id of {session.reference} cannot be cited"
        outcomes.append(Outcome(number, old, new, reason))
    for position, rest in reversed(inserts):
        raw = raw[:position] + rest + raw[position:]
    return raw, outcomes


def plan_citation_upgrade(
    text: str, heading: str | None, cited: Cited
) -> tuple[str, list[Outcome], list[Problem]]:
    """What the upgrade does to one document: the new text, the outcome of each short
    citation, and the problems of the table. It reads and writes nothing.

    Only the characters of an id change. The spacing of a row written by hand, its
    escapes, a strike and its line break (or the lack of one at the end of the file)
    stay as they are, because the row is not rendered again. With a table problem the
    text comes back unchanged: no writer touches a table that does not parse.
    """
    lines = text.splitlines(keepends=True)
    _notes, section = scan_annotations(lines, conversation_heading=heading)
    if section is None:
        return text, [], []
    rows, problems = parse_table(lines, section)
    outcomes: list[Outcome] = []
    for row in rows:
        line = lines[row.line - 1]
        table = bare_line(line).strip()  # the text that parse_row read
        spans = _cell_spans(table)
        if spans is None or len(spans) != 7:  # parse_row took this line, so it is a row
            raise DecisionError(f"row #{row.number} does not hold seven cells")
        offset = line.index(table)
        start, end = (offset + position for position in spans[6])
        cell, found = _with_full_ids(line[start:end], row.number, cited)
        outcomes.extend(found)
        lines[row.line - 1] = line[:start] + cell + line[end:]
    if problems or all(outcome.new is None for outcome in outcomes):
        return text, outcomes, problems
    return "".join(lines), outcomes, problems


class _CitedSessions:
    """The :data:``Cited`` of a store. A short id is made full only when it names one
    session and that session holds the cited frame: a short id whose own session is
    gone can match one other session by chance, and the frame number tells them apart
    when that session is shorter.

    The frame count of a session is kept until :meth:``forget``, so one pass over one
    document reads each cited session once. The upgrade calls it before each pass: a
    count from an earlier document must not refuse a citation, and a count from before
    the lock must not decide a write."""

    def __init__(self, store: SessionStore, sessions: list[SessionRecord]) -> None:
        self._store = store
        self._sessions = sessions
        self._frame_counts: dict[Path, int] = {}

    def forget(self) -> None:
        self._frame_counts.clear()

    def __call__(self, source: str, short: str, ordinal: str) -> SessionRecord:
        session = self._store.resolve(f"{source}:{short}", self._sessions)  # none, several
        if session.path not in self._frame_counts:
            try:
                _anchor, found = frames.locate(frames.read_text(session.path))
            except (OSError, UnicodeDecodeError) as exc:
                raise ValueError(f"cannot read {session.reference}: {exc}") from exc
            except ValueError as exc:  # a legacy or a corrupt export has no frames
                raise ValueError(f"{session.reference} has no frames to cite: {exc}") from exc
            self._frame_counts[session.path] = len(found)
        count = self._frame_counts[session.path]
        # A frame number is text here. One with more digits than the count is past it,
        # and int() refuses a number of several thousand digits.
        if len(ordinal) > len(str(count)) or int(ordinal) >= count:
            shown = ordinal if len(ordinal) <= 12 else f"{ordinal[:12]}..."
            raise ValueError(f"{session.reference} has no frame {shown}")
        return session


def _upgrade_document(
    record: SessionRecord, cited: _CitedSessions, *, write: bool
) -> tuple[list[Outcome], list[Problem]]:
    """The outcomes for one document, and the problems of its table. Raises when the
    document holds an upgradable citation and cannot be upgraded: :class:``TableProblem``
    for a table that does not parse, ``OSError`` or ``UnicodeDecodeError`` for a file that
    cannot be read, and :class:``~cairn.storage.ConcurrentChangeError`` for one that
    changed during the write.

    A problem comes back when no row that parses holds an upgradable citation. The table
    reader leaves out a row that does not parse, so a short citation in it is in no
    outcome: the caller names the problem, or the store would look clean.

    The first read is the prefix that the table reader reads, without a lock: most
    documents hold no short citation. A document that needs a write is read again
    whole, under its lock in a real run, and the outcomes come from that second read,
    with the frame counts read again after the lock is taken. So the report names what
    was written, and a dry run fails on the documents that a real run cannot read or
    parse. Only the write itself can still fail later.
    """
    heading = _HEADINGS.get(record.source, _CONVERSATION)
    path = record.path
    cited.forget()  # a count from an earlier document can be old: the session can grow
    _text, outcomes, problems = plan_citation_upgrade(read_prefix(path, heading), heading, cited)
    if all(outcome.new is None for outcome in outcomes):
        return outcomes, problems
    with locked(document_lock(path)) if write else nullcontext():
        cited.forget()  # a count from before the lock must not decide this write
        # Keep CRLF and every other byte exactly: frame lengths count them.
        with path.open(encoding="utf-8", newline="") as handle:
            text = handle.read()
        new_text, outcomes, problems = plan_citation_upgrade(text, heading, cited)
        if problems and any(outcome.new is not None for outcome in outcomes):
            raise TableProblem(problems[0].line, problems[0].reason)
        if write and new_text != text:
            atomic_write(path, new_text, check_unchanged=True, expected=text.encode("utf-8"))
    return outcomes, problems


def upgrade_citations(
    store: SessionStore, *, write: bool
) -> tuple[list[CitationUpgrade], dict[Path, str], list[tuple[Path, Problem]]]:
    """Give each stored citation with an id under ``MIN_ID`` characters the full session id.

    A row written before ``decide --source`` required ``MIN_ID`` characters can hold a
    shorter id, which ``cairn recall verify`` calls malformed. Such a citation changes
    only when it names exactly one session of the store and that session holds the
    cited frame, and only the characters of the id change
    (:func:``plan_citation_upgrade``). A citation that does not is reported and left:
    :data:``cairn.citations.STORED`` still reads it.

    ``write=False`` reads and reports only. Returns the outcome of each short citation
    of the documents that could be upgraded, for each document that holds an
    upgradable citation and could not be, the reason, and each table problem of the
    other documents: a row that does not parse was not checked for a short citation.
    It prints nothing itself. The store can warn about a document that it skips (one
    that is not UTF-8, for example): such a document is no record, so it is in no part
    of the result.
    """
    sessions = store.records(persist=write)
    cited = _CitedSessions(store, sessions)
    found: list[CitationUpgrade] = []
    failed: dict[Path, str] = {}
    unread: list[tuple[Path, Problem]] = []
    for record in [*sessions, *memory_records(store.config)]:
        try:
            outcomes, problems = _upgrade_document(record, cited, write=write)
        except TableProblem as exc:
            failed[record.path] = f"cannot parse ## Decisions: {exc}"
        except ConcurrentChangeError:
            failed[record.path] = "the file changed during the write"
        except (OSError, UnicodeDecodeError) as exc:
            failed[record.path] = str(exc)
        else:
            found.extend(CitationUpgrade(record, *outcome) for outcome in outcomes)
            unread.extend((record.path, problem) for problem in problems)
    return found, failed, unread


def run_upgrade(args: argparse.Namespace, store: SessionStore) -> int:
    """``cairn recall upgrade-citations``: list each short citation and its outcome."""
    found, failed, unread = upgrade_citations(store, write=not args.dry_run)
    changed = [upgrade for upgrade in found if upgrade.new is not None]
    left = [upgrade for upgrade in found if upgrade.new is None]
    for path, reason in failed.items():
        print(f"Error: {path}: {reason}", file=sys.stderr)
    for path, problem in unread:  # the line of ``recall decisions``, and what it means here
        print(
            f"Warning: {path}: line {problem.line}: {problem.reason} "
            "(not checked for short citations)",
            file=sys.stderr,
        )

    def entry(upgrade: CitationUpgrade) -> dict:
        return {
            "ref": f"{upgrade.record.reference}#{upgrade.number}",
            "path": str(upgrade.record.path),
            "old": upgrade.old,
            "new": upgrade.new,
            "reason": upgrade.reason or None,
        }

    if args.json:
        data = {
            "dry_run": bool(args.dry_run),
            "min_id": MIN_ID,
            "upgraded": [entry(upgrade) for upgrade in changed],
            "left": [entry(upgrade) for upgrade in left],
            "failed": [{"path": str(path), "reason": reason} for path, reason in failed.items()],
            "problems": [
                {"path": str(path), "line": problem.line, "reason": problem.reason}
                for path, problem in unread
            ],
        }
        print(json.dumps(data, indent=2))
        return 1 if failed else 0
    for upgrade in found:
        ref = f"{shown_ref(upgrade.record.source, upgrade.record.session_id)}#{upgrade.number}"
        if upgrade.new is None:
            print(f"{ref}  {upgrade.old}  left: {upgrade.reason}")
        else:
            print(f"{ref}  {upgrade.old} -> {upgrade.new}")
    documents = len({upgrade.record.path for upgrade in changed})
    verb = "to upgrade" if args.dry_run else "upgraded"
    print(
        f"{len(changed)} citations {verb} in {documents} documents, "
        f"{len(left)} left as they are, {len(failed)} documents failed"
    )
    return 1 if failed else 0


__all__ = [
    "CONFIDENCES",
    "HEADER",
    "HEADING",
    "KINDS",
    "MEMORY_DOC_TYPE",
    "MEMORY_SOURCE",
    "MEMORY_SOURCE_RE",
    "SEPARATOR",
    "STRUCK_RE",
    "SUPERSEDED_RE",
    "WITHDRAWN_RE",
    "ClaimWithdrawn",
    "DecisionError",
    "DecisionRow",
    "Problem",
    "TableProblem",
    "add_recall_parser",
    "apply",
    "cmd_decide",
    "cmd_forget",
    "full_ref",
    "memory_directory",
    "memory_document",
    "memory_label",
    "memory_records",
    "overdue_rows",
    "parse_row",
    "parse_table",
    "read_table",
    "render_row",
    "rewrite",
    "row_json",
    "run_recall",
    "shown_ref",
    "strike_withdrawn",
    "withdrawal",
]
