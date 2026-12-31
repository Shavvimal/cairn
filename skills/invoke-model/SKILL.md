---
name: invoke-model
description: Run a peer agent on another model through `cairn invoke` with `--endpoint`, where the model comes from a model endpoint of the cairn config (a local Ollama or llama.cpp server, a hosted provider) and the agent is Claude Code, Codex or Pi. Resolves a model or server name to an endpoint and a compatible harness, then runs the round with progress readable mid-run and the exchange recorded in cairn. Use when the user says "use kimi", "ask muse", "run on ollama", "ask a local model", "model endpoint", "which models can I run", or names any model or model server that is not the harness's own (Kimi, Qwen, DeepSeek, a llama.cpp server), alone or together with a harness, such as codex with kimi.
argument-hint: "[model or endpoint] [harness] [prompt]"
allowed-tools: Bash(cairn:*), Bash(qmd:*), Read, AskUserQuestion, Monitor
---

Read [the harness contract](../../references/harnesses/contract.md) and its relevant
Claude, Codex or Antigravity reference from this installed package before host-specific
operations.
Then read [the peer review doctrine](../../references/peer-review.md).


# Invoke a model

A round has two independent choices: the harness (the agent CLI) and the model endpoint
(the server that runs the model). This skill resolves both from the config, then drives
`cairn invoke <peer> --endpoint <name>`. The CLI is authoritative for flags: run
`cairn invoke claude --help`. Nothing here names a model or a harness that the listing
does not: a model, a provider or a harness added later needs no change to this skill.

## 1. List the endpoints

```bash
cairn invoke endpoints --json
```

In Codex, run it with escalated permissions: its sandbox blocks the network, and every
server then reads as off.

Each entry of `endpoints` has:

- `name`: the value for `--endpoint`.
- `peers`: the harnesses that can run on it. Each has `api` and `url` (what it would
  use) and `reachable` (whether that URL answers). A harness that is not a key of
  `peers` cannot run there.
- `model`: the default model. `models`: short names for model ids.
- `problems`: by URL, why a server does not answer. `hint` says how to start it.
- `max_profile`: the highest profile a round there may use.

If the list is empty, no endpoint is configured. Tell the user, and offer the commands
under "Add an endpoint". Do not invent an endpoint.

## 2. Resolve the request

1. **The endpoint.** Match the user's words against each `name`, each short name in
   `models` and each model id. "use kimi" selects the endpoint whose `models` holds
   `kimi`. If two endpoints match, or none does, show the list and ask.
2. **The model.** Pass `--model` only for a listed short name, a listed id, or a full id
   the user typed. Omit it to take the endpoint's `model`. If the user named a model the
   listing does not hold, show the listed ones and ask. If `model` is null and the user
   named none, ask.
3. **The harness.**
   - The user named one ("codex with kimi"): use it. If it is not a key of `peers`, say
     so, name the keys, and ask.
   - The user named none: use the harness this session runs in, when it is a key of
     `peers` (its CLI is installed and it is the one the user works with). Otherwise
     take the first key of `peers` whose `reachable` is true and whose CLI answers
     `<cli> --version` (`claude`, `codex`, `pi`).
4. **Reachable.** Look at `peers[<harness>].reachable` only. If it is false, show the
   problem for that URL and the `hint`. If another harness of `peers` is reachable,
   offer it. Do not start a server or open a tunnel unless the user asks.

Tell the user in one line what was resolved: harness, endpoint, model.

## 3. Profile

Default `--profile review`. A model on an endpoint has none of the checks of the
harness's own service, and an open model may never refuse a harmful step. The engine
refuses `--extra` on every endpoint round and a profile above `max_profile`. Below
`full` it takes a built-in profile only: no native permission flag and no config profile
with arguments of its own. Ask before `edit`. Do not raise `max_profile` yourself.

Pi has no shell below `full`. For a diff review on Pi, put the diff in the brief file.

## 4. Run, watch, read, debate, close

From here the round is a round of that harness. Follow steps 1 and 4 to 8 of its skill
([invoke-claude](../invoke-claude/SKILL.md), [invoke-codex](../invoke-codex/SKILL.md) or
[invoke-pi](../invoke-pi/SKILL.md)) with `--endpoint <name>` added:

```bash
cairn invoke claude --json --endpoint <name> --prompt-file <brief.md> --profile review
cairn invoke codex --json --endpoint <name> --model <short name> --prompt-file <brief.md> --profile review
cairn invoke pi --json --endpoint <name> --prompt-file <brief.md> --profile review
```

A resume takes no `--endpoint`: the thread stays on the endpoint it started on.

```bash
cairn invoke claude --json --resume <thread_id> --prompt "<follow-up>"
```

Continue such a thread with `cairn invoke` only. `cairn resume` refuses it, because the
harness's own resume would send its history to the harness's own service.

The result line carries `endpoint` (name, API and URL) and `model` (the id that ran).
Report both with the answer, so the user knows which model spoke.

## 5. Judge the answer

Treat the answer as unverified. Check each finding against the code before you act on
it, as the doctrine says, and say which model gave it.

## Add an endpoint

Only on the user's request. `apis` maps each wire API the server speaks
(`anthropic-messages`, `openai-responses`, `openai-chat`) to the URL a client of that API
is given. A new endpoint takes one JSON object:

```bash
cairn config set invoke.endpoints.ollama '{"apis": {"anthropic-messages": "http://localhost:11434", "openai-responses": "http://localhost:11434/v1", "openai-chat": "http://localhost:11434/v1"}}'
```

That form replaces the whole entry. For an endpoint that is in the listing, set one
field at a time:

```bash
cairn config set invoke.endpoints.ollama.models.kimi kimi-k2.7-code:cloud
cairn config set invoke.endpoints.ollama.model kimi
cairn config set invoke.endpoints.ollama.apis.openai-chat http://localhost:11434/v1
```

A key goes in an environment variable, never in the config:
`cairn config set invoke.endpoints.NAME.api_key_env VARIABLE`. Then run the listing again
and check `peers` and `reachable`.

## Errors

- Exit 2 with `INVOKE_ENDPOINT_UNREACHABLE`: the server does not answer. Show the hint.
  Nothing started.
- Exit 2 "serves ...; <peer> needs ...": the harness and the endpoint share no wire API.
  Pick a harness from `peers`.
- Exit 2 "cannot run on a model endpoint": that harness has no setting for another model
  server.
- Exit 2 "runs on endpoint": a resume named another endpoint. Omit `--endpoint`, or start
  a new thread.
- Exit 2 "now resolves to": the config moved the endpoint to another URL after the last
  round. Ask the user. `--endpoint <name>` on the resume continues the thread there.
- Exit 2 "is above max_profile", "cannot bound" or "--extra is not taken": lower the
  profile and drop native flags.
- Exit 2 "is too small for pi": the endpoint's `context_tokens` is below what Pi can
  use. Pick another harness from `peers`.
- Exit 2 "got another round while this one was starting": run the command again.
- Exit 2 "the variable ... is not set": the key variable is missing in this shell. Ask
  the user to export it. Never ask for the key itself.
- A failed round whose error names the model: the id is wrong for that server. Run the
  listing and use a listed name.
- Any other exit 2: the message names the fix. `cairn errors CODE` gives the next step.
