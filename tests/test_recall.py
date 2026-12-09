"""``cairn recall`` - date-range parsing + list/expand over a tmp JSONL fixture."""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from cairn import config, recall
from cairn.timeutil import parse_date_range


class TestParseDateRange(unittest.TestCase):
    def test_accepts_the_full_grammar(self):
        for expr in (
            "today",
            "yesterday",
            "2026-01-15",
            "3 days ago",
            "last 3 days",
            "this week",
            "last week",
            "last monday",
        ):
            start, end = parse_date_range(expr)
            self.assertLess(start, end, expr)
            self.assertEqual(start.tzinfo, UTC)

    def test_single_day_windows_span_one_day(self):
        start, end = parse_date_range("today")
        self.assertEqual(end - start, timedelta(days=1))

    def test_rejects_garbage(self):
        with self.assertRaises(ValueError):
            parse_date_range("whenever")


class _RecallFixture(unittest.TestCase):
    """Points CAIRN_CONFIG at a temp config whose claude store holds one session."""

    def setUp(self):
        self._tmp = TemporaryDirectory()
        root = Path(self._tmp.name)
        store = root / "projects"
        (store / "-proj-demo").mkdir(parents=True)
        now = datetime.now(UTC).replace(microsecond=0)
        records = [
            {
                "sessionId": "abc12345-feed-0000-0000-000000000000",
                "timestamp": now.isoformat().replace("+00:00", "Z"),
                "type": "user",
                "message": {"role": "user", "content": "Investigate the widget pipeline bug"},
            },
            {"type": "user", "message": {"role": "user", "content": "Try the second approach"}},
            {
                "type": "user",
                "message": {"role": "user", "content": "Now write the regression test"},
            },
            {
                "type": "assistant",
                "timestamp": now.isoformat().replace("+00:00", "Z"),
                "message": {"role": "assistant", "content": [{"type": "text", "text": "On it."}]},
            },
        ]
        body = "\n".join(json.dumps(r) for r in records) + "\n"
        (store / "-proj-demo" / "abc12345-feed-0000-0000-000000000000.jsonl").write_text(
            body, encoding="utf-8"
        )

        cfg_path = root / "cairn.config.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "data_root": str(root / ".context"),
                    "qmd_binary": "qmd",
                    "collections": {"claude-code-sessions": {"store": str(store)}},
                    "project_groups": {},
                    "repo_catalog": {},
                    "project_descriptions": {},
                }
            ),
            encoding="utf-8",
        )
        # HOME and the XDG homes go under the temp root too: catalogs and lock files
        # (in this process and in the export subprocess) must not land in the real home.
        env = patch.dict(
            os.environ,
            {
                "CAIRN_CONFIG": str(cfg_path),
                "HOME": str(root / "home"),
                "XDG_CACHE_HOME": str(root / "cache"),
                "XDG_CONFIG_HOME": str(root / "xdg"),
            },
        )
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(config.get_config.cache_clear)
        config.get_config.cache_clear()
        subprocess.run(
            [sys.executable, "-m", "cairn", "claude", "export", "--all", "--quiet"],
            check=True,
            capture_output=True,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = recall.main(argv)
        return code, buf.getvalue()


class TestRecallList(_RecallFixture):
    def test_list_today_json_finds_the_session(self):
        code, out = self._run(["list", "today", "--all-projects", "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(len(data), 1)
        self.assertTrue(data[0]["session_id"].startswith("abc12345"))
        self.assertEqual(data[0]["msgs"], 3)
        self.assertEqual(data[0]["title"], "Investigate the widget pipeline bug")

    def test_min_msgs_filters_the_session_out(self):
        code, out = self._run(["list", "today", "--all-projects", "--min-msgs", "10", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), [])

    def test_bad_date_fails_loud(self):
        code, _ = self._run(["list", "whenever", "--all-projects"])
        self.assertEqual(code, 1)

    def test_bad_date_json_failure_object(self):
        err = io.StringIO()
        with redirect_stderr(err):
            code, out = self._run(["list", "whenever", "--all-projects", "--json"])
        self.assertEqual(code, 1)
        first, second = err.getvalue().splitlines()
        self.assertTrue(first.startswith("Error: "))
        self.assertEqual(second, "code: RECALL_FAILED (run 'cairn errors RECALL_FAILED')")
        data = json.loads(out)
        self.assertEqual(
            (data["ok"], data["code"], data["error"], data["exit"], data["retryable"]),
            (False, "RECALL_FAILED", first.removeprefix("Error: "), 1, False),
        )
        self.assertEqual(data["fix"]["verify"], ["cairn", "recall", "list", "today"])

    def test_failed_refresh_names_its_code(self):
        # A child export that fails: refresh() names the source, then the code line and,
        # with --json, the failure object follow.
        err = io.StringIO()
        with redirect_stderr(err), patch.object(recall, "refresh", return_value=False):
            code, out = self._run(["list", "today", "--all-projects", "--refresh", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(
            err.getvalue().splitlines()[-1],
            "code: RECALL_FAILED (run 'cairn errors RECALL_FAILED')",
        )
        data = json.loads(out)
        self.assertEqual((data["ok"], data["code"], data["exit"]), (False, "RECALL_FAILED", 1))

    def test_list_json_has_provenance_and_owner(self):
        code, out = self._run(["list", "today", "--all-projects", "--json"])
        self.assertEqual(code, 0)
        row = json.loads(out)[0]
        self.assertEqual((row["provenance"], row["owner"]), ("tool", None))
        self.assertEqual(list(row)[-4:], ["parent", "provenance", "owner", "placement"])
        self.assertIsNone(row["placement"])
        code, out = self._run(["list", "today", "--all-projects"])
        self.assertIn("[messages] tool", out)

    def test_provenance_filter(self):
        argv = ["list", "today", "--all-projects", "--json", "--provenance"]
        code, out = self._run([*argv, "agent"])
        self.assertEqual((code, json.loads(out)), (0, []))
        code, out = self._run([*argv, "tool"])
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)), 1)
        code, out = self._run([*argv, "agent", "--provenance", "tool"])
        self.assertEqual(len(json.loads(out)), 1)

    PLACEMENT = (
        'multiplexer: "rex"\n'
        'multiplexer_pane: "block:00000000-0000-7000-8000-00000000000a"\n'
        'multiplexer_session: "session:00000000-0000-7000-8000-00000000000b"\n'
        'multiplexer_session_label: "🪨 Demo"'
    )

    def _set_placement(self) -> None:
        root = Path(json.loads(Path(os.environ["CAIRN_CONFIG"]).read_text())["data_root"])
        (doc,) = (root / "claude-code-sessions").rglob("*.md")
        text = doc.read_text(encoding="utf-8")
        doc.write_text(
            text.replace("\nprojects: []\n", f"\nprojects: []\n{self.PLACEMENT}\n", 1),
            encoding="utf-8",
        )

    def test_placement_in_json_and_text(self):
        self._set_placement()
        code, out = self._run(["list", "today", "--all-projects", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(out)[0]["placement"],
            {
                "multiplexer": "rex",
                "pane": "block:00000000-0000-7000-8000-00000000000a",
                "session": "session:00000000-0000-7000-8000-00000000000b",
                "session_label": "🪨 Demo",
            },
        )
        code, out = self._run(["list", "today", "--all-projects"])
        self.assertIn("[messages] tool rex=🪨 Demo", out)

    def test_multiplexer_session_filter_takes_an_id_or_a_label(self):
        argv = ["list", "today", "--all-projects", "--json", "--multiplexer-session"]
        code, out = self._run([*argv, "🪨 demo"])
        self.assertEqual((code, json.loads(out)), (0, []))  # no document is stamped yet
        self._set_placement()
        for wanted in ("🪨 demo", "🪨 Demo", "session:00000000-0000-7000-8000-00000000000b"):
            with self.subTest(wanted=wanted):
                code, out = self._run([*argv, wanted])
                self.assertEqual((code, len(json.loads(out))), (0, 1))
        for other in ("demo", "session:00000000-0000-7000-8000-00000000000c", "rex"):
            with self.subTest(other=other):
                code, out = self._run([*argv, other])
                self.assertEqual((code, json.loads(out)), (0, []))

    def test_an_empty_multiplexer_session_is_refused(self):
        # An unset shell variable gives "", which must not list every session.
        err = io.StringIO()
        for empty in ("", "  "):
            with (
                self.subTest(empty=empty),
                redirect_stderr(err),
                self.assertRaises(SystemExit) as stop,
            ):
                self._run(["list", "today", "--all-projects", "--multiplexer-session", empty])
            self.assertEqual(stop.exception.code, 2)
        self.assertIn("--multiplexer-session: must not be empty", err.getvalue())

    def _set_owner(self, line: str) -> None:
        root = Path(json.loads(Path(os.environ["CAIRN_CONFIG"]).read_text())["data_root"])
        (doc,) = (root / "claude-code-sessions").rglob("*.md")
        text = re.sub(r"\nowner: [^\n]*", "", doc.read_text(encoding="utf-8"), count=1)
        doc.write_text(text.replace("\nstatus: active\n", f"\nstatus: active\n{line}\n", 1))

    def test_owner_in_text_and_json(self):
        self._set_owner("owner: routine:example-daily")
        code, out = self._run(["list", "today", "--all-projects", "--json"])
        self.assertEqual(code, 0)
        row = json.loads(out)[0]
        # The stored key wins over the owner: the export wrote ``tool``.
        self.assertEqual((row["provenance"], row["owner"]), ("tool", "routine:example-daily"))
        code, out = self._run(["list", "today", "--all-projects"])
        self.assertEqual(code, 0)
        self.assertIn("[messages] tool owner=routine:example-daily", out)
        code, out = self._run(["expand", "abc12345", "--all-projects"])
        self.assertEqual(code, 0)
        self.assertIn("\nProvenance: tool (owner routine:example-daily)\n", out)

    def test_null_or_blank_owner_is_no_owner(self):
        for line in ("owner: null", 'owner: "  "'):
            with self.subTest(line=line):
                self._set_owner(line)
                code, out = self._run(["list", "today", "--all-projects", "--json"])
                self.assertEqual(code, 0)
                self.assertIsNone(json.loads(out)[0]["owner"])
                code, out = self._run(["list", "today", "--all-projects"])
                self.assertEqual(code, 0)
                self.assertNotIn("owner=", out)

    def test_bad_provenance_exits_2(self):
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            recall.main(["list", "today", "--all-projects", "--provenance", "robot"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--provenance", err.getvalue())


class TestRecallSubagents(_RecallFixture):
    """Children are hidden from ``list`` unless ``--include-subagents`` is given."""

    def setUp(self):
        super().setUp()
        cfg = json.loads(Path(os.environ["CAIRN_CONFIG"]).read_text(encoding="utf-8"))
        store = Path(cfg["collections"]["claude-code-sessions"]["store"])
        parent_id = "abc12345-feed-0000-0000-000000000000"
        folder = store / "-proj-demo" / parent_id / "subagents"
        folder.mkdir(parents=True)
        stamp = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        child = {
            "isSidechain": True,
            "agentId": "c0ffee",
            "sessionId": parent_id,
            "timestamp": stamp,
            "type": "user",
            "message": {"role": "user", "content": "Survey the widget tests"},
        }
        (folder / "agent-c0ffee.jsonl").write_text(json.dumps(child) + "\n", encoding="utf-8")
        (folder / "agent-c0ffee.meta.json").write_text(
            json.dumps({"agentType": "Explore", "description": "Survey widgets"}),
            encoding="utf-8",
        )
        subprocess.run(
            [sys.executable, "-m", "cairn", "claude", "export", "--all", "--quiet"],
            check=True,
            capture_output=True,
        )

    def test_children_hidden_by_default(self):
        code, out = self._run(["list", "today", "--all-projects", "--json"])
        self.assertEqual(code, 0)
        rows = json.loads(out)
        self.assertEqual([r["type"] for r in rows], ["claude-session"])
        self.assertIsNone(rows[0]["parent"])

    def test_include_subagents_lists_children_with_their_parent(self):
        code, out = self._run(["list", "today", "--all-projects", "--include-subagents", "--json"])
        self.assertEqual(code, 0)
        rows = {r["session_id"]: r for r in json.loads(out)}
        child = rows["agent-c0ffee"]
        self.assertEqual(child["type"], "claude-subagent")
        self.assertEqual(child["parent"], "abc12345-feed-0000-0000-000000000000")
        self.assertEqual(child["title"], "Survey widgets")
        code, out = self._run(["list", "today", "--all-projects", "--include-subagents"])
        self.assertIn("agent-c0ffee", out)
        self.assertIn("(subagent of abc12345)", out)

    def test_subagent_export_is_agent(self):
        root = Path(json.loads(Path(os.environ["CAIRN_CONFIG"]).read_text())["data_root"])
        (doc,) = (root / "claude-code-sessions").rglob("*c0ffee*.md")
        lines = doc.read_text(encoding="utf-8").split("\n")
        self.assertEqual(lines[lines.index("status: active") - 1], "provenance: agent")

    def test_provenance_agent_needs_include_subagents(self):
        argv = ["list", "today", "--all-projects", "--json", "--provenance", "agent"]
        code, out = self._run(argv)
        self.assertEqual((code, json.loads(out)), (0, []))
        code, out = self._run([*argv, "--include-subagents"])
        rows = json.loads(out)
        self.assertEqual([(r["session_id"], r["provenance"]) for r in rows],
                         [("agent-c0ffee", "agent")])  # fmt: skip


class TestRecallExpand(_RecallFixture):
    def test_expand_by_prefix(self):
        code, out = self._run(["expand", "abc12345", "--all-projects"])
        self.assertEqual(code, 0)
        self.assertIn("Investigate the widget pipeline bug", out)
        self.assertIn("3 user messages total", out)
        self.assertIn("\nProvenance: tool\n", out)

    def test_unknown_session_fails_loud(self):
        code, _ = self._run(["expand", "zzzzzzzz", "--all-projects"])
        self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
