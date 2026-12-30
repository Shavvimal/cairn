# Antigravity plugin acceptance

cairn's skills install in Google Antigravity (the `agy` CLI) from the same package as in
Claude Code and Codex. The engine still treats Antigravity as a peer, not as a host: the
registry row has no `host` flag, so no command detects a session that runs there. This
record separates what a test proves, what was observed on a
real `agy`, and what nobody has run yet. Packaging alone does not establish lifecycle
support: do not infer a working session from a successful install.

## Evidence (2026-12-30, cairn 2.26.0, commit a2922d9)

This table follows the convention in [the test discipline spec](test-discipline-spec.md),
section 5.2. The automated column names a test and the date and commit it last passed.
The manual column names what only a real Antigravity can show, who checks it and where the
result goes. A manual item moves to the automated column when a test covers it, and is
never deleted.

The tests prove that the package points an Antigravity session at a host reference that
names the right skills. Only a real session can prove that Antigravity loads the skills,
keeps setup explicit and runs a recall.

| Behaviour | Automated evidence (test name, date) | Remaining manual evidence (what, who, how to record) |
| --- | --- | --- |
| Every skill sends an Antigravity session to its host reference | `tests.test_plugin_manifest.TestAntigravityHost.test_every_skill_sends_an_antigravity_session_to_its_reference`, 2026-12-30, a2922d9 | None. |
| The reference names every skill as Antigravity does | `tests.test_plugin_manifest.TestAntigravityHost.test_antigravity_reference_names_every_skill_as_antigravity_does`, 2026-12-30, a2922d9 | What: in a live session `/recall` starts the recall skill, and no `/cairn:recall` exists. Not yet run. Who: the owner. How: a log row with the skill list of the session. |
| The update workflow names the Antigravity adapter | `tests.test_plugin_manifest.TestAntigravityHost.test_update_workflow_names_the_antigravity_adapter`, 2026-12-30, a2922d9 | None. |
| A skill body fits what Antigravity loads | `tests.test_plugin_manifest.TestAntigravityHost.test_each_skill_body_fits_what_antigravity_loads`, 2026-12-30, a2922d9 | What: `agy plugin validate` prints no "only the first 24000 are loaded" line (log row of 2026-12-30). Repeat on each new agy minor: the limit is agy's, not cairn's. Who: any maintainer. How: a log row. |
| Antigravity validates and installs the package | none | What: `agy plugin validate` passes and `agy plugin install` lists seven skills (log rows of 2026-12-30). Repeat on each new agy minor. Who: any maintainer. How: a log row with the last lines of each command. |
| The session-end export does not need the plugin's hook file | `tests.test_hooks.TestAntigravityHook.test_stop_event_exports_the_conversation`, 2026-12-30, a2922d9 | What: after `cairn hook install --harness antigravity`, end a turn in a session of the installed plugin and find the conversation in `cairn hook status --harness antigravity`. Not run for this record. Who: the owner. How: a log row with the status line. |
| Setup skips the recall-first block in Antigravity | `tests.test_plugin_manifest.TestAntigravityHost.test_setup_skips_the_recall_first_block_in_antigravity`, 2026-12-30, a2922d9 | None. |
| `cairn instructions` refuses Antigravity | `tests.test_instructions.TestStatusAndCli.test_antigravity_harness_is_a_usage_error`, 2026-12-30, a2922d9 | None. |
| Setup stays explicit-only in Antigravity | none | What: a request that matches the description of setup without naming it must not start setup. Antigravity is not known to read `disable-model-invocation`, so the guard is the text of the skill. Not yet run. Who: the owner. How: a log row with the request and the skills the session used. |
| A skill runs from start to end in a live session | none | What: `/recall yesterday` in a session of the installed plugin returns sessions, with the shell tool and the permission rules of that session. Not yet run: `agy` was not signed in on the machine of this record. Who: the owner. How: a log row with the command the session ran and its exit status. |
| Two plugins with a skill named `setup` | none | What: with a second plugin installed that also has a `setup` skill, `/setup` reaches the intended one, or Antigravity says how to choose. Not yet run. Who: the owner. How: a log row with what `/setup` offered. |

### Manual evidence log

| Date | Host and version | Item | Result | Excerpt |
| --- | --- | --- | --- | --- |
| 2026-12-30 | agy 1.5.32, macOS | Antigravity validates and installs the package | pass, one warning | `agy plugin validate` on a `git archive` copy of this release (2.26.0), and the same on `main` (2.25.0): "skills 7 · agents 0 · rules 0 · hooks 0", "Validation passed with 1 warning". The warning: "hooks/hooks.json: never loaded: plugin hooks are read only from hooks.json at the plugin root". |
| 2026-12-30 | agy 1.5.32, macOS | Antigravity validates and installs the package | pass | `agy plugin install` with the repository address, in an empty home: "skills : 7 installed (cairn, invoke-antigravity, invoke-claude, invoke-codex, recall, search, setup)" (`main`, 2.25.0), installed to `~/.gemini/config/plugins/cairn`; `agy plugin list` shows "cairn (enabled, 2.25.0)", source "antigravity". |
| 2026-12-30 | agy 1.5.32, macOS | Antigravity validates and installs the package | pass | `agy plugin install` of a `git archive` copy of this release, in an empty home: seven skills, `agy plugin list` shows "cairn (enabled, 2.26.0)", and the installed copy holds `references/harnesses/antigravity.md`. |
| 2026-12-30 | agy 1.5.32, macOS | Antigravity validates and installs the package | pass | A second `agy plugin install` of another plugin with the same manifest shape ended with "(replaced existing installation)". The update line of the host reference relies on this. |
| 2026-12-30 | agy 1.5.32, macOS | Antigravity validates and installs the package | fail, by design of agy | `agy plugin install` on a development checkout: "failed to copy plugin: symlink <checkout>/.venv/bin/python points outside <checkout>". A copy made by `git archive` installs. |
| 2026-12-30 | agy 1.5.32, macOS | A skill body fits what Antigravity loads | pass | `agy plugin validate` printed no size line for 2.26.0. The largest body is `skills/recall/SKILL.md` with 19,339 bytes. |

## What this release does not do

- **No host detection.** The engine keeps Antigravity as a peer (`src/cairn/registry.py`:
  no `host` flag). A session that runs there passes `--harness antigravity`, its
  conversation ID and `--parent antigravity:ID` explicitly.
- **No recall-first block.** `cairn instructions` takes `claude` and `codex`. Antigravity's
  user instruction file is not written.
- **No version check without a path.** `cairn doctor --harness antigravity` finds the
  plugin manifest only with `--plugin-manifest`; the installed copy is
  `~/.gemini/config/plugins/cairn/plugin.json`.
- **No hook from the plugin.** Antigravity reads plugin hooks only from a `hooks.json` at
  the plugin root, and this package keeps its Claude Code hook in `hooks/hooks.json`.
  `cairn hook install --harness antigravity` registers the `Stop` hook, as before.
