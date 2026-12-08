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
PINNED = {1: "55512fb5c49ec3275ad2c0a6098099f0ccb3822f6ca5923456c74c1d18a07077"}

LOADER = 'require("cairn").setup{ cairn = "/tmp/cairn" }\n'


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
        with patch.dict(os.environ, {"REX_CONFIG": "/tmp/dotfiles/rex/main.lua"}):
            self.assertEqual(self.target().config, Path("/tmp/dotfiles/rex/main.lua"))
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
        old = addon.shipped_text() + "-- an older text\n"
        self.module.write_text(old, encoding="utf-8")
        self.module.chmod(0o600)
        self.assertEqual(addon.inspect(self.target()).state, addon.STALE)
        code, out, _ = self.cli("install")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), [f"replaced {self.module}", "next: rex config reload"])
        self.assertEqual(self.module.read_text(encoding="utf-8"), addon.shipped_text())
        self.assertEqual(self.module.stat().st_mode & 0o777, 0o600)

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

    def test_a_foreign_file_is_refused_and_left_alone(self):
        mine = "-- my own module\nreturn {}\n"
        self.module.write_text(mine, encoding="utf-8")
        for action in ("install", "remove"):
            with self.subTest(action=action):
                code, out, err = self.cli(action, "--json")
                self.assertEqual(code, 1)
                self.assertIn("was not written by cairn", err)
                self.assertIn(
                    "\ncode: REX_ADDON_FOREIGN (run 'cairn errors REX_ADDON_FOREIGN')\n", err
                )
                data = json.loads(out)
                self.assertEqual(
                    (data["ok"], data["code"], data["exit"]), (False, "REX_ADDON_FOREIGN", 1)
                )
                self.assertEqual(self.module.read_text(encoding="utf-8"), mine)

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

    def test_an_init_that_had_errors_before_is_noted_and_does_not_block(self):
        self.config.write_text("-- LUA-ERROR\n", encoding="utf-8")
        code, out, err = self.cli("install")
        self.assertEqual(code, 0)
        self.assertIn(
            f"Note: {self.config} has errors that this change does not touch, and they "
            "hide the rest of the file from the check: init.lua:1: syntax error",
            err,
        )
        self.assertIn(f"written {self.module}", out)

    def test_an_update_that_would_break_the_config_is_not_written(self):
        # The config loads with the old module and would not load with the new one.
        self.config.write_text(LOADER, encoding="utf-8")
        old = addon.shipped_text() + "-- an older text\n"
        self.module.write_text(old, encoding="utf-8")
        with patch.object(addon, "_problems_with", return_value=("init.lua:1: no such option",)):
            code, _, err = self.cli("install")
        self.assertEqual(code, 1)
        self.assertIn(
            f"{self.config} would not load with the change, so nothing was written: "
            "init.lua:1: no such option",
            err,
        )
        self.assertIn("code: REX_CONFIG_BROKEN", err)
        self.assertEqual(self.module.read_text(encoding="utf-8"), old)

    def test_a_loader_line_that_the_module_refuses_stops_the_install(self):
        # The user wrote the loader line first, with a mistake. Now the config fails
        # with "module not found"; with the module it would fail in another way.
        self.config.write_text(LOADER, encoding="utf-8")
        with patch.object(
            addon, "_problems_with", return_value=("cairn.setup: unknown option bad",)
        ):
            code, _, err = self.cli("install")
        self.assertEqual(code, 1)
        self.assertIn("would not load with the change, so nothing was written", err)
        self.assertIn("cairn.setup: unknown option bad", err)
        self.assertFalse(self.module.exists())

    def test_a_link_that_leads_nowhere_is_foreign(self):
        self.module.symlink_to(self.root / "dotfiles" / "cairn.lua")
        self.assertEqual(json.loads(self.cli("status", "--json")[1])["state"], "foreign")
        code, _, err = self.cli("install")
        self.assertEqual(code, 1)
        self.assertIn("code: REX_ADDON_FOREIGN", err)
        self.assertTrue(self.module.is_symlink())
        self.assertFalse((self.root / "dotfiles").exists())

    def test_the_candidate_is_a_copy_of_the_lua_files_with_the_change_applied(self):
        self.config.write_text(LOADER, encoding="utf-8")
        (self.config.parent / "keys.lua").write_text("-- keys\n", encoding="utf-8")
        (self.config.parent / "notes.txt").write_text("not lua\n", encoding="utf-8")
        (self.config.parent / "lib").mkdir()
        (self.config.parent / "lib" / "init.lua").write_text("-- lib\n", encoding="utf-8")
        seen: dict[str, object] = {}

        def look(_binary, path, _env):
            root = path.parent
            seen["checked"] = path.name
            seen["files"] = sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())
            seen["module"] = (root / "cairn.lua").read_text(encoding="utf-8")
            seen["live"] = root == self.config.parent
            return addon._Check(frozenset(), (f"{root}/cairn.lua:9: an error",))

        target = self.target()
        assert target.binary is not None
        with patch.object(addon, "_check", side_effect=look):
            problems = addon._problems_with(target, target.binary, "-- new text\n")
        self.assertEqual(
            seen,
            {
                "checked": "init.lua",
                "files": ["cairn.lua", "init.lua", "keys.lua", "lib/init.lua"],
                "module": "-- new text\n",
                "live": False,
            },
        )
        # The message names the real directory, not the copy.
        self.assertEqual(problems, (f"{self.config.parent}/cairn.lua:9: an error",))
        self.assertFalse(self.module.exists())

    def test_a_command_that_is_stopped_during_the_check_changes_nothing(self):
        self.config.write_text(LOADER, encoding="utf-8")
        old = addon.shipped_text() + "-- an older text\n"
        self.module.write_text(old, encoding="utf-8")
        for action in ("install", "remove"):
            with (
                self.subTest(action=action),
                patch.object(addon, "_problems_with", side_effect=KeyboardInterrupt),
                self.assertRaises(KeyboardInterrupt),
            ):
                self.cli(action)
            self.assertEqual(self.module.read_text(encoding="utf-8"), old)

    def test_a_file_that_changed_during_the_command_is_left_alone(self):
        self.config.write_text("-- no loader\n", encoding="utf-8")
        old = addon.shipped_text() + "-- an older text\n"
        mine = "-- my own module now\nreturn {}\n"
        for action in ("install", "remove"):
            with self.subTest(action=action):
                self.module.write_text(old, encoding="utf-8")

                def replaced_by_an_editor(*_args):
                    self.module.write_text(mine, encoding="utf-8")
                    return ()

                with patch.object(addon, "_problems_with", side_effect=replaced_by_an_editor):
                    code, _, err = self.cli(action)
                self.assertEqual(code, 1)
                self.assertIn("changed", err)
                self.assertIn("code: REX_ADDON_FOREIGN", err)
                self.assertEqual(self.module.read_text(encoding="utf-8"), mine)

    def test_a_rex_that_fails_during_the_checks_writes_nothing(self):
        self.config.write_text(LOADER, encoding="utf-8")
        old = addon.shipped_text() + "-- an older text\n"
        self.module.write_text(old, encoding="utf-8")
        fake_rex.install(self.rex, config_exit=2)
        code, out, err = self.cli("install", "--json")
        self.assertEqual(code, 1)
        self.assertIn("rex config check exited 2", err)
        self.assertIn("code: REX_UNAVAILABLE", err)
        self.assertEqual(json.loads(out)["code"], "REX_UNAVAILABLE")
        self.assertEqual(self.module.read_text(encoding="utf-8"), old)

    def test_a_symlinked_module_is_written_through_the_link(self):
        real = self.root / "dotfiles" / "cairn.lua"
        real.parent.mkdir()
        real.write_text(addon.shipped_text() + "-- older\n", encoding="utf-8")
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
            "module cairn not found",
            err,
        )
        self.assertIn("code: REX_CONFIG_BROKEN", err)
        self.assertEqual(self.module.read_bytes(), before)

    def test_remove_is_refused_when_an_older_error_hides_the_loader_line(self):
        # init.lua loads the module and has an error of its own. Without the module it
        # would have a second error, which shows once the first one is repaired.
        self.config.write_text(LOADER + "-- LUA-ERROR\n", encoding="utf-8")
        code, _, err = self.cli("remove")
        self.assertEqual(code, 1)
        self.assertIn("so nothing was removed: module cairn not found", err)
        self.assertTrue(self.module.exists())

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

    def test_status_json_shape_and_stale_and_foreign(self):
        self.config.write_text(LOADER, encoding="utf-8")
        older = addon.shipped_text().replace("-- cairn:rex-addon v1", "-- cairn:rex-addon v0", 1)
        self.module.write_text(older, encoding="utf-8")
        code, out, _ = self.cli("status", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(
            json.loads(out),
            {
                "path": str(self.module),
                "state": "stale",
                "installed_version": 0,
                "shipped_version": addon.shipped_version(),
                "loaded": True,
                "problems": [],
            },
        )
        self.assertIn("stale: v0 in", self.cli("status")[1])
        self.module.write_text("return {}\n", encoding="utf-8")
        self.assertEqual(json.loads(self.cli("status", "--json")[1])["state"], "foreign")
        self.module.write_bytes(b"\xff\xfe not text")
        self.assertEqual(json.loads(self.cli("status", "--json")[1])["state"], "foreign")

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
    """The shipped Lua, loaded by the real rex. CI has no rex, so these run on a
    developer's machine only."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.module = self.dir / "cairn.lua"
        self.module.write_text(addon.shipped_text(), encoding="utf-8")
        assert REAL_REX is not None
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

    def test_the_action_with_stand_ins_for_the_rex_calls(self):
        test = (FIXTURES / "action_test.lua").read_text(encoding="utf-8")
        self.target.config.write_text(test.replace("@MODULE@", str(self.module)), encoding="utf-8")
        self.assertEqual(addon.inspect(self.target).problems, ())

    def test_picker_items_and_setup(self):
        test = (FIXTURES / "picker_items_test.lua").read_text(encoding="utf-8")
        self.target.config.write_text(test.replace("@MODULE@", str(self.module)), encoding="utf-8")
        self.assertEqual(addon.inspect(self.target).problems, ())


if __name__ == "__main__":
    unittest.main()
