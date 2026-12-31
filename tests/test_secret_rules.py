"""``cairn invoke deny-secrets``: what keeps each peer CLI away from SSH keys and dotenv
files, written to that CLI's own settings. Every path is in the temp root of the fixture."""

from __future__ import annotations

import io
import json
import os
import shutil
import stat
import subprocess
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from cairn import invoke
from cairn.config import INVOKE_PEERS
from cairn.harnesses import InvokeRequest, get_harness
from cairn.harnesses.claude import SECRET_DENY_RULES
from cairn.harnesses.codex import check_profile_args, secret_profile
from cairn.harnesses.codex_secrets import BLOCK_BEGIN, BLOCK_END, secret_block
from cairn.harnesses.pi import SECRET_EXTENSION, SECRET_EXTENSION_NAME
from cairn.harnesses.secret_rules import RULES_BY_PEER
from tests.test_shared_store import StoreFixture


class SecretFixture(StoreFixture):
    def setUp(self):
        super().setUp()
        self.claude_home = self.root / "claude-home"
        self.claude_home.mkdir()
        self.claude_settings = self.claude_home / "settings.json"
        self.agy_settings = self.antigravity / "settings.json"
        self.ssh_rule = f"read_file({self.root / 'home' / '.ssh'})"
        self.ssh_write_rule = f"write_file({self.root / 'home' / '.ssh'})"
        self.codex_home = Path(os.environ["CODEX_HOME"])
        self.codex_home.mkdir(exist_ok=True)
        self.codex_config = self.codex_home / "config.toml"
        self.pi_home = self.root / "pi-agent"
        self.pi_home.mkdir()
        os.environ["PI_CODING_AGENT_DIR"] = str(self.pi_home)  # the fixture restores os.environ
        self.pi_extension = self.pi_home / "extensions" / SECRET_EXTENSION_NAME

    def deny_secrets(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = invoke.main(["deny-secrets", *args])
        return code, out.getvalue(), err.getvalue()


class TestDenySecrets(SecretFixture):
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
        # Codex gets its profiles and Pi its extension.
        self.assertIn(
            f"codex: wrote the permission profiles cairn-review and cairn-edit in "
            f"{self.codex_config}",
            out,
        )
        self.assertEqual(secret_profile("review"), "cairn-review")
        self.assertIn(f"pi: wrote the extension {self.pi_extension}", out)
        self.assertEqual(self.pi_extension.read_bytes(), SECRET_EXTENSION.read_bytes())

    def test_a_second_run_changes_nothing(self):
        files = (self.claude_settings, self.agy_settings, self.codex_config, self.pi_extension)
        self.assertEqual(self.deny_secrets()[0], 0)
        before = [path.read_bytes() for path in files]
        stamps = [path.stat().st_mtime_ns for path in files]
        code, out, _ = self.deny_secrets()
        self.assertEqual(code, 0)
        self.assertEqual([path.read_bytes() for path in files], before)
        self.assertEqual([path.stat().st_mtime_ns for path in files], stamps)
        self.assertIn(f"claude: {self.claude_settings} already holds", out)
        self.assertIn(f"antigravity: {self.agy_settings} already holds", out)
        self.assertIn(f"codex: {self.codex_config} already holds", out)
        self.assertIn(f"pi: {self.pi_extension} already holds", out)
        self.assertNotIn("+ deny", out)

    def test_dry_run_prints_the_rules_and_writes_nothing(self):
        code, out, _ = self.deny_secrets("--dry-run")
        self.assertEqual(code, 0)
        self.assertIn(f"claude: would write 6 deny rules to {self.claude_settings}", out)
        self.assertIn("  + deny Edit(//**/.env)", out)
        self.assertIn(f"  + deny {self.ssh_rule}", out)
        self.assertIn("codex: would write the permission profiles", out)
        self.assertIn(f"pi: would write the extension {self.pi_extension}", out)
        for path in (
            self.claude_settings,
            self.agy_settings,
            self.codex_config,
            self.pi_extension,
        ):
            self.assertFalse(path.exists(), path)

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

    def test_a_peer_with_no_settings_directory_gets_no_file(self):
        self.claude_home.rmdir()
        code, out, _ = self.deny_secrets("--peer", "claude")
        self.assertEqual(code, 1)
        self.assertIn(f"claude: not covered. No settings directory at {self.claude_home}", out)
        self.assertFalse(self.claude_home.exists())
        self.pi_home.rmdir()
        code, out, _ = self.deny_secrets("--peer", "pi")
        self.assertEqual(code, 1)
        self.assertIn(f"pi: not covered. No settings directory at {self.pi_home}", out)
        self.assertFalse(self.pi_home.exists())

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


class TestCodexProfiles(SecretFixture):
    """Codex takes a file deny rule only in a permission profile, so the command writes
    two profiles in one block and a review or edit round names its profile."""

    USER_CONFIG = 'model = "gpt-test"\n\n[projects."/tmp/x"]\ntrust_level = "trusted"\n'

    def request(self, **overrides) -> InvokeRequest:
        fields: dict = {
            "peer": "codex",
            "prompt": "Review this",
            "cwd": Path("/work/repo"),
            "profile": "review",
            "native_policy": (),
            "model": None,
            "effort": None,
            "fast": False,
            "timeout_s": 60,
            "resume": None,
            "session_id": None,
            "output_schema": None,
            "last_message_path": None,
            "prompt_via_stdin": False,
            "extra": (),
        }
        return InvokeRequest(**{**fields, **overrides})

    def test_the_block_goes_after_the_users_config_and_names_what_it_denies(self):
        self.codex_config.write_text(self.USER_CONFIG, encoding="utf-8")
        self.codex_config.chmod(0o600)
        code, out, _ = self.deny_secrets("--peer", "codex")
        self.assertEqual(code, 0)
        text = self.codex_config.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(self.USER_CONFIG + "\n" + BLOCK_BEGIN + "\n"))
        self.assertTrue(text.endswith(BLOCK_END + "\n"))
        self.assertEqual(stat.S_IMODE(self.codex_config.stat().st_mode), 0o600)
        data = tomllib.loads(text)
        self.assertEqual(data["model"], "gpt-test")
        self.assertEqual(data["projects"]["/tmp/x"]["trust_level"], "trusted")
        review, edit = data["permissions"]["cairn-review"], data["permissions"]["cairn-edit"]
        self.assertEqual((review["extends"], edit["extends"]), (":read-only", ":workspace"))
        for profile in (review, edit):
            self.assertEqual(profile["filesystem"]["~/.ssh"], "deny")
            self.assertEqual(
                profile["filesystem"][":workspace_roots"],
                {"**/.env": "deny", "**/.env.*": "deny"},
            )
        # The user's own default is not set, and the report says what that means.
        self.assertNotIn("default_permissions", data)
        self.assertIn("  + deny ~/.ssh", out)
        self.assertIn("  + deny **/.env.* in the workspace", out)
        self.assertIn(
            "  ! your own Codex sessions do not use these profiles. To use one there, add this "
            'line at the top of the file: default_permissions = "cairn-edit"',
            out,
        )

    def test_a_glob_from_the_root_is_written_on_request_only(self):
        with_root = tomllib.loads(secret_block(root_globs=True))["permissions"]["cairn-review"]
        without = tomllib.loads(secret_block(root_globs=False))["permissions"]["cairn-review"]
        self.assertEqual(with_root["filesystem"]["/**/.env.*"], "deny")
        self.assertEqual(set(without["filesystem"]), {"~/.ssh", ":workspace_roots"})

    def test_the_users_own_default_profile_is_named_and_left_alone(self):
        self.codex_config.write_text('default_permissions = "guarded"\n', encoding="utf-8")
        code, out, _ = self.deny_secrets("--peer", "codex")
        self.assertEqual(code, 0)
        data = tomllib.loads(self.codex_config.read_text(encoding="utf-8"))
        self.assertEqual(data["default_permissions"], "guarded")
        self.assertIn(
            '  ! your own Codex sessions run under default_permissions = "guarded", which '
            "cairn does not change or check",
            out,
        )
        self.assertNotIn("add this line at the top", out)

    def test_a_block_that_was_edited_is_replaced_and_the_rest_is_kept(self):
        self.codex_config.write_text(self.USER_CONFIG, encoding="utf-8")
        self.deny_secrets("--peer", "codex")
        good = self.codex_config.read_text(encoding="utf-8")
        edited = good.replace('"~/.ssh" = "deny"', '"~/.ssh" = "read"') + "\n[tui]\nx = 1\n"
        self.codex_config.write_text(edited, encoding="utf-8")
        code, out, _ = self.deny_secrets("--peer", "codex")
        self.assertEqual(code, 0)
        self.assertIn("codex: replaced the permission profiles", out)
        self.assertEqual(self.codex_config.read_text(encoding="utf-8"), good + "\n[tui]\nx = 1\n")

    def test_a_config_cairn_cannot_extend_safely_fails_and_stays_as_it_is(self):
        cases = {
            "not valid TOML": "model = \n",
            "defines permissions.cairn-edit outside cairn's block": (
                '[permissions.cairn-edit]\nextends = ":danger-full-access"\n'
            ),
            "damaged cairn deny-secrets block": BLOCK_BEGIN + "\n",
        }
        for message, text in cases.items():
            with self.subTest(message):
                self.codex_config.write_text(text, encoding="utf-8")
                code, out, err = self.deny_secrets("--peer", "codex")
                self.assertEqual(code, 1)
                self.assertEqual(out, "")
                self.assertIn(f"Error: {self.codex_config}", err)
                self.assertIn(message, err)
                self.assertEqual(self.codex_config.read_text(encoding="utf-8"), text)

    def test_a_round_keeps_its_sandbox_mode_until_the_profiles_are_installed(self):
        codex = get_harness("codex")
        self.assertIsNone(secret_profile("review"))
        self.assertEqual(codex.policy_argv("review"), ("-s", "read-only"))
        self.assertEqual(codex.policy_argv("edit"), ("-s", "workspace-write"))

    def test_a_review_or_edit_round_names_its_profile_in_place_of_the_sandbox_mode(self):
        self.deny_secrets("--peer", "codex")
        codex = get_harness("codex")
        review = ("-c", 'default_permissions="cairn-review"')
        edit = ("-c", 'default_permissions="cairn-edit"')
        self.assertEqual(codex.policy_argv("review"), review)
        self.assertEqual(codex.policy_argv("edit"), edit)
        # A config profile keeps its own -c pairs after the profile.
        self.assertEqual(
            codex.policy_argv("edit", (), ("-c", "features.x=true")),
            (*edit, "-c", "features.x=true"),
        )
        fresh = codex.exec_argv(self.request())
        self.assertNotIn("-s", fresh)
        self.assertEqual(fresh[fresh.index("--skip-git-repo-check") + 1 :][:2], list(review))
        # A resume names the profile again and sets no sandbox mode.
        resumed = codex.exec_argv(self.request(resume="thread-1", profile="edit"))
        self.assertIn('default_permissions="cairn-edit"', resumed)
        self.assertFalse([arg for arg in resumed if arg.startswith("sandbox_mode=")])

    def test_full_an_explicit_sandbox_and_add_dir_keep_the_sandbox_mode(self):
        self.deny_secrets("--peer", "codex")
        codex = get_harness("codex")
        self.assertEqual(codex.policy_argv("full"), ("-s", "danger-full-access"))
        self.assertEqual(
            codex.policy_argv("review", ("-s", "workspace-write")), ("-s", "workspace-write")
        )
        self.assertEqual(
            codex.policy_argv("edit", ("--sandbox", "read-only"), ("-c", "a=1")),
            ("-s", "read-only", "-c", "a=1"),
        )
        self.assertEqual(
            codex.policy_argv("edit", (), ("--add-dir", "/tmp/more")),
            ("-s", "workspace-write", "--add-dir", "/tmp/more"),
        )
        resumed = codex.exec_argv(
            self.request(resume="thread-1", native_policy=("-s", "read-only"))
        )
        self.assertIn('sandbox_mode="read-only"', resumed)
        self.assertFalse([arg for arg in resumed if arg.startswith("default_permissions=")])

    def test_a_config_profile_cannot_choose_or_change_a_permission_profile(self):
        for pair in ('default_permissions="mine"', 'permissions.cairn-edit.extends=":workspace"'):
            with self.subTest(pair), self.assertRaisesRegex(ValueError, "would loosen the sandbox"):
                check_profile_args("edit", ("-c", pair))


class TestPiExtension(SecretFixture):
    def test_the_extension_is_copied_and_a_changed_copy_is_replaced(self):
        code, out, _ = self.deny_secrets("--peer", "pi")
        self.assertEqual(code, 0)
        self.assertIn(f"pi: wrote the extension {self.pi_extension}", out)
        self.assertEqual(self.pi_extension.read_bytes(), SECRET_EXTENSION.read_bytes())
        self.assertEqual(stat.S_IMODE(self.pi_extension.stat().st_mode), 0o644)
        other = self.pi_extension.with_name("mine.ts")
        other.write_text("export default function () {}\n", encoding="utf-8")
        self.pi_extension.write_text("// an older copy\n", encoding="utf-8")
        code, out, _ = self.deny_secrets("--peer", "pi")
        self.assertEqual(code, 0)
        self.assertIn(f"pi: replaced the extension {self.pi_extension}", out)
        self.assertEqual(self.pi_extension.read_bytes(), SECRET_EXTENSION.read_bytes())
        self.assertEqual(other.read_text(encoding="utf-8"), "export default function () {}\n")

    @unittest.skipUnless(shutil.which("node"), "the extension's own logic runs on Node.js")
    def test_the_extension_refuses_secret_paths_and_lets_the_rest_through(self):
        home = self.root / "home"
        cases = [
            ("read", {"path": ".env"}, "a dotenv file"),
            ("read", {"path": "config/.env.local"}, "a dotenv file"),
            ("write", {"path": f"{self.cwd}/.env.production"}, "a dotenv file"),
            ("read", {"path": "~/.ssh/id_ed25519"}, "~/.ssh"),
            ("ls", {"path": f"{home}/.ssh"}, "~/.ssh"),
            ("grep", {"pattern": "KEY", "path": ".", "glob": ".env*"}, "a dotenv file"),
            ("find", {"pattern": "**/.env.*"}, "a dotenv file"),
            ("bash", {"command": "cat .env | head"}, "a dotenv file"),
            ("bash", {"command": "cp ~/.ssh/id_rsa /tmp/x"}, "~/.ssh"),
            ("read", {"path": "src/app.py"}, None),
            ("read", {"path": ".envrc"}, None),
            ("read", {"path": "docs/env.md"}, None),
            ("grep", {"pattern": "\\.env", "path": "src"}, None),
            ("bash", {"command": "printenv PATH && echo environment"}, None),
            ("bash", {"command": "ssh example.org uptime"}, None),
            ("web_search", {"query": ".env"}, None),
        ]
        script = (
            f"import {{ deniedCall }} from {json.dumps(SECRET_EXTENSION.as_uri())};\n"
            f"const cases = {json.dumps([[tool, args] for tool, args, _ in cases])};\n"
            f"const cwd = {json.dumps(self.cwd)};\n"
            "console.log(JSON.stringify(cases.map(([t, a]) => deniedCall(t, a, cwd) ?? null)));\n"
        )
        result = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            env={**os.environ, "HOME": str(home)},
            text=True,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        got = json.loads(result.stdout)
        for (tool, args, want), found in zip(cases, got, strict=True):
            with self.subTest(tool=tool, args=args):
                self.assertEqual(found, want)
