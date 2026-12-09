"""Frontmatter parse / emit / mutate correctness - the regression bar for the
hand-rolled YAML handling. Each test pins a bug the prior review found.

Run: python3 -m unittest discover -s tests
"""

from __future__ import annotations

import unittest
from typing import ClassVar

from cairn.frontmatter import (
    FrontmatterParseError,
    head_close,
    head_open,
    parse_frontmatter,
    preserved_tail,
    rewrite_preserved_tail,
    scan_annotations,
    title_line,
)

CANONICAL = (
    "---\n"
    "type: claude-session\n"
    "date: 2026-06-19\n"
    "session_id: 41b8c5c7-9f09-4f14-b24a-dbff294f7282\n"
    "repo: context\n"
    'title: "ed plan ⎿ /plan to preview"\n'
    "messages: 164\n"
    "last_activity: 2026-06-22T11:29:35.633Z\n"
    "status: active\n"
    "tags: []\n"
    "rating: null\n"
    'comments: ""\n'
    "projects: []\n"
    "---\n"
    "\n"
    "# Title\n"
    "\n"
    "## Conversation\n"
    "### User\n"
    "I said the build status: failed and gave it a rating: 3 here.\n"
)


class TitleRoundTrip(unittest.TestCase):
    def test_quotes_round_trip_without_growing_backslashes(self):
        # B2: escaping must be symmetric so quotes don't accumulate backslashes.
        title = 'say "hi" to the world'
        line = title_line(title)
        parsed = parse_frontmatter(f"---\n{line}\n---\n")
        self.assertEqual(parsed["title"], title)
        # second round must be a fixed point
        self.assertEqual(title_line(parsed["title"]), line)

    def test_backslashes_round_trip(self):
        title = r'a \ b "c"'
        parsed = parse_frontmatter(f"---\n{title_line(title)}\n---\n")
        self.assertEqual(parsed["title"], title)


class PreservedTailEmission(unittest.TestCase):
    def test_canonical_tail_is_stable(self):
        fm = parse_frontmatter(CANONICAL)
        tail = preserved_tail(fm)
        self.assertEqual(
            tail, ["status: active", "tags: []", "rating: null", 'comments: ""', "projects: []"]
        )


class MutationScoping(unittest.TestCase):
    """The headline fixes: mutations touch only the frontmatter tail, never the body."""

    def _body(self, content: str) -> str:
        return content.split("\n---\n", 1)[1]

    def test_set_status_does_not_touch_body(self):
        # B3: 'status: failed' in the body must survive a status change.
        out = rewrite_preserved_tail(CANONICAL, lambda fm: fm.__setitem__("status", "done"))
        assert out is not None  # CANONICAL has frontmatter
        self.assertIn("status: done", out)
        self.assertEqual(self._body(CANONICAL), self._body(out))
        self.assertIn("the build status: failed", out)  # body line untouched

    def test_set_rating_does_not_touch_body(self):
        # B4: 'rating: 3' in the body must survive a rating change.
        out = rewrite_preserved_tail(CANONICAL, lambda fm: fm.__setitem__("rating", 8))
        assert out is not None  # CANONICAL has frontmatter
        self.assertIn("rating: 8", out)
        self.assertIn("gave it a rating: 3 here", out)

    def test_unchanged_mutation_is_byte_identical(self):
        # Re-emitting the same values must reproduce the file exactly (no churn).
        out = rewrite_preserved_tail(CANONICAL, lambda fm: None)
        self.assertEqual(out, CANONICAL)

    def test_tags_cannot_inject_frontmatter_keys(self):
        # B8: a newline in a tag must not create a new top-level key.
        out = rewrite_preserved_tail(
            CANONICAL, lambda fm: fm.__setitem__("tags", ["foo\nstatus: hacked".replace("\n", " ")])
        )
        assert out is not None  # CANONICAL has frontmatter
        reparsed = parse_frontmatter(out)
        self.assertEqual(reparsed["status"], "active")  # not "hacked"
        self.assertEqual(reparsed["tags"], ["foo status: hacked"])

    def test_comment_block_round_trips_through_reparse(self):
        # B5/B6: multi-line comment blocks survive a parse→emit cycle.
        step1 = rewrite_preserved_tail(CANONICAL, lambda fm: fm.__setitem__("comments", "first"))
        assert step1 is not None  # CANONICAL has frontmatter
        step2 = rewrite_preserved_tail(
            step1,
            lambda fm: fm.__setitem__(
                "comments", (parse_frontmatter(step1).get("comments") or "") + "\nsecond"
            ),
        )
        assert step2 is not None
        fm = parse_frontmatter(step2)
        self.assertEqual(fm["comments"], "first\nsecond")
        self.assertEqual(self._body(CANONICAL), self._body(step2))

    def test_no_frontmatter_returns_none(self):
        self.assertIsNone(rewrite_preserved_tail("no frontmatter here", lambda fm: None))

    def test_provenance_survives_tail_mutations(self):
        # The provenance key sits in the head, directly before status: every tail
        # mutation keeps the head, so the key survives byte for byte.
        doc = CANONICAL.replace("\nstatus: active", "\nprovenance: tool\nstatus: active", 1)
        head = doc.split("\nstatus:", 1)[0]
        mutations: tuple[tuple[str, object], ...] = (
            ("status", "done"),
            ("tags", ["widget"]),
            ("rating", 7),
            ("comments", "a note"),
            ("owner", "routine:example-daily"),
            ("links", ["parent claude:abc12345-feed-0000-0000-000000000000"]),
        )
        for key, value in mutations:
            with self.subTest(key=key):

                def mutate(fm: dict, k: str = key, v: object = value) -> None:
                    fm[k] = v

                out = rewrite_preserved_tail(doc, mutate)
                assert out is not None
                self.assertTrue(out.startswith(head + "\nstatus:"))
                self.assertEqual(parse_frontmatter(out)["provenance"], "tool")


class ParserHardening(unittest.TestCase):
    """The hardened parser fails loudly on YAML it can't faithfully round-trip,
    instead of silently mis-parsing it and corrupting preserved fields."""

    def test_no_block_returns_empty_dict(self):
        # A non-session markdown file has no fields - not an error (listing skips it).
        self.assertEqual(parse_frontmatter("# just a heading\n"), {})

    def test_block_dialect_round_trips(self):
        fm = parse_frontmatter(CANONICAL)
        self.assertEqual(fm["type"], "claude-session")
        self.assertEqual(fm["messages"], "164")
        self.assertEqual(fm["tags"], [])
        self.assertEqual(fm["projects"], [])
        self.assertEqual(fm["comments"], "")

    def test_block_sequence_items_parse(self):
        fm = parse_frontmatter("---\ntags:\n  - a\n  - b\n---\n")
        self.assertEqual(fm["tags"], ["a", "b"])

    def test_block_scalar_parses(self):
        fm = parse_frontmatter("---\ncomments: |\n  one\n  two\n---\n")
        self.assertEqual(fm["comments"], "one\ntwo")

    def test_flow_sequence_raises(self):
        with self.assertRaises(FrontmatterParseError):
            parse_frontmatter("---\ntags: [a, b]\n---\n")

    def test_flow_mapping_raises(self):
        with self.assertRaises(FrontmatterParseError):
            parse_frontmatter("---\nmeta: {x: 1}\n---\n")

    def test_folded_scalar_raises(self):
        with self.assertRaises(FrontmatterParseError):
            parse_frontmatter("---\nsummary: >\n  folded\n---\n")

    def test_nested_mapping_raises(self):
        with self.assertRaises(FrontmatterParseError):
            parse_frontmatter("---\nouter:\n  inner: 1\n---\n")

    def test_orphan_list_item_raises(self):
        with self.assertRaises(FrontmatterParseError):
            parse_frontmatter("---\n  - orphan\n---\n")

    def test_line_without_colon_raises(self):
        with self.assertRaises(FrontmatterParseError):
            parse_frontmatter("---\nnot a mapping line\n---\n")


class HeadHelpers(unittest.TestCase):
    """head_open/head_close emit exactly the lines the per-skill heads used to
    hand-build, so the shared seam is byte-identical to the old inline code."""

    def test_head_open_lines(self):
        self.assertEqual(
            head_open("claude-session", "2026-06-19", "session_id", "abc"),
            ["---", "type: claude-session", "date: 2026-06-19", "session_id: abc"],
        )

    def test_head_close_with_message_count(self):
        self.assertEqual(
            head_close("2026-06-22T11:29:35.633Z", 164),
            ["messages: 164", "last_activity: 2026-06-22T11:29:35.633Z"],
        )

    def test_head_close_without_message_count(self):
        # Meeting transcripts (granola) have no turn count.
        self.assertEqual(
            head_close("2026-06-22T11:29:35.633Z"),
            ["last_activity: 2026-06-22T11:29:35.633Z"],
        )

    def test_head_close_defaults_last_activity_to_now(self):
        lines = head_close(None, 5)
        self.assertEqual(lines[0], "messages: 5")
        self.assertTrue(lines[1].startswith("last_activity: "))
        self.assertGreater(len(lines[1]), len("last_activity: "))


if __name__ == "__main__":
    unittest.main()


class TestTitleLineFlattening(unittest.TestCase):
    def test_line_breaks_become_spaces(self):
        from cairn.frontmatter import parse_frontmatter, title_line

        line = title_line("First line\nSecond line\r\nThird")
        self.assertEqual(line, 'title: "First line Second line Third"')
        self.assertEqual(
            parse_frontmatter(f"---\n{line}\n---\n")["title"], "First line Second line Third"
        )


class TestQuotedLinkDedupe(unittest.TestCase):
    def test_hand_quoted_link_is_not_duplicated(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        from cairn.mutations import add_link

        # add_link takes a document lock under $HOME; keep it in the temp dir.
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"HOME": str(Path(tmp) / "home")}),
        ):
            doc = Path(tmp) / "s.md"
            doc.write_text(
                "---\ntype: codex-session\nsession_id: abc\nstatus: active\ntags: []\n"
                'rating: null\ncomments: ""\nprojects: []\nlinks:\n  - "peer claude:x"\n---\n'
            )
            self.assertTrue(add_link(lambda _sid: doc, "abc", "peer", "claude:x"))
            text = doc.read_text()
            self.assertEqual(text.count("peer claude:x"), 1)
            self.assertNotIn('"peer claude:x"', text)


class TestQuotedListItems(unittest.TestCase):
    def test_quoted_list_item_round_trips(self):
        from cairn.frontmatter import parse_frontmatter

        text = '---\nartifacts:\n  - "dir/a \\"b\\": c.md"\n  - plain.md\n---\nbody\n'
        parsed = parse_frontmatter(text)
        self.assertEqual(parsed["artifacts"], ['dir/a "b": c.md', "plain.md"])
        from cairn.frontmatter import preserved_tail

        quoted = (
            '---\nstatus: active\ntags:\n  - "\\"q\\""\n  - a b\nprojects:\n  - "\\"p\\""\n---\nx\n'
        )
        fm = parse_frontmatter(quoted)
        self.assertEqual(fm["tags"], ['"q"', "a b"])
        again = parse_frontmatter("---\n" + "\n".join(preserved_tail(fm)) + "\n---\nx\n")
        self.assertEqual(again["tags"], ['"q"', "a b"])
        self.assertEqual(again["projects"], ['"p"'])


class TestScanAnnotations(unittest.TestCase):
    def test_scan_annotations_unclosed_fence_fallback(self):
        notes = "## My Notes\n\n```md\n## Not a heading\n```\nmine\n\n"
        table = "## Decisions\n\n| # | claim |\n```python\n| left open\n"
        body = "## Conversation\n\n<!-- cairn:turn 9 -->\n### User\nhi\n"
        lines = (notes + table + body).splitlines()
        # The fence in My Notes is closed, so its heading stays inside My Notes; the
        # fence in Decisions is not, so that section falls back to ending at the
        # next heading instead of swallowing the conversation.
        self.assertEqual(scan_annotations(lines), ((0, 7), (7, 12)))
        self.assertEqual(lines[12], "## Conversation")
        self.assertEqual(scan_annotations(lines, conversation_heading=None), ((0, 7), (7, 12)))


class TestPlacementKeys(unittest.TestCase):
    """The placement keys of the preserved tail, and ``mutations.set_placement``."""

    FULL: ClassVar[dict[str, str]] = {
        "multiplexer": "rex",
        "multiplexer_pane": "block:00000000-0000-7000-8000-00000000000a",
        "multiplexer_session": "session:00000000-0000-7000-8000-00000000000b",
        "multiplexer_session_label": 'a "quoted": label 🪨',
    }

    def test_a_document_without_a_placement_renders_byte_identically(self):
        self.assertEqual(rewrite_preserved_tail(CANONICAL, lambda fm: None), CANONICAL)
        blank = {key: " " for key in self.FULL}
        self.assertEqual(preserved_tail(blank), preserved_tail(None))

    def test_placement_keys_come_last_and_are_always_quoted(self):
        tail = preserved_tail({"owner": "routine:example-daily", **self.FULL})
        self.assertEqual(
            tail[-5:],
            [
                "owner: routine:example-daily",
                'multiplexer: "rex"',
                'multiplexer_pane: "block:00000000-0000-7000-8000-00000000000a"',
                'multiplexer_session: "session:00000000-0000-7000-8000-00000000000b"',
                'multiplexer_session_label: "a \\"quoted\\": label 🪨"',
            ],
        )
        again = parse_frontmatter("---\n" + "\n".join(tail) + "\n---\nx\n")
        self.assertEqual({key: again[key] for key in self.FULL}, self.FULL)
        self.assertEqual(preserved_tail(again), tail)

    def run_set(self, fields):
        import io
        import os
        import tempfile
        from contextlib import redirect_stderr
        from pathlib import Path
        from unittest.mock import patch

        from cairn.mutations import set_placement

        # set_placement takes a document lock under $HOME; keep it in the temp dir.
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, {"HOME": str(Path(tmp) / "home")}),
        ):
            doc = Path(tmp) / "s.md"
            doc.write_text(CANONICAL, encoding="utf-8")
            results = []
            err = io.StringIO()
            with redirect_stderr(err):
                for one in fields:
                    results.append(set_placement(lambda _sid: doc, "abc", one))
            return results, doc.read_text(encoding="utf-8"), err.getvalue()

    def test_set_placement_writes_the_tail_and_leaves_head_and_body(self):
        (written,), text, _ = self.run_set([self.FULL])
        self.assertTrue(written)
        self.assertEqual({key: parse_frontmatter(text)[key] for key in self.FULL}, self.FULL)
        head, body = CANONICAL.split("status: active", 1)[0], CANONICAL.split("\n---\n", 1)[1]
        self.assertTrue(text.startswith(head + "status: active"))
        self.assertTrue(text.endswith("\n---\n" + body))

    def test_a_placement_in_another_pane_removes_the_older_session(self):
        other = {
            **self.FULL,
            "multiplexer_pane": "block:00000000-0000-7000-8000-00000000000c",
            "multiplexer_session": None,
            "multiplexer_session_label": None,
        }
        results, text, _ = self.run_set([self.FULL, other])
        self.assertEqual(results, [True, True])
        fm = parse_frontmatter(text)
        self.assertEqual(fm["multiplexer_pane"], other["multiplexer_pane"])
        self.assertNotIn("multiplexer_session", fm)
        self.assertNotIn("multiplexer_session_label", fm)

    def test_a_pane_only_placement_in_the_same_pane_keeps_the_known_session(self):
        # The pane closes with its agent, so the session cannot be asked this time.
        pane_only = {**self.FULL, "multiplexer_session": None, "multiplexer_session_label": None}
        results, text, _ = self.run_set([self.FULL, pane_only])
        self.assertEqual(results, [True, True])
        fm = parse_frontmatter(text)
        self.assertEqual({key: fm[key] for key in self.FULL}, self.FULL)

    def test_a_new_session_in_the_same_pane_never_keeps_the_old_label(self):
        # The pane moved to another session, and that session's label could not be stored.
        moved = {
            **self.FULL,
            "multiplexer_session": "session:00000000-0000-7000-8000-00000000000d",
            "multiplexer_session_label": None,
        }
        results, text, _ = self.run_set([self.FULL, moved])
        self.assertEqual(results, [True, True])
        fm = parse_frontmatter(text)
        self.assertEqual(fm["multiplexer_session"], moved["multiplexer_session"])
        self.assertNotIn("multiplexer_session_label", fm)

    def test_a_value_that_is_not_one_line_is_refused_and_nothing_is_written(self):
        for bad in ("two\nlines", "tab\there", " ", "line\u2028break", "del\x7f", "c1\x85"):
            with self.subTest(bad=bad):
                (written,), text, err = self.run_set(
                    [{**self.FULL, "multiplexer_session_label": bad}]
                )
                self.assertFalse(written)
                self.assertEqual(text, CANONICAL)
                self.assertIn("invalid multiplexer_session_label", err)

    def test_a_partial_or_unknown_key_set_is_refused(self):
        partial = {"multiplexer": "rex", "multiplexer_pane": "block:x"}
        extra = {**self.FULL, "status": "done"}
        results, text, err = self.run_set([partial, extra])
        self.assertEqual(results, [False, False])
        self.assertEqual(text, CANONICAL)
        self.assertIn("a placement names exactly multiplexer,", err)
