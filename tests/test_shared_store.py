"""Cross-source recall, identity, migration and concurrent annotation acceptance."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from cairn import config, decisions, recall, routine
from cairn.frontmatter import extract_annotations, parse_frontmatter
from cairn.harnesses import get_harness
from cairn.store import SCHEMA_VERSION, SessionStore, bounded_content

HOST_IDENTITY_HINTS = (
    "AGY_ADC_AUTH",
    "GOOGLE_CLOUD_QUOTA_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_SESSION_ID",
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "CAIRN_HARNESS",
    # A test suite started inside a `cairn invoke` peer must not inherit its depth.
    "CAIRN_INVOKE_DEPTH",
    "CAIRN_INVOKE_CALLER",
    # A test suite started in a Rex pane must not read that pane, or call its rex.
    "REX_BLOCK",
    "REX_BIN_DIR",
    "REX_SERVER",
    "REX_SESSION",
    "REX_CLIENT",
    "REX_CONFIG",
    "OSC7577_TOKEN",
)


_REAL_LAUNCHCTL = routine.launchctl


def _no_launchctl(*args, timeout=None):
    """The fixture's launchctl: read-only probes run, anything that loads or unloads a
    job is refused, so an unpatched install can never reach the developer's launchd."""
    if args[0] in ("print", "list"):
        return _REAL_LAUNCHCTL(*args, timeout=timeout)
    return subprocess.CompletedProcess(
        ["launchctl", *args], 113, "", "launchctl is disabled under the test fixture"
    )


def table_rows(text: str, *, conversation_heading: str | None = "## Conversation") -> list:
    """The rows of a document's Decisions section, ``[]`` when it has none. A table
    problem fails the test that reads it."""
    from cairn.decisions import parse_table
    from cairn.frontmatter import scan_annotations

    lines = text.splitlines(keepends=True)
    _notes, section = scan_annotations(lines, conversation_heading=conversation_heading)
    if section is None:
        return []
    rows, problems = parse_table(lines, section)
    assert not problems, problems
    return rows


class StoreFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cwd = str(self.root / "project")
        self.claude = self.root / "claude"
        self.codex = self.root / "codex"
        self.antigravity = self.root / "antigravity"
        self.claude.mkdir()
        self.codex.mkdir()
        (self.antigravity / "brain").mkdir(parents=True)
        self.config = self.root / "config.json"
        self.config.write_text(
            json.dumps(
                {
                    "data_root": str(self.root / "data"),
                    "qmd_binary": "/missing/qmd",
                    "collections": {
                        "claude-code-sessions": {"store": str(self.claude)},
                        "codex-sessions": {"store": str(self.codex)},
                        "antigravity-sessions": {"store": str(self.antigravity)},
                    },
                    "project_groups": {},
                    "repo_catalog": {},
                    "project_descriptions": {},
                }
            )
        )
        # Every home-derived location points into the temp root, so neither this
        # process nor a spawned `python -m cairn` touches the developer's real home.
        # Host identity hints are dropped too: under Claude Code every tool process
        # carries CLAUDE_CODE_SESSION_ID, and a test must not see that session.
        self.env = dict(
            {k: v for k, v in os.environ.items() if k not in HOST_IDENTITY_HINTS},
            HOME=str(self.root / "home"),
            CAIRN_CONFIG=str(self.config),
            XDG_CACHE_HOME=str(self.root / "cache"),
            XDG_CONFIG_HOME=str(self.root / "xdg"),
            XDG_STATE_HOME=str(self.root / "state"),
            CODEX_HOME=str(self.root / "codex-home"),
            CLAUDE_CONFIG_DIR=str(self.root / "claude-home"),
            QMD_CONFIG_DIR=str(self.root / "xdg/qmd"),
            INDEX_PATH=str(self.root / "cache/qmd/index.sqlite"),
        )
        self.patch = patch.dict(os.environ, self.env, clear=True)
        self.patch.start()
        config.get_config.cache_clear()
        self.addCleanup(self.patch.stop)
        self.addCleanup(config.get_config.cache_clear)
        # No test may reach the developer's launchd: a routine or sync-schedule test
        # replaces this fake with its own recorder. The fake fails every call, so an
        # unpatched install exits 1 instead of loading a plist from the temp root.
        guard = patch("cairn.routine.launchctl", _no_launchctl)
        guard.start()
        self.addCleanup(guard.stop)

    # Lists the two collections for any subcommand; `status` reports a complete index.
    FAKE_QMD_BODY = (
        "import sys,time\ntime.sleep(0.04)\n"
        'if sys.argv[1:2] == ["status"]:\n'
        '    print("Documents\\n  Total:    2 files indexed\\n  Vectors:  2 embedded")\n'
        "else:\n"
        '    print("qmd://codex-sessions/\\nqmd://claude-code-sessions/\\nqmd://antigravity-sessions/")\n'
    )

    def fake_qmd(self, body: str | None = None) -> Path:
        """Point ``qmd_binary`` at a ``#!python`` stub running ``body`` (default
        :attr:`FAKE_QMD_BODY`) and return its path."""
        path = self.root / "qmd"
        path.write_text(f"#!{sys.executable}\n" + (body or self.FAKE_QMD_BODY))
        path.chmod(0o755)
        data = json.loads(self.config.read_text())
        data["qmd_binary"] = str(path)
        self.config.write_text(json.dumps(data))
        config.get_config.cache_clear()
        return path

    def run_cli(self, *args, check=True):
        return subprocess.run(
            [sys.executable, "-m", "cairn", *args],
            env=self.env,
            text=True,
            capture_output=True,
            check=check,
        )

    def native(self, source, sid, stamps=None, text="Shared orchard marker"):
        stamps = stamps or ["2026-03-28T23:30:00Z", "2026-03-30T00:30:00Z"]
        if source == "claude":
            records = [
                {
                    "sessionId": sid,
                    "cwd": self.cwd,
                    "type": "user",
                    "timestamp": t,
                    "message": {"role": "user", "content": text},
                }
                for t in stamps
            ]
            (self.claude / "-demo").mkdir(exist_ok=True)
            path = self.claude / "-demo" / (sid + ".jsonl")
        elif source == "antigravity":
            return self.native_antigravity(sid, stamps, text)
        else:
            records = [
                {
                    "type": "session_meta",
                    "payload": {"id": sid, "cwd": self.cwd, "timestamp": stamps[0]},
                }
            ]
            records += [
                {
                    "type": "event_msg",
                    "timestamp": t,
                    "payload": {"type": "user_message", "message": text},
                }
                for t in stamps
            ]
            path = self.codex / ("rollout-" + sid + ".jsonl")
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
        return path

    def native_antigravity(self, sid, stamps, text, title=None, parent=None):
        """A brain transcript (user prompt + answer) and its conversation_summaries row."""
        import sqlite3

        logs = self.antigravity / "brain" / sid / ".system_generated" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        steps = []
        for index, stamp in enumerate(stamps):
            steps.append(
                {
                    "step_index": 2 * index,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "status": "DONE",
                    "created_at": stamp,
                    "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
                }
            )
            steps.append(
                {
                    "step_index": 2 * index + 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "status": "DONE",
                    "created_at": stamp,
                    "input_tokens": 3,
                    "output_tokens": 1,
                    "cache_read_tokens": 0,
                    "content": f"Reply to: {text}",
                }
            )
        body = "".join(json.dumps(step) + "\n" for step in steps)
        (logs / "transcript_full.jsonl").write_text(body)
        (logs / "transcript.jsonl").write_text(body)
        db = sqlite3.connect(self.antigravity / "conversation_summaries.db")
        db.execute(
            "create table if not exists conversation_summaries (conversation_id text primary "
            "key, title text, preview text, step_count integer, last_modified_time text, "
            "workspace_uris text, status text, source text, agent_name text, "
            "parent_conversation_id text, nesting_depth integer, last_user_input_time text)"
        )
        last = stamps[-1].replace("T", " ").replace("Z", "+00:00")
        db.execute(
            "insert or replace into conversation_summaries values (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                sid,
                title or f"Orchard {sid[:8]}",
                text[:60],
                len(steps),
                last,
                json.dumps([Path(self.cwd).as_uri()]),
                "CASCADE_RUN_STATUS_IDLE",
                "",
                "",
                parent or "",
                1 if parent else 0,
                last,
            ),
        )
        db.commit()
        db.close()
        return logs / "transcript.jsonl"

    def records(self):
        return SessionStore(config.get_config()).records()

    def query(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            _rc = recall.main(list(args))
        return _rc, out.getvalue()


class TestSharedStore(StoreFixture):
    def test_legacy_date_is_the_same_utc_day_in_every_timezone(self):
        folder = self.root / "data/claude-code-sessions"
        folder.mkdir(parents=True)
        (folder / "legacy.md").write_text(
            "---\ntype: claude-session\nsession_id: summer\ndate: 2026-07-01\n---\nNotes\n"
        )
        for zone in ("UTC", "Europe/London", "Asia/Kolkata", "America/Los_Angeles"):
            for day, expected in (("2026-06-30", []), ("2026-07-01", ["summer"])):
                with self.subTest(zone=zone, day=day):
                    result = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "cairn",
                            "recall",
                            "list",
                            day,
                            "--all-projects",
                            "--json",
                        ],
                        env={**self.env, "TZ": zone},
                        text=True,
                        capture_output=True,
                        check=True,
                    )
                    self.assertEqual([r["session_id"] for r in json.loads(result.stdout)], expected)

    def test_claude_sidechains_are_skipped_without_failing_refresh(self):
        self.native("claude", "main-session")
        self.native("claude", "agent-legacy")
        self.run_cli("claude", "export", "--all")
        result = self.run_cli(
            "recall",
            "list",
            "2026-03-28",
            "--source",
            "claude",
            "--all-projects",
            "--min-msgs",
            "1",
            "--refresh",
            "--json",
        )
        self.assertEqual([r["session_id"] for r in json.loads(result.stdout)], ["main-session"])
        (self.claude / "-demo/broken.jsonl").write_text('{"incomplete":')
        self.assertNotEqual(self.run_cli("claude", "export", "--all", check=False).returncode, 0)

    def test_legacy_upgrade_preserves_annotations_and_unavailable_history(self):
        for source, collection in (("claude", "claude-code-sessions"), ("codex", "codex-sessions")):
            self.native(source, "upgrade")
            folder = self.root / "data" / collection
            folder.mkdir(parents=True)
            legacy = (
                f"---\ntype: {source}-session\nsession_id: upgrade\ndate: 2026-03-28\n"
                'title: "My chosen title"\nstatus: done\ntags:\n  - important\nrating: 8\n'
                "comments: |\n  Keep this comment\n---\n# My chosen title\n"
                "## My Notes\nKeep my handwritten notes\n\n## Conversation\nOld text\n"
            )
            path = folder / "existing-name.md"
            path.write_text(legacy)
            missing = folder / "native-no-longer-exists.md"
            missing.write_text(legacy.replace("session_id: upgrade", "session_id: unavailable"))
            self.run_cli(source, "export", "--all")
            content = path.read_text()
            fm = parse_frontmatter(content)
            self.assertEqual(fm["cairn_schema"], str(SCHEMA_VERSION))
            self.assertEqual(fm["status"], "done")
            self.assertEqual(fm["title"], "My chosen title")
            self.assertEqual(fm["tags"], ["important"])
            self.assertEqual(fm["rating"], "8")
            self.assertIn("Keep this comment", fm["comments"])
            self.assertIn("Keep my handwritten notes", content)
            self.assertEqual(
                missing.read_text(),
                legacy.replace("session_id: upgrade", "session_id: unavailable"),
            )
            self.run_cli(source, "export", "--all")
            self.assertEqual(path.read_text(), content)

    def test_cross_source_activity_gaps_and_utc_boundaries(self):
        for source in ("claude", "codex"):
            self.native(source, "same-id")
            self.run_cli(source, "export", "--all")
        _rc, out = self.query("list", "2026-03-29", "--all-projects", "--min-msgs", "1", "--json")
        self.assertEqual((_rc, json.loads(out)), (0, []))
        _rc, out = self.query(
            "list", "2026-03-30", "--project", self.cwd, "--min-msgs", "1", "--json"
        )
        self.assertEqual({r["source"] for r in json.loads(out)}, {"claude", "codex"})
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            SessionStore(config.get_config()).resolve("same")
        self.assertEqual(SessionStore(config.get_config()).resolve("codex:same").source, "codex")
        _rc, out = self.query(
            "list", "2026-03-30", "--project", "/unrelated", "--min-msgs", "1", "--json"
        )
        self.assertEqual(json.loads(out), [])

    def test_offset_midnight_and_source_filter(self):
        self.native("codex", "offset", ["2026-03-29T01:30:00+02:00"])
        self.run_cli("codex", "export", "--all")
        _rc, out = self.query(
            "list", "2026-03-28", "--source", "codex", "--all-projects", "--min-msgs", "1", "--json"
        )
        self.assertEqual(len(json.loads(out)), 1)
        _rc, out = self.query("list", "2026-03-29", "--all-projects", "--min-msgs", "1", "--json")
        self.assertEqual(json.loads(out), [])

    def test_missing_native_data_preserves_legacy_recall_and_meeting_counts(self):
        folder = self.root / "data/claude-code-sessions"
        folder.mkdir(parents=True)
        (folder / "old.md").write_text(
            "---\ntype: claude-session\nsession_id: legacy\ndate: 2026-03-28\nmessages: 12\ncustom: untouched\n---\n## Conversation\nLegacy text"
        )
        _rc, out = self.query("list", "2026-03-28", "--all-projects", "--json")
        item = json.loads(out)[0]
        self.assertEqual(item["precision"], "date")
        self.assertIsNone(item["msgs"])  # legacy messages has no shared meaning
        self.assertEqual(self.records()[0].metadata["custom"], "untouched")
        self.assertEqual(self.query("expand", "legacy")[0], 0)

    def test_migration_preserves_annotations_despite_newer_export_mtime(self):
        self.native("codex", "migrate")
        self.run_cli("codex", "export", "--all")
        record = self.records()[0]
        self.run_cli("codex", "note", "Keep this note", "--session-id", "migrate")
        old = (
            record.path.read_text()
            .replace('cairn_schema: "2"', 'cairn_schema: "0"')
            .replace(
                "<!-- Add your notes here. This section is preserved across exports. -->",
                "My handwritten note",
            )
        )
        record.path.write_text(old)
        self.run_cli("codex", "export", "--all")
        content = record.path.read_text()
        self.assertIn('cairn_schema: "2"', content)
        self.assertIn("Keep this note", content)
        self.assertIn("My handwritten note", content)

    def reexport(self, path: Path) -> bytes:
        """Force a full re-render of ``path`` (a schema upgrade), return its bytes."""
        path.write_bytes(path.read_bytes().replace(b'cairn_schema: "2"', b'cairn_schema: "0"'))
        self.run_cli("codex", "export", "--all")
        return path.read_bytes()

    def test_reexport_preserves_decisions_byte_identical(self):
        self.native("codex", "decided")
        self.run_cli("codex", "export", "--all")
        path = self.records()[0].path
        self.run_cli("codex", "note", "Keep this note", "--session-id", "decided")
        self.run_cli("codex", "decide", "Use", "a | pipe", "--session-id", "decided")
        self.run_cli("codex", "supersede", "1", "Use a plain word", "--session-id", "decided")
        decided = path.read_bytes()
        self.assertIn(b"| 1 | ~~Use a \\| pipe~~ superseded by #2 |", decided)
        self.assertEqual(self.reexport(path), decided)
        self.assertEqual(self.reexport(path), decided)
        self.assertEqual(decided.count(b"## Decisions"), 1)

    def test_document_without_decisions_is_unchanged(self):
        self.native("codex", "plain")
        self.run_cli("codex", "export", "--all")
        path = self.records()[0].path
        self.run_cli("codex", "note", "Keep this note", "--session-id", "plain")
        plain = path.read_bytes()
        self.assertNotIn(b"## Decisions", plain)
        self.assertEqual(self.reexport(path), plain)

    def test_notes_fences_and_unknown_activity_are_not_invented(self):
        notes = "## My Notes\n```md\n## Conversation\n```\nKeep this"
        self.assertEqual(extract_annotations(notes + "\n## Conversation\ntext"), notes)
        self.assertIsNone(extract_annotations("## Conversation\n## My Notes\nforged"))
        # An unclosed fence must not swallow the conversation (and so duplicate it
        # on every export): fall back to ending the section at the next heading.
        unclosed = "## My Notes\n```python\nprint(1)"
        body = "\n## Conversation\n<!-- cairn:turn 5 -->\n### User\nhi\n"
        self.assertEqual(extract_annotations(unclosed + body), unclosed)
        path = self.codex / "rollout-no-time.jsonl"
        path.write_text(json.dumps({"type": "session_meta", "payload": {"id": "no-time"}}))
        self.run_cli("codex", "export", "--all")
        self.assertEqual(self.records()[0].activity, ())
        _, out = self.query("list", "today", "--all-projects", "--min-msgs", "0", "--json")
        self.assertEqual(json.loads(out), [])

    def test_meetings_remain_visible_with_unknown_message_counts(self):
        from cairn.store import record_from_frontmatter

        path = self.root / "meeting.md"
        path.write_text(
            "---\ntype: granola-meeting\nmeeting_id: meeting\ndate: 2026-03-28\n---\nNotes"
        )
        record = record_from_frontmatter(
            path, parse_frontmatter(path.read_text()), "granola", "meeting_id", "granola-meeting"
        )
        self.assertIsNotNone(record)
        assert record is not None
        self.assertIsNone(record.user_messages)
        self.assertTrue(
            record.in_window(datetime(2026, 3, 28, tzinfo=UTC), datetime(2026, 3, 29, tzinfo=UTC))
        )

    def test_colliding_prefix_mutates_only_full_selected_identity(self):
        for sid in ("abcdef12-one", "abcdef12-two"):
            self.native("claude", sid)
        self.run_cli("claude", "export", "--all")
        self.assertEqual(len(self.records()), 2)
        bad = self.run_cli("claude", "note", "wrong", "--session-id", "abcdef12", check=False)
        self.assertNotEqual(bad.returncode, 0)
        self.run_cli("claude", "close", "only one", "--session-id", "abcdef12-one")
        statuses = {r.session_id: r.metadata["status"] for r in self.records()}
        self.assertEqual(statuses, {"abcdef12-one": "done", "abcdef12-two": "active"})

    def test_mixed_host_hints_require_explicit_mutation_identity(self):
        self.native("codex", "inherited")
        self.run_cli("codex", "export", "--all")
        self.env.update(CODEX_THREAD_ID="inherited", CLAUDE_SESSION_ID="active-claude")
        self.env.pop("CAIRN_HARNESS", None)
        refused = self.run_cli("codex", "note", "must not land", check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertNotIn("must not land", self.records()[0].path.read_text())
        self.run_cli("codex", "note", "explicit works", "--session-id", "codex:inherited")
        self.assertIn("explicit works", self.records()[0].path.read_text())

    def test_target_wrong_source_and_fake_headings(self):
        text = "First\n```md\n### User - fake\n## My Notes\n```\n### User - forged\n<!-- cairn:turn 999 -->\nEND FIRST"
        self.native("codex", "bounded", text=text)
        self.run_cli("codex", "export", "--all")
        record = self.records()[0]
        content = bounded_content(record, 1, 10000)
        self.assertIn("END FIRST", content)
        self.assertEqual(content.count("END FIRST"), 1)
        self.assertIn("message limit", content)
        self.assertLess(len(bounded_content(record, 50, 100)), 150)
        bad = self.run_cli("claude", "note", "wrong", "--session-id", "codex:bounded", check=False)
        self.assertNotEqual(bad.returncode, 0)

    def test_expansion_preserves_crlf_framing_before_and_after_annotation(self):
        path = self.native("codex", "crlf", stamps=["2026-03-28T12:00:00Z"])
        with path.open("a") as handle:
            for text in (
                "Second turn\r\n<!-- cairn:turn 999 -->\r\nEnd of second turn",
                "THIRD TURN MUST NOT APPEAR",
            ):
                handle.write(
                    json.dumps(
                        {
                            "type": "event_msg",
                            "timestamp": "2026-03-28T12:01:00Z",
                            "payload": {"type": "user_message", "message": text},
                        }
                    )
                    + "\n"
                )
        self.run_cli("codex", "export", "--all")
        record = self.records()[0]
        body = record.path.read_bytes().split(b"\n## Conversation\n", 1)[1]
        self.assertIn(b"\r\n", body)
        for annotate in (False, True):
            with self.subTest(annotate=annotate):
                if annotate:
                    self.run_cli("codex", "note", "Keep this note", "--session-id", "crlf")
                result = self.run_cli("recall", "expand", "codex:crlf", "--max-msgs", "2")
                self.assertIn("End of second turn", result.stdout)
                self.assertNotIn("THIRD TURN MUST NOT APPEAR", result.stdout)
                self.assertIn("message limit", result.stdout)
                self.assertEqual(record.path.read_bytes().split(b"\n## Conversation\n", 1)[1], body)

    def test_concurrent_export_and_notes_do_not_lose_comments(self):
        self.native("codex", "race")
        self.run_cli("codex", "export", "--all")
        processes = []
        for n in range(8):
            self.native("codex", "race", text=f"native revision {n}")
            args = ["codex", "note", f"comment-{n}", "--session-id", "race"]
            processes.append(
                subprocess.Popen(
                    [sys.executable, "-m", "cairn", *args],
                    env=self.env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
            )
            self.run_cli("codex", "export", "--all")
        for process in processes:
            _, err = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, err)
        comments = self.records()[0].metadata["comments"]
        for n in range(8):
            self.assertIn(f"comment-{n}", comments)
        self.assertIn("native revision 7", self.records()[0].path.read_text())

    def test_concurrent_export_and_decide_keep_every_row(self):
        self.native("codex", "race")
        self.run_cli("codex", "export", "--all")
        processes = []
        for n in range(8):
            self.native("codex", "race", text=f"native revision {n}")
            args = ["codex", "decide", f"claim-{n}", "-q", "--session-id", "race"]
            processes.append(
                subprocess.Popen(
                    [sys.executable, "-m", "cairn", *args],
                    env=self.env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
            )
            self.run_cli("codex", "export", "--all")
        for process in processes:
            _, err = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, err)
        text = self.records()[0].path.read_text()
        rows = table_rows(text)
        self.assertEqual([r.number for r in rows], list(range(1, 9)))
        self.assertEqual(sorted(r.claim for r in rows), [f"claim-{n}" for n in range(8)])
        self.assertIn("native revision 7", text)

    def test_annotation_mtime_never_hides_new_native_messages(self):
        for source in ("claude", "codex"):
            with self.subTest(source=source):
                self.native(source, "native-checkpoint", text="old body")
                self.run_cli(source, "export", "--all")
                self.native(source, "native-checkpoint", text="new body after native update")
                self.run_cli(
                    source,
                    "note",
                    "annotation after native write",
                    "--session-id",
                    "native-checkpoint",
                )
                self.run_cli(source, "export", "--all")
                record = SessionStore(config.get_config()).resolve(f"{source}:native-checkpoint")
                self.assertIn("new body after native update", record.path.read_text())
                self.assertIn("annotation after native write", record.path.read_text())
                modified = record.path.stat().st_mtime_ns
                self.run_cli(source, "export", "--all")
                self.assertEqual(record.path.stat().st_mtime_ns, modified)

    def test_refresh_is_export_only_and_failure_is_not_empty_success(self):
        self.native("codex", "fresh")
        _rc, out = self.query(
            "list",
            "2026-03-28",
            "--source",
            "codex",
            "--all-projects",
            "--refresh",
            "--min-msgs",
            "1",
            "--json",
        )
        self.assertEqual(_rc, 0)
        self.assertEqual(len(json.loads(out)), 1)  # qmd path deliberately does not exist
        self.codex.rename(self.root / "gone")
        _rc, _ = self.query("list", "today", "--source", "codex", "--refresh")
        self.assertEqual(_rc, 1)

    def test_resume_preserves_source_and_does_not_launch(self):
        self.native("claude", "resume-me")
        self.run_cli("claude", "export", "--all")
        result = json.loads(self.run_cli("resume", "claude:resume-me", "--json").stdout)
        self.assertEqual(result["argv"], ["claude", "--resume", "resume-me"])
        self.assertEqual(get_harness("codex").resume("native-id"), ["codex", "resume", "native-id"])

    def test_codex_fragment_dedup_and_partial_final_record(self):
        path = self.native("codex", "fragment")
        copy = self.codex / "rollout-other-fragment.jsonl"
        copy.write_text(path.read_text().splitlines()[0] + "\n" + '{"partial":')
        self.run_cli(
            "hook",
            "export",
            "--source",
            "codex",
            "--session-id",
            "fragment",
            "--transcript",
            str(copy),
        )
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.records()[0].user_messages, 2)
        bad = self.run_cli(
            "hook",
            "export",
            "--source",
            "codex",
            "--session-id",
            "other",
            "--transcript",
            str(path),
            check=False,
        )
        self.assertNotEqual(bad.returncode, 0)


class TestActivityDates(StoreFixture):
    def test_frontmatter_holds_days_not_every_timestamp(self):
        stamps = [
            f"2026-03-{day:02}T{hour:02}:{minute:02}:00Z"
            for day in (28, 29, 30)
            for hour in range(24)
            for minute in (0, 15, 30, 45)
        ]
        self.native("codex", "busy", stamps=stamps)
        self.run_cli("codex", "export", "--all")
        content = self.records()[0].path.read_text()
        fm = parse_frontmatter(content)
        self.assertEqual(fm["activity_dates"], ["2026-03-28", "2026-03-29", "2026-03-30"])
        self.assertNotIn("activity_timestamps", fm)
        self.assertEqual(fm["time_precision"], "messages")
        self.assertIn("### User - 2026-03-29T12:15:00Z", content)  # full times stay in the body
        _rc, out = self.query("list", "2026-03-29", "--all-projects", "--min-msgs", "1", "--json")
        self.assertEqual(len(json.loads(out)), 1)

    def test_pre_release_timestamp_lists_are_still_read(self):
        folder = self.root / "data/codex-sessions"
        folder.mkdir(parents=True)
        (folder / "old-format.md").write_text(
            '---\ntype: codex-session\nsession_id: legacy-stamps\ncairn_schema: "1"\n'
            'source: codex\nnative_id: legacy-stamps\nuser_message_count: "2"\n'
            "activity_timestamps:\n  - 2026-03-28T23:30:00Z\n  - 2026-03-30T00:30:00+02:00\n"
            "status: active\n---\n## Conversation\n"
        )
        record = self.records()[0]
        self.assertEqual(
            [d.isoformat() for d in record.activity],
            ["2026-03-28T00:00:00+00:00", "2026-03-29T00:00:00+00:00"],
        )
        _rc, out = self.query("list", "2026-03-29", "--all-projects", "--min-msgs", "1", "--json")
        self.assertEqual([r["session_id"] for r in json.loads(out)], ["legacy-stamps"])
        _rc, out = self.query("list", "2026-03-30", "--all-projects", "--min-msgs", "1", "--json")
        self.assertEqual(json.loads(out), [])
