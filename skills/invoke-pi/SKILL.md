---
name: invoke-pi
description: Run the Pi coding agent headlessly through `cairn invoke pi` for a second opinion, a code review, a plan review or an independent pass, on Pi's own providers or on a model endpoint of the cairn config (a local Ollama or llama.cpp server), with progress readable mid-run, the session resumable later, and the exchange recorded in cairn. Use when the user says "invoke pi", "ask pi", "run pi", "pi review", "pi agent", or asks for a quality gate from Pi. Not for Raspberry Pi work, and not for developing Pi itself or an extension for it.
argument-hint: "[prompt or gate name] [endpoint] [model]"
allowed-tools: Bash(cairn:*), Bash(qmd:*), Bash(pi --version *), Bash(pi --list-models *), Read, AskUserQuestion, Monitor
---

Read [the harness contract](../../references/harnesses/contract.md) and its relevant
Claude, Codex or Antigravity reference from this installed package before host-specific
operations.
Then read [the peer review doctrine](../../references/peer-review.md).


# Invoke Pi

The engine is `cairn invoke pi`. This skill only drives it. The CLI is authoritative for
flags: run `cairn invoke pi --help`. Every run is recorded under cairn's data root, and an
exchange document with the prompt, progress, answer and result per round lands in the
calling session's folder. Pi's own session file is not exported yet, so the exchange
document is the record. It needs a known caller: from a plain terminal, pass
`--parent SOURCE:ID`, or the round stays in its run directory only (the result warns).

Pi must be installed (`pi --version`). If it is not, tell the user: the install is theirs
to approve.

## 1. Prompt

Take the prompt from the user's words, or pick a gate prompt from the doctrine. Write
anything longer than a few lines to a file and pass `--prompt-file`. Always ask for the
`VERDICT:` line when the task is a review.

Pi has no shell below profile `full`, so it cannot run `git diff` or the tests itself.
For a diff review, write the diff into the brief file, then the question:
`git diff HEAD > <brief.md>` for the work in the tree (staged and unstaged), or
`git diff main...HEAD` for a branch. A new file that git does not track yet is in neither:
add its text. Check that the brief is not empty. For a test review, run the tests yourself
and put the output in the brief.

## 2. Model

Two ways. If the user named a model or a server, look in this order:

1. **A model endpoint of the cairn config** (a local or hosted model server). Run
   `cairn invoke endpoints --json`. If a `name`, a short name in `models` or a model id
   matches and `peers` holds `pi`, pass `--endpoint NAME` and, for a named model,
   `--model SHORT_NAME_OR_ID`. Pi needs no provider entry of its own for this. The
   [invoke-model](../invoke-model/SKILL.md) skill describes the listing. In Codex, run
   the listing with escalated permissions: its sandbox blocks the network, and every
   server then reads as off.
2. **Pi's own providers** (`pi --list-models`). If nothing in the config matches, pass
   `--model` as Pi takes it.

If both match, use the endpoint and say so. If the user named nothing, omit both: the
round takes the config's `invoke.pi.model`, or Pi's own default model when that is not set.

`--effort` is a Pi thinking level: `off`, `minimal`, `low`, `medium`, `high`, `xhigh`,
`max`. cairn refuses any other value. Defaults come from the config
(`cairn config show --json`, key `invoke.pi`); on an endpoint neither the default model
nor the default effort of that key is used. An endpoint whose `context_tokens` is below 16,384 is refused for Pi.

## 3. Profile

Pi has no sandbox and asks for no approval: a tool call runs with the rights of the
account, in any directory. A profile is therefore a tool allowlist. `cairn invoke deny-secrets`
installs an extension that refuses tool calls on `~/.ssh` and dotenv files. It is a
best-effort gate, not a sandbox.

| Profile | Tools | Also |
|---|---|---|
| `review` (default) | read, grep, find, ls | no MCP server, no project extension |
| `edit` | review plus edit and write, in any directory the account can write | no MCP server, no project extension |
| `full` | edit plus bash | the user's Pi configuration decides the rest |

Ask before `edit` and before `full`. On an endpoint the engine refuses a profile above
the endpoint's `max_profile` (default `edit`), and it takes no `--extra` there.
The record stores the exact flags that ran.

## 4. Run in the background

Start it the way the host reference describes (Claude: `Bash` with `run_in_background:
true`; Codex: `exec_command` with a long yield) and keep the handle:

```bash
cairn invoke pi --json --prompt-file <brief.md> [--endpoint <name>] [--model <model>] [--effort <level>] \
  --profile review [--cd <repo>] [--timeout-s 1800]
```

Pi picks the session id. The first stderr line names it, as soon as Pi has printed its
session header. Nested runs are refused at depth 1 unless the user asks for
`--allow-nested`.

## 5. Watch

```bash
cairn invoke status <session_id>              # health line, progress, answer so far
cairn invoke tail <session_id>                # one line per event, until RESULT <outcome>
cairn invoke wait <session_id> --json         # block until the round exits; its result line
```

`silent` beyond the stall threshold means a probable hang: wait one more interval, then
`cairn invoke cancel <session_id>` and resume with a narrower task, or report. Silence
from the host task is never completion.

## 6. Read the result

One JSON line on the task's stdout. Lead with `last_message`. Then check `status`,
`outcome`, `exit_code`, `retryable`, `warnings`, `model` and `endpoint`. Evaluate
critically per the doctrine, and say which model answered. If `model` is null, Pi's own
default model ran. Pi itself exits 0 after a
failed answer, so trust `status`, not the exit code of Pi. Exit codes of the command:
0 succeeded; 2 a usage, endpoint or depth refusal; 75 thread busy; 124 wall-clock
timeout; 125 idle timeout; 130 cancelled; otherwise Pi's own exit code, or 1 when Pi
exited 0 after a failed answer.
A round that did not succeed carries `code` and `fix`; `cairn errors CODE` gives the next step.

## 7. Debate

```bash
cairn invoke pi --json --resume <session_id> --prompt "This is <host> (<model>) following up. Re: <finding>. <evidence>. Convince me otherwise or concede. End with one line: VERDICT: accept | reject | unresolved - <reason>."
```

Resume inherits the recorded cwd, profile, model, effort and endpoint. At most three
rounds per thread, then escalate to the user with the accepted, dismissed and unresolved
lists.

## 8. Close

Tell the user: the session id, the exchange document path from the result, the model and
endpoint that ran, and how to continue: `cairn invoke pi --resume <session_id> --prompt "…"`.
Every Pi thread continues through `cairn invoke pi --resume`: cairn has no `cairn resume`
for Pi. A thread on Pi's own providers also opens in Pi itself with `pi --session <session_id>`.
Do not open a thread that ran on an endpoint that way: Pi alone does not know the endpoint.

## Errors

- Exit 2 before any run: an unknown thinking level, `--fast` (Codex only), `--output-schema` (Pi takes none), an endpoint refusal (see the `invoke-model`
  skill), or a nested run refused.
- A failed round with an error that names the model or a status such as 404: the model id
  is wrong for that provider. List the models and retry with one of them.
- Exit 124 or 125: raise `--timeout-s` or `--idle-timeout-s`, or narrow the task. Never
  retry blind; read `status` first.
- `warnings`: the answer is saved but a publishing step is pending.
  `cairn invoke publish <session_id>` finishes it; the next `cairn sync` also does.
- `status: busy` (exit 75): another round of this session is running. Wait or `status` it.
