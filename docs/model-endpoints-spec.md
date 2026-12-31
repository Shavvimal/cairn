# Model endpoints and the Pi peer

Status: implemented in 2.27.0. Written 2026-12-31.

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
| R4 | A new provider or model is a config entry. A new harness is one registry row and one adapter. Neither edit touches the other side or the runner. |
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

Commands:

```bash
cairn config set invoke.endpoints.ollama '{"apis": {"openai-chat": "http://localhost:11434/v1"}}'
cairn config set invoke.endpoints.ollama.apis.anthropic-messages http://localhost:11434
cairn config set invoke.endpoints.ollama.models.kimi kimi-k2.7-code:cloud
cairn config set invoke.endpoints.ollama.model kimi
cairn config unset invoke.endpoints.ollama
cairn invoke endpoints
cairn invoke endpoints --json
cairn invoke claude --endpoint ollama --prompt "Review the diff"
cairn invoke codex --endpoint ollama --model kimi --prompt "Review the diff"
cairn invoke pi --endpoint muse --prompt "Review the diff"
```

## 4. What each harness does with a target

| Harness | Wire APIs, in order | Route | Checked live |
|---|---|---|---|
| Claude Code | `anthropic-messages` | Environment: `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`, an empty `ANTHROPIC_API_KEY`, the model for each tier, the other providers switched off, the claude.ai connectors and error reports off | 2.1.358, 2026-12-31 |
| Codex | `openai-responses` | `-c` overrides that define one provider (`cairn-<name>`) for the run and select it. The key is read from `CAIRN_ENDPOINT_KEY`. Nothing is written to the Codex config | 0.180.0, 2026-12-31 |
| Pi | `openai-chat`, `openai-responses`, `anthropic-messages` | `-e` loads cairn's extension (`pi_endpoint.mjs`), which registers one provider (`cairn-<name>`) from `CAIRN_PI_ENDPOINT`. Nothing is written to Pi's config | 1.11.0, 2026-12-31 |
| Antigravity | none | Refused: `agy` has no setting for another model server | 1.6.6, 2026-12-31 |

## 5. Rules

1. **A thread stays on its service.** The thread records the endpoint's name. A resume or
   a fork runs there, and `--endpoint` with another name is refused. A thread's history
   was written by that model, and nobody decided to send it to another party. The URL and
   the key variable come from the config of the day, so a moved server needs no new thread.
2. **The key stays in the environment.** cairn puts it in `CAIRN_ENDPOINT_KEY` for the
   peer. A route names that variable, and no argv and no record holds the key. A tool the
   model runs can read the variable, as it can read the key of any CLI that holds one.
3. **A profile cap.** A model on an endpoint has none of the checks of the peer's own
   service, and an open model may never refuse. A round above `max_profile` is refused. So
   is a native permission flag (`--permission-mode`, `--sandbox`) on an endpoint whose cap
   is below `full`, because the cap cannot bound it. `--extra` stays unchecked, as on every
   peer.
4. **The server is asked first.** One request with a 3 second limit, to the URL the round
   uses. Any HTTP answer counts. No answer ends the command with exit 2 and
   `INVOKE_ENDPOINT_UNREACHABLE` before a peer starts. `--skip-self-check` skips it.
5. **No model check on an endpoint.** The peer's own model catalogue has nothing to say
   about an endpoint's model. `--fast` is refused there.
6. **Pi has no sandbox.** A Pi profile is a tool allowlist: `review` reads and searches,
   `edit` also writes files (anywhere the account can), `full` adds the shell. `review`
   and `edit` load no MCP server and no project extension.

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

Not checked: a llama.cpp server (none was reachable that day), a hosted endpoint with a
real key, Pi 1.12.0 (the package was younger than the npm release-age limit of the
machine), and a context window passed to Codex.

## 7. How to extend

- **A provider or a model**: one entry under `invoke.endpoints`. No code.
- **A harness**: a `HarnessSpec` row with its `endpoint_apis`, and `endpoint_route` on its
  adapter. `tests/test_invoke_endpoints.py` (`TestHarnessRowsAndRouters`) fails for a row
  that names an API its adapter cannot route.
- **A wire API**: a name in `WIRE_APIS`, then the rows and adapters of the harnesses that
  can drive it.

## 8. Not in this change

- Pi as a host (a Pi session that calls cairn), a hook for Pi, and a source adapter that
  exports Pi's own session files. A Pi round is kept as its exchange document.
- A default endpoint per peer, and a routine on an endpoint.
- Facts per model (a context window per model, not per endpoint).
- Antigravity on an endpoint: one registry field and one method, when `agy` gets a setting.
