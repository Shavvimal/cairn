"""The plugin manifest version is locked to the Python package version.

cairn ships two artifacts from one repo - the Claude Code plugin (skills + hook) and
the `cairn` CLI engine - that update on different clocks. Pinning `plugin.json` to
`cairn.__version__` keeps them from drifting in the repo; this test fails the build the
moment they diverge, so `make check`/CI catch it before release.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

import cairn

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PLUGIN_JSON = _REPO_ROOT / ".claude-plugin" / "plugin.json"
_MARKETPLACE_JSON = _REPO_ROOT / ".claude-plugin" / "marketplace.json"


@unittest.skipUnless(_PLUGIN_JSON.is_file(), "plugin manifest not present (sdist-only run)")
class TestPluginManifestVersion(unittest.TestCase):
    def test_plugin_version_matches_package(self):
        manifest = json.loads(_PLUGIN_JSON.read_text(encoding="utf-8"))
        self.assertEqual(
            manifest.get("version"),
            cairn.__version__,
            "plugin.json version must equal cairn.__version__ - bump both together",
        )

    def test_marketplace_entries_have_no_version(self):
        # Version resolution is plugin.json -> marketplace entry -> git SHA, and the docs
        # warn that plugin.json wins silently if set in both. Keep the single source of
        # truth in plugin.json by leaving marketplace entries version-less.
        if not _MARKETPLACE_JSON.is_file():
            self.skipTest("no marketplace.json")
        marketplace = json.loads(_MARKETPLACE_JSON.read_text(encoding="utf-8"))
        for entry in marketplace.get("plugins", []):
            self.assertNotIn(
                "version",
                entry,
                f"marketplace entry {entry.get('name')!r} must not pin a version "
                "(set it only in plugin.json)",
            )


class TestPortablePackage(unittest.TestCase):
    def test_all_versions_and_compat_projection(self):
        root = json.loads((_REPO_ROOT / "plugin.json").read_text())
        compat = json.loads((_REPO_ROOT / ".codex-plugin/plugin.json").read_text())
        expected = {k: root[k] for k in ("name", "version", "description")}
        expected.update(skills="./skills/", **root["extensions"]["com.openai"])
        self.assertEqual(compat, expected)
        self.assertEqual(root["version"], cairn.__version__)
        self.assertEqual(
            root["$schema"], "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
        )

    def test_resources_resolve_from_copied_cache(self):
        import shutil
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as temporary:
            cache = Path(temporary) / "plugin"
            shutil.copytree(
                _REPO_ROOT, cache, ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__")
            )
            root = json.loads((cache / "plugin.json").read_text())
            extension = root["extensions"]["com.openai"]
            for key in ("hooks", "onboardingSkill"):
                value = extension[key]
                self.assertTrue(value.startswith("./"))
                self.assertTrue((cache / value).resolve().is_relative_to(cache.resolve()))
                self.assertTrue((cache / value).is_file())
            self.assertEqual(extension["hooks"], "./hooks/codex.json")
            for skill in (cache / "skills").glob("*/SKILL.md"):
                self.assertTrue((skill.parent / "../../references/harnesses/contract.md").is_file())
            for name in ("contract", "claude", "codex", "antigravity"):
                self.assertTrue((cache / f"references/harnesses/{name}.md").is_file())
            policy = (cache / "skills/setup/agents/openai.yaml").read_text()
            self.assertIn("allow_implicit_invocation: false", policy)
            # Every other skill states its Codex policy instead of relying on the default.
            for skill in sorted((cache / "skills").glob("*/SKILL.md")):
                if skill.parent.name == "setup":
                    continue
                policy_file = skill.parent / "agents/openai.yaml"
                self.assertTrue(
                    policy_file.is_file(), f"{skill.parent.name}: no agents/openai.yaml"
                )
                self.assertIn("allow_implicit_invocation: true", policy_file.read_text())
            self.assertIn(
                "disable-model-invocation: true", (cache / "skills/setup/SKILL.md").read_text()
            )
            self.assertTrue((cache / "references/peer-review.md").is_file())
            for name in (
                "invoke-codex",
                "invoke-claude",
                "invoke-antigravity",
                "invoke-pi",
                "invoke-model",
            ):
                skill = cache / "skills" / name
                policy = (skill / "agents/openai.yaml").read_text()
                self.assertIn("allow_implicit_invocation: true", policy)
                text = (skill / "SKILL.md").read_text()
                self.assertTrue((skill / "../../references/peer-review.md").is_file())
                self.assertIn("references/peer-review.md", text)
                # Host-agnostic: no Claude-only skill syntax that Codex would not honour.
                for forbidden in (
                    "disable-model-invocation",
                    "$ARGUMENTS",
                    "CLAUDE_SKILL_DIR",
                    "```!",
                    "when_to_use",
                ):
                    self.assertNotIn(forbidden, text, f"{name} uses {forbidden}")

    def test_catalog_and_separate_hooks(self):
        market = json.loads((_REPO_ROOT / ".agents/plugins/marketplace.json").read_text())
        self.assertEqual(market["name"], "cairn")
        self.assertEqual(market["plugins"][0]["source"], {"source": "local", "path": "./"})
        for host, file in (("claude", "hooks.json"), ("codex", "codex.json")):
            groups = json.loads((_REPO_ROOT / "hooks" / file).read_text())["hooks"]["SessionEnd"]
            self.assertEqual(len(groups), 1)
            hook = groups[0]["hooks"][0]
            self.assertIn("--harness " + host, hook["command"])
            self.assertLessEqual(hook["timeout"], 3)
            self.assertNotIn("async", hook)


# `agy plugin validate` (agy 1.5.32) reports "the body is N bytes; only the first 24000 are
# loaded" for a longer skill. The body is the text after the frontmatter.
_ANTIGRAVITY_BODY_LIMIT = 24_000
_HARNESS_REFERENCES = _REPO_ROOT / "references" / "harnesses"


def _skill_files() -> list[Path]:
    return sorted((_REPO_ROOT / "skills").glob("*/SKILL.md"))


class TestAntigravityHost(unittest.TestCase):
    """The same skills load in Antigravity. It installs the package from root
    `plugin.json` and names each skill by its folder, with no plugin name."""

    def test_every_skill_sends_an_antigravity_session_to_its_reference(self):
        self.assertTrue((_HARNESS_REFERENCES / "antigravity.md").is_file())
        contract = (_HARNESS_REFERENCES / "contract.md").read_text(encoding="utf-8")
        for name in ("claude", "codex", "antigravity"):
            self.assertIn(f"]({name}.md)", contract)
        skills = _skill_files()
        self.assertGreaterEqual(len(skills), 7)
        for skill in skills:
            head = skill.read_text(encoding="utf-8")[:1800]
            self.assertIn("references/harnesses/contract.md", head, skill.parent.name)
            self.assertIn("Claude, Codex or Antigravity reference", head, skill.parent.name)

    def test_antigravity_reference_names_every_skill_as_antigravity_does(self):
        # Antigravity drops the plugin name: `cairn:recall` is `/recall` there. A skill
        # added later must get its name into the list of the "Skills" section, or a session
        # cannot map `/cairn:NAME` in skill text to a command that exists.
        reference = (_HARNESS_REFERENCES / "antigravity.md").read_text(encoding="utf-8")
        section = reference.split("\n## Skills\n", 1)[1].split("\n## ", 1)[0]
        listed = section.split("Skill text that", 1)[0]
        missing = [s.parent.name for s in _skill_files() if f"`/{s.parent.name}`" not in listed]
        self.assertEqual(missing, [])
        self.assertNotIn("`/cairn:", listed)

    def test_update_workflow_names_the_antigravity_adapter(self):
        path = _REPO_ROOT / "skills/setup/references/updating.md"
        updating = path.read_text(encoding="utf-8")
        link = re.search(r"\[Antigravity\]\(([^)]+)\)", updating)
        self.assertIsNotNone(link)
        assert link is not None
        target = (path.parent / link.group(1)).resolve()
        self.assertEqual(target, (_HARNESS_REFERENCES / "antigravity.md").resolve())
        self.assertTrue(target.is_file())
        self.assertIn("# replace HOST with claude, codex or antigravity", updating)
        self.assertIn("Antigravity has no recall-first block", updating)

    def test_setup_skips_the_recall_first_block_in_antigravity(self):
        # `cairn instructions` takes claude and codex. A setup run in Antigravity that
        # reached `cairn instructions install --harness antigravity` would exit 2.
        setup = (_REPO_ROOT / "skills/setup/SKILL.md").read_text(encoding="utf-8")
        question = setup.split("- **recall-first note?**", 1)[1][:260]
        self.assertIn("in Antigravity skip", question)
        step = setup.split("Then the recall-first note from step 2", 1)[1][:200]
        self.assertIn("--harness antigravity", step)
        self.assertIn("skip", step)

    def test_each_skill_body_fits_what_antigravity_loads(self):
        # A characterisation test: every body fits today. It fails when a skill grows past
        # the limit, and the end of its text would then not load in Antigravity.
        for skill in _skill_files():
            raw = skill.read_bytes()
            body = raw[raw.index(b"\n---\n", 4) + 5 :].lstrip(b"\n")
            self.assertLessEqual(len(body), _ANTIGRAVITY_BODY_LIMIT, skill.parent.name)

    def test_no_second_skill_file_below_a_skill(self):
        # A characterisation test: none exists today. Codex CLI 0.180.0 reads every SKILL.md
        # below skills/, six folders deep, as a skill of its own, and skips only a folder
        # whose name starts with a dot. A stored copy of another skill would load there.
        skills = _REPO_ROOT / "skills"
        extra = []
        for path in skills.rglob("SKILL.md"):
            folders = path.relative_to(skills).parts[:-1]
            if len(folders) != 1 and not any(part.startswith(".") for part in folders):
                extra.append(str(path.relative_to(_REPO_ROOT)))
        self.assertEqual(extra, [])


if __name__ == "__main__":
    unittest.main()
