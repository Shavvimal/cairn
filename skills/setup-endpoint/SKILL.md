---
name: setup-endpoint
description: Add a model server to the cairn config as a model endpoint, so that Claude Code, Codex and Pi can run on its models through `cairn invoke` with `--endpoint`. Covers a local Ollama or llama.cpp server, LM Studio, vLLM and a hosted provider. Asks the server which wire APIs it serves and which models it lists, sets the model names, the context window and the key variable with `cairn config set`, then proves the entry with the matrix and one live round per harness. Also repairs an endpoint that stopped working. Not for running a prompt on a model that is already set up (the invoke-model skill). Use when the user says "add an endpoint", "set up ollama", "llama.cpp server", "new model server", "connect a provider", "endpoint setup", "configure an endpoint", "pull a model for the peers", or asks why a peer cannot run on a model server.
argument-hint: "[server URL or product] [endpoint name]"
allowed-tools: Bash(cairn:*), Bash(ollama list:*), Bash(ollama ps:*), Bash(ollama show:*), Read, AskUserQuestion, Monitor
---

Read [the harness contract](../../references/harnesses/contract.md) and its relevant
Claude, Codex or Antigravity reference from this installed package before host-specific
operations.


# Set up a model endpoint

A model endpoint is one entry under `invoke.endpoints` in the cairn config: a model server,
the wire APIs it speaks (each with its URL), its models and a few limits. A harness can run
on it when the two share a wire API. The engine finds that out, so this skill asks the
engine and never guesses: `cairn invoke discover` asks a server what it serves,
`cairn config set` writes the entry, and `cairn invoke matrix` shows what each harness can
do on it.

Three kinds of step need a yes from the user first, because each one costs them
something: a download (`ollama pull`), a change to a server they run (a restart, a new
setting), and the first round on a model that runs outside this machine. This skill
pre-approves only the Ollama commands that read (`list`, `ps`, `show`). `ollama pull`
and `ollama run` ask the user each time, on purpose.

Copy this checklist and tick it off:

```
Endpoint setup:
- [ ] 1. The engine is new enough
- [ ] 2. The server answers, and discover lists its wire APIs
- [ ] 3. The models are chosen, with a default and short names
- [ ] 4. The context window fits a coding agent
- [ ] 5. The entry is written and read back
- [ ] 6. The matrix shows the pairs, and one live round per harness succeeded
- [ ] 7. The report is given
```

## 1. Check the engine

```bash
cairn --version
cairn invoke discover --help
```

`discover` and `matrix` need cairn 2.28.0 or later. If the second command prints
`invalid choice`, stop and tell the user to update cairn (the `setup` skill has the update
workflow). This matters past this skill: a cairn older than 2.27.0 refuses a config that
holds `invoke.endpoints` (`CONFIG_UNKNOWN_KEY`), so the session hook and the scheduled sync
of an old engine fail the moment the entry is written.

## 2. Ask the server what it serves

Take the URL from the user, or from the product they name. [references/servers.md](references/servers.md)
has the usual address, the start command and the context setting of each product.

Take the endpoint name from the user too, or propose one. A name has lower-case letters,
digits and `-` only: `ollama`, `llama-cpp`, `lm-studio`. A dot is not allowed, because
it splits the config key.

```bash
cairn invoke endpoints --json
cairn invoke discover http://localhost:11434 --name ollama --json
```

In Codex, run three groups of commands with escalated permissions: each `cairn invoke`
command and each `ollama` command, because its sandbox blocks the network and a server
that runs then reads as unreachable, and each `cairn config set` or `unset`, because the
config is outside the workspace.

The first command shows whether an endpoint of that name exists, with its `model`,
`models`, `context_tokens` and `hint`. Keep that: steps 3 to 5 must not replace a value
the user set without asking.

**One endpoint or two.** `context_tokens` is one value for the whole endpoint, not one
per model. A model that runs on Ollama's service (see the reference for how to tell)
runs at its own maximum, and a local model at what the server gives it. So if the
endpoint exists and already has a model of the other kind, do not add the new model to
it, also when its `context_tokens` is still null. Propose a second endpoint for the same
address (`ollama-local` beside `ollama`) and let the user choose. Then run `discover`
again with the name they chose, and use that name in every later command: `commands`
is empty for an endpoint whose addresses are already right, and a field cannot be set
on an endpoint that does not exist yet.

The answer of `discover` has:

- `apis`: each wire API the server proved a route for, with the URL a client of it is
  given.
- `models`: what the server lists. `null` means it has no list. An empty list does not
  mean that nothing runs: Ollama lists local models only, and a cloud model still answers.
- `problems`: each API that was not proved and a missing model list, with the reason.
- `commands`: the `cairn config` lines that write the entry. Use them as they are. For
  an endpoint that exists they change only what differs. They `unset` an API only when
  the server said that its route is not there (a 404 or a 405). An API whose route gave
  no clear answer (a timeout, a rate limit, a gateway error) is kept, and `problems`
  names it: run `discover` again before you decide about it.

What each outcome means:

| Outcome | Do |
|---|---|
| Exit 0 | Go to step 3. Tell the user which harnesses the APIs allow: `anthropic-messages` is Claude Code and Pi, `openai-responses` is Codex and Pi, `openai-chat` is Pi. If `needs_key` or `key_refused` is true, some route wants a key or refused it: handle that as the two key rows below before you go on. |
| Exit 2, `INVOKE_ENDPOINT_UNREACHABLE` | No server answers, or a gateway answers 502, 503 or 504 for it. Give the start command from the reference. Start the server or open a tunnel only after a yes: it is their process. |
| Exit 2, "asks for a key before it shows its routes" | Ask for the name of the environment variable that holds the key, and run again with `--key-env VARIABLE`. Never ask for the key itself and never write it anywhere. |
| Exit 2, "is shorter than 8 characters" | cairn takes no key that short, here or in a round. If the server needs no key, run again without `--key-env`. Otherwise the user sets a longer key on their server and in the variable. |
| Exit 2, "holds white space or a control character" | The value of the variable is not the key alone: a line end from a file is the usual cause. cairn takes no such key, here or in a round. Ask the user to set the variable again without it. |
| Exit 2, "the variable VARIABLE is not set" | The key is not in the environment of this session. The user sets the variable in the shell that starts the agent, then starts the session again: an export in another terminal does not reach a session that already runs. Never ask for the key. |
| Exit 2, "refused the key in VARIABLE" | The server did not take the key. Ask the user to check the key and the variable. Do not run it again unchanged. |
| Exit 1, `INVOKE_ENDPOINT_NO_API` | Something answers, but not a model API. The address is wrong (a web page, a proxy, another port). The message lists what each route answered. Ask for the right address. |

## 3. Choose the models

A harness is a coding agent, so the model must call tools. A model that cannot is of no
use here, however well it chats.

1. List what the server has: `models` of step 2, and for Ollama `ollama list`. The
   `ollama` commands ask the server that `OLLAMA_HOST` names (this machine by default).
   For an Ollama server on another machine, run them there, or trust `models` alone.
2. If the user named a model that is not there, say so. For Ollama, offer
   `ollama pull MODEL`. Say the download size first: it is on the model's page of the
   Ollama library (`https://ollama.com/library/MODEL/tags`). If you cannot read it, say
   "size unknown". `ollama show` does not help here: it knows a model only after the
   pull. Run the pull only after a yes.
3. For a model that is pulled, `ollama show MODEL` prints its capabilities and its
   context length. Without `tools` in the capabilities, tell the user and ask before
   you go on.
4. Give each model a short name without a dot, and choose the default model. If the
   endpoint exists and has a default (`model` in step 2), ask before you replace it.

```bash
cairn config set invoke.endpoints.ollama.models.qwen qwen4:latest
cairn config set invoke.endpoints.ollama.model qwen
```

Run these after the entry exists (step 5 writes it first).

## 4. Make the context window fit

A coding agent sends a long system prompt and its tool definitions with every request:
tens of thousands of tokens before the user's words. A server whose window is smaller
answers with an error or drops the start of the prompt without saying so, and the agent
then looks broken or dim. So check the window before the first round, not after.

1. Find the window the server gives the model. The reference says how for each
   product. For Ollama, load the model with one short request:
   `ollama run MODEL "Reply with the one word: ready"`. With the prompt in the command
   it answers once and exits; without it, it opens a chat. Loading takes memory and can
   take a minute, and `ollama run` pulls a model that is missing, so run it only for a
   local model that step 3 found, and say first what it does. Then read the CONTEXT
   column. For an Ollama cloud model, skip this: it is not loaded here. Take its window
   from the model's page of the Ollama library, or leave `context_tokens` unset and say
   so in the report. Do not guess a number.

```bash
ollama ps
```

2. If CONTEXT is under 64000, tell the user and give the setting from the reference.
   Changing it restarts or reconfigures their server, so do it only after a yes. After
   the change, load the model again and read CONTEXT again: the number you write must
   be the one the server gives now. If the user keeps a small window, say what it costs:
   a harness can refuse it before a round starts (Pi does under 16,384), and the matrix
   then shows that pair as `blocked`.
3. Tell the harnesses the window, so that none assumes a window of its own. Use the
   number you read, not an example. Like the lines of step 3, this one runs after the
   entry exists (step 5 writes it first):

```bash
cairn config set invoke.endpoints.ollama.context_tokens CONTEXT
```

If the endpoint already has a `context_tokens` that differs, ask before you replace it.

## 5. Write the entry and read it back

Run each line of `commands` from step 2. Then the lines of steps 3 and 4.

If the endpoint has no `hint` yet, set one for the day the server is off. Write the
start command that was really used, with its settings: a hint that drops the context
setting brings the server back with a smaller window than `context_tokens` says.

```bash
cairn config set invoke.endpoints.ollama.hint "start it with: OLLAMA_CONTEXT_LENGTH=64000 ollama serve"
```

Leave `max_profile` at its default (`edit`). A model on an endpoint has none of the checks
of the harness's own service, so raising the cap is the user's decision alone.

Read it back: `cairn invoke endpoints --json` must show the entry with its `model`,
`models` and `context_tokens`.

## 6. Prove it

```bash
cairn invoke matrix
```

Each harness has one cell for the endpoint: `ready` with the wire API, `blocked` with the
reason on a line below the table, or `refused` (no shared wire API, which no setting
changes). Fix what blocks a pair, or report it. The user can look at the same data in a
terminal UI with `cairn invoke matrix --tui`.

Then one live round per `ready` harness. Three things first:

- Name the model in each round with `--model`, the short name of step 3. Without it
  the round takes the endpoint's default, which can be another model than the one you
  set up.
- If that model runs outside this machine (a hosted provider, or an Ollama cloud
  model: the reference says how to tell), the prompt and what the agent reads go to
  that service. Say so, and start the first round only after a yes.
- The prompt must make the model use a tool, because a model can answer in words and
  still fail at tools. Give it a file of your own to read, so that the result does not
  depend on the directory you are in. Make a directory (`/tmp/cairn-endpoint-check`) with one file (`NOTE.md`) whose first line
  is a heading that you choose (`# Orchard 4127`), and pass the directory with `--cd`:

```bash
cairn invoke pi --endpoint ollama --model qwen --profile review --cd /tmp/cairn-endpoint-check --json --prompt "Read the file NOTE.md in the working directory. Reply with its first heading and nothing else."
cairn invoke claude --endpoint ollama --model qwen --profile review --cd /tmp/cairn-endpoint-check --json --prompt "Read the file NOTE.md in the working directory. Reply with its first heading and nothing else."
cairn invoke codex --endpoint ollama --model qwen --profile review --cd /tmp/cairn-endpoint-check --json --prompt "Read the file NOTE.md in the working directory. Reply with its first heading and nothing else."
```

A round can take minutes on a local model, so run it as the harness skill says
(`invoke-pi`, `invoke-claude`, `invoke-codex`: in the background, with
`cairn invoke wait`). A round passes when `status` is `succeeded`, `model` is the id you
set, and `last_message` holds your heading. A round that succeeds with a wrong or empty
answer is a model that cannot drive that harness: report it as such, not as a pass.

## 7. Report

Lead with what works. Use this shape:

```
Endpoint ollama is set up: http://localhost:11434, default model qwen (qwen4:latest), context 262144.

| Harness | Wire API | Matrix | Live round |
|---|---|---|---|
| pi | openai-chat | ready | passed: read the file, 41 s |
| claude | anthropic-messages | ready | passed: read the file, 63 s |
| codex | openai-responses | ready | failed: the model wrote the tool call as text |
| antigravity | none | refused | not run: agy has no setting for another server |

Use it: cairn invoke pi --endpoint ollama --prompt "..."
Not done: (each step that was skipped, and why)
```

## When an endpoint stopped working

Run `cairn invoke matrix` first: it says which of these is wrong.

- `NO ANSWER` on the endpoint line: the server is off or moved. If it is off, give the
  start command. If it moved, run step 2 with the new address and the same `--name`,
  and apply its `commands`: they set each address that changed and `unset` each API
  that the server at the new address does not have.
- `the variable ... is not set`: the key variable is missing in the environment of this
  session. The user sets it in the shell that starts the agent and starts the session
  again. Never ask for the key.
- `the key in ... is shorter than 8 characters` or `holds white space`: cairn refuses the
  round. See the row for it in step 2.
- `context_tokens ... is too small for ...`: that harness cannot work in the window of the
  endpoint. Do step 4 again. Never write a larger number than the server gives.
- `the ... CLI is not on PATH`: that harness is not installed here.
- The matrix says `ready` and a round still fails: read the round's error.
  `cairn errors CODE` gives the next step for a code. An error that names the model means
  the id is wrong for that server (step 3). A prompt that is too long, or an answer that
  ignores the task, points at the context window (step 4).
