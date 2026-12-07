"""Smoke tests for the moved sources, CLI parity, and the lazy dispatcher.

Confirms each source imports + exposes ``main`` + (conversation sources) a
ConversationSource subclass; that every source exposes the canonical verb set
with the shared flags; and that the dispatcher routes/fails as designed.
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

from cairn import cli, config
from cairn.sources.base import ConversationSource

CONVERSATION_SOURCES = {
    "claude": "ClaudeSource",
    "codex": "CodexSource",
    "antigravity": "AntigravitySource",
    "cursor": "CursorSource",
    "granola": "GranolaSource",
}
CANONICAL_VERBS = {
    "export",
    "list",
    "context",
    "note",
    "close",
    "log",
    "decide",
    "supersede",
    "forget",
}


def _source(mod: str, cls: str) -> ConversationSource:
    adapter: ConversationSource = getattr(importlib.import_module(f"cairn.sources.{mod}"), cls)(
        config.get_config()
    )
    return adapter


class TestSourceModules(unittest.TestCase):
    def test_conversation_sources_expose_main_and_subclass(self):
        for mod, cls in CONVERSATION_SOURCES.items():
            with self.subTest(source=mod):
                m = importlib.import_module(f"cairn.sources.{mod}")
                self.assertTrue(callable(getattr(m, "main", None)))
                self.assertTrue(issubclass(getattr(m, cls), ConversationSource))

    def test_conversation_sources_match_registry_types(self):
        from cairn.registry import BY_NAME

        for mod, cls in CONVERSATION_SOURCES.items():
            module = importlib.import_module(f"cairn.sources.{mod}")
            source = getattr(module, cls)(config.get_config())
            entry = BY_NAME[source.source_name]
            self.assertEqual(source.session_type, entry.session_type)
            self.assertEqual(source.subagent_type, entry.subagent_type)
            self.assertEqual(source.session_types, entry.session_types)

    def test_service_docs_exposes_main(self):
        m = importlib.import_module("cairn.sources.service_docs")
        self.assertTrue(callable(getattr(m, "main", None)))


class TestCliParity(unittest.TestCase):
    def _subcommands(self, parser):
        action = next(a for a in parser._actions if getattr(a, "choices", None))
        return set(action.choices)

    def test_every_source_has_the_canonical_verbs(self):
        for mod, cls in CONVERSATION_SOURCES.items():
            with self.subTest(source=mod):
                cmds = self._subcommands(cli.build_parser(_source(mod, cls)))
                self.assertTrue(CANONICAL_VERBS.issubset(cmds), f"{mod}: {cmds}")

    def test_export_has_shared_flags(self):
        parser = cli.build_parser(_source("codex", "CodexSource"))
        a = parser.parse_args(["export", "--since", "3d"])
        self.assertFalse(a.all)
        self.assertIsInstance(a.since, float)
        a = parser.parse_args(["export", "--all", "--json", "--quiet"])
        self.assertTrue(a.all and a.json and a.quiet)

    def test_since_and_all_are_mutually_exclusive(self):
        parser = cli.build_parser(_source("codex", "CodexSource"))
        with self.assertRaises(SystemExit):
            parser.parse_args(["export", "--since", "1d", "--all"])


class TestResumeUsesTheConfigOfItsSource(unittest.TestCase):
    def test_the_resume_verb_of_a_source_is_bound_to_the_adapter_config(self):
        """``cairn codex resume`` resolves the session in the store of the adapter that
        built the parser, not in the store of the global config."""
        other = dataclasses.replace(config.get_config(), data_root=Path("/tmp/other-root"))
        for name, cls in (("codex", "CodexSource"), ("antigravity", "AntigravitySource")):
            with self.subTest(source=name):
                module = importlib.import_module(f"cairn.sources.{name}")
                args = cli.build_parser(getattr(module, cls)(other)).parse_args(["resume", "abc"])
                self.assertIs(args.func.keywords["config"], other)


class TestResumeReportsAConfigThatDoesNotLoad(unittest.TestCase):
    def test_main_prints_one_error_line_and_exits_1(self):
        """A config can fail to load with more than ``ConfigError``: a wrong value type
        raises ``ValueError``, an unreadable file ``OSError``. None is a traceback."""
        from cairn import resume

        for error in (config.ConfigError("no config"), ValueError("bad value"), OSError("locked")):
            with self.subTest(error=type(error).__name__):
                err = io.StringIO()
                with (
                    mock.patch.object(resume, "get_config", side_effect=error),
                    redirect_stderr(err),
                ):
                    code = resume.main(["codex:abc"])
                self.assertEqual(code, 1)
                self.assertEqual(err.getvalue(), f"Error: {error}\n")


class TestDispatcher(unittest.TestCase):
    def _run(self, argv):
        from cairn import __main__ as dispatcher

        with mock.patch.object(sys, "argv", argv), self.assertRaises(SystemExit) as ctx:
            dispatcher.main()
        return ctx.exception.code

    def test_unknown_command_exits_2(self):
        self.assertEqual(self._run(["cairn", "bogus"]), 2)

    def test_help_exits_0(self):
        self.assertEqual(self._run(["cairn", "help"]), 0)

    def test_version_exits_0(self):
        self.assertEqual(self._run(["cairn", "--version"]), 0)

    def test_route_rewrites_argv(self):
        from cairn import __main__ as dispatcher

        seen = {}

        def fake_main():
            seen["argv"] = list(sys.argv)

        with (
            mock.patch.object(dispatcher, "_resolve", return_value=fake_main),
            mock.patch.object(sys, "argv", ["cairn", "codex", "export", "--all"]),
            self.assertRaises(SystemExit),
        ):
            dispatcher.main()
        self.assertEqual(seen["argv"], ["cairn codex", "export", "--all"])


class TestServiceDocsChecksTheCollectionFirst(unittest.TestCase):
    """A config with no ``service-docs`` collection fails before a command touches the
    output directory."""

    def _config(self, output_dir: Path) -> mock.Mock:
        missing = config.ConfigError("No collection 'service-docs'")
        return mock.Mock(
            output_dir=mock.Mock(return_value=output_dir),
            collection=mock.Mock(side_effect=missing),
        )

    def test_clean_deletes_nothing_when_the_collection_is_missing(self):
        from cairn.sources import service_docs

        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp) / "service-docs"
            output_dir.mkdir()
            kept = output_dir / "kept.md"
            kept.write_text("kept")
            with self.assertRaises(config.ConfigError):
                service_docs.cmd_export(
                    self._config(output_dir), argparse.Namespace(clean=True, quiet=True)
                )
            self.assertTrue(kept.exists())

    def test_list_fails_when_the_collection_is_missing(self):
        from cairn.sources import service_docs

        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(config.ConfigError):
            service_docs.cmd_list(self._config(Path(tmp) / "absent"), argparse.Namespace())

    def test_main_checks_the_collection_before_the_arguments(self):
        from cairn.sources import service_docs

        broken = mock.Mock(collection=mock.Mock(side_effect=config.ConfigError("no collection")))
        with (
            mock.patch.object(service_docs, "get_config", return_value=broken),
            self.assertRaises(config.ConfigError),
        ):
            service_docs.main(["--help"])


if __name__ == "__main__":
    unittest.main()
