# Model endpoints and the Pi peer

Status: implemented in 2.27.0. Written 2026-12-31. Section 9 records two adversarial
reviews of the first version (a fresh Claude agent and Codex) and what changed after them.

`cairn invoke` ran each peer on its own service only: Codex on OpenAI, Claude Code on
Anthropic, Antigravity on Google. This change adds a second axis, the model endpoint, so
that a peer can run on another model server (a local Ollama or llama.cpp server, a hosted
provider), and adds the Pi coding agent as a fourth peer.

## 1. Requirements

The owner stated these on 2026-12-31. A review of this change checks each one.

| Id | Requirement |
|---|---|
| R1 | The model endpoint is a second axis beside the harness. One mechanism in the engine serves every harness: no copy of the logic per harness. |
| R2 | An endpoint is data in the cairn config. A server is defined once and each compatible harness can use it. |
| R3 | Compatibility is computed from data. A harness that cannot use an endpoint is refused before anything starts, with the reason and the harnesses that can. |
| R4 | A new provider or model is a config entry. A new harness is one registry row and one adapter. Neither edit touches the other side or the runner. (A harness with native flags of its own also adds them to the command parser.) |
| R5 | The skills cover both axes: a request that names only a model ("use kimi") and one that names a harness and a model ("codex with kimi"). |
| R6 | The code is simple and open for extension: clean architecture, the design-pattern and Python standards of the owner, held in review. |
| R7 | At least Claude Code and Pi run a model of a local llama.cpp server and of Ollama (a cloud model such as Kimi). |

## 2. Design

### 2.1 The problem, as change

Two things vary and neither depends on the other: the agent CLI (how a round is started,
watched and recorded) and the model server (where the model runs). The round itself
(lock, spawn, watchdogs, record) stays the same. One peer per pair (`claude-ollama`,
`pi-muse`) would grow as harnesses times servers.

### 2.2 Two tables, one resolver, one method

```text
config: invoke.endpoints.<name>          registry: HarnessSpec.endpoint_apis
  apis: {wire API: URL}                    the wire APIs the CLI can be pointed at
  model, models, api_key_env, ...          (most preferred first)
            \                                   /
             cairn.endpoints.target_for(peer, endpoint, model, env)
                  -> EndpointTarget(name, api, url, model, key, context_tokens)
                                   |
             adapter.endpoint_route(target) -> EndpointRoute(argv, env)
                                   |
             the runner adds argv and env to the round it already runs
```

- A **wire API** is a protocol a server speaks and a CLI can be pointed at:
  `anthropic-messages`, `openai-responses`, `openai-chat` (`WIRE_APIS` in
  `src/cairn/registry.py`).
- An **endpoint** (`EndpointSpec`, `src/cairn/config.py`) maps each wire API its server
  speaks to the URL a client of that API is given. It names no harness.
- A **harness row** names the wire APIs its CLI can drive. It names no endpoint.
- `src/cairn/endpoints.py` is the only place the two meet. A harness can use an endpoint
  when the lists share an API, and the first one the harness names wins.
- An adapter has one method, `endpoint_route`, which turns the resolved target into its
  own flags and variables. It reads no config and no environment.
- The runner holds one `EndpointBinding` per round (the config entry, the target, the
  route) or none. It adds the route to the round it already runs, and it tests no peer
  name for any of this.

### 2.3 The pattern decision

```text
Problem: the harness and the model server vary independently; the round stays stable
Layer: use case (cairn.endpoints) over adapters (cairn.harnesses); boundary: yes
Recommendation: a Bridge by composition: the endpoint is a value object from config,
  the harness adapter holds one translation method, a pure resolver joins them
Why: a new server is a config entry, a new harness is a row and a method
Cost: one module (endpoints.py), two value types, one method on three adapters
Rejected: one peer per pair, because it multiplies rows and skills
Rejected: an endpoint field per harness (claude_env, pi_provider), because each new
  harness would then edit every endpoint
Rejected: config profiles that carry environment, because a profile is the permission
  axis, and a thread could not be pinned to its service
Rejected: wrapping "ollama launch", because it serves one provider and puts a process
  between cairn and the peer it must signal
Revisit if: a harness needs a server feature that no wire API name expresses
```

## 3. The config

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
    },
    "muse": {
      "apis": {
        "anthropic-messages": "http://localhost:8080",
        "openai-chat": "http://localhost:8080/v1"
      },
      "model": "muse-glimmer-1.5-uncensored",
      "context_tokens": 262144,
      "hint": "open the tunnel to the model server, then start it"
    }
  }
}
```

| Key | Meaning |
|---|---|
| `apis` | Required. Each wire API the server speaks, with the URL a client of that API is given. An Anthropic client gets the server root. An OpenAI client gets the URL that ends in `/v1`. |
| `model` | The model of a round that passes no `--model`: a short name or an id. |
| `models` | Short names for model ids. `--model kimi` becomes `kimi-k2.7-code:cloud`. |
| `api_key_env` | The name of the environment variable that holds the key. The key never goes in the config. Absent: the server needs none. |
| `context_tokens` | The context window the server gives a model. Each harness is told. |
| `max_profile` | The highest built-in profile a round on this endpoint may use. Default `edit`. |
| `hint` | Shown when the server does not answer. |
| `env` | More variables for the peer. A name that the route sets itself is refused. |

Commands, in order for a new endpoint:

```bash
cairn config set invoke.endpoints.ollama '{"apis": {"anthropic-messages": "http://localhost:11434", "openai-responses": "http://localhost:11434/v1", "openai-chat": "http://localhost:11434/v1"}}'
cairn config set invoke.endpoints.ollama.models.kimi kimi-k2.7-code:cloud
cairn config set invoke.endpoints.ollama.model kimi
cairn invoke endpoints
cairn invoke endpoints --json
cairn invoke claude --endpoint ollama --prompt "Review the diff"
cairn invoke codex --endpoint ollama --model kimi --prompt "Review the diff"
cairn invoke pi --endpoint ollama --prompt "Review the diff"
```

To change one field later, and to remove an endpoint:

```bash
cairn config set invoke.endpoints.ollama.apis.openai-chat http://localhost:11434/v1
cairn config unset invoke.endpoints.ollama.models.kimi
cairn config unset invoke.endpoints.ollama
```

## 4. What each harness does with a target

| Harness | Wire APIs, in order | Route | Checked live |
|---|---|---|---|
| Claude Code | `anthropic-messages` | Environment: `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, an empty `ANTHROPIC_API_KEY`, the model for each tier, the other providers switched off, the claude.ai connectors and error reports off | 2.1.358, 2026-12-31 |
| Codex | `openai-responses` | `-c` overrides that define one provider (`cairn-<name>`) for the run and select it. The key is read from `CAIRN_ENDPOINT_KEY`. Nothing is written to the Codex config | 0.180.0, 2026-12-31 |
| Pi | `openai-chat`, `openai-responses`, `anthropic-messages` | `-e` loads cairn's extension (`pi_endpoint.mjs`), which registers one provider (`cairn-<name>`) from `CAIRN_PI_ENDPOINT`. Nothing is written to Pi's config | 1.11.0, 2026-12-31 |
| Antigravity | none | Refused: `agy` has no setting for another model server | 1.6.6, 2026-12-31 |

## 5. Rules

1. **A thread stays on its server.** The thread records the endpoint's name, and each
   round records the wire API and the URL it used. A resume or a fork runs on the
   recorded endpoint, and `--endpoint` with another name is refused. If the config
   moved the endpoint to another URL (or another API now wins) after the last round, the
   resume is refused until `--endpoint <name>` states the move: the thread's history
   goes to a server only by a decision. The harness's own resume (`cairn resume`, the
   Claude picker, the recorded resume command) is refused for such a thread, because it
   would send the history to the harness's own service. `cairn invoke --resume` is the
   way to continue it.
2. **The key.** cairn puts the key in the peer's environment (`CAIRN_ENDPOINT_KEY`) and
   in no argv and no record. A route names the variable. Two limits: a tool the model
   runs can read the variable, as with the key of any CLI; and a server or a tool can
   print the key, and then the peer's raw stream (`events-NN.jsonl`, `stderr-NN.log`)
   holds it. cairn redacts the key from everything it derives from the stream (the
   answer, the progress, the error, the result line, the exchange document). A later
   `status` or `tail` redacts too when its own shell has the key variable. Treat a run
   directory as sensitive.
3. **A profile cap.** A model on an endpoint has none of the checks of the peer's own
   service, and an open model may never refuse. A round above `max_profile` is refused.
   Below `full` a round takes a built-in profile and nothing native: a native permission
   flag, a config profile with arguments of its own and `--extra` are refused, because
   each can widen what the peer may do or send it to another server, and the cap cannot
   read them. With the cap at `full`, all of them run, as on the peer's own service.
4. **The server is asked first.** One GET with a 3 second limit, straight to the host of
   the URL the round uses. Any HTTP answer counts, a redirect too (it is not followed).
   No answer, or a 502, 503 or 504, ends the command with exit 2 and
   `INVOKE_ENDPOINT_UNREACHABLE` before a peer starts. The probe uses no proxy, so a
   server that only a proxy can reach reads as off; `--skip-self-check` skips the probe.
   A listing asks every server at the same time.
5. **No model or effort check on an endpoint.** The peer's own model catalogue has
   nothing to say about an endpoint's model or its effort names; the CLI reports a value
   it does not take. The peer's default model and default effort are not used there.
   `--fast` is refused. A model id that a thread recorded is used as it is on a resume
   and is not read as a short name again.
6. **The environment.** An endpoint's `env` may not set a `CAIRN_*` variable, a
   variable the engine removes for every peer, or one the route sets. A peer that
   starts another peer passes its environment on; the nested round drops everything the
   endpoint round set (`CAIRN_ENDPOINT_VARS` lists the names). A variable of the user's
   own shell that sends a CLI to another server (`ANTHROPIC_BASE_URL`) is kept for a
   round on the peer's own service, and the round warns that its record cannot say
   where it ran. On an endpoint, the Claude route clears inherited request headers.
7. **Pi has no sandbox.** A Pi profile is a tool allowlist: `review` reads and searches,
   `edit` also writes files (anywhere the account can), `full` adds the shell. `review`
   and `edit` load no MCP server and no project extension. Pi cannot run `git diff`
   below `full`, so a diff review needs the diff in the prompt.

## 6. Evidence

All on 2026-12-31, macOS, Ollama 0.40.26 with the cloud model `kimi-k2.7-code:cloud`.

| Behaviour | Result |
|---|---|
| `cairn invoke claude --endpoint ollama` | Succeeded. The stream's assistant messages name the Ollama model. |
| `cairn invoke codex --endpoint ollama` | Succeeded on the Responses API. Codex warns that it has no metadata for the model. |
| `cairn invoke pi --endpoint ollama` | Succeeded on `openai-chat`. A hand-run Pi also answered on `openai-responses` and `anthropic-messages` with the same extension. |
| A resume of each of the three threads | Succeeded on the same endpoint with no `--endpoint`. |
| A resume with another `--endpoint` | Refused, exit 2. |
| `cairn invoke antigravity --endpoint ollama` | Refused, exit 2, names the peers that can. |
| `cairn invoke codex` on an endpoint with no Responses API | Refused, exit 2. |
| An endpoint whose server is off | Refused, exit 2, `INVOKE_ENDPOINT_UNREACHABLE`, with the hint. |
| Pi with an unknown model | Pi exits 0. The stream says `stopReason: error`, and cairn reports the round as failed. |
| Pi `--session`, `--fork`, stdin before the first message | As the Pi documents say. |

Not checked: a llama.cpp server (none was reachable that day, so R7 is proven for Ollama
only), a hosted endpoint with a real key, Pi 1.12.0 (the package was younger than the npm
release-age limit of the machine), and a context window passed to Codex.

## 7. How to extend

- **A provider or a model**: one entry under `invoke.endpoints`. No code.
- **A harness**: a `HarnessSpec` row with its `endpoint_apis`, and an adapter with
  `endpoint_route` whose `exec_argv` carries the route. The peer's policy
  (`invoke.<peer>`) and its subcommand come from the row. A harness with native flags of
  its own also adds them in `build_parser`. `tests/test_invoke_endpoints.py`
  (`TestHarnessRowsAndRouters`) fails for a row that names an API its adapter cannot
  route, and for an argv (fresh, resume or fork) that leaves the route out.
- **A wire API**: a name in `WIRE_APIS`, then the rows and adapters of the harnesses that
  can drive it.

## 8. Not in this change

- Pi as a host (a Pi session that calls cairn), a hook for Pi, and a source adapter that
  exports Pi's own session files. A Pi round is kept as its exchange document when the
  caller is known. With no caller it stays in its run directory, and the result warns.
- A default endpoint per peer, and a routine on an endpoint.
- Facts per model (a context window per model, not per endpoint).
- Antigravity on an endpoint: one registry field and one method, when `agy` gets a setting.
- An auth style per endpoint. Claude Code sends the key as a bearer token; a server that
  takes only `x-api-key` cannot be an endpoint for it yet. One endpoint has one key.
- Reading a Pi stream with state. Pi may go on after an `agent_end`; `cairn invoke tail`
  can end before Pi has settled, and a round's usage is that of its last run.

## 9. Review record

Two adversarial reviews read the first version of this change (commit 213a441) on
2026-12-31: a fresh Claude agent and Codex (`gpt-6.3-astra`, high). Both used the
owner's design-pattern and Python rubrics. Both accepted the seam (R1 to R3) and
rejected the version. What they found, and what changed:

| Finding | Change |
|---|---|
| `--extra` and a config profile's own arguments passed the profile cap | Rule 3: below `full`, nothing native |
| The thread pin held a name, not a server; a native resume left the endpoint | Rule 1: the destination is recorded and checked; native resume is refused |
| A recorded model id was read as a short name again on a resume | Rule 5 |
| Inherited request headers reached the endpoint; a nested peer inherited the route; `env` could set the engine's own variables | Rule 6 |
| An error text that echoes the key reached the records; the documents overclaimed | Rule 2: redaction of what cairn derives, and the limit stated |
| The probe crashed on a listener that is not HTTP, followed redirects, trusted a proxy, and gave one flag for all URLs | Rule 4; reachability is per peer in the listing |
| A new harness needed four source files | Peer policies are a table by registry name, and a plain peer's subcommand comes from its row |
| A route that `exec_argv` forgets was silent | A guard test over every harness, for a fresh run, a resume and a fork |
| `endpoint_router()` built a second adapter | Removed; the runner narrows the adapter it holds |
| Pi: a retried run could leave an old success; a small window left no room for an answer; stdin was glued to the first message | The retried run fails until replaced; the answer limit is at most a quarter of the window; a large prompt is stdin alone |
| A Pi round with no caller left no document and no warning | A warning, and the documents say so |
| `cairn config set` wrote the per-user config when `$CAIRN_CONFIG` named a file that did not load | The editor writes the file in effect only, validates a draft first, and replaces the file in one step |

Left open on purpose: an auth style per endpoint, facts per model, a stateful Pi stream
reader, and a per-adapter classification of errors (a Pi "Not logged in" text still gets
the Claude keychain advice). Each is listed in section 8 or here.
