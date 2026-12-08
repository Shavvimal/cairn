"""Placement as data, the Rex capture, and the variables a peer must not inherit."""

from __future__ import annotations

import json
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from cairn.frontmatter import PLACEMENT_FIELDS, parse_frontmatter, preserved_tail
from cairn.multiplexers import PEER_SCRUB_ENV, Capture, Placement, capture
from tests import fake_rex
from tests.fake_rex import LABEL, PANE, SESSION


class TestPlacement(unittest.TestCase):
    def test_tail_fields_name_every_placement_key_in_order(self):
        fields = Placement("rex", PANE, SESSION, LABEL).tail_fields()
        self.assertEqual(tuple(fields), PLACEMENT_FIELDS)
        self.assertEqual(
            fields,
            {
                "multiplexer": "rex",
                "multiplexer_pane": PANE,
                "multiplexer_session": SESSION,
                "multiplexer_session_label": LABEL,
            },
        )
        self.assertEqual(
            Placement("rex", PANE).tail_fields(),
            {
                "multiplexer": "rex",
                "multiplexer_pane": PANE,
                "multiplexer_session": None,
                "multiplexer_session_label": None,
            },
        )

    def test_front_matter_round_trip_keeps_an_emoji_and_a_quote_in_the_label(self):
        for label in (LABEL, 'say "hi": now', "plain"):
            with self.subTest(label=label):
                placement = Placement("rex", PANE, SESSION, label)
                lines = preserved_tail(placement.tail_fields())
                fm = parse_frontmatter("---\n" + "\n".join(lines) + "\n---\nbody\n")
                self.assertEqual(Placement.from_front_matter(fm), placement)

    def test_a_document_without_a_pane_records_no_placement(self):
        self.assertIsNone(Placement.from_front_matter({}))
        self.assertIsNone(Placement.from_front_matter({"multiplexer": "rex"}))
        self.assertIsNone(Placement.from_front_matter({"multiplexer_pane": PANE}))
        self.assertEqual(
            Placement.from_front_matter({"multiplexer": "rex", "multiplexer_pane": PANE}),
            Placement("rex", PANE),
        )

    def test_capture_report_round_trip(self):
        self.assertEqual(Capture().report(), {})
        for captured in (
            Capture(Placement("rex", PANE, SESSION, LABEL)),
            Capture(Placement("rex", PANE), "only the pane is recorded: closed"),
            Capture(problem="REX_BLOCK is not a Rex block id: 'x'"),
        ):
            with self.subTest(captured=captured):
                report = json.loads(json.dumps(captured.report()))
                self.assertEqual(Capture.from_report({"state": "queued", **report}), captured)

    def test_a_request_with_a_malformed_placement_is_refused(self):
        with self.assertRaises(TypeError):
            Capture.from_report({"placement": "rex"})
        with self.assertRaises(TypeError):
            Capture.from_report({"placement": {"multiplexer": "rex", "tab": "x"}})
        with self.assertRaises(TypeError):
            Capture.from_report({"placement_problem": 3})


class TestRexCapture(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name) / "bin"

    def env(self, **extra: str) -> dict[str, str]:
        # PATH holds no rex: only REX_BIN_DIR can lead to one.
        return {"PATH": os.defpath, "REX_BIN_DIR": str(self.bin), **extra}

    def test_no_pane_variable_means_no_placement_and_no_rex_call(self):
        fake_rex.install(self.bin)
        self.assertEqual(capture(self.env()), Capture())
        self.assertEqual(capture(self.env(REX_BLOCK="")), Capture())
        self.assertEqual(fake_rex.calls(self.bin), [])

    def test_an_open_pane_gives_its_session_and_label(self):
        fake_rex.install(self.bin)
        self.assertEqual(
            capture(self.env(REX_BLOCK=PANE)), Capture(Placement("rex", PANE, SESSION, LABEL))
        )
        (argv,) = fake_rex.calls(self.bin)
        # The lookup never starts a server and never waits long for one.
        self.assertEqual(
            argv[:6], ["--autostart=false", "--timeout", "1s", "api", "call", "target.resolve"]
        )
        self.assertEqual(json.loads(argv[6]), {"kinds": ["session"], "queries": [PANE]})

    def test_a_malformed_pane_id_is_a_problem_and_no_placement(self):
        fake_rex.install(self.bin)
        for bad in ("garbage", "block:1234", PANE + "\nmultiplexer: x", SESSION):
            with self.subTest(bad=bad):
                captured = capture(self.env(REX_BLOCK=bad))
                self.assertIsNone(captured.placement)
                self.assertIn("REX_BLOCK is not a Rex block id", captured.problem or "")
        self.assertEqual(fake_rex.calls(self.bin), [])

    def assert_pane_only(self, captured: Capture, reason: str) -> None:
        self.assertEqual(captured.placement, Placement("rex", PANE))
        self.assertEqual(captured.problem, f"only the pane is recorded: {reason}")

    def test_a_closing_pane_keeps_the_pane_and_says_why_the_session_is_missing(self):
        fake_rex.install(self.bin, resolve=fake_rex.not_found())
        self.assert_pane_only(capture(self.env(REX_BLOCK=PANE)), f'no open block has ID "{PANE}"')

    def test_a_server_that_is_down_keeps_the_pane(self):
        fake_rex.install(self.bin, exit=4, stderr="Error: no Rex server is running\n")
        self.assert_pane_only(
            capture(self.env(REX_BLOCK=PANE)),
            "rex api call exited 4: Error: no Rex server is running",
        )

    def test_a_rex_that_hangs_is_stopped_inside_the_hook_budget(self):
        # The host gives a session-end hook 3 s. A rex that ignores SIGTERM must not use them.
        fake_rex.install(self.bin, hang=True)
        started = time.monotonic()
        captured = capture(self.env(REX_BLOCK=PANE))
        self.assertLess(time.monotonic() - started, 2.5)
        self.assert_pane_only(captured, "rex api did not exit in 1.25 s and was stopped")

    def test_a_bin_dir_that_cannot_be_read_keeps_the_pane(self):
        self.bin.mkdir(parents=True)
        (self.bin / "rex").write_text("#!/bin/sh\n", encoding="utf-8")
        self.bin.chmod(0o000)
        self.addCleanup(self.bin.chmod, 0o700)
        self.assert_pane_only(
            capture(self.env(REX_BLOCK=PANE)), "rex is not in REX_BIN_DIR or on PATH"
        )

    def test_a_label_that_is_not_one_line_keeps_the_session_and_drops_the_label(self):
        for label in ("bad\tlabel", "two\nlines", "del\x7f", " ", ""):
            with self.subTest(label=label):
                fake_rex.install(self.bin, resolve=fake_rex.resolved(label=label))
                self.assertEqual(
                    capture(self.env(REX_BLOCK=PANE)),
                    Capture(
                        Placement("rex", PANE, SESSION), f"the label of {SESSION} is not stored"
                    ),
                )

    def test_an_answer_for_another_target_keeps_the_pane(self):
        other = "block:00000000-0000-7000-8000-00000000000f"
        fake_rex.install(self.bin, resolve=fake_rex.resolved(pane=other))
        self.assert_pane_only(
            capture(self.env(REX_BLOCK=PANE)), "target.resolve answered for another target"
        )

    def test_a_missing_binary_keeps_the_pane(self):
        self.assert_pane_only(
            capture(self.env(REX_BLOCK=PANE)), "rex is not in REX_BIN_DIR or on PATH"
        )

    def test_an_answer_that_is_not_the_documented_shape_keeps_the_pane(self):
        answers = {
            "not json": "rex api call did not print JSON: Expecting value: line 1 column 1 (char 0)",
            "[]": "rex api call printed JSON that is not an object",
            '{"results": []}': "target.resolve did not answer with one result",
            json.dumps(fake_rex.resolved(session="window:x")): (
                "target.resolve gave no session id: 'window:x'"
            ),
        }
        for stdout, reason in answers.items():
            with self.subTest(stdout=stdout):
                fake_rex.install(self.bin, stdout=stdout)
                self.assert_pane_only(capture(self.env(REX_BLOCK=PANE)), reason)


class TestPeerScrub(unittest.TestCase):
    def test_the_pane_variables_and_the_resume_token_are_scrubbed(self):
        self.assertEqual(
            set(PEER_SCRUB_ENV), {"OSC7577_TOKEN", "REX_BLOCK", "REX_SESSION", "REX_CLIENT"}
        )

    def test_the_server_locator_stays(self):
        # Without REX_SERVER a rex command in the peer could start a second server.
        self.assertNotIn("REX_SERVER", PEER_SCRUB_ENV)
        self.assertNotIn("REX_BIN_DIR", PEER_SCRUB_ENV)


if __name__ == "__main__":
    unittest.main()
