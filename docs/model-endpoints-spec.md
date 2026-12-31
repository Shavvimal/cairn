# Model endpoints and the Pi peer

Status: implemented in 2.27.0. Written 2026-12-31. Section 9 records two adversarial
reviews of the first version (a fresh Claude agent and Codex) and what changed after them.
Section 10 (the matrix, its terminal UI and discovery) was added in 2.28.0 on the same day.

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
   round records the wire API, the URL and the name of the key variable it used. A resume
   or a fork runs on the recorded endpoint, and `--endpoint` with another name is
   refused. If the config moved the endpoint to another URL (or another API now wins)
   after the last round, the resume is refused until `--endpoint <name>` states the
   move: the thread's history goes to a server only by a decision. A round that another
   round of the same thread overtook between its checks and the thread lock is refused
   and must be run again. The harness's own resume (`cairn resume`, the Claude picker,
   the recorded resume command) is refused for such a thread, because it would send the
   history to the harness's own service; it is refused too when the thread record
   cannot be read. `cairn invoke --resume` is the way to continue it.
2. **The key.** cairn puts the key in the peer's environment (`CAIRN_ENDPOINT_KEY`) and
   in no argv and no record. A route names the variable. A key must have 8 characters or
   more and no white space or control character, so that cairn can look for it. What cairn keeps clean: the answer (the answer
   file of Codex too), the progress, the error, the result line, the thread record and
   the exchange document. One object owns this for the runner and for every later
   reader (`Redactor` in `src/cairn/endpoints.py`). It takes the key out of each stream
   line before the harness adapter reads the line. It decodes the line first, and JSON
   text inside a string too, to any depth, so a JSON escape cannot hide the key, and no
   cut or quoting of an adapter comes before the search. The adapter gets each line
   once, without the key. Output that stops inside the key loses the part it wrote. It also takes the key out of the answer file of Codex and out of the end of
   stderr, where it reads more bytes than it keeps, so that the cut cannot leave a part
   of the key.
   What cairn does not keep clean: the peer's own output. A tool the model runs can read
   the variable, as with the key of any CLI. If a server or a tool prints the key, the
   raw stream files (`events-NN.jsonl`, `stderr-NN.log`, created readable by their owner
   only) and the peer's own transcript, which cairn exports as a session document, hold
   it. Treat a run directory and the exported session of such a round as sensitive.
   A later `status`, `tail` or adoption of a dead round reads the key variable from its
   own shell. With the variable, it redacts as the runner did. Without it, it cannot
   look for the key, so it shows no text that it would have to read from the stream
   itself: a finished round shows the record its runner wrote, and every other text of
   the peer is withheld. The output, the result line and the record then carry
   `redaction: withheld: ...`, which names the variable. Each round with a key records a
   check value of it (`key_check`: four hex digits of a salted hash, which cannot give
   the key back). A reader whose variable holds another key, a new one after a change
   for example, withholds the text in the same way.
   Two limits stay. A key that equals a word of a harness's stream protocol makes that
   stream unreadable for cairn, because the adapter gets no line with the key: the round
   can then fail or end with no answer, and nothing leaks. A key that a peer prints in
   another encoding (base64, a URL escape) is not found.
3. **What a round may carry.** A model on an endpoint has none of the checks of the
   peer's own service, and an open model may never refuse. `--extra` is refused on every
   endpoint round: raw native flags can name another provider, model or session, and no
   profile gives the right to leave the endpoint. A round above `max_profile` is
   refused. Below `full` a round takes a built-in profile only: a native permission flag
   and a config profile with arguments of its own are refused, because the cap cannot
   read them.
4. **The server is asked first.** One GET, straight to the host of the URL the round
   uses, with a 3 second limit for the connection and for each read. Any HTTP answer
   counts, a redirect too (it is not followed). No answer, or a 502, 503 or 504, ends the
   command with exit 2 and `INVOKE_ENDPOINT_UNREACHABLE` before a peer starts. The probe
   uses no proxy, so a server that only a proxy can reach reads as off;
   `--skip-self-check` skips the probe. A listing asks eight servers at a time.
5. **Model and effort.** The peer's own model catalogue has nothing to say about an
   endpoint's model, and its default model and default effort are not used there. An
   effort value is checked against what the CLI itself takes (Claude Code and Pi have a
   fixed list; Codex takes any). `--fast` is refused. A model id that a thread recorded
   is used as it is on a resume and is not read as a short name again.
6. **The environment.** One cleaned environment serves the whole round: the key is read
   from it, and the peer starts from it. An endpoint's `env` may not set a `CAIRN_*`
   variable, `PATH`, `HOME`, a variable the engine removes for every peer, or one the
   route sets, and `api_key_env` may not name a `CAIRN_*` variable. A peer that starts
   another peer passes its environment on; the nested round drops everything the
   endpoint round set (`CAIRN_ENDPOINT_VARS` lists the names) and puts no earlier value
   back, so it never takes its caller's key. A variable of the user's own shell that
   sends a CLI to another server (`ANTHROPIC_BASE_URL`) is kept for a round on the peer's
   own service, and the round warns that its record cannot say where it ran. On an
   endpoint, the Claude route clears inherited request headers.
7. **Pi.** Pi has no sandbox. A Pi profile is a tool allowlist: `review` reads and
   searches, `edit` also writes files (anywhere the account can), `full` adds the shell.
   `review` and `edit` load no MCP server and no project extension. Pi cannot run
   `git diff` below `full`, so a diff review needs the diff in the prompt. Pi keeps
   4,096 tokens of a window free, so cairn refuses a `context_tokens` below 16,384 for
   it. When Pi starts the work again inside one round, the verdict and the answer of the
   run before it are withdrawn.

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
  can drive it, and its route in `API_ROUTES` of `src/cairn/endpoints.py` (section 10.3).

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

A second round read the fix commit (5a44849): Codex on its own thread, and another fresh
Claude agent. Both confirmed the design (a synthetic fifth harness needed a registry row
and an adapter, and nothing else) and both rejected again, on what the fixes missed:

| Finding | Change |
|---|---|
| The key reached the Codex answer file and the error of an adopted round; a key with a quote escaped redaction; a short key was never looked for | One owner (`_finish`) redacts the answer and the error for a live and an adopted round; events are redacted after parsing; a key under 8 characters is refused |
| A nested endpoint round could take its caller's key, because the key was read before the environment was cleaned | One cleaned environment per round, read for the key, the warning and the spawn |
| With the cap at `full`, `--extra` could replace the destination | `--extra` is refused on every endpoint round |
| The destination check ran before the thread lock | A round that another round overtook is refused |
| The native-resume guard read an unreadable record as "own service" | It refuses |
| Two editors of the config shared one draft file | The data is validated in memory and written once, only if the file did not change |
| An IPv6 URL with no port crashed the probe | The default port is given; every failure stays inside the probe |
| A 4,096-token window left Pi no room for an answer | A window below 16,384 is refused for Pi |
| A second Pi run could leave the first run's answer | A new run withdraws the verdict and the answer |
| A bad Pi thinking level was not refused on an endpoint | The effort is checked against the CLI's own list |
| The guard test passed for a row that names an API its adapter does not speak | Each adapter refuses an API outside its row, and a test holds it |

A third round read the second fix commit (75c92b2): a fresh Claude agent, with the same
two rubrics. Codex did not take part. Its service stopped the thread twice with a content
flag ("possible cybersecurity risk"; the review tests how the key is handled), and the
prompt was not reworded to pass the flag. The agent confirmed the design once more (a
synthetic fifth harness needed two source files, a registry row and an adapter) and
rejected the version on:

| Finding | Change |
|---|---|
| `status` and `tail` printed the key from a shell without the key variable, and no output said that redaction was not done | Rule 2: a reader that cannot read the key withholds the text and says so; a finished round shows its record |
| A key that an adapter cut or wrote as JSON reached the progress, and the cut of stderr could start inside the key | Rule 2: the key leaves the stream line before the adapter reads it; one owner (`Redactor`) for every reader |
| `cairn config set` failed for ever on a config with CRLF line ends | The edit compares the bytes on disk |
| Two cairn editors could still lose an edit | Each edit holds one lock from its read to its replace |
| A config that is a JSON list, or whose `invoke` is not an object, gave a traceback | A message |
| Seven rules had no test that fails without them | A test for each, and 19 more mutation probes |

A fresh agent then tried to break only those fixes (commit 35cd5ae). All five held:
767,416 generated stream lines left no part of an ordinary key, and two loops of 100
concurrent config edits kept 200 of 200. It found more of the same kind, and they are
fixed too:

| Finding | Change |
|---|---|
| A key variable with white space at an end (a line end from a file) was sent trimmed by the client, so the search missed the key the server echoed | Such a key is refused before anything starts |
| A reader whose variable held another key showed the old one | The round's check value; that reader withholds the text |
| The adapter was called twice for a line with the key, once with the key; an adapter that keeps state could give it back | The adapter gets each line once, without the key |
| Output that stopped inside the key left its start; JSON text two levels deep kept the key; a line nested 2,000 deep ended the runner | Rule 2; a line too deep to walk is left out with a notice |

Left open on purpose: the peer's own transcript is exported as it is (rule 2), a key
that is a protocol word or is printed in another encoding (rule 2), an auth
style per endpoint, facts per model, a stored Pi credential under the provider name
`cairn-<endpoint>` (it would win over the endpoint's key; cairn creates none),
`cairn invoke tail` ending before Pi has settled, and a per-adapter classification of
errors (a Pi "Not logged in" text still gets the Claude keychain advice). Two older
defects were found on the way and are not part of this change: the Antigravity reference
tells a caller to pass `--parent antigravity:ID`, which the engine refuses, and
`cairn config set` gives a traceback for a config whose `collections`, `sync`,
`project_groups` or `repo_catalog` block is not an object.

## 10. The matrix, its terminal UI and discovery (2.28.0)

Three additions read the join of section 2 and add no second copy of it.

### 10.1 `cairn invoke matrix`

`cairn.endpoints.matrix` returns every harness against every endpoint:

| Part | Holds |
|---|---|
| `harnesses` | Each peer: its CLI, where the CLI is on PATH (`null`: not found), the wire APIs it drives. |
| `endpoints` | Each endpoint: its data, `key_set`, and `servers`: per URL, why no server answers there (`null`: one does). `servers` is `null` with `--no-check`. |
| `pairs` | One per harness and endpoint: `api`, `url`, `state`, `notes`, `command`. |

A pair has one of four states:

| State | Meaning |
|---|---|
| `ready` | Nothing known stops a round. |
| `unchecked` | The pair can run. The server was not asked. |
| `blocked` | The pair can run once its notes are dealt with: the CLI is not on PATH, the key variable is not set, the round would refuse the key, the context window or the endpoint's `env`, or no server answers. |
| `refused` | The two share no wire API. The note is the text a round would be refused with. |

A refusal of the key (rule 2), of the context window (rule 7) or of an `env` that sets a
variable of the route or of cairn (rule 6) is not restated: the matrix resolves the
target, asks the adapter for its route and calls `env_refusal`, as a round does, and the
note is the text of the refusal. The key variables are read from the cleaned environment
of rule 6.

The profile (rule 3) blocks no pair, because another profile always runs. The matrix asks
`profile_refusal`, as a round does, about the default profile of the peer. If the endpoint
refuses it (it is above `max_profile`, or it is a config profile with arguments of its own
below `full`), the command holds `--profile review`. If the endpoint takes it, the command names no
profile.

The servers are asked at once, each URL one time, so five servers that are off cost one
timeout of 3 seconds.

### 10.2 The terminal UI

`cairn invoke matrix --tui` shows the matrix in a terminal UI. The decision record:

```text
Problem: the matrix is a table with detail per cell; a person wants to move over it
Layer: a second reader of "cairn invoke matrix --json"; boundary: a child process and JSON
Decision: a TypeScript app on the tui library of Vercel Labs, shipped in the wheel as
  source and started by the engine
Why: the owner chose a cairn command over a tool of the checkout (2026-12-31)
Cost: Node.js 24 or later at run time for this one flag; an npm install on the first run
Kept: the engine has no dependency. Without Node.js the flag exits 1 and names the
  plain command, which gives the same data
Rule: the app decides nothing. A state, a note and a command come from the engine
```

- The app is `src/cairn/matrix_tui/`: `schema.ts` (a runtime schema), `logic.ts` (state,
  key table, no terminal library), `engine.ts` (runs the engine and checks its answer),
  `theme.ts`, `view.ts`, `main.ts` (the runner and the one shutdown).
- `launcher.py` copies the modules and the two npm manifests into
  `$XDG_STATE_HOME/cairn/matrix-tui` and runs
  `npm ci --ignore-scripts --omit=optional --omit=dev --no-audit --no-fund` there. A stamp
  holds a digest of what was copied: a later run starts at once, a changed module is
  copied again, and only a changed lockfile installs again.
- The packages are `tui` 0.5.3 and its dependency `scriptc` 0.6.0. The optional packages
  of `scriptc` (a native compiler, about 440 MB) are left out: the app runs on Node.js.
- The launcher refuses to start without a terminal, before it installs anything, and
  names `cairn invoke matrix`. It holds a lock while it copies and installs, and it
  removes the stamp before the first change, so a run that stops half way is done again.
- The app starts the engine as `python -P -m cairn`: `-P` keeps the current directory
  off the import path, so a file named `json.py` in a cloned repository does not run.
- The answer of the engine passes a strict schema: a key the app does not know is an
  error. `tests/fixtures/invoke/matrix.json` is the contract. A Python test holds its
  keys and states to the engine, and a TypeScript test parses it with the app's schema.

### 10.3 `cairn invoke discover`

`cairn.endpoints.discover` asks a server that is in no config what it serves. For each
wire API it sends one POST of an empty object to the API's route (`API_ROUTES`), and one
to a route that cannot exist (the control):

| Answer of a route | Reading |
|---|---|
| 2xx, 500, or 4xx other than those below | The route exists, unless the control got the same answer. |
| The same status as the control | Proves nothing: the server says this to every path (a gateway that checks the key first, a site that answers 200 to all). |
| 404, 405 | No such route. |
| 3xx, 407, 408, 429, 502, 503, 504, no answer | Proves nothing: the API is left out and the reason is listed. |

- No request names a model, so nothing is generated.
- The request goes straight to the host of the URL, as `probe` does: no proxy of the
  environment, no redirect. A key goes only to the host the caller named.
- A key is read from the variable `--key-env` names, under the rules of `api_key_env`
  (rules 2 and 6): the cleaned environment, no `CAIRN_*` variable, 8 characters or more,
  no white space or control character. The function that a round reads its key with
  (`endpoint_key`) holds this for both, so `discover` takes no key that every round would
  refuse. A key that is not ASCII is refused here too, because the request sends it in a
  header. Each refusal comes before any request, and the key is in no message. `Redactor`
  takes a key that the server sends back out of the model list and the problems, as it
  does for the text of a peer.
- A 502, 503 or 504 to every request reads as no answer, as in rule 4.
- `needs_key` says the server answered 401 or 403 with no key sent. `key_refused` says
  it did so to the key that was sent. With no API proved, each is an exit 2 with the
  next step.
- The model list is `GET /v1/models` in the OpenAI shape, which Anthropic's list
  shares. It is read up to 1 MB and within the time limit of one request. A character
  of an id that is not printable is replaced.
- `--name` must be a valid endpoint name. For an endpoint that exists, the printed
  lines set only the addresses that differ, and `unset` an API only when the server said
  that its route is not there (404 or 405, listed as `absent`). An API whose route gave
  no clear answer (a timeout, a rate limit) is kept.

### 10.4 Evidence (2026-12-31, macOS)

| Behaviour | Result |
|---|---|
| `cairn invoke discover http://localhost:11434` on Ollama 0.40.26 | All three wire APIs found: each route answered 400 to the empty object, and the control route 404. With a local model pulled, `models` listed it. |
| `cairn invoke matrix` with four endpoints (two up, one off, one with an unset key variable) | `ready`, `blocked` and `refused` pairs, each with its notes. |
| `cairn invoke matrix --tui` in a pseudo-terminal, 100 x 30 | The first run installed 3.1 MB (`tui`, `scriptc`). The screen drew, the keys moved the selection, the help opened, `q` ended it with exit 0. |
| The app's own tests | 58 tests on Node.js 24.22.3, and a type check with TypeScript 7.1.2. |
| A local model: `qwen4:latest` (36 GB, `tools` in its capabilities), set up by the steps of the `setup-endpoint` skill as endpoint `ollama-local`, context 262144 as `ollama ps` reported it | One round each with a prompt that needs a file read, run twice: once when the model was first loaded, and once at the last commit of this change. Pi on `openai-chat`: succeeded, 129 s, then 10 s. Claude Code on `anthropic-messages`: succeeded, 71 s, then 20 s. Codex on `openai-responses`: succeeded, 47 s, then 31 s. Each answer held the heading of the file. |

Not checked: the UI in each terminal program by a person, a server that needs a key,
and a llama.cpp, LM Studio or vLLM server. This closes the "local model" gap of
section 6; the llama.cpp gap of R7 stays open.
