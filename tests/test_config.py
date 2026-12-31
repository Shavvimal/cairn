"""Config resolution precedence + the shared --since parser.

These cover the decoupling work: $CAIRN_CONFIG > XDG > repo fallback, and that
find_repo_root degrades to None (rather than raising) when no config is above the
start path - the property that lets a global install fall through to XDG.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cairn import config
from cairn.timeutil import parse_since

REPO = Path(__file__).resolve().parents[1]


class TestConfigPrecedence(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in ("CAIRN_CONFIG", "XDG_CONFIG_HOME")}

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_env_override_wins(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "my.json"
            p.write_text("{}", encoding="utf-8")
            os.environ["CAIRN_CONFIG"] = str(p)
            self.assertEqual(config.config_path_in_effect(), p)

    def test_env_override_missing_raises(self):
        os.environ["CAIRN_CONFIG"] = "/nonexistent/cairn-xyz.json"
        with self.assertRaises(config.ConfigError):
            config.config_path_in_effect()

    def test_missing_config_carries_code(self):
        with tempfile.TemporaryDirectory() as d:
            os.environ.pop("CAIRN_CONFIG", None)
            os.environ["XDG_CONFIG_HOME"] = d
            with (
                mock.patch.object(config, "find_repo_root", return_value=None),
                self.assertRaises(config.ConfigError) as caught,
            ):
                config.config_path_in_effect()
        self.assertEqual(caught.exception.code, "CONFIG_NOT_FOUND")
        self.assertTrue(str(caught.exception).startswith("No cairn config found"))

    def test_unknown_key_carries_code(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "my.json"
            data = {
                "data_root": "/tmp/ctx",
                "collections": {"x": {"store": "/tmp/x", "efort": 1}},
                "project_groups": {},
                "repo_catalog": {},
                "project_descriptions": {},
            }
            p.write_text(json.dumps(data))
            with self.assertRaises(config.ConfigError) as caught:
                config.load_config_from(p)
        self.assertEqual(caught.exception.code, "CONFIG_UNKNOWN_KEY")
        self.assertIn("has unknown keys: efort", str(caught.exception))

    def test_unknown_key_code_at_every_parser_site(self):
        # One unknown key at each of the six parser sites (collection, invoke peer, peer,
        # billing, profile, routine): each raises CONFIG_UNKNOWN_KEY, not CONFIG_INVALID.
        base = json.loads((REPO / "src" / "cairn" / "config.example.json").read_text())
        sites = {
            "collection": lambda d: d["collections"][next(iter(d["collections"]))],
            "invoke": lambda d: d["invoke"],
            "peer": lambda d: d["invoke"]["codex"],
            "billing": lambda d: d["invoke"]["antigravity"]["billing"],
            "profile": lambda d: d["invoke"]["claude"]["profiles"]["scheduled"],
            "routine": lambda d: d["routines"]["example-daily"],
            "cron": lambda d: d["cron"],
            "deep": lambda d: d["recall"]["deep"],
        }
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "my.json"
            p.write_text(json.dumps(base))
            config.load_config_from(p)  # the example itself loads
            for site, pick in sites.items():
                with self.subTest(site=site):
                    data = json.loads(json.dumps(base))
                    pick(data)["zzunknown"] = 1
                    p.write_text(json.dumps(data))
                    with self.assertRaises(config.ConfigError) as caught:
                        config.load_config_from(p)
                    self.assertIn("zzunknown", str(caught.exception))
                    self.assertEqual(caught.exception.code, "CONFIG_UNKNOWN_KEY")

    def test_missing_override_file_carries_not_found_code(self):
        with tempfile.TemporaryDirectory() as d:
            os.environ["CAIRN_CONFIG"] = str(Path(d) / "none.json")
            with self.assertRaises(config.ConfigError) as caught:
                config.config_path_in_effect()
        self.assertEqual(caught.exception.code, "CONFIG_NOT_FOUND")
        self.assertIn("is set but no such file exists", str(caught.exception))

    def test_invalid_json_carries_default_code(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "my.json"
            p.write_text("{not json")
            with self.assertRaises(config.ConfigError) as caught:
                config.load_config_from(p)
        self.assertEqual(caught.exception.code, "CONFIG_INVALID")

    def test_xdg_preferred_over_repo(self):
        with tempfile.TemporaryDirectory() as d:
            os.environ.pop("CAIRN_CONFIG", None)
            os.environ["XDG_CONFIG_HOME"] = d
            target = Path(d) / "cairn" / "config.json"
            target.parent.mkdir(parents=True)
            target.write_text("{}", encoding="utf-8")
            self.assertEqual(config.user_config_path(), target)
            self.assertEqual(config.config_path_in_effect(), target)


class TestScheduleAndRecallBlocks(unittest.TestCase):
    """``cron.*`` and ``recall.deep.*``: defaults when absent, CONFIG_INVALID naming the key."""

    def test_defaults_when_absent(self):
        self.assertEqual(config.parse_schedule(None), config.SyncSchedule())
        self.assertEqual(config.parse_schedule({}), config.SyncSchedule())
        self.assertEqual(config.parse_recall(None), config.RecallPolicy())
        self.assertEqual(config.parse_recall({"deep": {}}), config.RecallPolicy())
        self.assertEqual(config.SyncSchedule().schedule, config.DEFAULT_CRON_SCHEDULE)
        self.assertEqual(config.DeepRecall().max_vector_age_h, 72)

    def test_index_block_defaults_and_invalid_values(self):
        self.assertEqual(config.parse_index(None), config.IndexPolicy())
        self.assertEqual(config.parse_index({}), config.IndexPolicy())
        policy = config.parse_index(
            {"update_timeout_s": 600, "collection_timeout_s": 45, "analyze": False}
        )
        self.assertEqual(policy, config.IndexPolicy(600, 45, False))
        for spec, needle in (
            ({"update_timeout_s": 0}, "index.update_timeout_s must be an integer from 1 to 3600"),
            ({"collection_timeout_s": 3601}, "index.collection_timeout_s must be an integer"),
            ({"update_timeout_s": True}, "index.update_timeout_s must be an integer"),
            ({"analyze": "yes"}, "index.analyze must be true or false"),
            ({"vacuum": True}, "index has unknown keys: vacuum"),
        ):
            with self.subTest(spec=spec), self.assertRaisesRegex(config.ConfigError, needle):
                config.parse_index(spec)

    def test_invalid_schedule_values_name_the_key(self):
        bad = {
            "schedule": "hourly",
            "backend": "systemd",
            "priority": "high",
            "embed": "weekly",
            "embed_at": "3:00",
            "embed_deadline": "25:00",
            "embed_max_sessions": 13,
            "embed_on_battery": "wait",
            "embed_catchup": "yes",
        }
        for key, value in bad.items():
            with self.subTest(key=key):
                with self.assertRaises(config.ConfigError) as caught:
                    config.parse_schedule({key: value})
                self.assertEqual(caught.exception.code, "CONFIG_INVALID")
                self.assertIn(f"cron.{key}", str(caught.exception))
        with self.assertRaises(config.ConfigError) as caught:
            config.parse_schedule({"embed_max_sessions": True})
        self.assertIn("cron.embed_max_sessions", str(caught.exception))

    def test_invalid_deep_values_name_the_key(self):
        bad = {
            "auto": "true",
            "min_hits": 51,
            "min_top_score": 1.5,
            "timeout_s": 0,
            "rerank": 1,
            "n": 0,
            "max_vector_age_h": 0,
        }
        for key, value in bad.items():
            with self.subTest(key=key):
                with self.assertRaises(config.ConfigError) as caught:
                    config.parse_recall({"deep": {key: value}})
                self.assertEqual(caught.exception.code, "CONFIG_INVALID")
                self.assertIn(f"recall.deep.{key}", str(caught.exception))

    def test_nullable_deep_values_and_comments(self):
        policy = config.parse_recall(
            {"//note": "x", "deep": {"//why": "x", "max_vector_age_h": None, "min_top_score": 0.4}}
        )
        self.assertIsNone(policy.deep.max_vector_age_h)
        self.assertEqual(policy.deep.min_top_score, 0.4)
        self.assertEqual(config.parse_schedule({"//x": 1, "embed": "off"}).embed, "off")


class TestFindRepoRoot(unittest.TestCase):
    def test_returns_none_when_no_config_above(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(config.find_repo_root(Path(d)))


class TestParseSince(unittest.TestCase):
    def test_accepts_keywords_durations_and_iso(self):
        for token in ("today", "yesterday", "7d", "2w", "2026-01-01"):
            self.assertIsInstance(parse_since(token), float)

    def test_today_is_after_yesterday(self):
        self.assertGreater(parse_since("today"), parse_since("yesterday"))

    def test_rejects_garbage(self):
        with self.assertRaises(ValueError):
            parse_since("whenever")


if __name__ == "__main__":
    unittest.main()
