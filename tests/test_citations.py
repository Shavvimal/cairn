"""The frame citation format (:mod:`cairn.citations`) and the upgrade of stored citations.

The upgrade tests write real export documents into a temp store, as
'tests.test_decisions' does, and run 'cairn recall upgrade-citations' in process.
"""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from cairn import decisions
from cairn.citations import JOURNAL, MIN_ID, STORED, is_input
from cairn.decisions import plan_citation_upgrade
from cairn.registry import SOURCES
from tests.test_decisions import SID, doc, messages, notes_with
from tests.test_recall_digest import document, msg
from tests.test_shared_store import table_rows
from tests.test_withdrawals import WithdrawalFixture

OTHER = "3f2a0000-aaaa-4bbb-8ccc-000000000002"  # shares "3f2a" with SID, not "3f2a9"
SHORT_ROWS = (
    "| 1 | Cited by a short id | decision | high | 2026-10-28 |  | [claude:3f2a9 f1] |\n"
    "| 2 | Cited by a long id | fact | high | 2026-10-28 |  | [claude:3f2a9c1e f2] |\n"
    "| 3 | Two citations | decision | medium | 2026-10-29 |  |"
    " supersedes #1 [claude:3f2a9 f0] [codex:9b f4] |\n"
    "| 4 | A start that two sessions share | decision | low | 2026-10-29 |  | [claude:3f2a f7] |"
)
# One row that cites the other session, so the document that holds it is not its target.
OTHER_ROW = "| 1 | Cites the other session | decision | high | 2026-10-28 |  | [claude:3f2a0 f1] |"
FULL_1 = f"[claude:{SID} f1]"
FULL_0 = f"[claude:{SID} f0]"


def upgraded(text: str) -> str:
    """'text' with the two short ids of SHORT_ROWS that name one session made full."""
    return text.replace("[claude:3f2a9 f1]", FULL_1).replace("[claude:3f2a9 f0]", FULL_0)


def tree(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


class TestFormat(unittest.TestCase):
    def test_each_reader_has_its_own_strictness(self):
        cases = (  # text, a journal reads it, decide takes it, a stored row reads it
            ("[claude:3f2a9c1e f12]", True, True, True),
            ("[claude:3f2a9c1 f12]", False, False, True),  # 7 characters
            ("[claude:3 f0]", False, False, True),
            ("[claude:3f2a9c1e f007]", True, False, False),  # a leading zero
            ("[notasource:3f2a9c1e f1]", True, False, False),  # the verifier names it
            ("[memory:3f2a9c1e f1]", True, False, False),
            ("[claude:3f2a9c1e f]", False, False, False),
            ("[claude:_f2a9c1e f1]", False, False, False),
            ("[Claude:3f2a9c1e f1]", False, False, False),
        )
        for text, journal, accepted, stored in cases:
            with self.subTest(text=text):
                self.assertEqual(JOURNAL.fullmatch(text) is not None, journal)
                self.assertEqual(is_input(text), accepted)
                self.assertEqual(STORED.fullmatch(text) is not None, stored)

    def test_what_decide_takes_the_verifier_reads(self):
        """The fault this module removes: an input that 'decide' stored and
        'recall verify' then called malformed."""
        ids = ("3", "3f2a", "3f2a9c1", "3f2a9c1e", "3f2a9c1e-5b7d-4c11", "A.b_c-d9", "x" * 40)
        accepted = 0
        for source in (*(s.source for s in SOURCES), "memory", "other"):
            for ident in ids:
                for frame in ("0", "1", "12", "007", ""):
                    text = f"[{source}:{ident} f{frame}]"
                    if not is_input(text):
                        continue
                    accepted += 1
                    with self.subTest(text=text):
                        self.assertIsNotNone(JOURNAL.fullmatch(text))
                        self.assertIsNotNone(STORED.fullmatch(text))
                        self.assertGreaterEqual(len(ident), MIN_ID)
        self.assertGreater(accepted, 0)

    def test_input_is_a_list_with_single_spaces(self):
        one = "[claude:3f2a9c1e f12]"
        self.assertTrue(is_input(f"{one} [codex:9b1d07aa f4]"))
        for value in ("", f"{one}  {one}", f"{one},{one}", f" {one}", f"{one}\n", f"see {one}"):
            with self.subTest(value=value):
                self.assertFalse(is_input(value))

    def test_a_session_source_of_the_registry_is_cited_without_an_edit(self):
        for source in SOURCES:
            text = f"[{source.source}:3f2a9c1e f1]"
            with self.subTest(source=source.source):
                self.assertEqual(is_input(text), bool(source.session_type))
                self.assertEqual(STORED.fullmatch(text) is not None, bool(source.session_type))

    def test_the_named_parts_of_a_match(self):
        match = JOURNAL.search("as shown [codex:9b1d07aa f4] here")
        assert match is not None
        self.assertEqual(
            (match["source"], match["id"], match["ordinal"]), ("codex", "9b1d07aa", "4")
        )
        stored = STORED.fullmatch("[codex:9b f4]")
        assert stored is not None
        self.assertEqual((stored["source"], stored["id"], stored["ordinal"]), ("codex", "9b", "4"))


def one_session(source: str, short: str, ordinal: str) -> SimpleNamespace:
    """The session that a citation names, for the plan tests: always SID, of its source."""
    return SimpleNamespace(source=source, session_id=SID, reference=f"{source}:{SID}")


class TestPlan(unittest.TestCase):
    """plan_citation_upgrade reads and writes nothing, so the edge cases run on text."""

    def plan(self, rows: str, resolve=one_session) -> tuple[str, str, list, list]:
        text = notes_with(rows)
        new, outcomes, problems = plan_citation_upgrade(text, None, resolve)
        return text, new, outcomes, problems

    def test_only_the_characters_of_the_id_change_in_a_row_written_by_hand(self):
        row = (
            "|  7 |   Spaced \\| piped   | decision |high| 2026-10-28 |  |   [claude:3f2a9 f3]   |"
        )
        text, new, outcomes, problems = self.plan(row)
        self.assertEqual(problems, [])
        self.assertEqual(new, text.replace("3f2a9 f3", f"{SID} f3"))
        self.assertEqual(outcomes, [(7, "[claude:3f2a9 f3]", f"[claude:{SID} f3]", "")])

    def test_a_citation_written_with_escapes_is_found_and_keeps_them(self):
        """The reader unescapes a cell before it looks for citations, so the upgrade
        must find what the reader finds."""
        for cell, upgraded_cell in (
            ("\\[claude:3f2a9 f1\\]", f"\\[claude:{SID} f1\\]"),
            ("[claude:3f\\2a9 f1]", f"[claude:3f\\2a9{SID[5:]} f1]"),
            (
                "a \\| b [claude:3f f0] \\\\ [claude:3f2a f2]",
                f"a \\| b [claude:{SID} f0] \\\\ [claude:{SID} f2]",
            ),
        ):
            with self.subTest(cell=cell):
                row = f"| 1 | A claim | decision | high | 2026-10-28 |  | {cell} |"
                text, new, outcomes, problems = self.plan(row)
                self.assertEqual(problems, [])
                self.assertEqual(new, text.replace(cell, upgraded_cell))
                self.assertEqual(decisions.unescape_cell(cell), decisions._decoded_cell(cell)[0])
                # What the report shows is what the reader shows: the unescaped citation.
                read = table_rows(new, conversation_heading=None)[0].citations
                self.assertEqual([new_citation for _n, _old, new_citation, _r in outcomes], read)

    def test_a_struck_row_and_crlf_line_breaks_stay(self):
        rows = (
            "| 1 | ~~Old plan~~ superseded by #2 | decision | low | 2026-10-29 |  | [claude:3f f1] |\r\n"
            "| 2 | New plan | decision | low | 2026-10-29 |  | supersedes #1 [claude:3f f2] |\r\n"
        )
        text, new, _outcomes, problems = self.plan(rows)
        self.assertEqual(problems, [])
        self.assertEqual(new, text.replace("[claude:3f f", f"[claude:{SID} f"))
        self.assertEqual(new.count("\r\n"), 2)

    def test_a_last_row_with_no_line_break_gets_none(self):
        text, new, _outcomes, _problems = self.plan(SHORT_ROWS.splitlines()[0])
        self.assertFalse(text.endswith("\n"))
        self.assertEqual(new, text.replace("3f2a9 f1", f"{SID} f1"))

    def test_a_frame_number_too_long_for_an_int_is_text(self):
        long = "[claude:3f2a9c1e f" + "1" * 5000 + "]"
        row = f"| 1 | A claim | decision | high | 2026-10-28 |  | {long} [claude:3f f2] |"
        text, new, outcomes, _problems = self.plan(row)
        self.assertEqual(new, text.replace("[claude:3f f2]", f"[claude:{SID} f2]"))
        self.assertEqual([old for _number, old, _new, _reason in outcomes], ["[claude:3f f2]"])

    def test_a_session_id_that_the_format_cannot_hold_is_left(self):
        def odd(source: str, short: str, ordinal: str) -> SimpleNamespace:
            return SimpleNamespace(
                source=source, session_id="abc:defghi", reference="claude:abc:defghi"
            )

        row = "| 1 | A claim | decision | high | 2026-10-28 |  | [claude:abc f1] |"
        text, new, outcomes, _problems = self.plan(row, odd)
        self.assertEqual(new, text)
        self.assertEqual(
            outcomes,
            [(1, "[claude:abc f1]", None, "the id of claude:abc:defghi cannot be cited")],
        )

    def test_a_session_of_another_source_is_not_taken(self):
        def other_source(source: str, short: str, ordinal: str) -> SimpleNamespace:
            return SimpleNamespace(source="codex", session_id=SID, reference=f"codex:{SID}")

        row = "| 1 | A claim | decision | high | 2026-10-28 |  | [claude:3f f1] |"
        text, new, outcomes, _problems = self.plan(row, other_source)
        self.assertEqual(new, text)
        self.assertEqual(
            outcomes, [(1, "[claude:3f f1]", None, f"the id of codex:{SID} cannot be cited")]
        )

    def test_a_table_with_a_problem_comes_back_unchanged(self):
        text, new, outcomes, problems = self.plan(SHORT_ROWS + "\n| x | not a row |")
        self.assertEqual(new, text)
        self.assertEqual([problem.reason for problem in problems], ["expected 7 cells, got 2"])
        self.assertTrue(any(new_citation for _n, _old, new_citation, _reason in outcomes))


class TestUpgrade(WithdrawalFixture):
    def setUp(self):
        super().setUp()
        self.path = self.write_doc("a.md", doc(rows=SHORT_ROWS))
        self.write_doc("b.md", doc(OTHER, rows=None))
        self.before = self.path.read_bytes()

    def test_dry_run_lists_the_changes_and_writes_nothing(self):
        files = tree(self.root)
        code, text, err = self.recall("upgrade-citations", "--dry-run")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(
            text,
            f"claude:3f2a9c1e#1  [claude:3f2a9 f1] -> {FULL_1}\n"
            f"claude:3f2a9c1e#3  [claude:3f2a9 f0] -> {FULL_0}\n"
            "claude:3f2a9c1e#3  [codex:9b f4]  left: no session found matching 'codex:9b'\n"
            "claude:3f2a9c1e#4  [claude:3f2a f7]  left: ambiguous session 'claude:3f2a'; "
            f"choose claude:{SID}, claude:{OTHER}\n"
            "2 citations to upgrade in 1 documents, 2 left as they are, 0 documents failed\n",
        )
        self.assertEqual(tree(self.root), files)  # no document, cache or lock file

    def test_upgrade_changes_the_two_ids_and_no_other_byte(self):
        code, text, _ = self.recall("upgrade-citations")
        self.assertEqual(code, 0)
        self.assertTrue(
            text.endswith(
                "2 citations upgraded in 1 documents, 2 left as they are, 0 documents failed\n"
            )
        )
        self.assertEqual(self.path.read_bytes(), upgraded(self.before.decode()).encode())
        rows = table_rows(self.path.read_text())
        self.assertEqual(
            rows[2].citations, [FULL_0, "[codex:9b f4]"]
        )  # the reader still reads both
        self.assertTrue(is_input(FULL_1))

    def test_an_escaped_citation_is_upgraded_in_both_modes(self):
        rows = "| 1 | Escaped | decision | high | 2026-10-28 |  | \\[claude:3f2a9 f1\\] |"
        path = self.write_doc("a.md", doc(rows=rows))
        before = path.read_bytes()
        line = f"claude:3f2a9c1e#1  [claude:3f2a9 f1] -> {FULL_1}\n"
        code, text, _ = self.recall("upgrade-citations", "--dry-run")
        self.assertEqual(
            (code, text),
            (
                0,
                line
                + "1 citations to upgrade in 1 documents, 0 left as they are, 0 documents failed\n",
            ),
        )
        self.assertEqual(path.read_bytes(), before)
        code, text, _ = self.recall("upgrade-citations")
        self.assertEqual(
            (code, text),
            (
                0,
                line
                + "1 citations upgraded in 1 documents, 0 left as they are, 0 documents failed\n",
            ),
        )
        self.assertEqual(path.read_bytes(), before.replace(b"3f2a9 f1", f"{SID} f1".encode()))

    def test_a_crlf_document_keeps_its_line_breaks(self):
        crlf = doc(rows=OTHER_ROW).replace("\n", "\r\n").encode()
        self.path.write_bytes(crlf)
        code, _text, err = self.recall("upgrade-citations")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.path.read_bytes(), crlf.replace(b"3f2a0 f1", f"{OTHER} f1".encode()))
        self.assertNotIn(b"\r\r", self.path.read_bytes())

    def test_a_second_run_changes_nothing(self):
        self.recall("upgrade-citations")
        after = self.path.read_bytes()
        code, text, _ = self.recall("upgrade-citations")
        self.assertEqual(code, 0)
        self.assertTrue(
            text.endswith(
                "0 citations upgraded in 0 documents, 2 left as they are, 0 documents failed\n"
            )
        )
        self.assertEqual(self.path.read_bytes(), after)

    def test_json_names_each_outcome(self):
        code, data, _ = self.recall("upgrade-citations", "--dry-run", "--json")
        self.assertEqual(code, 0)
        self.assertEqual((data["dry_run"], data["min_id"], data["failed"]), (True, MIN_ID, []))
        self.assertEqual(
            [(u["ref"], u["old"], u["new"]) for u in data["upgraded"]],
            [
                (f"claude:{SID}#1", "[claude:3f2a9 f1]", FULL_1),
                (f"claude:{SID}#3", "[claude:3f2a9 f0]", FULL_0),
            ],
        )
        self.assertEqual([u["old"] for u in data["left"]], ["[codex:9b f4]", "[claude:3f2a f7]"])
        self.assertTrue(all(u["new"] is None and u["reason"] for u in data["left"]))

    def test_a_table_that_does_not_parse_fails_the_same_in_a_dry_run(self):
        """The dry run reads the whole document, as the write does, so both modes fail
        on the same documents."""
        content = doc(rows=SHORT_ROWS + "\n| x | not a row |").encode()
        self.path.write_bytes(content)
        for argv in (("upgrade-citations", "--dry-run"), ("upgrade-citations",)):
            with self.subTest(argv=argv):
                code, text, err = self.recall(*argv)
                self.assertEqual(code, 1)
                self.assertIn(f"Error: {self.path}: cannot parse ## Decisions: line ", err)
                self.assertTrue(text.endswith("0 left as they are, 1 documents failed\n"))
                self.assertNotIn("->", text)  # no line claims an upgrade of this document
                self.assertEqual(self.path.read_bytes(), content)

    def test_a_row_that_does_not_parse_is_named_in_both_modes(self):
        """The table reader leaves out a row that does not parse, so a short citation in
        it is in no list. The command names the row: without that line, '0 left' and
        exit 0 would say that the store holds no short citation."""
        rows = "| 1 | Cited by a short id | nokind | high | 2026-10-28 |  | [claude:3f2a9 f1] |"
        content = doc(rows=rows).encode()
        self.path.write_bytes(content)
        for argv in (("upgrade-citations", "--dry-run"), ("upgrade-citations",)):
            with self.subTest(argv=argv):
                code, text, err = self.recall(*argv)
                self.assertEqual(code, 0)
                self.assertTrue(text.endswith("0 left as they are, 0 documents failed\n"))
                self.assertRegex(
                    err,
                    rf"^Warning: {re.escape(str(self.path))}: line \d+: unknown kind 'nokind'.* "
                    r"\(not checked for short citations\)\n$",
                )
                self.assertEqual(self.path.read_bytes(), content)
        code, data, _err = self.recall("upgrade-citations", "--dry-run", "--json")
        self.assertEqual((code, data["upgraded"], data["left"], data["failed"]), (0, [], [], []))
        [problem] = data["problems"]
        self.assertEqual(problem["path"], str(self.path))
        self.assertTrue(problem["reason"].startswith("unknown kind 'nokind'"))

    def test_a_document_that_the_store_cannot_read_is_skipped_in_both_modes(self):
        """A document that is not UTF-8 is not a record of the store, so no reader and no
        writer sees it. Both modes say the same and leave it."""
        content = doc(rows=OTHER_ROW).encode() + b"\xff\n"
        self.path.write_bytes(content)
        for argv in (("upgrade-citations", "--dry-run"), ("upgrade-citations",)):
            with self.subTest(argv=argv):
                code, text, err = self.recall(*argv)
                self.assertEqual(code, 0)
                self.assertIn(f"Warning: skipping {self.path}: 'utf-8' codec can't decode", err)
                self.assertTrue(text.startswith("0 citations "))
                self.assertEqual(self.path.read_bytes(), content)

    def test_json_gives_the_reason_of_a_failed_document(self):
        self.path.write_bytes(doc(rows=SHORT_ROWS + "\n| x | not a row |").encode())
        code, data, _err = self.recall("upgrade-citations", "--json")
        self.assertEqual((code, data["upgraded"]), (1, []))
        [failure] = data["failed"]
        self.assertEqual(failure["path"], str(self.path))
        self.assertTrue(failure["reason"].startswith("cannot parse ## Decisions: line "))

    def test_a_frame_that_the_session_does_not_hold_keeps_the_short_id(self):
        """A short id whose own session is gone can match one other session by chance.
        The document of SID holds frames 0, 1 and 2, so frame 3 is not a pointer into it."""
        long = "7" * 5000
        rows = (
            "| 1 | Cited | decision | high | 2026-10-28 |  |"
            f" [claude:3f2a9 f3] [claude:3f2a9 f2] [claude:3f2a9 f{long}] |"
        )
        self.path.write_bytes(doc(rows=rows).encode())
        code, text, _ = self.recall("upgrade-citations")
        self.assertEqual(code, 0)
        self.assertEqual(
            text,
            f"claude:3f2a9c1e#1  [claude:3f2a9 f3]  left: claude:{SID} has no frame 3\n"
            f"claude:3f2a9c1e#1  [claude:3f2a9 f2] -> [claude:{SID} f2]\n"
            f"claude:3f2a9c1e#1  [claude:3f2a9 f{long}]  left: claude:{SID} has no frame"
            " 777777777777...\n"
            "1 citations upgraded in 1 documents, 2 left as they are, 0 documents failed\n",
        )
        self.assertIn(
            f"[claude:3f2a9 f3] [claude:{SID} f2] [claude:3f2a9 f7".encode(), self.path.read_bytes()
        )

    def test_a_session_with_no_frames_is_not_cited(self):
        empty = document(OTHER, [], notes=notes_with(None))
        self.write_doc("b.md", empty)
        self.path.write_bytes(doc(rows=OTHER_ROW.replace("f1", "f0")).encode())
        code, text, _ = self.recall("upgrade-citations")
        self.assertEqual(code, 0)
        self.assertIn("[claude:3f2a0 f0]  left: ", text)
        self.assertTrue(
            text.endswith(
                "0 citations upgraded in 0 documents, 1 left as they are, 0 documents failed\n"
            )
        )

    def test_a_conversation_that_loses_frames_before_the_lock_is_not_cited(self):
        """The document cites its own frame 2. Between the first read and the lock,
        another writer cuts its conversation to one frame. The count of frames comes
        from the file as it is under the lock, so nothing is upgraded."""
        rows = "| 1 | Cites itself | decision | high | 2026-10-28 |  | [claude:3f2a9 f2] |"
        self.path.write_bytes(doc(rows=rows).encode())
        shorter = document(SID, messages()[:1], notes=notes_with(rows)).encode()
        real = decisions.document_lock

        def shorten_then_lock(path: Path) -> Path:
            if path == self.path:  # after the first read and its frame count, before the lock
                self.path.write_bytes(shorter)
            return real(path)

        with mock.patch.object(decisions, "document_lock", shorten_then_lock):
            code, text, _ = self.recall("upgrade-citations")
        self.assertEqual(code, 0)
        self.assertEqual(
            text,
            f"claude:3f2a9c1e#1  [claude:3f2a9 f2]  left: claude:{SID} has no frame 2\n"
            "0 citations upgraded in 0 documents, 1 left as they are, 0 documents failed\n",
        )
        self.assertEqual(self.path.read_bytes(), shorter)

    def test_a_replacement_of_equal_size_and_time_is_counted_again(self):
        """The same race, with a replacement of the same size and the same modification
        time: a count kept by those two values would be reused."""
        rows = "| 1 | Cites itself | decision | high | 2026-10-28 |  | [claude:3f2a9 f2] |"
        original = doc(rows=rows).encode()
        self.path.write_bytes(original)
        before = self.path.stat()
        shorter = b""
        for pad in range(len(original)):  # one message, padded to the same size
            only = [msg("user", "2026-10-28T09:00:00Z", "Plan." + "x" * (pad // 2))]
            title = "Fix the widget pipeline retry bug" + "y" * (pad - pad // 2)
            shorter = document(SID, only, notes=notes_with(rows), title=title).encode()
            if len(shorter) >= len(original):
                break
        self.assertEqual(len(shorter), len(original))
        real = decisions.document_lock

        def replace_then_lock(path: Path) -> Path:
            if path == self.path:
                self.path.write_bytes(shorter)
                os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
            return real(path)

        with mock.patch.object(decisions, "document_lock", replace_then_lock):
            code, text, _ = self.recall("upgrade-citations")
        self.assertEqual(code, 0)
        self.assertIn(f"[claude:3f2a9 f2]  left: claude:{SID} has no frame 2\n", text)
        self.assertEqual(self.path.read_bytes(), shorter)

    def test_a_cited_session_that_grows_between_two_documents_is_counted_again(self):
        """Document a.md cites frame 0 of the other session while it holds one frame.
        The session then grows to three frames, and c.md cites its frame 2. The count
        from a.md must not refuse the citation of c.md."""
        third = "9c000000-cccc-4ddd-8eee-000000000003"
        row = (
            "| 1 | Cites the other session | decision | high | 2026-10-28 |  | [claude:3f2a0 f{}] |"
        )
        self.path.write_bytes(doc(rows=row.format(0)).encode())
        other = self.write_doc("b.md", document(OTHER, messages()[:1], notes=notes_with(None)))
        last = self.write_doc("c.md", doc(third, rows=row.format(2)))
        real = decisions.read_prefix

        def grow_before_the_last(path: Path, heading: str | None) -> str:
            if path == last:
                other.write_bytes(doc(OTHER, rows=None).encode())  # three frames now
            return real(path, heading)

        with mock.patch.object(decisions, "read_prefix", grow_before_the_last):
            code, text, _ = self.recall("upgrade-citations")
        self.assertEqual(code, 0)
        self.assertTrue(
            text.endswith(
                "2 citations upgraded in 2 documents, 0 left as they are, 0 documents failed\n"
            )
        )
        self.assertIn(f"[claude:{OTHER} f0]".encode(), self.path.read_bytes())
        self.assertIn(f"[claude:{OTHER} f2]".encode(), last.read_bytes())

    def test_a_document_that_cannot_be_read_whole_fails_the_same_in_a_dry_run(self):
        """The table is readable and the bytes far into the conversation are not UTF-8.
        The store takes the document, the first read stops before the conversation,
        and the whole read fails: in a dry run too, because it reads the whole file."""
        content = doc(rows=OTHER_ROW).encode() + b"x" * 2_000_000 + b"\xff\n"
        self.path.write_bytes(content)
        for argv in (("upgrade-citations", "--dry-run", "--json"), ("upgrade-citations", "--json")):
            with self.subTest(argv=argv):
                code, data, err = self.recall(*argv)
                self.assertEqual((code, data["upgraded"], data["left"]), (1, [], []))
                [failure] = data["failed"]
                self.assertEqual(failure["path"], str(self.path))
                self.assertIn("codec can't decode byte 0xff", failure["reason"])
                self.assertIn(f"Error: {self.path}: ", err)
                self.assertEqual(self.path.read_bytes(), content)


if __name__ == "__main__":
    unittest.main()
