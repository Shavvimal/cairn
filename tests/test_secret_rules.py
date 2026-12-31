"""``cairn invoke deny-secrets``: the deny rules for SSH keys and dotenv files that go
into the settings file of each peer CLI. Every path is in the temp root of the fixture."""

from __future__ import annotations

import io
import json
import stat
from contextlib import redirect_stderr, redirect_stdout

from cairn import invoke
from cairn.config import INVOKE_PEERS
from cairn.harnesses.claude import SECRET_DENY_RULES
from cairn.harnesses.secret_rules import RULES_BY_PEER
from tests.test_shared_store import StoreFixture


class TestDenySecrets(StoreFixture):
    def setUp(self):
        super().setUp()
        self.claude_home = self.root / "claude-home"
        self.claude_home.mkdir()
        self.claude_settings = self.claude_home / "settings.json"
        self.agy_settings = self.antigravity / "settings.json"
        self.ssh_rule = f"read_file({self.root / 'home' / '.ssh'})"
        self.ssh_write_rule = f"write_file({self.root / 'home' / '.ssh'})"

    def deny_secrets(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = invoke.main(["deny-secrets", *args])
        return code, out.getvalue(), err.getvalue()

    def test_writes_the_missing_rules_and_keeps_every_other_setting(self):
        self.claude_settings.write_text(
            json.dumps(
                {
                    "model": "opus",
                    "permissions": {
                        "defaultMode": "plan",
                        "allow": ["Bash(ls *)"],
                        "deny": ["Read(~/.ssh/**)", "WebFetch"],
                    },
                    "note": "café",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.claude_settings.chmod(0o644)
        code, out, _ = self.deny_secrets()
        self.assertEqual(code, 0)
        data = json.loads(self.claude_settings.read_text(encoding="utf-8"))
        missing = [rule for rule in SECRET_DENY_RULES if rule != "Read(~/.ssh/**)"]
        self.assertEqual(data["permissions"]["deny"], ["Read(~/.ssh/**)", "WebFetch", *missing])
        self.assertEqual(data["permissions"]["allow"], ["Bash(ls *)"])
        self.assertEqual(data["permissions"]["defaultMode"], "plan")
        self.assertEqual(data["model"], "opus")
        # The file keeps its mode and its non-ASCII text.
        self.assertEqual(stat.S_IMODE(self.claude_settings.stat().st_mode), 0o644)
        self.assertIn("café", self.claude_settings.read_text(encoding="utf-8"))
        self.assertIn(f"claude: wrote 5 deny rules to {self.claude_settings}", out)
        self.assertIn("  + deny Read(//**/.env.*)", out)
        self.assertNotIn("+ deny Read(~/.ssh/**)", out)  # it was there already
        # agy had no settings file: it gets the deny list and no empty allow list.
        agy = json.loads(self.agy_settings.read_text(encoding="utf-8"))
        self.assertEqual(set(agy), {"permissions"})
        self.assertEqual(set(agy["permissions"]), {"deny"})
        self.assertIn("read_file(.env)", agy["permissions"]["deny"])
        self.assertIn("read_file(.env.production)", agy["permissions"]["deny"])
        self.assertIn("write_file(.env.production)", agy["permissions"]["deny"])
        self.assertIn(self.ssh_rule, agy["permissions"]["deny"])
        self.assertEqual(agy["permissions"]["deny"][-1], self.ssh_write_rule)
        self.assertIn(f"  + deny {self.ssh_rule}", out)
        # Codex is named, with the reason, and the run still exits 0.
        self.assertIn("codex: not covered. Codex takes a file deny rule only in", out)
        self.assertIn("pi: not covered. Pi has no permission settings", out)

    def test_a_second_run_changes_nothing(self):
        self.assertEqual(self.deny_secrets()[0], 0)
        before = (self.claude_settings.read_bytes(), self.agy_settings.read_bytes())
        stamps = (self.claude_settings.stat().st_mtime_ns, self.agy_settings.stat().st_mtime_ns)
        code, out, _ = self.deny_secrets()
        self.assertEqual(code, 0)
        self.assertEqual(
            (self.claude_settings.read_bytes(), self.agy_settings.read_bytes()), before
        )
        self.assertEqual(
            (self.claude_settings.stat().st_mtime_ns, self.agy_settings.stat().st_mtime_ns),
            stamps,
        )
        self.assertIn(f"claude: {self.claude_settings} already holds", out)
        self.assertIn(f"antigravity: {self.agy_settings} already holds", out)
        self.assertNotIn("+ deny", out)

    def test_dry_run_prints_the_rules_and_writes_nothing(self):
        code, out, _ = self.deny_secrets("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn(f"claude: would write 6 deny rules to {self.claude_settings}", out)
        self.assertIn("  + deny Edit(//**/.env)", out)
        self.assertIn(f"  + deny {self.ssh_rule}", out)
        self.assertFalse(self.claude_settings.exists())
        self.assertFalse(self.agy_settings.exists())

    def test_a_rule_the_user_allows_is_skipped_and_reported(self):
        self.claude_settings.write_text(
            json.dumps({"permissions": {"allow": ["Read(//**/.env.*)"]}}), encoding="utf-8"
        )
        code, out, _ = self.deny_secrets("--peer", "claude")
        self.assertEqual(code, 1)  # the one peer asked for is not fully covered
        data = json.loads(self.claude_settings.read_text(encoding="utf-8"))
        self.assertEqual(data["permissions"]["allow"], ["Read(//**/.env.*)"])
        self.assertNotIn("Read(//**/.env.*)", data["permissions"]["deny"])
        self.assertEqual(len(data["permissions"]["deny"]), len(SECRET_DENY_RULES) - 1)
        self.assertIn(
            "  - skipped deny Read(//**/.env.*): it is in permissions.allow, which you chose", out
        )
        self.assertNotIn("antigravity:", out)
        self.assertFalse(self.agy_settings.exists())

    def test_a_rule_on_ask_is_denied_and_named_on_every_run(self):
        self.claude_settings.write_text(
            json.dumps({"permissions": {"ask": ["Read(//**/.env)", "Bash(git push *)"]}}),
            encoding="utf-8",
        )
        note = (
            "  ! Read(//**/.env) is also in permissions.ask: deny wins, so the CLI refuses "
            "and does not ask"
        )
        code, out, _ = self.deny_secrets("--peer", "claude")
        self.assertEqual(code, 0)
        data = json.loads(self.claude_settings.read_text(encoding="utf-8"))
        self.assertEqual(data["permissions"]["deny"], list(SECRET_DENY_RULES))
        self.assertEqual(data["permissions"]["ask"], ["Read(//**/.env)", "Bash(git push *)"])
        self.assertIn("claude: wrote 6 deny rules", out)
        self.assertEqual(out.count("is also in permissions.ask"), 1)
        self.assertIn(note, out)
        # The second run writes nothing and still names the ask rule.
        before = self.claude_settings.read_bytes()
        code, out, _ = self.deny_secrets("--peer", "claude")
        self.assertEqual(code, 0)
        self.assertEqual(self.claude_settings.read_bytes(), before)
        self.assertIn("already holds", out)
        self.assertIn(note, out)

    def test_codex_alone_is_refused_with_the_reason(self):
        code, out, _ = self.deny_secrets("--peer", "codex")
        self.assertEqual(code, 1)
        self.assertEqual(out.count("\n"), 1)
        self.assertIn("codex: not covered.", out)
        self.assertIn("--sandbox", out)
        self.assertFalse(self.claude_settings.exists())

    def test_a_peer_with_no_settings_directory_gets_no_file(self):
        self.claude_home.rmdir()
        code, out, _ = self.deny_secrets("--peer", "claude")
        self.assertEqual(code, 1)
        self.assertIn(f"claude: not covered. No settings directory at {self.claude_home}", out)
        self.assertFalse(self.claude_home.exists())

    def test_a_symlinked_settings_file_stays_a_symlink(self):
        real = self.root / "dotfiles" / "claude-settings.json"
        real.parent.mkdir()
        real.write_text(json.dumps({"model": "opus"}), encoding="utf-8")
        self.claude_settings.symlink_to(real)
        self.assertEqual(self.deny_secrets("--peer", "claude")[0], 0)
        self.assertTrue(self.claude_settings.is_symlink())
        data = json.loads(real.read_text(encoding="utf-8"))
        self.assertEqual(data["permissions"]["deny"], list(SECRET_DENY_RULES))
        self.assertEqual(data["model"], "opus")

    def test_a_broken_settings_file_fails_with_its_path_and_stays_as_it_is(self):
        self.claude_settings.write_text("{", encoding="utf-8")
        code, out, err = self.deny_secrets("--peer", "claude")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn(f"Error: {self.claude_settings} is not valid JSON", err)
        self.assertEqual(self.claude_settings.read_text(encoding="utf-8"), "{")

    def test_every_invoke_peer_has_a_row(self):
        # A new peer needs a decision: its rules, or the reason cairn cannot write them.
        self.assertEqual(set(RULES_BY_PEER), set(INVOKE_PEERS))
