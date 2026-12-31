---
name: invoke-model
description: Run a peer agent on another model through `cairn invoke` with `--endpoint`, where the model comes from a model endpoint of the cairn config (a local Ollama or llama.cpp server, a hosted provider) and the agent is Claude Code, Codex or Pi. Resolves a model or server name to an endpoint and a compatible harness, then runs the round with progress readable mid-run and the exchange recorded in cairn. Use when the user says "use kimi", "ask muse", "ollama model", "open model", "local model", "model endpoint", "another model", names a harness together with a model that is not its own such as codex on a local server, or asks which models a peer can run.
argument-hint: "[model or endpoint] [harness] [prompt]"
allowed-tools: Bash(cairn:*), Bash(qmd:*), Read, AskUserQuestion, Monitor
---

Read [the harness contract](../../references/harnesses/contract.md) and its relevant
Claude, Codex or Antigravity reference from this installed package before host-specific
operations.
Then read [the peer review doctrine](../../references/peer-review.md).


# Invoke a model

A round has two independent choices: the harness (the agent CLI: `claude`, `codex`, `pi`)
and the model endpoint (the server that runs the model). This skill resolves both, then
drives `cairn invoke <peer> --endpoint <name>`. The CLI is authoritative for flags: run
`cairn invoke claude --help`.

## 1. List the endpoints

```bash
cairn invoke endpoints --json
```

Each entry of `endpoints` has:

- `name`: the value for `--endpoint`.
- `peers`: the harnesses that can run on it, each with the wire API it would use. A
  harness that is not listed cannot run there.
- `model`: the default model. `models`: short names for model ids.
- `reachable` and `problems`: whether the server answers. `hint` says how to start it.
- `max_profile`: the highest profile a round there may use.

If the list is empty, no endpoint is configured. Tell the user, and offer the command that
adds one (see "Add an endpoint"). Do not invent an endpoint.

## 2. Resolve the request

1. **The endpoint.** Match the user's words against each `name`, each short name in
   `models` and each model id. "use kimi" selects the endpoint whose `models` holds
   `kimi`. If two endpoints match, or none does, ask the user with the host's input tool.
2. **The model.** Pass `--model <short name or id>` when the user named one. Omit it to
   take the endpoint's default.
3. **The harness.** Use the one the user named ("codex with kimi" is `codex`). If the
   user named none, take the first key of `peers`. If the named harness is not in
   `peers`, say so, name the ones that are, and ask.
4. **Reachable.** If `reachable` is false, show `problems` and the `hint`, and stop. Do
   not start the server or open a tunnel unless the user asks.

Tell the user in one line what was resolved: harness, endpoint, model.

## 3. Profile

Default `--profile review`. A model on an endpoint has none of the checks of the
harness's own service, and an open model may never refuse a harmful step. The engine
refuses a profile above the endpoint's `max_profile` (default `edit`) and refuses a native
permission flag there. Ask before `edit`. Do not raise `max_profile` yourself.

## 4. Run, watch, read, debate, close

From here the round is a round of that harness. Follow steps 4 to 8 of its skill
(`invoke-claude`, `invoke-codex` or `invoke-pi`) with `--endpoint <name>` added:

```bash
cairn invoke claude --json --endpoint ollama --model kimi --prompt-file <brief.md> --profile review
cairn invoke codex --json --endpoint ollama --prompt-file <brief.md> --profile review
cairn invoke pi --json --endpoint muse --prompt-file <brief.md> --profile review
```

A resume takes no `--endpoint`: the thread stays on the endpoint it started on.

```bash
cairn invoke claude --json --resume <thread_id> --prompt "<follow-up>"
```

The result line carries `endpoint` (name, API and URL) and `model` (the id that ran).
Report both with the answer, so the user knows which model spoke.

## 5. Judge the answer

An open model is a weaker reviewer than the harness's own. Check each finding against the
code before you act on it, as the doctrine says, and say which model gave it.

## Add an endpoint

Only on the user's request. `apis` maps each wire API the server speaks
(`anthropic-messages`, `openai-responses`, `openai-chat`) to the URL a client of that API
is given.

```bash
cairn config set invoke.endpoints.ollama '{"apis": {"anthropic-messages": "http://localhost:11434", "openai-responses": "http://localhost:11434/v1", "openai-chat": "http://localhost:11434/v1"}}'
cairn config set invoke.endpoints.ollama.models.kimi kimi-k2.7-code:cloud
cairn config set invoke.endpoints.ollama.model kimi
```

A key goes in an environment variable, never in the config:
`cairn config set invoke.endpoints.NAME.api_key_env VARIABLE`.

## Errors

- Exit 2 with `INVOKE_ENDPOINT_UNREACHABLE`: the server does not answer. Show the hint.
  Nothing started.
- Exit 2 "serves ...; <peer> needs ...": the harness and the endpoint share no wire API.
  Pick a harness from `peers`.
- Exit 2 "cannot run on a model endpoint": that harness has no setting for another model
  server (Antigravity today).
- Exit 2 "runs on endpoint": a resume named another endpoint. Omit `--endpoint`, or start
  a new thread.
- Exit 2 "is above max_profile": lower the profile.
- Exit 2 "the variable ... is not set": the key variable is missing in this shell. Ask
  the user to export it. Never ask for the key itself.
- A failed round whose error names the model: the id is wrong for that server. Run
  `cairn invoke endpoints` and use a listed name.
- Any other result: `cairn errors CODE` gives the next step.
