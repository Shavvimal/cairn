<p align="center">
  <img src="docs/images/hero.gif" width="900" alt="A cairn in ASCII characters: six stones stacked one at a time, the top one cyan, beside the name cairn.">
</p>

<h1 align="center">One memory. Any harness. Any model.</h1>

<p align="center">The local interop layer for AI coding agents.</p>

<p align="center">
  <a href="https://github.com/Shavvimal/cairn/actions/workflows/ci.yml"><img src="https://github.com/Shavvimal/cairn/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/Shavvimal/cairn/releases"><img src="https://img.shields.io/github/v/release/Shavvimal/cairn" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="License: MIT"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11%2B-blue.svg" alt="Python 3.11+"></a>
</p>

**cairn makes your coding agents interchangeable.** It keeps one searchable memory of every
session you run in Claude Code, Codex, Antigravity and Cursor, lets one agent call another,
and runs each harness on the model you choose, open-weight models included. Your context is
plain markdown on your own disk, so a change of harness or model costs one flag, not your
history.

```text
/plugin marketplace add shavvimal/cairn
/plugin install cairn@cairn
/reload-plugins
/cairn:setup
```

Those four lines install cairn in Claude Code. For Codex, Antigravity or the CLI alone, see
[Installation](#installation).

> **cairn** *(n.)*, from Scottish Gaelic *càrn*, "a heap of stones". Stones stacked one at a
> time to mark a trail, so that the next traveller, or you on the way back, does not lose
> the path.

## TL;DR

### The problem

You use more than one coding agent, and each one is an island.

- **Your history is split.** Each harness keeps its transcripts in its own format, in its
  own folder. Codex cannot read what Claude Code did yesterday, and neither knows what you
  said in a meeting.
- **The model is tied to the harness.** You like the Claude Code harness but want to try an
  open-weight model in it. You like Codex but want a review from a model of another
  provider. Each pair needs its own set of environment variables and flags.
- **A second opinion is copy and paste.** You carry a diff from one terminal to another by
  hand, and nothing records the exchange.
- **A switch costs you everything.** A new harness or a new model starts with no memory of
  your project, so you stay where you are.

### The solution

cairn sits beside the harnesses, not inside one of them. It does three jobs.

1. **Memory.** It exports every session, meeting and doc to markdown, indexes the markdown
   on the device, and gives each harness the same `/recall` and `/search`.
2. **Switchboard.** `cairn invoke` runs one harness from another as a peer, on its own
   service or on a model server that you name. Each exchange goes into the memory.
3. **Routines.** The same peer run on a daily schedule, with a command that decides whether
   the day is done.

### Why cairn?

| You want to | cairn gives you | Example |
| --- | --- | --- |
| Continue where another agent stopped | One memory across Claude Code, Codex, Antigravity, Cursor and Granola meetings | `/recall yesterday` |
| Find the exact error from three weeks ago | Exact and regex search over every session | `/search ECONNRESET --exact` |
| Get a second opinion from another model | A peer run with a thread id that you can resume days later | `cairn invoke codex --prompt-file brief.md --profile review` |
| Run an open-weight model in the harness you like | A model endpoint, chosen per run | `cairn invoke claude --endpoint ollama --model kimi --prompt "…"` |
| See which harness runs on which model server | One table, checked against the live servers | `cairn invoke matrix` |
| Keep a decision past the session that made it | Decision rows with a review date | `cairn recall decisions --overdue` |
| Trust a summary that an agent wrote | A daily digest in which each line cites its source frame, and a checker for the citations | `cairn recall verify journal.md --digest DIR` |
| Run an agent every morning | A scheduled peer run with a validation gate | `cairn routine install example-daily` |
| Keep each agent away from your SSH keys and dotenv files | Deny rules in the settings of each peer's own CLI, written once per machine | `cairn invoke deny-secrets` |
| Own your data | Plain markdown files that `grep` and `git` can read | `cairn config show` |

## Quick example

Ten commands show the core workflow. Each one is real, and you can copy it.

```bash
cairn doctor                                    # check the install, the index and the sync schedule
cairn recall list yesterday --all-projects      # every session of yesterday, from every harness
cairn recall search "webhook retries" --deep    # keyword search, plus one hybrid (vector) search
cairn codex decide "Use one PR per layer" --kind decision --revisit-by 2027-03-01

cairn invoke discover http://localhost:11434 --name ollama   # what a model server offers, and the lines that add it
cairn invoke matrix                             # each harness on each model endpoint
cairn invoke codex --prompt-file brief.md --profile review --json   # Codex reviews, read-only
cairn invoke claude --endpoint ollama --model kimi --prompt "Review the diff against main."
cairn invoke status THREAD_ID                   # health, progress and the answer so far
cairn resume codex:FULL_ID                      # the native command that opens a session again
```

`cairn invoke matrix` on a machine with one Ollama endpoint prints this:

```text
HARNESS      CLI    ollama
codex        found  ready (openai-responses)
claude       found  ready (anthropic-messages)
antigravity  found  refused
pi           found  ready (openai-chat)
endpoint ollama: answers; model kimi
```

In a session you do not type these commands. You say what you want, and a skill runs them:

```text
/recall yesterday                    # where was I?
/search ECONNRESET --exact           # find the literal string
ask codex to review this diff        # the invoke-codex skill runs the peer and reads the verdict
use kimi to review this plan         # the invoke-model skill picks the endpoint and a harness
```

## How it fits together

### Memory: one store for every session

<p align="center">
  <img src="docs/images/memory.svg" width="900" alt="Seven sources (Claude Code, Codex, Antigravity, Cursor, Granola, service docs and notes) flow into one markdown store on your disk. A hook exports the first three when a session ends, and an hourly sync covers all seven. The store keeps one document per session, with provenance, notes and decisions, and a folder for subagents, peer rounds and images. A QMD index on the device gets keywords after each export and vectors each night. Claude Code, Codex or any shell reads the files by date, exact text, digest and decisions, and searches the index by topic. Below: the parser-drift guard, the gap check, cairn recall gaps and cairn doctor.">
</p>

A session-end hook exports each session a moment after it ends, and an hourly job catches
the rest. Keyword search sees a session as soon as it is exported. Vector search sees it
after the nightly embed. [QMD](https://github.com/tobi/qmd) does the indexing on the
device: BM25, vector embeddings and a reranker.

| Collection | Source |
| --- | --- |
| `claude-code-sessions` | Claude Code transcripts, subagent transcripts, peer exchanges |
| `codex-sessions` | Codex rollouts, subagent rollouts, peer exchanges |
| `antigravity-sessions` | Antigravity (`agy`) conversations and subagent conversations |
| `cursor-sessions` | Cursor's SQLite databases |
| `granola-sessions` | Granola meeting transcripts and summaries |
| `service-docs` | Markdown docs mirrored from your repos |
| `notes` | A local notes directory |
| `journal`, `decisions` | What routines and the memory import write |

The store holds more than transcripts. A session document carries your notes, a
`## Decisions` table with review dates, links to the subagents and peers it started, and
a `provenance` key that says whether a person or an agent wrote the prompts. Details:
[the recall guide](docs/guides/recall.md).

### Switchboard: the harness and the model are two choices

<p align="center">
  <img src="docs/images/switchboard.svg" width="900" alt="A Claude Code session, a Codex session, any shell or a routine calls cairn invoke, which checks the wire API, asks if the server answers, starts the peer and records the round. The harness claude drives anthropic-messages, codex drives openai-responses, and pi drives both and openai-chat. The highlighted route, claude over anthropic-messages to ollama, is ready. Antigravity runs on its own service only. Below: the four matrix states (ready, blocked, refused, unchecked), the thread commands, the permission profiles, the keys of an endpoint entry and the record of each round.">
</p>

This half was built for work with open-weight models on your own hardware, inside the
coding agents that you already use. The fastest way to run a model changes often, and it
differs from one machine to the next. So a model server is one entry in the config: you
change the server and keep the agent, its threads and the memory.

A harness is the agent program: Claude Code, Codex, Pi, Antigravity. A model endpoint is the
server that runs the model: the harness's own service, a local Ollama or llama.cpp server,
or a hosted provider. cairn keeps the two apart. An endpoint is one config entry that lists
the wire APIs its server speaks. Each harness lists the wire APIs its CLI drives. cairn
joins the two and refuses a pair that shares none, before anything starts.

| Harness | Wire APIs its CLI drives | On another endpoint |
| --- | --- | --- |
| Claude Code | `anthropic-messages` | yes |
| Codex | `openai-responses` | yes |
| Pi | `openai-chat`, `openai-responses`, `anthropic-messages` | yes |
| Antigravity | none | no: `agy` has no setting for another model server |

`cairn invoke matrix --tui` shows every pair on a real machine: four harnesses, three
endpoints, nine pairs ready and three refused.

<p align="center">
  <img src="docs/images/matrix-tui-live.png" width="860" alt="The terminal UI of cairn invoke matrix. A table lists the harnesses codex, claude, antigravity and pi against the endpoints muse, ollama and ollama-local. Nine pairs are ready and the three antigravity pairs are refused. Below the table, the selected pair, codex on muse, is drawn as two cards joined by the wire API openai-responses, with the command that runs it: cairn invoke codex --endpoint muse --prompt TEXT.">
</p>

A peer run is one thread. You can read its progress while it runs, wait for it, cancel it
and resume it days later. cairn records the prompt, the progress, the answer and the exact
permission flags of each round:

```mermaid
sequenceDiagram
    participant You
    participant Host as Claude Code (host)
    participant cairn
    participant Peer as Codex (peer)
    participant Store as Markdown store
    You->>Host: ask codex to review this diff
    Host->>cairn: cairn invoke codex --profile review
    cairn->>Peer: one headless round, read-only
    Peer-->>cairn: findings and a VERDICT line
    cairn->>Store: exchange document, both sessions linked
    cairn-->>Host: result line with the thread id
    Host-->>You: accepted, dismissed, unresolved
    Note over Store: next week, /recall finds the exchange in Claude Code or Codex
```

Details: [the invoke guide](docs/guides/invoke.md).

### Routines: the same run, every day

<p align="center">
  <img src="docs/images/routines.svg" width="900" alt="Once a day launchd starts a routine on macOS. For each due UTC day it refreshes the session exports, runs prepare, runs the peer and runs validate. Validate exit 0 marks the day done. Exit 3 from prepare or validate marks it empty. Any other result fails the day, and the next run tries it again, up to 3 counted attempts. Missed days are picked up, and 3 failed runs in a row pause the routine.">
</p>

A routine is a named job in the config. Once a day it refreshes the session exports, runs
a `prepare` command, runs a peer with your prompt file, and then runs your `validate`
command. The day is done only when `validate` exits 0. A failed day is tried again on the
next run, and three failed runs in a row pause the routine. The example in the config
template writes a daily journal from the digest and fails the day when a citation does not
match its frame.

```bash
cairn routine run example-daily --dry-run   # print what each due day would run
cairn routine install example-daily         # add the launchd job (macOS)
cairn routine status example-daily          # state, stamps and the last run
```

Details: [the routines guide](docs/guides/routines.md).

## Design principles

1. **Your context is yours.** The store is markdown on your disk and the index runs on the
   device. No cairn server exists. `rg` over the folder finds what the index finds.
2. **The harness and the model are separate choices.** A new model server is one config
   entry. A new harness is one registry row and one adapter. Neither needs a change to the
   other.
3. **Config is data.** One JSON file holds each path, source switch, profile, endpoint and
   routine. `cairn config set` changes it and checks it.
4. **A failure says so.** An export that renders no messages is refused as parser drift and
   the last good document stays. An embed that exits 0 with failed chunks fails the run. An
   empty recall on a store with gaps reports `degraded-miss`, not "nothing happened". Each
   failure has a code, and `cairn errors CODE` gives the next step.
5. **A small engine.** The runtime is the Python standard library with no dependency. The
   docs say what a live run checked and what no run checked yet.

## How cairn compares

cairn overlaps with three kinds of tool. It does not replace all of them.

| | cairn | What a harness has built in | A memory plugin for one harness | A model gateway or proxy |
| --- | --- | --- | --- | --- |
| Reads the sessions of several harnesses | Yes: five session sources, and docs | Its own sessions only | Usually one harness | No |
| Storage | Markdown files and a local index | The vendor's transcript format | Often a database of summaries | None |
| Search without the tool | Yes: `rg` over the files | No | Depends on the store | Not applicable |
| One agent calls another, with a record | Yes: a thread you can resume, and an exchange document | Subagents of its own kind | No | No |
| A harness on another model server | Yes, per run: `--endpoint NAME` | Environment variables, set by hand | No | Yes, for all traffic |
| Translates between wire APIs | No: the harness and the server must share one | No | No | Yes |
| Scheduled runs with a pass or fail gate | Yes (macOS) | Some, in the vendor's cloud | No | No |
| Sync between machines or a team | No | Some | Some | Not applicable |

Use a gateway such as LiteLLM or OpenRouter when you need API translation, routing rules or
spend limits for all traffic. A gateway that speaks one of the three wire APIs can be a
cairn endpoint, but no such run is on record. Use a hosted memory
product when a team must share one memory. Use cairn when one person works with several
harnesses and models on one machine and wants one memory under them.

## Installation

**Requirements.** [uv](https://docs.astral.sh/uv/) for the `cairn` CLI, and
[QMD](https://github.com/tobi/qmd) for the index (`npm install -g @tobilu/qmd`). Optional:
[ripgrep](https://github.com/BurntSushi/ripgrep) for exact search, the CLI of each peer you
call (`codex`, `claude`, `agy`, `pi`), a model server such as
[Ollama](https://ollama.com) for an endpoint, and Node.js 24 or later for the matrix
terminal UI. The setup skill checks them and offers to install what is missing.

**Claude Code**

```text
/plugin marketplace add shavvimal/cairn
/plugin install cairn@cairn
/reload-plugins
/cairn:setup
```

**Codex**

```sh
codex plugin marketplace add shavvimal/cairn --ref main
codex plugin add cairn@cairn
```

Restart Codex, select **cairn:setup** in `/skills` or the `$` picker, and run it.

**Antigravity** (`agy`)

```sh
agy plugin install https://github.com/shavvimal/cairn
```

Start a new session and run `/setup`. The install is checked. A live session in
Antigravity is not checked yet ([record](docs/antigravity-acceptance.md)).

**The CLI alone**, with no plugin

```sh
uv tool install "git+https://github.com/shavvimal/cairn"
cairn config init
cairn sync --cron
cairn hook install --harness claude
cairn cron install
cairn doctor --strict-index
```

**From source**

```sh
git clone https://github.com/shavvimal/cairn
cd cairn
make install
```

> [!NOTE]
> The first embed downloads about 2 GB of models (embeddings, reranker, query expansion)
> and takes a few minutes. Each later run embeds only new or changed documents.

Updates, removal, hook trust in Codex and the development checkout:
[the install guide](docs/guides/install.md).

## Quick start

1. Install the plugin and run the setup skill. It installs the engine, writes the config,
   exports your sessions, builds the index, installs the hook and the two scheduled jobs,
   and checks that a real query returns results.
2. Work as usual. Each session is exported when it ends.
3. In a new session, type `/recall yesterday` or `/recall <topic>`.
4. Ask for a second opinion: "ask codex to review this diff".
5. Add a model server: run the `/setup-endpoint` skill, or
   `cairn invoke discover http://localhost:11434 --name ollama`. Then `cairn invoke matrix`
   shows what runs on it.

## Commands

`cairn help` prints the full list. Each group has a guide with every flag.

| Group | What it does | Example | Guide |
| --- | --- | --- | --- |
| `cairn <source> export` | Export one source to markdown | `cairn claude export --since 7d` | [recall](docs/guides/recall.md) |
| `cairn <source> note`, `decide`, `forget` | Annotate a session: notes, decision rows, withdrawals | `cairn codex note "got it working"` | [recall](docs/guides/recall.md) |
| `cairn recall list` | Sessions in a date window | `cairn recall list "last week" --json` | [recall](docs/guides/recall.md) |
| `cairn recall search` | Keyword search, with one hybrid search on demand | `cairn recall search "pricing idea" --deep` | [recall](docs/guides/recall.md) |
| `cairn recall digest`, `frame`, `verify` | One day condensed, each frame citable, each citation checked | `cairn recall digest yesterday --all-projects --json` | [recall](docs/guides/recall.md) |
| `cairn recall gaps` | What recall cannot see now | `cairn recall gaps --json` | [recall](docs/guides/recall.md) |
| `cairn resume` | The native resume command for a session | `cairn resume codex:FULL_ID` | [recall](docs/guides/recall.md) |
| `cairn invoke <peer>` | Run Codex, Claude Code, Antigravity or Pi as a peer | `cairn invoke pi --prompt "…"` | [invoke](docs/guides/invoke.md) |
| `cairn invoke status`, `tail`, `wait`, `cancel` | Follow or stop a running round | `cairn invoke wait THREAD_ID --json` | [invoke](docs/guides/invoke.md) |
| `cairn invoke endpoints`, `matrix`, `discover` | Model endpoints and what runs on each | `cairn invoke matrix --tui` | [invoke](docs/guides/invoke.md) |
| `cairn invoke deny-secrets` | Deny `~/.ssh` and dotenv files in each peer's own settings | `cairn invoke deny-secrets --dry-run` | [invoke](docs/guides/invoke.md) |
| `cairn agents` | Peer runs and subagents of a session, with health | `cairn agents list` | [invoke](docs/guides/invoke.md) |
| `cairn routine` | Scheduled peer runs | `cairn routine status example-daily` | [routines](docs/guides/routines.md) |
| `cairn sync`, `embed`, `cron`, `hook` | Keep the store and the index fresh | `cairn sync --light` | [configuration](docs/guides/configuration.md) |
| `cairn config` | Read and change the config | `cairn config set codex.on_hook false` | [configuration](docs/guides/configuration.md) |
| `cairn instructions` | The recall-first block in `CLAUDE.md` or `AGENTS.md` | `cairn instructions install --harness claude` | [recall](docs/guides/recall.md) |
| `cairn rex` | A resume key for the Rex terminal multiplexer | `cairn rex install` | [rex](docs/guides/rex.md) |
| `cairn doctor`, `cairn errors` | Check the install, and explain a failure code | `cairn errors QMD_MISSING` | [error codes](docs/error-codes.md) |

The skills that a session uses: `/recall`, `/search`, `/cairn`, `/invoke-codex`,
`/invoke-claude`, `/invoke-antigravity`, `/invoke-pi`, `/invoke-model`,
`/setup-endpoint` and `/setup`.

## Configuration

`cairn config init` writes `~/.config/cairn/config.json`. cairn reads `$CAIRN_CONFIG` first,
then `$XDG_CONFIG_HOME/cairn/config.json`. The file holds the data root, one block per
collection, the invoke defaults, the model endpoints and the routines.
[`cairn.config.example.json`](cairn.config.example.json) documents each key.

```bash
cairn config show                                  # the resolved config and the enabled sources
cairn config set codex.on_hook false               # stop the export at the end of a Codex session
cairn config add-service-doc api "~/Code/myapp/api/docs" -d "Backend API docs"
cairn config set invoke.endpoints.ollama '{"apis": {"anthropic-messages": "http://localhost:11434", "openai-responses": "http://localhost:11434/v1", "openai-chat": "http://localhost:11434/v1"}}'
```

A key for a hosted endpoint stays in an environment variable. The config holds the name of
the variable, never the key. Details: [the configuration guide](docs/guides/configuration.md).

## Architecture

<!-- cairn-cli: skip -->
```text
 Claude Code   Codex   Antigravity   Cursor   Granola   your docs
      |          |          |           |        |          |
      +----------+----------+-----+-----+--------+----------+
                                  |   source adapters: one per source, read-only
                                  v
                    +---------------------------+
                    |  markdown store (.context) |<--- notes, decisions, journal
                    +-------------+-------------+
                                  |   cairn sync: hook, hourly, nightly embed
                                  v
                    +---------------------------+
                    |  QMD index (BM25 + vectors) |
                    +-------------+-------------+
                                  |
              /recall  /search  cairn recall ...   <--- any harness, any shell
                                  ^
                                  |   exchange documents, peer sessions
                    +-------------+-------------+
                    |        cairn invoke        |---> harness adapters: codex, claude, antigravity, pi
                    +-------------+-------------+---> model endpoints: own service, Ollama, llama.cpp, hosted
                                  ^
                                  |
                           cairn routine (launchd, daily)
```

```text
src/cairn/                 the engine: config, schema, renderer, CLI, sync
src/cairn/sources/         source adapters, one per transcript format
src/cairn/harnesses/       harness adapters, one per peer CLI of cairn invoke
src/cairn/endpoints.py     model endpoints: joins the harness table and the endpoint table
src/cairn/matrix_tui/      the terminal UI of cairn invoke matrix (TypeScript)
src/cairn/multiplexers/    where a session ran: the Rex adapter
skills/                    the plugin skills (recall, search, invoke-*, setup, setup-endpoint, cairn)
hooks/                     session-end hooks for Claude Code, Codex and Antigravity
references/                the shared skill contract and the peer review doctrine
docs/                      guides, specs, post-mortems and acceptance records (index: docs/README.md)
tests/                     a standard-library unittest suite
```

A new source is one adapter and one registry row. A new harness is the same. Source parsing
does not depend on harness execution. Each design decision has a dated document in
[docs/](docs/README.md), with what was rejected and why.

## Troubleshooting

`cairn doctor` is the first step for each problem. A failure names a code, and
`cairn errors CODE` prints its meaning, the next step and a command that verifies the fix.
The full list is in [docs/error-codes.md](docs/error-codes.md).

| Symptom | Cause | Fix |
| --- | --- | --- |
| `[QMD_MISSING]` in `cairn doctor` | The configured `qmd_binary` is not on PATH and is not a file | Install QMD, or run `cairn config set qmd_binary /usr/local/bin/qmd` with the real path. Then run `cairn doctor`. |
| Recall finds nothing for work that you know happened | An export or the index is behind, or a source is disabled | `cairn recall gaps` names each gap and its fix. `cairn sync --light` exports and indexes now. |
| Keyword search works, but a search by meaning misses new sessions (`[QMD_INDEX_INCOMPLETE]`) | Documents wait for the nightly embed | `cairn embed --until-complete`, then `cairn doctor --strict-index`. |
| Codex sessions do not appear (`[HOOK_NOT_TRUSTED]`) | Codex did not confirm that it trusts the hook | Review the hook in `/hooks` in Codex, then run `cairn hook status --harness codex`. |
| `Error: parser drift: ...` from an export | The harness changed its transcript format | cairn kept the last good document. Update cairn, then run `cairn doctor`. If it stays, report the format change. |
| `[INVOKE_ENDPOINT_UNREACHABLE]` from `cairn invoke` | No server answers at the address of the endpoint | Start the server or open the tunnel, then run `cairn invoke matrix` to check each pair. |

## Limitations

- **Recall shares context by search.** It does not move a live session from one harness to
  another. `cairn resume` opens a session again in the harness that ran it.
- **cairn does not translate between wire APIs.** A harness runs on an endpoint only when
  the two share an API. Antigravity runs on its own service only.
- **An open-weight model in a harness is only as good as the model.** The harness's prompts
  and tools were made for its own models. cairn checks that the context window fits and
  reports the pair as blocked when it does not. It cannot check the quality of the answers.
- **Endpoint evidence is narrow.** Live runs exist for Ollama, with a cloud model and with
  a local model, on Claude Code, Codex and Pi. A llama.cpp server and a server that needs a
  key take the same kind of entry, but no live run is on record
  ([evidence](docs/model-endpoints-spec.md)).
- **Not every source is a host.** Claude Code and Codex are full hosts: plugin, skills and
  hook. The plugin installs in Antigravity, but no live session is on record there. Cursor
  and Granola are sources only. Pi is a peer only.
- **macOS first.** Development and the live checks run on macOS. On Linux the sync jobs use
  crontab, and that path has no live record. Routines schedule with launchd only. Windows
  is not supported.
- **The secret rules differ in strength.** `cairn invoke deny-secrets` gives Codex a sandbox
  profile. For Claude Code and `agy` it writes tool-permission rules, and a shell command
  that the CLI may run can still read the files. For Pi it is a best-effort gate.
- **One person, one machine.** No sync between machines, no team memory, no server.
- **Forget does not erase.** `forget` withdraws a decision row from recall. The text stays
  in the session document until you edit the file.
- **The first embed is heavy.** About 2 GB of models, and a few minutes. Vector search sees
  a new session after the nightly embed, not at once.

## FAQ

**Does anything leave my machine?**
cairn sends your context nowhere. The store, the index and the search models are local.
Three things do use the network, as they do without cairn: a peer talks to its own service,
a hosted endpoint gets the prompt of a round that you send to it, and the Granola export
reads your meetings from Granola's API.

**Do I need each harness?**
No. One harness is enough for the memory. Each source has an `enabled` switch, and a
missing CLI shows as `blocked` in the matrix and stops nothing else.

**Can my interactive Claude Code session run on a local model?**
Not through cairn. An endpoint applies to a peer run: `cairn invoke claude --endpoint ollama`.
cairn starts the harness with the server address for that round and writes nothing to the
config of Claude Code, Codex or Pi, so your own session stays on its service.

**Is cairn a model proxy?**
No. No proxy process runs, and no request passes through cairn. cairn starts the harness
with the right address, key variable and model for one round, then records the result.

**How fresh is recall?**
A session is exported a moment after it ends, and the hourly job catches what the hook
missed. Keyword and exact search see it then. Vector search sees it after the nightly
embed. `cairn recall gaps` says what recall cannot see now.

**Why markdown and not a database?**
You can read it, `grep` it, put it in git and move it to another tool. If QMD or cairn
stops, the files stay useful. The index and each cache can be built again from the files.

**How do I remove it?**
`cairn hook uninstall` and `cairn cron uninstall` remove the automation, and the plugin
manager of the host removes the plugin. Your exported data stays. The lines for each host
are in [the install guide](docs/guides/install.md#disable-or-remove).

**Where does the idea come from?**
[I Open-Sourced My Coding Agents' Memory](https://shav.dev/blog/i-open-sourced-my-coding-agents-memory)
tells why cairn exists and what three months of broken tools did to its design.

## Contributing

Contributions are welcome, from a typo fix to a new source adapter. Read
[CONTRIBUTING.md](CONTRIBUTING.md) first: one logical change per pull request,
`make check` before a push, and a new test comes with evidence that it fails without its
fix. Security reports: [SECURITY.md](SECURITY.md).

## License

[MIT](LICENSE)
