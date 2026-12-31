# Install, update and remove cairn

Requirements, the install lines for each host, updates, removal and a development checkout. This guide describes the current version. Start at the [README](../../README.md); the other guides are listed in the [documents index](../README.md).

## Requirements

- [QMD](https://github.com/tobi/qmd): `npm install -g @tobilu/qmd`
- [uv](https://docs.astral.sh/uv/) (for the `cairn` CLI)
- Optional: [ripgrep](https://github.com/BurntSushi/ripgrep) (`brew install ripgrep`) for exact-match and regex search in `/search` and `/recall`
- Optional: for `cairn invoke`, the CLI of each peer you call (`codex`, `claude`, `agy`, or [Pi](https://github.com/earendil-works/pi): `npm install -g @earendil-works/pi-coding-agent`). For a [model endpoint](invoke.md#model-endpoints-choose-the-harness-and-the-model-separately), a model server such as [Ollama](https://ollama.com) or llama.cpp
- Claude Code or Codex CLI (for the plugin + skills). See [acceptance evidence](../codex-acceptance.md) for tested clients and remaining desktop checks. The plugin also installs in Antigravity (`agy`): the install is checked, a live session is not yet ([record](../antigravity-acceptance.md)).

## Installation

Cairn ships one set of skills, host-specific lifecycle adapters, and a globally installed `cairn` CLI. This repo is **both** the marketplace and the plugin.

For Codex CLI (tested on 0.160.0; hook discovery also checked on 0.163.0; hook trust
written by `cairn hook install` verified on 0.165.0):

```sh
codex plugin marketplace add shavvimal/cairn --ref main
codex plugin add cairn@cairn
```

Restart Codex, select **cairn:setup** in `/skills` or the `$` picker, and explicitly run it.
The plugin's onboarding action points to this same setup skill. Setup is never implicitly
invoked. Setup runs `cairn hook install --harness codex`, which also writes the Codex
trust entry for Cairn's SessionEnd command on the Codex versions it was verified against
(0.165.x). On another Codex version, or with `--no-trust`, review/trust the command in
`/hooks` when prompted.

For Claude Code:

```text
/plugin marketplace add shavvimal/cairn   # add the marketplace
/plugin install cairn@cairn               # install skills + hook
/reload-plugins                           # load the freshly installed skills
/cairn:setup                              # install the CLI, write config, register cron
```

`/cairn:setup` installs the engine globally (`uv tool install git+https://github.com/shavvimal/cairn`), writes a per-user config, exports your sessions, **registers the QMD collections, runs the first embed**, and installs an hourly keyword sync and a nightly embed — then verifies a real query returns results. After it, the skills work out of the box; there are no manual `qmd` steps.

Collection registration is automatic and self-healing: every `cairn sync` idempotently runs `qmd collection add` for each enabled collection that has markdown on disk, so sources that produce data later (Cursor/Codex/Granola) register themselves on a subsequent sync — no manual step ever.

> [!NOTE]
> The first embed downloads ~2GB of models (embeddings + reranker + query
> expansion) and takes a few minutes — `/cairn:setup` waits for it. Every run
> after that is incremental — only new or changed documents need embedding.

For Antigravity (`agy`; install checked on 1.5.32):

```sh
agy plugin install https://github.com/shavvimal/cairn
```

Start a new session and run `/setup`: Antigravity names a skill without the plugin name.
Setup runs `cairn hook install --harness antigravity`, which registers agy's `Stop` hook,
because Antigravity does not load the hook file of the plugin. This is an install path, not
full host support yet: the engine does not detect a session that runs in Antigravity, there
is no recall-first block for it, and no skill has run in a live Antigravity session for the
[acceptance record](../antigravity-acceptance.md). Whether setup stays explicit-only
there is also not checked.

### Updating cairn

Run the [setup skill](../../skills/setup/SKILL.md) again and ask it to update Cairn:

- **Claude Code:** `/cairn:setup`
- **Codex:** select **cairn:setup** in `/skills` or the `$` picker and explicitly run it.
- **Antigravity:** `/setup`

Setup detects existing installations and follows its [update workflow](../../skills/setup/references/updating.md):
upgrade the engine and plugin, preserve your configuration, refresh hooks and any existing
cron entry, run incremental sync, and verify search. It also walks you through required
host restarts and hook trust checks.

For a manual Codex update from your terminal:

```sh
uv tool upgrade cairn
codex plugin marketplace upgrade cairn
codex plugin add cairn@cairn
cairn hook install --harness codex
```

Then restart Codex. On Codex 0.165.x the install refreshes the trust entry for the changed
command; on another version, review the changed hook in `/hooks`.

For a manual Antigravity update from your terminal:

```sh
uv tool upgrade cairn
agy plugin install https://github.com/shavvimal/cairn
cairn hook install --harness antigravity
```

The install line replaces the installed copy. Then start a new agy session.

For a manual Claude Code update, in a session:

```text
/plugin marketplace update cairn   # refresh the marketplace and update the plugins installed from it
```

Closing the panel runs `/reload-plugins` for you; if it warns about the prompt cache, run
`/reload-plugins --force`. Then upgrade the engine with `uv tool upgrade cairn` and run
`cairn hook install --harness claude`. `/plugin update cairn@cairn` on its own reinstalls
the version the marketplace last saw. The guided workflow also refreshes existing cron
entries and verifies incremental sync and search.

If you use the Rex add-on, run `cairn rex status` after an update. When it says `stale`,
run `cairn rex install`, then `rex config reload`.

If your installed setup skill still says “fresh setup only”, refresh the plugin using
the [Claude](../../references/harnesses/claude.md), [Codex](../../references/harnesses/codex.md) or
[Antigravity](../../references/harnesses/antigravity.md) instructions, then reload/restart the host to load the updated skill.

**Existing stores need no conversion or full re-index for 2.4.0.** Keep your Markdown
and QMD database. The setup skill explains optional historical metadata backfill and
its re-embedding cost; there is no separate “v2 store” to create.

### Disable or remove

Disable a source's automatic synchronization with `cairn config set codex.on_hook false`
(or `claude.on_hook false`); `enabled false` also prevents source export. Codex fallback
hooks additionally check that the plugin remains enabled and installed.

```sh
cairn hook uninstall --harness codex  # only Cairn's unchanged Codex handler and trust entry
cairn instructions remove --harness codex  # the recall-first block; records an opt-out
codex plugin remove cairn@cairn
codex plugin marketplace remove cairn
```

Claude removal uses `/plugin uninstall cairn@cairn`. Antigravity removal uses
`cairn hook uninstall --harness antigravity`, then `agy plugin uninstall cairn`. Shared exported data, annotations,
QMD collections, and the other host's launcher/configuration are preserved. To remove all
automatic maintenance intentionally, also run `cairn cron uninstall` and `cairn hook uninstall`.
For the Rex add-on, delete its two lines from `init.lua`, then run `cairn rex remove`.
Public-directory submission is deferred; this release is distributed through GitHub.

### Developing cairn

Clone the repo and `uv pip install -e .`. The editable install finds `cairn.config.json` at the repo root via the dev fallback, so live edits are picked up — no global install.

`agy plugin install` refuses a checkout that holds a `.venv`, because its interpreter link points outside the folder. To try the plugin in Antigravity from a branch, install a copy that `git archive` made: `git archive HEAD | tar -x -C "$DIR"`, then `agy plugin install "$DIR"`.

Retrieval quality has its own test: `tests/test_recall_qrels.py` runs fixed queries over an invented exported store and gates recall@5 and top-1 per query family. See [the recall qrels spec](../recall-qrels-spec.md), including how to add a query when a retrieval bug is fixed.
