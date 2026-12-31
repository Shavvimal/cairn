# Configuration and sync

The config file, collections, profiles, the hooks and schedules that keep the store fresh, and the limits for a large index. This guide describes the current version. Start at the [README](../../README.md); the other guides are listed in the [documents index](../README.md).

## Configuration

Config is data, not code. `cairn config init` writes `~/.config/cairn/config.json` (XDG) —
the single source of truth for every path and the project catalog. cairn resolves config in
order: `$CAIRN_CONFIG` → `$XDG_CONFIG_HOME/cairn/config.json` → repo root (dev fallback).

**Service docs** are the one collection configured by folder rather than an app store. Point
it at any docs directories you want mirrored and searched:

```bash
cairn config set service-docs.enabled true
cairn config add-service-doc api "~/Code/myapp/api/docs" -d "Backend API docs"
cairn config remove-service-doc api    # drop one later
```

Each collection carries a `sync` block — its on/off switch and policy:

<details><summary>Per-collection <code>sync</code> config</summary>

```json
"collections": {
  "claude-code-sessions": {
    "store": "~/.claude/projects",
    "sync": { "enabled": true, "since": "1d", "on_hook": true }
  },
  "codex-sessions": {
    "store": "~/.codex/sessions",
    "sync": { "enabled": false, "since": "1d" }
  }
}
```

</details>

- `enabled` — `cairn sync` runs only enabled sources. Disabled or absent sources are skipped without crashing the sync.
- `since` — export window (`today` | `yesterday` | `Nd` | `Nw` | `YYYY-MM-DD`, default `1d`).
- `on_hook` — explicit false opts a source out of its host's SessionEnd hook. Each host defaults to exporting its own session. Legacy `sync --hook` retains the Claude-default policy.

**Images.** The Claude export saves the images you paste into a prompt. Each one becomes a file in an `images/` folder beside the session document, named by its content hash, and the `[Image #N]` placeholder in the exported turn becomes a markdown image link to it. `"images"` on the `claude-code-sessions` collection sets the scope: `off`, `pasted` (the default) or `all`, which also saves the images inside tool results such as screenshots. QMD indexes markdown only, so the files are not searched; an agent that reads a session opens them through the link.

```bash
cairn config set claude.images all
cairn claude export --all    # add the images of older sessions whose transcripts still exist
```

To change later, edit `sync.enabled` per collection and re-run `cairn doctor` — no reinstall.

**Config profiles.** Besides the built-in `review`, `edit` and `full`, Claude and Codex take
named profiles under `invoke.<peer>.profiles`. Each one is a built-in `base` plus
`extra_args`, a native argv list emitted after the base's flags:

```json
"profiles": {
  "scheduled": { "base": "edit", "extra_args": ["--permission-mode", "dontAsk", "--allowedTools", "Read,Glob,Grep,Edit,Write", "--add-dir", "{{JOURNAL_DIR}}"] }
}
```

`--profile scheduled`, `invoke.claude.profile` and a routine's `profile` all accept the name.
A profile cannot drop its base's deny rules or switch to a looser permission mode, and flags
cairn sets itself (`--model`, `--resume`, `--output-format` and the like) are refused. It can
widen what its base approves without a prompt, which is the point: in Claude, deny beats
allow, so `--allowedTools "Bash(pnpm:*)"` plus `--disallowedTools "Bash(pnpm publish:*)"`
runs every pnpm script except publishing. Write a Bash rule as `Bash(cmd *)`, the form the
permission dialog writes; `Bash(cmd:*)` is an equivalent spelling of the trailing wildcard.
A path-scoped rule needs the `//` absolute form: `Edit(/{{JOURNAL_DIR}}/**)` renders to
`Edit(//...)`. `--settings`, `--mcp-config`, `--strict-mcp-config` and
`--permission-prompt-tool` need base `full`, because they can add allow rules, hooks or an
approval tool behind the base's back. Codex `extra_args` take only `--add-dir DIR` and
`-c KEY=VALUE` pairs.
`{{NAME}}` tokens are rendered only by `cairn routine run`; plain `cairn invoke` refuses a
profile that holds one. Set and remove profiles from the CLI:

```bash
cairn config set invoke.claude.profiles.scheduled '{"base": "edit", "extra_args": ["--permission-mode", "dontAsk"]}'
cairn config set invoke.claude.profiles.scheduled.extra_args '["--permission-mode", "dontAsk", "--add-dir", "{{JOURNAL_DIR}}"]'
cairn config unset invoke.claude.profiles.scheduled
```

`config set` also takes `routines.<name>` (a JSON object), `routines.<name>.<field>` and
`routines.<name>.outputs.<key>`; argv fields take only JSON arrays. `config unset` removes a
routine, an optional routine field, an output or a profile, and re-validates the file.

**Model endpoints.** `invoke.endpoints.<name>` holds one model server that a peer can run on
with `--endpoint <name>`. The keys and the commands are under
[Model endpoints](invoke.md#model-endpoints-choose-the-harness-and-the-model-separately).

**Owner labels.** `cairn invoke <peer> --owner LABEL` records who started a round, separate
from the calling session: the thread, each round, the result line, the exchange document and
the peer session's front matter carry `owner: LABEL`. A routine passes `routine:<name>`. On
resume the recorded owner stays, and a different `--owner` is refused.

**Journal.** The `journal` collection (`"journal": { "sync": { "enabled": true } }`) is
store-less: nothing is exported into it, and `cairn sync` registers `<data_root>/journal` in
QMD once a routine has written markdown there.

## Keeping it fresh

`cairn sync` is a single orchestration command; each collection runs as its own subprocess, so one failing source never blocks the others. Two triggers keep context current:

- **SessionEnd hook** — queues the originating Claude or Codex session and starts a detached worker. Export, collection registration and `qmd update` run after the callback returns. Embeddings stay out of this path. Antigravity has no SessionEnd; its `Stop` hook (end of every turn) does the same through `cairn hook handle --harness antigravity`, which always answers `{}` so it never blocks agy.
- **Hourly light sync** (`cairn cron install`) — retries failed work, exports every enabled source and runs `qmd update`, so keyword search is at most an hour behind. It does not embed.
- **Nightly embed** (`cairn cron install`, 03:00 local by default) — embeds what the day added, for up to three QMD embed sessions while the pending count falls. On a laptop it waits for mains power by default (`cron.embed_on_battery`): a deferred night runs at the next hourly sync on AC power. Both jobs run at background priority: LaunchAgents with `ProcessType Background` and `LowPriorityIO` on macOS (launchd also runs a job missed during sleep on wake), crontab lines under `nice` and `ionice` elsewhere. Set `cron.embed` to `hourly` for the old behaviour, or `off` to embed only by hand.

Configure with `cairn hook install --harness claude|codex|antigravity`. The Antigravity
installer writes one named hook (`cairn`) into the global `~/.gemini/config/hooks.json`,
shared by the agy CLI, the IDE and the Antigravity 2.0 app; `--grant-commands` also writes
the allow rules (read-only and test shell commands) and deny rules (cloud, database, network,
interpreters, history-moving git, dotenv files, the SSH directory) a headless run needs into agy's
`settings.json`, printing every rule it adds. The Codex installer inspects
actual hook discovery. Codex 0.160.0/0.163.0 currently expose portable skills/onboarding
but omit portable hooks; Cairn installs a narrowly owned user hook as a fallback. If a
client discovers the bundled hook, setup removes the fallback instead. Unrelated host
hooks are preserved. On the Codex versions where cairn verified Codex's trust-hash format
(0.165.x), the installer also writes the `[hooks.state."<key>"]` trust table for its own
SessionEnd group in `$CODEX_HOME/config.toml`, keeps a byte backup in
`config.toml.cairn-bak`, and records a sha256 per entry in
`$CODEX_HOME/cairn-hook-receipt.json`. `--dry-run` prints every planned write and cairn
writes nothing (Codex's own `hooks/list` answer can still create Codex state files);
`--no-trust` leaves trust to you. On another Codex version cairn writes no trust:
review/trust the hook in `/hooks`. `cairn hook uninstall --harness codex` removes only the
entries whose sha256 still matches the receipt.

The environment that cron, the hook launcher, the Codex and Antigravity hook registrations
and a routine's launchd job record pins `CAIRN_CONFIG`, `PATH`, the XDG and QMD paths. It
no longer pins `CLAUDE_CONFIG_DIR` or `CODEX_HOME` unless the host shell set them. With
`CLAUDE_CONFIG_DIR` exported, headless `claude -p` looks for its account file at
`<CLAUDE_CONFIG_DIR>/.claude.json` instead of `~/.claude.json` and reports `Not logged in`.
An existing install keeps the old values until `cairn hook install` and `cairn cron install`
run again. Upgrading from 2.20 or earlier: run `cairn cron install` once to replace the
hourly embedding entry; until then `cairn doctor` warns `SYNC_SCHEDULE_LEGACY`.

Codex SessionEnd occurs on normal shutdown, archive/delete of an open conversation, or
its idle-session timeout; switching tabs does not immediately end the session. Check
`cairn hook status --harness codex` for actual registration/trust and separate queue
completion. A completed request plus a query returning the session verifies indexing.
Failed requests get at most three attempts across hook workers and cron. After that,
`cairn hook status` reports `exhausted` with the error, retained for seven days.
After fixing the cause, run `cairn hook retry SOURCE:FULL_SESSION_ID` to start a fresh
attempt budget. A new SessionEnd event also creates a fresh request. A failed spawn returns an
error even though the request was saved. This POSIX worker uses flock and detached sessions;
no new Windows support is claimed.

```bash
cairn sync --hook      # fast: claude-sessions only + qmd update
cairn sync --light     # hourly: all exports + qmd update, no embed
cairn sync --nightly   # nightly: --light, then embed under the power policy
cairn sync --cron      # full: all exports + qmd update + one qmd embed
cairn embed --until-complete   # embed sessions now, while the pending count falls
cairn cron status      # the installed jobs, the last embed and any owed embed
```

One `cairn sync` runs per data root at a time. A second one (an hourly cron run that
overlaps a manual run, say) records its mode under `<data_root>/sync-requests/`, logs one
`skipped: another cairn sync is running` line and exits 0. Before the running sync exits,
it runs once the stages the skipped request needs that it did not run itself (for example
the embed a `--cron` request needs after a legacy `--hook` run). A step that times out takes its whole process group with it, so a `qmd` wrapper's
Node child cannot keep running outside the index lock. When a run fails, the log names the
failed steps on a `failed steps:` line just before `=== FAILED ===`.

QMD exits 0 even when embedding chunks fail. Full sync reads the whole `qmd embed` output
and fails on reported chunk failures, then logs a `[qmd-verify]` line with the index-wide
documents, vectors and pending documents from `qmd status`. Pending documents left after
the embed fail the run as `INCOMPLETE` (`failed steps: qmd-verify (incomplete)`), which is
unfinished work, not corruption. The embed step logs `exited 0`; `[qmd-verify]` gives the
verdict. QMD 1.1.5 and 2.5.3 cap one embed session at 30 minutes, so a large backlog takes
several sessions: the nightly embed runs up to `cron.embed_max_sessions` (default 3) while
the pending count falls, and `cairn embed --until-complete` drains the rest at once.
Completed documents keep their vectors, but QMD 2.5.3 removes the vectors of
a partly embedded document, so that document restarts on the next run. Check progress with
the pending count in `cairn doctor`: if it does not fall across runs, a document may never
fit in one session, so investigate instead of retrying. BM25 keyword search works as soon as a session is exported and `qmd update`
runs (the SessionEnd hook and the hourly light sync do both); semantic and deep search see it after the next nightly embed.

### Large indexes

Three `index.*` keys bound QMD's index commands (`cairn config set index.KEY VALUE`):

| Key | Default | What it bounds |
|---|---|---|
| `index.update_timeout_s` | 120 | one `qmd update` in a sync, the hook worker and an invoke publish |
| `index.collection_timeout_s` | 300 | one `qmd collection add`, which scans the whole directory the first time |
| `index.analyze` | `true` | `cairn sync` runs SQLite `ANALYZE` on the QMD index before `qmd update` |

QMD 2.9.0 removes orphaned vectors at the end of every `qmd update`, and it never runs
`ANALYZE`. Without planner statistics that step took 183 s on an index with 1.46 million
vectors and 17,000 documents, and 1.9 s on the same index with them (one machine, QMD
2.9.0, macOS arm64). So `cairn sync` refreshes the statistics itself: on the first sync, and
again when the index file changed size by more than a fifth. It logs `[qmd-analyze] ok`
when it ran and `[qmd-analyze] skipped - REASON` when SQLite refused (the update still
runs). `ANALYZE` writes statistics only; cairn names no QMD table and changes no QMD row.
Set `index.analyze` to `false` to turn it off. A failed `qmd-update` step logs the active
limit and points to `cairn errors QMD_UPDATE_SLOW`.

A first `qmd collection add` that still passes its limit is not lost: QMD keeps the files
it scanned, and the next sync continues.
