"""The frame citation format (:mod:``cairn.citations``) and the upgrade of stored citations.

The upgrade tests write real export documents into a temp store, as
``tests.test_decisions`` does, and run ``cairn recall upgrade-citations`` in process.
"""

from __future__ import annotations

import unittest

from cairn.citations import JOURNAL, MIN_ID, STORED, Citation, is_input
from cairn.registry import SOURCES
from tests.test_decisions import SID, doc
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
FULL_1 = f"[claude:{SID} f1]"
FULL_3 = f"supersedes #1 [claude:{SID} f0] [codex:9b f4]"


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
        """The fault this module removes: an input that ``decide`` stored and
        ``recall verify`` then called malformed."""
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

    def test_the_parts_of_a_citation_round_trip(self):
        match = JOURNAL.search("as shown [codex:9b1d07aa f4] here")
        assert match is not None
        cited = Citation.of(match)
        self.assertEqual(cited, Citation("codex", "9b1d07aa", 4))
        self.assertEqual(str(cited), "[codex:9b1d07aa f4]")
        self.assertEqual(str(cited._replace(id="9b1d07aa-0001")), "[codex:9b1d07aa-0001 f4]")


class TestUpgrade(WithdrawalFixture):
    def setUp(self):
        super().setUp()
        self.path = self.write_doc("a.md", doc(rows=SHORT_ROWS))
        self.write_doc("b.md", doc(OTHER, rows=None))
        self.before = self.path.read_text()

    def sources(self) -> list[str]:
        return [row.source for row in table_rows(self.path.read_text())]

    def test_dry_run_lists_the_changes_and_writes_nothing(self):
        code, text, err = self.recall("upgrade-citations", "--dry-run")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(
            text,
            f"claude:3f2a9c1e#1  [claude:3f2a9 f1] -> {FULL_1}\n"
            f"claude:3f2a9c1e#3  [claude:3f2a9 f0] -> [claude:{SID} f0]\n"
            "claude:3f2a9c1e#3  [codex:9b f4]  left: no session found matching 'codex:9b'\n"
            "claude:3f2a9c1e#4  [claude:3f2a f7]  left: ambiguous session 'claude:3f2a'; "
            f"choose claude:{SID}, claude:{OTHER}\n"
            "2 citations to upgrade in 1 documents, 2 left as they are\n",
        )
        self.assertEqual(self.path.read_text(), self.before)

    def test_upgrade_rewrites_only_the_short_ids_that_name_one_session(self):
        code, text, _ = self.recall("upgrade-citations")
        self.assertEqual(code, 0)
        self.assertTrue(text.endswith("2 citations upgraded in 1 documents, 2 left as they are\n"))
        self.assertEqual(
            self.sources(), [FULL_1, "[claude:3f2a9c1e f2]", FULL_3, "[claude:3f2a f7]"]
        )
        # Every line but the two rows keeps its bytes.
        old, new = self.before.splitlines(keepends=True), self.path.read_text().splitlines(True)
        changed = [number for number, (a, b) in enumerate(zip(old, new, strict=True)) if a != b]
        self.assertEqual(len(changed), 2)
        # What it wrote is input that decide takes, and what stays still reads.
        self.assertTrue(is_input(FULL_1))
        row = table_rows(self.path.read_text())[2]
        self.assertEqual(row.citations, [f"[claude:{SID} f0]", "[codex:9b f4]"])

    def test_a_second_run_changes_nothing(self):
        self.recall("upgrade-citations")
        after = self.path.read_text()
        code, text, _ = self.recall("upgrade-citations")
        self.assertEqual(code, 0)
        self.assertTrue(text.endswith("0 citations upgraded in 0 documents, 2 left as they are\n"))
        self.assertEqual(self.path.read_text(), after)

    def test_json_names_each_outcome(self):
        code, data, _ = self.recall("upgrade-citations", "--dry-run", "--json")
        self.assertEqual(code, 0)
        self.assertEqual((data["dry_run"], data["min_id"], data["failed"]), (True, MIN_ID, []))
        self.assertEqual(
            [(u["ref"], u["old"], u["new"]) for u in data["upgraded"]],
            [
                (f"claude:{SID}#1", "[claude:3f2a9 f1]", FULL_1),
                (f"claude:{SID}#3", "[claude:3f2a9 f0]", f"[claude:{SID} f0]"),
            ],
        )
        self.assertEqual([u["old"] for u in data["left"]], ["[codex:9b f4]", "[claude:3f2a f7]"])
        self.assertTrue(all(u["new"] is None and u["reason"] for u in data["left"]))

    def test_a_table_that_does_not_parse_is_reported_and_left(self):
        broken = SHORT_ROWS + "\n| x | not a row |"
        path = self.write_doc("a.md", doc(rows=broken))
        before = path.read_text()
        code, text, err = self.recall("upgrade-citations")
        self.assertEqual(code, 1)
        self.assertIn("cannot parse ## Decisions in a.md", err)
        self.assertIn("claude:3f2a9c1e#1  [claude:3f2a9 f1]  not written\n", text)
        self.assertTrue(text.endswith("0 citations upgraded in 0 documents, 2 left as they are\n"))
        self.assertEqual(path.read_text(), before)


if __name__ == "__main__":
    unittest.main()
