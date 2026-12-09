"""``cairn rex install | status | remove``: the add-on file that cairn owns beside init.lua."""

from __future__ import annotations

import hashlib
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from cairn.multiplexers.rex import addon
from cairn.multiplexers.rex.environment import find_binary
from tests import fake_rex

FIXTURES = Path(__file__).parent / "fixtures" / "rex"
# The rex of the developer's machine, read before any fixture replaces the environment.
REAL_REX = find_binary(os.environ)

# The sha256 of the shipped cairn.lua for each version in its first line. A change of
# the text needs a new version: add a row, never edit one.
PINNED = {1: "5a0425e4b9a24a8f6da25cec6101d404648591c2e8e996836a9b50bfee5b7f49"}

LOADER = 'require("cairn").setup{ cairn = "/tmp/cairn" }\n'


def older() -> str:
    """A module that an earlier cairn wrote: the shipped text with another last line."""
    return addon.shipped_text() + "-- an older text\n"


class AddonFixture(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "xdg" / "rex" / "init.lua"
        self.config.parent.mkdir(parents=True)
        self.module = self.config.parent / "cairn.lua"
        self.rex = fake_rex.install(self.root / "rex-bin")
        self.env = {
            "HOME": str(self.root / "home"),
            "XDG_CONFIG_HOME": str(self.root / "xdg"),
            "REX_BIN_DIR": str(self.rex),
            "PATH": os.defpath,
        }
        env = patch.dict(os.environ, self.env, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def target(self) -> addon.Target:
        return addon.Target.from_env(os.environ)

    def cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = addon.main(list(argv))
        return code, out.getvalue(), err.getvalue()


class TestShippedModule(unittest.TestCase):
    def test_text_is_pinned_to_its_version(self):
        version = addon.shipped_version()
        digest = hashlib.sha256(addon.shipped_text().encode("utf-8")).hexdigest()
        self.assertEqual(
            PINNED.get(version),
            digest,
            "cairn.lua changed: raise the version in its first line and add a row to PINNED, "
            "so that an installed copy reads as stale",
        )

    def test_the_module_names_no_machine(self):
        text = addon.shipped_text()
        self.assertTrue(text.startswith("-- cairn:rex-addon v"))
        self.assertIn('name        = "cairn_resume"', text)
        self.assertNotIn("/Users/", text)
        self.assertNotIn("/home/", text)


class TestTarget(AddonFixture):
    def test_config_file_resolution(self):
        self.assertEqual(self.target().config, self.config)
        self.assertEqual(self.target().module, self.module)
        self.assertEqual(self.target().binary, str(self.rex / "rex"))
        with patch.dict(os.environ, {"REX_CONFIG": "/tmp/dotfiles/rex/main"}):
            self.assertEqual(self.target().config, Path("/tmp/dotfiles/rex/main"))
            self.assertEqual(self.target().module, Path("/tmp/dotfiles/rex/cairn.lua"))
        del os.environ["XDG_CONFIG_HOME"]
        self.assertEqual(self.target().config, self.root / "home/.config/rex/init.lua")
        del os.environ["REX_BIN_DIR"]
        self.assertIsNone(self.target().binary)


class TestInstall(AddonFixture):
    def test_install_writes_the_shipped_text_and_prints_the_loader_lines(self):
        with patch.object(addon, "cairn_invocation", return_value=["/tmp/bin/cairn"]):
            code, out, err = self.cli("install")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(self.module.read_text(encoding="utf-8"), addon.shipped_text())
        self.assertEqual(self.module.stat().st_mode & 0o777, 0o644)
        self.assertEqual(
            out.splitlines(),
            [
                f"written {self.module}",
                f"add these lines to {self.config}, then run: "
                "rex config check && rex config reload",
                '  require("cairn").setup{ cairn = "/tmp/bin/cairn" }',
                '  rex.bind("ctrl+cmd+r", "cairn_resume")',
            ],
        )

    def test_install_twice_writes_once_and_keeps_the_mtime(self):
        self.assertEqual(self.cli("install")[0], 0)
        os.utime(self.module, (1_000_000_000, 1_000_000_000))
        calls = len(fake_rex.calls(self.rex))
        code, out, _ = self.cli("install")
        self.assertEqual(code, 0)
        self.assertIn(f"unchanged {self.module}", out)
        self.assertEqual(self.module.stat().st_mtime, 1_000_000_000)
        # An unchanged module is inspected only; no draft is checked.
        self.assertEqual(len(fake_rex.calls(self.rex)), calls)

    def test_a_stale_module_is_replaced_and_a_loaded_one_needs_only_a_reload(self):
        self.config.write_text(LOADER, encoding="utf-8")
        self.module.write_text(older(), encoding="utf-8")
        self.module.chmod(0o400)
        self.assertEqual(addon.inspect(self.target()).state, addon.STALE)
        code, out, _ = self.cli("install")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [f"replaced {self.module}", "next: rex config reload"])
        self.assertEqual(self.module.read_text(encoding="utf-8"), addon.shipped_text())
        # A read-only module is replaced, and stays read-only.
        self.assertEqual(self.module.stat().st_mode & 0o777, 0o400)

    def test_dry_run_prints_a_diff_and_writes_nothing(self):
        code, out, _ = self.cli("install", "--dry-run")
        self.assertEqual(code, 0)
        self.assertFalse(self.module.exists())
        self.assertIn(f"+++ b/{self.module}", out)
        self.assertIn("+-- cairn:rex-addon v", out)
        self.assertIn(f"would write {self.module}", out)
        code, out, _ = self.cli("install", "--dry-run", "--json")
        data = json.loads(out)
        self.assertEqual(
            (data["action"], data["dry_run"], data["state"], data["state_before"]),
            ("would write", True, "absent", "absent"),
        )
        self.assertFalse(self.module.exists())

    def assert_foreign(self, reason: str) -> None:
        readable = self.module.is_file() and os.access(self.module, os.R_OK)
        before = self.module.read_bytes() if readable else None
        for action in ("install", "remove"):
            with self.subTest(action=action):
                code, out, err = self.cli(action, "--json")
                self.assertEqual(code, 1)
                self.assertIn(f"is not a file that cairn wrote ({reason}", err)
                self.assertIn(
                    "\ncode: REX_ADDON_FOREIGN (run 'cairn errors REX_ADDON_FOREIGN')\n", err
                )
                data = json.loads(out)
                self.assertEqual(
                    (data["ok"], data["code"], data["exit"]), (False, "REX_ADDON_FOREIGN", 1)
                )
                if before is not None:
                    self.assertEqual(self.module.read_bytes(), before)
        code, out, _ = self.cli("status", "--json")
        data = json.loads(out)
        self.assertEqual((code, data["state"]), (0, "foreign"))
        self.assertIn(reason, data["reason"])
        self.assertIn(
            f"foreign: {self.module} is not a file that cairn wrote", self.cli("status")[1]
        )

    def test_a_file_without_the_marker_line_is_foreign(self):
        self.module.write_text("-- my own module\nreturn {}\n", encoding="utf-8")
        self.assert_foreign("it does not start with the '-- cairn:rex-addon' line")

    def test_a_file_that_is_not_text_is_foreign(self):
        self.module.write_bytes(b"\xff\xfe not text")
        self.assert_foreign("it does not start with the '-- cairn:rex-addon' line")

    def test_a_link_that_leads_nowhere_is_foreign(self):
        self.module.symlink_to(self.root / "dotfiles" / "cairn.lua")
        self.assert_foreign("it is a link that leads nowhere")
        self.assertTrue(self.module.is_symlink())
        self.assertFalse((self.root / "dotfiles").exists())

    def test_a_directory_and_an_unreadable_file_are_foreign(self):
        self.module.mkdir()
        self.assert_foreign("it cannot be read: ")
        self.module.rmdir()
        self.module.write_text(older(), encoding="utf-8")
        self.module.chmod(0o000)
        self.addCleanup(self.module.chmod, 0o600)
        self.assert_foreign("it cannot be read: ")

    def test_without_rex_nothing_is_written(self):
        del os.environ["REX_BIN_DIR"]
        code, _, err = self.cli("install")
        self.assertEqual(code, 1)
        self.assertIn("rex was not found in REX_BIN_DIR or on PATH", err)
        self.assertIn("code: REX_UNAVAILABLE", err)
        self.assertFalse(self.module.exists())

    def test_without_a_rex_config_directory_none_is_created(self):
        os.environ["XDG_CONFIG_HOME"] = str(self.root / "elsewhere")
        code, _, err = self.cli("install")
        self.assertEqual(code, 1)
        self.assertIn(f"{self.root / 'elsewhere' / 'rex'} does not exist", err)
        self.assertIn("code: REX_UNAVAILABLE", err)
        self.assertFalse((self.root / "elsewhere").exists())

    def test_a_module_that_this_rex_does_not_load_is_not_written(self):
        broken = addon.shipped_text() + "-- LUA-ERROR\n"
        with patch.object(addon, "shipped_text", return_value=broken):
            code, _, err = self.cli("install")
        self.assertEqual(code, 1)
        self.assertIn("this rex does not load the shipped cairn.lua, so nothing was written", err)
        self.assertIn("code: REX_CONFIG_BROKEN", err)
        self.assertFalse(self.module.exists())

    def test_an_update_that_would_break_the_config_is_not_written(self):
        # The config loads with the old module and would not load with the new one.
        self.config.write_text(LOADER, encoding="utf-8")
        self.module.write_text(older(), encoding="utf-8")
        answers = [(), ("init.lua: no such option",)]  # as it is, then with the change
        with patch.object(addon, "_config_problems", side_effect=answers):
            code, _, err = self.cli("install")
        self.assertEqual(code, 1)
        self.assertIn(
            f"{self.config} would not load with the change, so nothing was written: "
            "init.lua: no such option",
            err,
        )
        self.assertIn("code: REX_CONFIG_BROKEN", err)
        self.assertEqual(self.module.read_text(encoding="utf-8"), older())

    def test_a_loader_line_that_the_module_refuses_stops_the_install(self):
        # The user wrote the loader line first, with a mistake. Now the config fails
        # with "module not found"; with the module it would fail in another way.
        self.config.write_text(LOADER, encoding="utf-8")
        answers = [("init.lua: module cairn not found",), ("cairn.setup: unknown option bad",)]
        with patch.object(addon, "_config_problems", side_effect=answers):
            code, _, err = self.cli("install")
        self.assertEqual(code, 1)
        self.assertIn("so nothing was written: cairn.setup: unknown option bad", err)
        self.assertFalse(self.module.exists())

    def test_an_error_that_the_change_does_not_touch_is_noted_and_does_not_block(self):
        self.config.write_text("-- LUA-ERROR\n", encoding="utf-8")
        code, out, err = self.cli("install")
        self.assertEqual(code, 0)
        self.assertIn(
            f"Note: {self.config} has errors that this change does not touch, and they "
            "hide the rest of the file from the check: init.lua:1: syntax error",
            err,
        )
        self.assertIn(f"written {self.module}", out)

    def test_the_check_loads_the_real_config_with_only_the_module_swapped(self):
        self.config.write_text(LOADER, encoding="utf-8")
        seen: list[dict] = []

        def look(_binary, wrapper, _env):
            lines = wrapper.read_text(encoding="utf-8").splitlines()
            candidate = wrapper.parent / "candidate"
            seen.append(
                {
                    "name": wrapper.name,
                    "lines": [line.replace(str(wrapper.parent), "SCRATCH") for line in lines],
                    "candidate": candidate.read_text("utf-8") if candidate.exists() else None,
                    "in the config directory": wrapper.parent == self.config.parent,
                }
            )
            return addon._Check(frozenset(), ())

        target = self.target()
        assert target.binary is not None
        home = self.config.parent
        # The search path is the one Rex gives the real config: its directory only.
        path = f'package.path = "{home}/?.lua;{home}/?/init.lua"'
        run = f'dofile("{self.config}")'
        candidate = (
            'local swapped = function(...) return assert(loadfile("SCRATCH/candidate"))(...) end'
        )
        removed = (
            'local swapped = function() error("module cairn.lua not found: it is removed", 0) end'
        )
        swap = 'package.preload["cairn"] = swapped'
        # A config that takes the redirection away cannot be checked: fail closed.
        kept = (
            'if package.preload["cairn"] ~= swapped then error("the config changes '
            'package.preload for cairn, so the change cannot be checked", 0) end'
        )
        with patch.object(addon, "_check", side_effect=look):
            addon._config_problems(target, target.binary)
            addon._config_problems(target, target.binary, "-- new text\n")
            addon._config_problems(target, target.binary, addon.REMOVED)
        common = {"name": "wrapper", "in the config directory": False}
        self.assertEqual(
            seen,
            [
                {**common, "lines": [path, run], "candidate": None},
                {
                    **common,
                    "lines": [path, candidate, swap, run, kept],
                    "candidate": "-- new text\n",
                },
                {**common, "lines": [path, removed, swap, run, kept], "candidate": None},
            ],
        )
        # Nothing was written beside the real config.
        self.assertEqual(sorted(p.name for p in home.iterdir()), ["init.lua"])

    def test_a_command_that_is_stopped_during_the_check_changes_nothing(self):
        self.config.write_text(LOADER, encoding="utf-8")
        self.module.write_text(older(), encoding="utf-8")
        for action in ("install", "remove"):
            with (
                self.subTest(action=action),
                patch.object(addon, "_config_problems", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                self.cli(action)
            self.assertEqual(self.module.read_text(encoding="utf-8"), older())

    def test_a_file_that_changed_during_the_command_is_left_alone(self):
        self.config.write_text("-- no loader\n", encoding="utf-8")
        mine = "-- my own module now\nreturn {}\n"
        for action in ("install", "remove"):
            with self.subTest(action=action):
                self.module.write_text(older(), encoding="utf-8")

                def replaced_by_an_editor(*_args):
                    self.module.write_text(mine, encoding="utf-8")
                    return ()

                with patch.object(addon, "_config_problems", side_effect=replaced_by_an_editor):
                    code, out, err = self.cli(action, "--json")
                self.assertEqual(code, 1)
                # The check before a removal, or the one inside the atomic write.
                self.assertRegex(err, "changed (during the command|while it was being updated)")
                self.assertEqual(json.loads(out)["code"], "REX_ADDON_FOREIGN")
                self.assertEqual(self.module.read_text(encoding="utf-8"), mine)

    def test_a_file_or_a_link_that_appears_during_the_command_is_left_alone(self):
        self.config.write_text("-- no loader\n", encoding="utf-8")
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()

        def a_link_appears(*_args):
            if not self.module.is_symlink():
                self.module.symlink_to(elsewhere / "target.lua")
            return ()

        with patch.object(addon, "_config_problems", side_effect=a_link_appears):
            code, _, err = self.cli("install")
        self.assertEqual(code, 1)
        self.assertIn("changed during the command", err)
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_a_module_that_vanishes_during_an_update_is_reported_as_changed(self):
        self.config.write_text("-- no loader\n", encoding="utf-8")
        self.module.write_text(older(), encoding="utf-8")

        def deleted_by_the_user(*_args):
            self.module.unlink(missing_ok=True)
            return ()

        with patch.object(addon, "_config_problems", side_effect=deleted_by_the_user):
            code, _, err = self.cli("install")
        self.assertEqual(code, 1)
        self.assertIn("changed during the command", err)
        self.assertFalse(self.module.exists())

    def test_a_rex_that_fails_during_the_checks_writes_nothing(self):
        self.config.write_text(LOADER, encoding="utf-8")
        self.module.write_text(older(), encoding="utf-8")
        fake_rex.install(self.rex, config_exit=2)
        code, out, err = self.cli("install", "--json")
        self.assertEqual(code, 1)
        self.assertIn("rex config check exited 2", err)
        self.assertIn("code: REX_UNAVAILABLE", err)
        self.assertEqual(json.loads(out)["code"], "REX_UNAVAILABLE")
        self.assertEqual(self.module.read_text(encoding="utf-8"), older())

    def test_a_write_that_the_system_refuses_is_a_failure_with_its_code(self):
        self.config.parent.chmod(0o500)
        self.addCleanup(self.config.parent.chmod, 0o700)
        code, out, err = self.cli("install", "--json")
        self.assertEqual(code, 1)
        self.assertIn("code: REX_ADDON_FAILED", err)
        self.assertEqual(json.loads(out)["code"], "REX_ADDON_FAILED")

    def test_a_symlinked_module_is_written_through_the_link(self):
        real = self.root / "dotfiles" / "cairn.lua"
        real.parent.mkdir()
        real.write_text(older(), encoding="utf-8")
        self.module.symlink_to(real)
        self.assertEqual(self.cli("install")[0], 0)
        self.assertTrue(self.module.is_symlink())
        self.assertEqual(real.read_text(encoding="utf-8"), addon.shipped_text())


class TestRemove(AddonFixture):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.cli("install")[0], 0)

    def test_remove_deletes_the_module(self):
        code, out, _ = self.cli("remove")
        self.assertEqual((code, out), (0, f"removed {self.module}\n"))
        self.assertFalse(self.module.exists())
        code, out, _ = self.cli("remove")
        self.assertEqual((code, out), (0, f"absent {self.module}\n"))

    def test_remove_is_refused_while_init_still_loads_the_module(self):
        self.config.write_text(LOADER, encoding="utf-8")
        before = self.module.read_bytes()
        code, _, err = self.cli("remove")
        self.assertEqual(code, 1)
        self.assertIn(
            f"{self.config} would not load with the change, so nothing was removed: "
            "init.lua: module cairn.lua not found: it is removed",
            err,
        )
        self.assertIn("code: REX_CONFIG_BROKEN", err)
        self.assertEqual(self.module.read_bytes(), before)

    def test_remove_is_refused_when_init_has_an_error_after_the_loader_line(self):
        # Without the module the config would fail earlier, at the loader line: an
        # error that it does not have now.
        self.config.write_text(LOADER + "RUNTIME-ERROR\n", encoding="utf-8")
        code, _, err = self.cli("remove")
        self.assertEqual(code, 1)
        self.assertIn("so nothing was removed: init.lua: module cairn.lua not found", err)
        self.assertTrue(self.module.exists())

    def test_an_error_that_hides_the_loader_line_cannot_stop_a_remove(self):
        # A syntax error: nothing of init.lua runs, with or without the module. The
        # check cannot see the loader line, and the note says so.
        self.config.write_text(LOADER + "-- LUA-ERROR\n", encoding="utf-8")
        code, out, err = self.cli("remove")
        self.assertEqual(code, 0)
        self.assertIn("hide the rest of the file from the check: init.lua:1: syntax error", err)
        self.assertIn(f"removed {self.module}", out)

    def test_remove_dry_run_keeps_the_module(self):
        code, out, _ = self.cli("remove", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn(f"would remove {self.module}", out)
        self.assertTrue(self.module.exists())


class TestStatus(AddonFixture):
    def test_status_lines(self):
        code, out, _ = self.cli("status")
        self.assertEqual(
            (code, out), (0, f"rex add-on absent: no {self.module}; run 'cairn rex install'\n")
        )
        self.cli("install")
        # No init.lua exists yet, so nothing loads the module.
        self.assertEqual(
            self.cli("status")[1],
            f"rex add-on current: v{addon.shipped_version()} in {self.module}; init.lua does "
            "not load it ('cairn rex install' prints the lines)\n",
        )

    def test_status_says_whether_init_loads_the_module(self):
        self.cli("install")
        version = addon.shipped_version()
        self.config.write_text("-- no loader\n", encoding="utf-8")
        self.assertIn("; init.lua does not load it", self.cli("status")[1])
        self.config.write_text(LOADER, encoding="utf-8")
        self.assertEqual(
            self.cli("status")[1],
            f"rex add-on current: v{version} in {self.module}; init.lua loads it\n",
        )
        del os.environ["REX_BIN_DIR"]
        self.assertIn(
            "; not checked whether init.lua loads it (rex not found)", self.cli("status")[1]
        )

    def test_status_json_shape_and_stale(self):
        self.config.write_text(LOADER, encoding="utf-8")
        v0 = addon.shipped_text().replace("-- cairn:rex-addon v1", "-- cairn:rex-addon v0", 1)
        self.module.write_text(v0, encoding="utf-8")
        code, out, _ = self.cli("status", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(out),
            {
                "path": str(self.module),
                "state": "stale",
                "reason": None,
                "installed_version": 0,
                "shipped_version": addon.shipped_version(),
                "loaded": True,
                "problems": [],
            },
        )
        self.assertIn("stale: v0 in", self.cli("status")[1])

    def test_status_reports_the_errors_of_init(self):
        self.cli("install")
        self.config.write_text("-- LUA-ERROR\n", encoding="utf-8")
        data = json.loads(self.cli("status", "--json")[1])
        self.assertEqual(data["problems"], ["init.lua:1: syntax error"])
        # The text line shows the error, and does not say "does not load it".
        self.assertEqual(
            self.cli("status")[1],
            f"rex add-on current: v{addon.shipped_version()} in {self.module}; "
            "init.lua has errors: init.lua:1: syntax error\n",
        )

    def test_status_exits_0_when_the_config_directory_cannot_be_searched(self):
        self.cli("install")
        self.config.write_text(LOADER, encoding="utf-8")
        self.config.parent.chmod(0o000)
        self.addCleanup(self.config.parent.chmod, 0o700)
        code, out, _ = self.cli("status", "--json")
        data = json.loads(out)
        self.assertEqual((code, data["state"], data["loaded"]), (0, "foreign", None))
        self.assertIn("it cannot be read", data["reason"])
        self.assertIn("not checked: ", data["problems"][0])

    def test_status_exits_0_when_rex_fails(self):
        self.cli("install")
        self.config.write_text(LOADER, encoding="utf-8")
        fake_rex.install(self.rex, config_exit=2)
        code, out, _ = self.cli("status", "--json")
        data = json.loads(out)
        self.assertEqual((code, data["state"], data["loaded"]), (0, "current", None))
        self.assertIn("not checked: rex config check exited 2", data["problems"][0])
        code, out, _ = self.cli("status")
        self.assertEqual(code, 0)
        self.assertIn("init.lua has errors: not checked: rex config check exited 2", out)


class TestLoaderLines(unittest.TestCase):
    def test_one_path_or_an_argv(self):
        self.assertEqual(
            addon.loader_lines(["/tmp/bin/cairn"]),
            'require("cairn").setup{ cairn = "/tmp/bin/cairn" }\n'
            'rex.bind("ctrl+cmd+r", "cairn_resume")\n',
        )
        self.assertIn(
            'cairn = { "/tmp/py thon", "-m", "cairn" }',
            addon.loader_lines(["/tmp/py thon", "-m", "cairn"]),
        )
        self.assertIn(r'cairn = "/tmp/a\\b\"c"', addon.loader_lines(['/tmp/a\\b"c']))

    def test_a_path_with_a_line_break_stays_one_lua_line(self):
        lines = addon.loader_lines(["/tmp/odd\nname/cairn", "é"])
        self.assertEqual(lines.count("\n"), 2)
        self.assertIn(r'"/tmp/odd\010name/cairn"', lines)
        self.assertIn('"é"', lines)


@unittest.skipUnless(REAL_REX, "rex is not installed on this machine")
class TestWithRealRex(unittest.TestCase):
    """The shipped Lua and the check of a config, with the real rex and its real Lua.
    CI has no rex, so these run on a developer's machine only."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name) / "config"
        self.dir.mkdir()
        self.module = self.dir / "cairn.lua"
        self.module.write_text(addon.shipped_text(), encoding="utf-8")
        assert REAL_REX is not None
        self.binary = REAL_REX
        self.target = addon.Target(self.dir / "init.lua", REAL_REX, dict(os.environ))

    def test_rex_loads_the_module_and_the_loader_lines_define_the_action(self):
        self.target.config.write_text(addon.loader_lines(["/tmp/bin/cairn"]), encoding="utf-8")
        view = addon.inspect(self.target)
        self.assertEqual((view.state, view.loaded, view.problems), (addon.CURRENT, True, ()))

    def test_loader_lines_with_odd_characters_load(self):
        odd = addon.loader_lines(['/tmp/a "quoted"\\ path\nwith a break/cairn'])
        self.target.config.write_text(odd, encoding="utf-8")
        view = addon.inspect(self.target)
        self.assertEqual((view.loaded, view.problems), (True, ()))

    def test_the_check_sees_what_rex_sees_and_swaps_only_the_module(self):
        # A sibling module, a module in a sub-directory, and one behind a relative link.
        (self.dir / "keys.lua").write_text('rex.bind("ctrl+cmd+9", "pane.zoom")\n', "utf-8")
        (self.dir / "lib").mkdir()
        (self.dir / "lib" / "init.lua").write_text("return { n = 1 }\n", "utf-8")
        (self.dir.parent / "dotfiles").mkdir()
        (self.dir.parent / "dotfiles" / "extra.lua").write_text("return {}\n", "utf-8")
        (self.dir / "extra.lua").symlink_to("../dotfiles/extra.lua")
        self.target.config.write_text(
            'require("keys")\nrequire("lib")\nrequire("extra")\n'
            'require("cairn").setup{ cairn = "/tmp/cairn" }\n',
            encoding="utf-8",
        )
        check = addon._config_problems
        self.assertEqual(check(self.target, self.binary), ())
        self.assertEqual(check(self.target, self.binary, addon.shipped_text()), ())
        refuses = 'return { setup = function() error("the new module refuses", 0) end }\n'
        self.assertEqual(check(self.target, self.binary, refuses), ("the new module refuses",))
        (removed,) = check(self.target, self.binary, addon.REMOVED)
        self.assertIn("module cairn.lua not found: it is removed", removed)
        # The module on disk was never touched.
        self.assertEqual(self.module.read_text(encoding="utf-8"), addon.shipped_text())

    def test_a_config_that_sets_its_own_search_path_still_gets_the_candidate(self):
        # The config replaces package.path and has a module of its own named "check".
        (self.dir / "check.lua").write_text("return { mine = true }\n", "utf-8")
        self.target.config.write_text(
            f'package.path = "{self.dir}/?.lua"\n'
            'assert(require("check").mine, "not the module of the user")\n'
            'require("cairn").setup{ cairn = "/tmp/cairn" }\n',
            encoding="utf-8",
        )
        check = addon._config_problems
        self.assertEqual(check(self.target, self.binary), ())
        refuses = 'return { setup = function() error("the new module refuses", 0) end }\n'
        # The candidate is what loads, not the module on disk.
        self.assertEqual(check(self.target, self.binary, refuses), ("the new module refuses",))
        self.assertEqual(
            check(self.target, self.binary, addon.REMOVED),
            ("module cairn.lua not found: it is removed",),
        )
        with self.assertRaises(addon.ConfigBroken):
            addon.remove(self.target, dry_run=False)
        self.assertTrue(self.module.exists())

    def test_a_config_that_takes_the_swap_away_cannot_be_checked_and_is_refused(self):
        unchecked = "the config changes package.preload for cairn, so the change cannot be checked"
        refuses = 'return { setup = function() error("the new module refuses", 0) end }\n'
        for clears in ('package.preload["cairn"] = nil', "package.preload = {}"):
            with self.subTest(clears=clears):
                self.module.write_text(addon.shipped_text(), encoding="utf-8")
                self.target.config.write_text(
                    f'{clears}\nrequire("cairn").setup{{ cairn = "/tmp/cairn" }}\n', "utf-8"
                )
                check = addon._config_problems
                self.assertEqual(check(self.target, self.binary), ())
                # The module on disk loaded, not the swap: the check says that it is blind.
                self.assertEqual(check(self.target, self.binary, addon.REMOVED), (unchecked,))
                self.assertEqual(check(self.target, self.binary, refuses), (unchecked,))
                with self.assertRaises(addon.ConfigBroken):
                    addon.remove(self.target, dry_run=False)
                self.assertTrue(self.module.exists())

    def test_a_config_that_reads_the_module_cache_is_checked_as_usual(self):
        self.target.config.write_text(
            'assert(package.loaded["cairn"] == nil)\n'
            'local first = require("cairn")\n'
            'package.loaded["cairn"] = nil\n'
            'require("cairn").setup{ cairn = "/tmp/a \\"quoted\\" path/cairn" }\n',
            encoding="utf-8",
        )
        check = addon._config_problems
        self.assertEqual(check(self.target, self.binary), ())
        self.assertEqual(
            check(self.target, self.binary, addon.REMOVED),
            ("module cairn.lua not found: it is removed",),
        )
        # After the cache is reset, the second require loads the candidate again.
        refuses = 'return { setup = function() error("the new module refuses", 0) end }\n'
        self.assertEqual(check(self.target, self.binary, refuses), ("the new module refuses",))
        self.assertEqual(check(self.target, self.binary, addon.shipped_text()), ())

    def test_a_config_directory_with_quotes_and_a_space_in_its_name_is_checked(self):
        odd = self.dir.parent / 'it\'s an "odd" name'
        odd.mkdir()
        (odd / "cairn.lua").write_text(addon.shipped_text(), encoding="utf-8")
        (odd / "keys.lua").write_text("return {}\n", encoding="utf-8")
        config = odd / "init.lua"
        config.write_text(
            'require("keys")\nrequire("cairn").setup{ cairn = "/tmp/cairn" }\n', encoding="utf-8"
        )
        target = addon.Target(config, self.binary, dict(os.environ))
        check = addon._config_problems
        self.assertEqual(check(target, self.binary), ())
        self.assertEqual(check(target, self.binary, addon.shipped_text()), ())
        self.assertEqual(
            check(target, self.binary, addon.REMOVED),
            ("module cairn.lua not found: it is removed",),
        )

    def test_a_candidate_that_does_not_compile_is_an_error_of_the_change(self):
        self.target.config.write_text('require("cairn").setup{ cairn = "/tmp/cairn" }\n', "utf-8")
        (problem,) = addon._config_problems(self.target, self.binary, "this is not lua\n")
        self.assertIn("candidate", problem)

    def test_an_error_of_the_config_reads_the_same_with_and_without_the_change(self):
        # A message that named a temporary directory would look like a new error.
        self.target.config.write_text('require("missing_other")\n', encoding="utf-8")
        check = addon._config_problems
        as_it_is = check(self.target, self.binary)
        self.assertEqual(len(as_it_is), 1)
        self.assertEqual(check(self.target, self.binary, addon.shipped_text()), as_it_is)
        self.assertEqual(check(self.target, self.binary, addon.REMOVED), as_it_is)

    def test_a_config_named_without_the_lua_suffix_is_checked_too(self):
        config = self.dir / "config"
        config.write_text('require("cairn").setup{ cairn = "/tmp/cairn" }\n', encoding="utf-8")
        target = addon.Target(config, self.binary, dict(os.environ))
        self.assertEqual(addon._config_problems(target, self.binary), ())
        with self.assertRaises(addon.ConfigBroken):
            addon.remove(target, dry_run=False)
        self.assertTrue(self.module.exists())

    def test_remove_with_an_older_error_in_init(self):
        loader = 'require("cairn").setup{ cairn = "/tmp/cairn" }\n'
        # A runtime error after the loader line: removal would add an earlier error.
        self.target.config.write_text(loader + 'error("my own mistake")\n', encoding="utf-8")
        with self.assertRaises(addon.ConfigBroken) as refused:
            addon.remove(self.target, dry_run=False)
        self.assertIn("module cairn.lua not found: it is removed", str(refused.exception))
        self.assertTrue(self.module.exists())
        # A syntax error: nothing runs, so the check cannot see the loader line.
        self.target.config.write_text(loader + "this is not lua\n", encoding="utf-8")
        outcome = addon.remove(self.target, dry_run=False)
        self.assertEqual(outcome.action, "removed")
        self.assertIn("hide the rest of the file from the check", outcome.note or "")

    def test_install_is_refused_when_the_loader_line_has_a_mistake(self):
        self.module.unlink()
        self.target.config.write_text(
            'require("cairn").setup{ cairn = "/tmp/cairn", bad = 1 }\n', encoding="utf-8"
        )
        with self.assertRaises(addon.ConfigBroken) as refused:
            addon.install(self.target, dry_run=False)
        self.assertIn("cairn.setup: unknown option bad", str(refused.exception))
        self.assertFalse(self.module.exists())

    def test_a_path_that_names_no_file_is_an_error_not_a_clean_check(self):
        with self.assertRaises(addon.RexError):
            addon._check(self.binary, self.dir / "nope.lua", dict(os.environ))

    def run_fixture(self, name: str) -> None:
        test = (FIXTURES / name).read_text(encoding="utf-8")
        self.target.config.write_text(test.replace("@MODULE@", str(self.module)), encoding="utf-8")
        self.assertEqual(addon.inspect(self.target).problems, ())

    def test_the_action_with_stand_ins_for_the_rex_calls(self):
        self.run_fixture("action_test.lua")

    def test_picker_items_and_setup(self):
        self.run_fixture("picker_items_test.lua")


if __name__ == "__main__":
    unittest.main()
