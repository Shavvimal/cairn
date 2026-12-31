# Model servers: address, start, models and context

One section per product. "Checked" says what was run against the product for this
skill, and when. A line marked "from its documents" or "usual default" was not run:
confirm it with `cairn invoke discover` and with the user.

## Contents

- Ollama
- llama.cpp (`llama-server`)
- LM Studio
- vLLM
- A hosted provider

## Ollama

Checked 2026-12-31 on macOS (128 GiB of memory) with Ollama 0.40.26 and the local model
`qwen4:latest`, except where a line says otherwise. That model ran one round each
under Pi, Claude Code and Codex through one endpoint, and each round read a file with
a tool.

| Fact | Value |
|---|---|
| Address | `http://localhost:11434` |
| Start | `ollama serve`, or open the Ollama app |
| Wire APIs | all three: `anthropic-messages` at the root, `openai-responses` and `openai-chat` at `/v1` |
| Key | none for a local server ("The local server does not validate API keys", from its documents) |
| Model list | `ollama list`, and `models` of `cairn invoke discover`. The `ollama` commands ask the server that `OLLAMA_HOST` names (this machine by default) |
| Pull a model | `ollama pull MODEL`. The size is on `https://ollama.com/library/MODEL/tags` |
| What a pulled model can do | `ollama show MODEL`: a Capabilities list (`completion`, `tools`, `vision`, `thinking`) and the model's own context length. It fails for a model that is not pulled |
| Load a model | `ollama run MODEL "Reply with the one word: ready"`: one request, then it exits. With no prompt it opens a chat instead |
| Loaded models | `ollama ps`: empty until a model is loaded. The CONTEXT column is the window the server gave the model |

Context window of a local model:

- The default depends on the memory of the machine (from its documents: 4k under 24 GiB
  of VRAM, 32k from 24 to 48 GiB, 256k from 48 GiB). It is not the model's maximum: on
  the machine of the check, `ollama show` gave 1048576 for the model and `ollama ps`
  gave 262144 for the loaded model.
- Its documents ask for at least 64000 tokens for coding tools and agents.
- Set it for the server: `OLLAMA_CONTEXT_LENGTH=64000 ollama serve`, or the context
  slider in the settings of the Ollama app (from its documents). The server must start
  again to take it.
- Check it: load the model, then read CONTEXT in `ollama ps`.

Local and cloud models:

- A local model runs on this machine and is in `ollama list`.
- A cloud model runs on Ollama's service through the same local server, so the prompt
  leaves the machine. Its tag is `cloud` or ends in `-cloud`: `kimi-k2.7-code:cloud`,
  `gpt-oss:120b-cloud`. It needs an Ollama account (`ollama signin`) and it runs at
  its maximum context (from its documents). It was not in `ollama list` on the day of
  the check, so an empty model list does not mean that the endpoint has no model.
- The two kinds have different windows, and `context_tokens` is one value per
  endpoint. Two endpoints for the one address keep them apart: `ollama` for the cloud
  models and `ollama-local` for the local ones.

Limits that affect a harness (from its documents): the Responses API came in Ollama
0.13.3 and has no stored conversation, which Codex does not need. The Anthropic API has
no token counting route and no prompt caching.

## llama.cpp (`llama-server`)

Not run for this skill: no llama.cpp server was reachable. From the server README of
the llama.cpp repository, read 2026-12-31.

| Fact | Value |
|---|---|
| Address | The README's default is `http://127.0.0.1:9931`. A server that was started with `--port` is elsewhere (8080 is common). Ask the user, and pass `--port` in a start command |
| Start | `llama-server -m MODEL.gguf -c 65536 --port 8080` |
| Wire APIs | The README documents all three (`/v1/messages`, `/v1/responses`, `/v1/chat/completions`). An older build can lack one: `cairn invoke discover` says what this server has |
| Key | none, unless the server was started with `--api-key`. cairn takes a key of 8 characters or more only, with no white space |
| Models | one model named at start, or several in router mode (`--models-dir`), where each request names its model |
| Model list | `models` of `cairn invoke discover` (`GET /v1/models`) |
| Context | `-c` (`--ctx-size`) at start. Pass it: with no `-c`, the server fits the context to the memory of the device (`--fit`, on by default, down to 4096), which can be far below the model's size and below what a harness accepts (Pi refuses under 16,384). `GET /props` and `GET /slots` report `n_ctx`, the window of one slot. With an explicit `--parallel N` the context is split between the slots, so read `n_ctx` and do not assume the `-c` value |
| Tools | Tool calls need the Jinja chat template, which is on by default (`--jinja`). Some models need `--chat-template-file` for a template that knows tools |

## LM Studio

Not run for this skill. Usual defaults.

| Fact | Value |
|---|---|
| Address | `http://localhost:1234` |
| Start | the Developer tab of the app, "Start Server" |
| Wire APIs | ask it: `cairn invoke discover` |
| Context | the context length of the loaded model, in the app's model settings |

## vLLM

Not run for this skill. Usual defaults.

| Fact | Value |
|---|---|
| Address | `http://localhost:8000` |
| Start | `vllm serve MODEL` |
| Wire APIs | ask it: `cairn invoke discover` |
| Context | `--max-model-len` at start |
| Tools | tool calling is off until the server is started with its tool-call flags for the model |

## A hosted provider

Not run for this skill with a real key.

1. Take the base URL from the provider's documents. Give `discover` the root or the URL
   that ends in `/v1`: it finds the same server from both.
2. The key lives in an environment variable. Ask the user for the variable's name, and
   pass it: `cairn invoke discover https://api.example.com --name NAME --key-env VARIABLE`.
   Without it, most providers answer every route with 401, and `discover` then says
   that the server asks for a key before it shows its routes. A name that starts with
   `CAIRN_` is refused: those variables belong to cairn. So is a key under 8 characters
   or with white space, such as the line end of a file.
3. `discover` adds the line that sets `api_key_env`. The key itself never goes in the
   config, in a command or in your reply.
4. A hosted model has a known window: set `context_tokens` to the number in the
   provider's documents.
5. The user's prompts and code go to that provider. Say so, and start the first round
   only after a yes.
