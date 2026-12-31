# Antigravity execution

Checked on agy 1.5.32 (2026-12-30): `agy plugin validate`, and `agy plugin install` with
the skill list it prints. Not yet checked on a live session: how the shell tool behaves
during long work, and whether Antigravity keeps setup explicit-only. The engine treats
Antigravity as a peer, not as a host: it does not detect that a session runs here, so pass
IDs and `--harness antigravity` explicitly.
[The acceptance record](../../docs/antigravity-acceptance.md) lists what is open. Where
this file gives no host fact, decide from what a tool returns and from the log, never from
elapsed time.

Use the shell tool of this client for commands (`run_command` in agy's step stream) and its
file tools: `read_file` for reads, and `write_to_file`, `replace_file_content` or
`multi_replace_file_content` for edits. In a headless run agy cannot prompt: a command
that no permission rule allows, or a read outside the workspace, is refused, and the turn
goes on without it. The rules are in `permissions.allow` and `permissions.deny` of agy's
`settings.json`; `skills/cairn/reference/antigravity.md`, section "Permissions for headless
runs", gives their form. Report a refused call. Do not work around it.

## Long work: the first sync and embed

One shell call cannot be trusted to wait for a ten-minute model download, so judge
`cairn sync --cron` from its log and its exit status. The engine writes to
`<data_root>/logs/context-sync.log`; get `DATA_ROOT` from `cairn config show --json`.

1. Start the sync with the shell tool:

   ```bash
   cairn sync --cron
   ```

2. If the tool returns before the process ends, read bounded log output until it does:

   ```bash
   tail -n 20 "$DATA_ROOT/logs/context-sync.log"
   ```

   Completion prints `✓ Done! Embedded N chunks from M documents`, a `[qmd-verify]` line
   with the index-wide document/vector/pending counts, and then `=== done ===`; progress
   prints percentages, "model" or "download"; failures show
   `Error`/`Traceback`/`failed`/`Killed`/`OOM`, a `failed steps:` line and
   `=== FAILED ===`.

3. Decide from evidence: exit 0 plus `=== done ===` is sync success. Zero new chunks can
   mean the index is already current, so verify total documents/vectors and a real query.
   A non-zero exit or `=== FAILED ===` means stop and report with the log.
   `[qmd-embed] FAILED - qmd exited 0 but reported: N chunks failed` or
   `[qmd-verify] INCOMPLETE` means QMD stopped early; rerun only while the pending count
   in `cairn doctor` falls. If the only new line is
   `=== context-sync (...) skipped: another cairn sync is running ... ===`, your run
   exited 0 without doing work: judge the running sync by its own `=== done ===` or
   `=== FAILED ===`. Silence with download lines means keep reading; silence without
   them means report it as wedged.

Collect missing settings in ordinary conversation, one question at a time, unless this
client offers a tool for questions. Keep required answers pending; elapsed time is not an
answer or permission.

## Skills

Antigravity names a skill without the plugin name: `/setup`, `/cairn`, `/recall`,
`/search`, `/invoke-codex`, `/invoke-claude`, `/invoke-antigravity`, `/invoke-pi`,
`/invoke-model` and `/setup-endpoint`. Skill text that
says `/cairn:recall` or `$recall` means `/recall` here. Run setup only on explicit request
or explicit onboarding: it installs software and writes the crontab. Whether Antigravity
honours `disable-model-invocation` is not checked, so this sentence is the guard.

## Hooks, instructions and session IDs

Antigravity does not load `hooks/hooks.json` of this package: it reads plugin hooks only
from a `hooks.json` at the plugin root, and `agy plugin validate` says so. The session-end
export comes from `cairn hook install --harness antigravity`, which writes one named
`Stop` hook into `~/.gemini/config/hooks.json`. agy has no SessionEnd, so the hook fires
at the end of every turn; exporting an unchanged conversation again is a no-op.
`cairn hook status --harness antigravity` shows the registration.

There is no recall-first block for Antigravity: `cairn instructions` covers Claude Code
and Codex only. Do not write to a user instruction file by hand.

A session is an agy conversation, and its ID is the conversation ID
(`agy --conversation ID` resumes it). No current-conversation variable is verified for a
tool process, so take the ID from `cairn recall list today --source antigravity --json`
or ask. For operations, pass
it to `cairn antigravity note|close|log|decide|supersede|forget --session-id ID`.

## Peer runs and fan-out health

Run `cairn invoke <peer> … --json` with the shell tool and wait for it to exit; the last
stdout line is the JSON result. The engine cannot name an Antigravity caller on its own, so
pass `--parent antigravity:ID` with the ID of this conversation. If the tool returns first,
read the first stderr line for the thread id and poll `cairn invoke status <id>`, or run
`cairn invoke wait <id> --json` for one blocking call that prints the result line;
`cairn invoke tail <id> --no-follow` dumps the events so far. A peer needs its own login
and network: report a refused command, and do not start a nested `agy` inside a peer.

## Manifest and update

The manifest is root `plugin.json`; the installed copy is
`~/.gemini/config/plugins/cairn/plugin.json`. Check the installed package with
`cairn doctor --harness antigravity --plugin-manifest PATH`. Update with:

```sh
uv tool upgrade cairn
agy plugin install https://github.com/shavvimal/cairn
cairn hook install --harness antigravity
```

The install line replaces the installed copy. Start a new agy session afterwards. Remove
with `cairn hook uninstall --harness antigravity`, then `agy plugin uninstall cairn`.
`agy plugin install` refuses a folder that holds a link to a path outside it, such as the
`.venv` of a development checkout: install from the repository address, or from a copy
that `git archive` made.
