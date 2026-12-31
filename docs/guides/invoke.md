# Peer agents, model endpoints and the matrix

`cairn invoke` runs another agent as a peer, on its own service or on a model endpoint, and `cairn invoke matrix` shows what runs where. This guide describes the current version. Start at the [README](../../README.md); the other guides are listed in the [documents index](../README.md).

## `/invoke-codex`, `/invoke-claude`, `/invoke-antigravity`, `/invoke-pi`, `/invoke-model` and `/setup-endpoint` — ask another agent

Run another agent headlessly from either host, for an adversarial review, a plan review or
an independent pass, and keep the whole exchange searchable:

```bash
cairn invoke codex --json --prompt-file brief.md --effort high   # background it; --json gives one result line
cairn invoke status <thread-id>                             # health line, progress, answer so far
cairn invoke tail <thread-id>                               # one line per tool call, until the final event
cairn invoke wait <thread-id> --json                        # block until the round exits; its result line
cairn invoke codex --resume <thread-id> --prompt "…"         # continue the same thread, days later too
cairn invoke claude --prompt "…" --profile review            # the mirror direction
cairn invoke antigravity --prompt "…" --model gemini-3.1-pro-high   # Google Antigravity (agy), a Gemini opinion
cairn invoke pi --prompt "…"                                # the Pi coding agent
cairn invoke endpoints                                      # model endpoints, and the peers that can run on each
cairn invoke claude --endpoint ollama --model kimi --prompt "…"   # Claude Code on another model server
cairn invoke matrix                                         # each harness on each endpoint: ready, blocked or refused
cairn invoke matrix --tui                                   # the same in a terminal UI (Node.js 24 or later)
cairn invoke discover http://localhost:11434 --name ollama  # what a server serves, and the lines that add it
cairn invoke deny-secrets                                   # deny ~/.ssh and dotenv files in each peer's own settings
cairn agents list                                           # peer runs and subagents of this session, with health
cairn agents wait --session claude:<id>                     # one completion notice for a whole fan-out
```

Each run captures the peer's real thread id, streams its events to a per-thread log under
`<data_root>/logs/invoke/`, exports the peer session at once, writes `links:` on both
session documents, and records an exchange document (prompt, progress, answer and result
per round) in the calling session's folder. Profiles `review` (read-only), `edit` and
`full` map to each peer's native sandbox, permission or mode flags, and the record stores the
exact flags that ran. `agy` must be logged in once interactively; its conversation is
exported like any other session, linked to the caller, and resumable with
`cairn resume antigravity:<id>`. Which
credits a headless `agy` run bills is a per-machine choice (`invoke.antigravity.billing`):
`inherit` the host environment, force the consumer `plan` quota, or `gcp` (Vertex AI through
Application Default Credentials on a named quota project, checked before the spawn and read
back from agy's log afterwards). `cairn invoke antigravity --billing ROUTE` overrides one round. The doctrine for adversarial review and the bounded debate loop is
in [references/peer-review.md](../../references/peer-review.md); the design is in
[docs/agent-exchange-plan.md](../agent-exchange-plan.md).

A peer loads the user settings of its own CLI, so `cairn invoke deny-secrets` puts what
keeps it away from SSH keys and dotenv files there, once per machine:

| Peer | What the command writes | What it stops |
| --- | --- | --- |
| Claude Code | `Read` and `Edit` deny rules for `~/.ssh/**`, `.env` and `.env.*` anywhere on the disk, in the user `settings.json` | Claude's file tools, in every session |
| agy | `read_file` and `write_file` deny rules for the common dotenv names and the SSH directory, in agy's `settings.json` | agy's file tools, in the CLI and its ACP clients |
| Codex | two permission profiles, `cairn-review` and `cairn-edit`, in one marked block of `config.toml` | every shell command of a `cairn invoke codex` round with `--profile review` or `edit`: the sandbox refuses `~/.ssh` and dotenv files |
| Pi | the extension `cairn-deny-secrets.ts` in Pi's extension directory | each tool call that names `~/.ssh` or a dotenv file, by path or in a shell command, in every Pi session |

The command writes only what is missing, prints each rule, and keeps every other setting,
so a second run changes nothing. It skips a rule that you allow explicitly. A rule that
you keep on `ask` is denied, because deny is the stricter of the two, and each run prints
a line that names it. `--dry-run` writes nothing and `--peer NAME` takes one peer.
`.env.*` includes `.env.example`.

The strength differs. The Codex profile is enforced by Codex's sandbox on each command. A
Codex sandbox mode (`-s`) has no file deny rule, so once the profiles are in the config a
`review` or `edit` round names its profile in place of `-s`; a round with `--profile full`,
with `--sandbox`, or with a config profile that has `--add-dir` runs as before, without
the rules. The command does not set `default_permissions`, so your own Codex sessions
change only if you name a profile there. The Claude and agy rules are tool-permission
rules, not an operating-system sandbox: a shell command that the CLI may run can still
read the files. The Pi extension is a best-effort gate, because Pi has no permission
settings and no sandbox: a command that builds the path when it runs is not seen.
Checked live on macOS with Codex 0.180.0 and Pi 1.11.0; the Codex profiles have no run on
Linux yet. To remove the Codex profiles, delete the block between the two
marker lines (`# >>> cairn deny-secrets` and `# <<< cairn deny-secrets`).

A peer can also run on another model server in place of its own service: see
[Model endpoints](#model-endpoints-choose-the-harness-and-the-model-separately), next.

## Model endpoints: choose the harness and the model separately

A harness (Claude Code, Codex, Pi) and the model it runs on are two separate choices. By
default each peer of `cairn invoke` runs on its own service. With `--endpoint NAME` it runs
on a **model endpoint** instead: a local Ollama or llama.cpp server, or a hosted provider.
So an open-weight model such as Kimi can do a review inside the Claude Code harness, the
Codex harness or the Pi harness, with the same threads, records and exchange documents as
any other round.

An endpoint is one entry of the config, written once and used from every harness that can
drive it. It lists the wire APIs its server speaks, each with its URL, and it names no
harness. Each harness lists the wire APIs its CLI can drive. cairn joins the two:

| Harness     | Wire APIs its CLI drives                                | On an endpoint |
| ----------- | ------------------------------------------------------- | -------------- |
| Claude Code | `anthropic-messages`                                    | yes |
| Codex       | `openai-responses`                                      | yes |
| Pi          | `openai-chat`, `openai-responses`, `anthropic-messages` | yes |
| Antigravity | none                                                    | refused: `agy` has no setting for another model server |

A harness and an endpoint that share no API are refused before anything starts, and the
message names the harnesses that can use the endpoint. A new model server is one more
config entry. A new harness is one registry row and one adapter.

```bash
cairn config set invoke.endpoints.ollama '{"apis": {"anthropic-messages": "http://localhost:11434", "openai-responses": "http://localhost:11434/v1", "openai-chat": "http://localhost:11434/v1"}}'
cairn config set invoke.endpoints.ollama.models.kimi kimi-k2.7-code:cloud   # a short name for a model id
cairn config set invoke.endpoints.ollama.model kimi                         # the default model
cairn invoke endpoints                                                      # who can run on it, and whether it answers
cairn invoke claude --endpoint ollama --prompt "…"                          # Claude Code on the endpoint's default model
cairn invoke codex --endpoint ollama --prompt "…"                           # the same endpoint, another harness
cairn invoke pi --endpoint ollama --model kimi --prompt "…"
```

The entry those commands write, with the other keys an endpoint takes:

```json
"invoke": {
  "endpoints": {
    "ollama": {
      "apis": {
        "anthropic-messages": "http://localhost:11434",
        "openai-responses": "http://localhost:11434/v1",
        "openai-chat": "http://localhost:11434/v1"
      },
      "model": "kimi",
      "models": { "kimi": "kimi-k2.7-code:cloud" }
    }
  }
}
```

- `apis` (required): each wire API the server speaks, with the URL a client of that API is given.
- `model` and `models`: the default model, and short names for model ids.
- `api_key_env`: the name of the environment variable that holds the key. The key itself never goes in the config.
- `context_tokens`: the context window the server gives a model. Each harness is told.
- `max_profile`: the highest permission profile a round on this endpoint may use (default `edit`).
- `hint`: shown when the server does not answer. `env`: more variables for the peer.

In a session, two skills cover both choices. `/invoke-model` takes a request that names the
model first ("use kimi", "ask kimi to review this") or the harness and the model ("codex
with kimi"): it reads `cairn invoke endpoints --json` and picks the endpoint and a harness
that can run it. `/invoke-pi` drives the Pi harness, on Pi's own providers or on an endpoint.

cairn asks the server whether it answers before it starts the peer. A thread stays on
the endpoint and the server it started on, and the harness's own resume is refused for
it. The key stays in an environment variable (`api_key_env` names it): cairn puts it in
no command line and no record, and redacts it from the answer, the progress, the error
and the exchange document. The peer's own stream files and its exported transcript keep
what the peer printed. A `status` or `tail` from a shell that does not hold the round's
key withholds the peer's text and says so. A round there takes no `--extra` and is capped at a permission profile
(`max_profile`, default `edit`); below `full` it takes no native permission flag. Nothing is written to the
configuration of Claude Code, Codex or Pi. A Pi round is recorded as an exchange document
when the caller is known.

Checked live with Ollama and a cloud model (Kimi) on Claude Code, Codex and Pi. A llama.cpp
server takes the same kind of entry, but that pair has no live run on record yet. The
design, the rules, the limits and the live evidence are in
[docs/model-endpoints-spec.md](../model-endpoints-spec.md).

## `cairn invoke matrix`: what runs where

A round has two independent choices: the harness (the agent CLI) and the model endpoint
(the server that runs the model). `cairn invoke matrix` shows every harness against every
endpoint of your config, and what each pair can do now.

<p align="center">
  <img src="../images/matrix-tui.svg" width="860" alt="The terminal UI of cairn invoke matrix. A table lists the harnesses codex, claude, antigravity and pi against the endpoints hosted, muse and ollama, each pair marked ready, blocked or refused. Below it the selected pair, claude on ollama, is drawn as two cards joined by a line with the wire API anthropic-messages and the word ready.">
</p>

```bash
cairn invoke matrix            # a text table: one row per harness, one column per endpoint
cairn invoke matrix --json     # the same data for a script or a skill
cairn invoke matrix --tui      # the terminal UI in the picture
```

| State | Meaning |
|---|---|
| `ready` | The harness and the endpoint share a wire API, the CLI is on PATH, the key variable is set, the server answers, and a round takes the endpoint's key, context window and `env`. If the endpoint does not take the default profile of the harness, the command names one it takes (`--profile review`). |
| `blocked` | The pair can run once its notes are dealt with. Each note names one cause: a missing CLI, an unset key variable, a key that cairn does not take (under 8 characters, or with white space), a context window that is too small for that harness, an `env` entry that sets a variable cairn or the route sets itself, a server that gives no answer. |
| `refused` | The two share no wire API. No setting changes that. The note is the text a round would be refused with. |
| `unchecked` | The pair can run, and no server was asked (`--no-check`). |

In the terminal UI the arrow keys or `hjkl` move over the pairs. The panel below the
table shows the selected pair from both sides: what the harness drives and which
endpoints it can use, what the endpoint serves and which harnesses can use it, the wire
API the two share, and the command that runs the pair. Enter gives that panel the whole
screen, `r` asks each server again, `?` lists the keys and `q` ends it.

The terminal UI needs Node.js 24 or later; the rest of cairn does not. Its first run
copies the app into `$XDG_STATE_HOME/cairn/matrix-tui` and installs two npm packages
there from a lockfile (`tui` 0.5.3 and `scriptc` 0.6.0, about 3 MB, with no install
script). Without Node.js, `cairn invoke matrix` gives the same data as text.

To add a server to the matrix, ask it what it serves:

```bash
cairn invoke discover http://localhost:11434 --name ollama
```

It prints the wire APIs the server has a route for, the models it lists, and the
`cairn config set` lines that add it as an endpoint. No model runs, and nothing is
written. The `/setup-endpoint` skill does the whole job from there: it chooses the
models, checks that the context window fits a coding agent, writes the entry and
proves it with one live round per harness.
