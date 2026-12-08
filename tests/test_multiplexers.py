"""Placement as data, the Rex capture, and the variables a peer must not inherit."""

from __future__ import annotations

import json
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar

from cairn.frontmatter import PLACEMENT_FIELDS, parse_frontmatter, preserved_tail
from cairn.multiplexers import PEER_SCRUB_ENV, Capture, Placement, capture, locate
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


class RexFixture(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name) / "bin"

    def env(self, **extra: str) -> dict[str, str]:
        # PATH holds no rex: only REX_BIN_DIR can lead to one.
        return {"PATH": os.defpath, "REX_BIN_DIR": str(self.bin), **extra}


class TestRexCapture(RexFixture):
    """The hook's part: the environment is read, and nothing is started."""

    def test_no_pane_variable_means_no_placement(self):
        self.assertEqual(capture(self.env()), Capture())
        self.assertEqual(capture(self.env(REX_BLOCK="")), Capture())

    def test_a_pane_is_recorded_with_the_way_back_to_its_server_and_rex_is_not_run(self):
        fake_rex.install(self.bin)
        server = "unix:///tmp/example-rex.sock"
        captured = capture(self.env(REX_BLOCK=PANE, REX_SERVER=server, OSC7577_TOKEN="example"))
        self.assertEqual(captured.placement, Placement("rex", PANE))
        self.assertIsNone(captured.problem)
        # Only what a later question to that server needs: no PATH, no token.
        self.assertEqual(captured.environment, {"REX_BIN_DIR": str(self.bin), "REX_SERVER": server})
        self.assertEqual(fake_rex.calls(self.bin), [])

    def test_a_malformed_pane_id_is_a_problem_and_no_placement(self):
        for bad in ("garbage", "block:1234", PANE + "\nmultiplexer: x", SESSION):
            with self.subTest(bad=bad):
                captured = capture(self.env(REX_BLOCK=bad))
                self.assertIsNone(captured.placement)
                self.assertIn("REX_BLOCK is not a Rex block id", captured.problem or "")
                self.assertEqual(captured.environment, {})

    def test_a_capture_survives_the_request_file(self):
        captured = capture(self.env(REX_BLOCK=PANE, REX_SERVER="unix:///tmp/example-rex.sock"))
        report = json.loads(json.dumps(captured.report()))
        self.assertEqual(set(report), {"placement", "placement_env"})
        self.assertEqual(Capture.from_report(report), captured)
        with self.assertRaises(TypeError):
            Capture.from_report({"placement_env": {"REX_SERVER": 3}})
        with self.assertRaises(TypeError):
            Capture.from_report({"placement_env": ["REX_SERVER"]})


class TestRexLocate(RexFixture):
    """The worker's part: one bounded question to the server of the pane."""

    # The worker runs outside the pane: its own environment names no Rex.
    WORKER: ClassVar[dict[str, str]] = {"PATH": os.defpath}

    def located(self, **extra: str) -> Capture:
        return locate(capture(self.env(REX_BLOCK=PANE, **extra)), self.WORKER)

    def test_an_open_pane_gives_its_session_and_label(self):
        fake_rex.install(self.bin)
        located = self.located()
        self.assertEqual(located.placement, Placement("rex", PANE, SESSION, LABEL))
        self.assertIsNone(located.problem)
        (argv,) = fake_rex.calls(self.bin)
        # The question never starts a server and never waits long for one.
        self.assertEqual(
            argv[:6], ["--autostart=false", "--timeout", "1s", "api", "call", "target.resolve"]
        )
        self.assertEqual(json.loads(argv[6]), {"kinds": ["session"], "queries": [PANE]})

    def test_a_placement_that_has_its_session_is_not_asked_again(self):
        fake_rex.install(self.bin)
        once = self.located()
        self.assertEqual(locate(once, self.WORKER), once)
        self.assertEqual(len(fake_rex.calls(self.bin)), 1)

    def test_no_placement_and_another_multiplexer_come_back_as_they_are(self):
        fake_rex.install(self.bin)
        other = Capture(Placement("another", "pane-1"))
        for captured in (Capture(), Capture(problem="x"), other):
            with self.subTest(captured=captured):
                self.assertIs(locate(captured, self.env()), captured)
        self.assertEqual(fake_rex.calls(self.bin), [])

    def assert_pane_only(self, located: Capture, reason: str) -> None:
        self.assertEqual(located.placement, Placement("rex", PANE))
        self.assertEqual(located.problem, f"only the pane is recorded: {reason}")

    def test_a_closed_pane_keeps_the_pane_and_says_why_the_session_is_missing(self):
        fake_rex.install(self.bin, resolve=fake_rex.not_found())
        self.assert_pane_only(self.located(), f'no open block has ID "{PANE}"')

    def test_a_server_that_is_down_keeps_the_pane(self):
        fake_rex.install(self.bin, exit=4, stderr="Error: no Rex server is running\n")
        self.assert_pane_only(
            self.located(), "rex api call exited 4: Error: no Rex server is running"
        )

    def test_a_rex_that_hangs_is_stopped_in_about_two_seconds(self):
        fake_rex.install(self.bin, hang=True)
        started = time.monotonic()
        located = self.located()
        self.assertLess(time.monotonic() - started, 2.5)
        self.assert_pane_only(located, "rex api did not exit in 1.25 s and was stopped")

    def test_a_bin_dir_that_cannot_be_read_keeps_the_pane(self):
        self.bin.mkdir(parents=True)
        (self.bin / "rex").write_text("#!/bin/sh\n", encoding="utf-8")
        self.bin.chmod(0o000)
        self.addCleanup(self.bin.chmod, 0o700)
        self.assert_pane_only(self.located(), "rex is not in REX_BIN_DIR or on PATH")

    def test_a_missing_binary_keeps_the_pane(self):
        self.assert_pane_only(self.located(), "rex is not in REX_BIN_DIR or on PATH")

    def test_a_label_that_is_not_one_line_keeps_the_session_and_drops_the_label(self):
        for label in ("bad\tlabel", "two\nlines", "del\x7f", " ", ""):
            with self.subTest(label=label):
                fake_rex.install(self.bin, resolve=fake_rex.resolved(label=label))
                located = self.located()
                self.assertEqual(located.placement, Placement("rex", PANE, SESSION))
                self.assertEqual(located.problem, f"the label of {SESSION} is not stored")

    def test_an_answer_for_another_target_keeps_the_pane(self):
        other = "block:00000000-0000-7000-8000-00000000000f"
        fake_rex.install(self.bin, resolve=fake_rex.resolved(pane=other))
        self.assert_pane_only(self.located(), "target.resolve answered for another target")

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
                self.assert_pane_only(self.located(), reason)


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
