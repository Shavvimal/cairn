"""The Pi coding agent (``pi``) as a ``cairn invoke`` peer.

Pi is a peer only: cairn runs it headless and reads its stream. No Pi session calls
cairn, no hook reports a Pi session, and no source adapter exports Pi's own session
files yet, so a round is kept as its exchange document and its run directory.

Checked live on Pi 1.11.0 against Ollama 0.40.26 (2026-12-31), after the documents of
Pi 1.12.0 (``docs/cli.md``, ``docs/json.md``, ``docs/custom-provider.md``,
``docs/security.md``).

Headless mode is ``pi --mode json``: one JSON object per line on stdout, diagnostics on
stderr. The first record is the session header (``type: session``, with the session
``id``). ``message_end`` carries each finished message, ``tool_execution_start`` and
``tool_execution_end`` each tool call, and ``agent_end`` closes one agent run with the
messages it made. JSON mode exits 0 after a failed answer (seen live with an unknown
model), so the verdict is read from the stream: the ``stopReason`` of the last
assistant message of the last ``agent_end`` (``stop`` is the only success; a failure
carries ``errorMessage``). Pi may start another run after an ``agent_end`` (a retry, a
compaction, then the prompt again), and ``agent_settled`` ends the stream. So each
``agent_start`` is a ``run_started`` event, which withdraws the verdict and the answer
of the run before it: a stream that stops inside a later run is not a success, and an
earlier answer does not stand in for a later empty one. A run that Pi says it will
retry (``willRetry``) counts as failed until the next run replaces it.

Limits: ``cairn invoke tail`` follows the stream to the first verdict and can print
its last line before Pi has settled, while the round's record waits for the process.
The usage of a round is that of its last run; a retried run's tokens are not added.

A session is continued with ``--session <id>`` (same id) and forked with ``--fork <id>``
(a new id). The prompt is one argument after ``--``. A prompt too large for the command
line goes through stdin with no message argument (Pi glues stdin to a first message
with no separator, so the two are never used together).

Permissions: Pi has no sandbox and asks for no approval. A tool call runs with the
rights of the account, and the working directory limits nothing. So a profile is a
tool allowlist (``--tools``): ``review`` can read and search, ``edit`` can also write
files anywhere the account can, ``full`` adds the shell and whatever the user's Pi
configuration turns on. ``review`` and ``edit`` also pass ``--no-mcp`` (no MCP server
connects) and ``--no-approve`` (a repository's own ``.pi`` extensions and settings do
not load, whatever the saved trust decision says).

Model endpoints: Pi takes a provider from an extension (``pi.registerProvider``). cairn
ships one, ``pi_endpoint.mjs``, loads it with ``-e`` and hands it the endpoint in
``CAIRN_PI_ENDPOINT``; the provider is named after the endpoint with a ``cairn-``
prefix, so it does not replace a provider of the user's own, and nothing is written
to Pi's configuration. A credential that Pi has stored under that same provider name
would win over the endpoint's key; cairn creates none. Pi is told that the model can
reason, reads text only and costs nothing, because the endpoint states none of it:
a reported cost of zero means unknown, and is left out of the usage. Pi reads a bare ``provider/id`` model as a hint only, so the route names
the provider too: ``--provider NAME --model NAME/ID`` (the form of Ollama's launcher,
``ollama/ollama cmd/launch/pi.go``). The three wire APIs ran live against Ollama.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from .base import (
    ENDPOINT_KEY_ENV,
    EndpointRoute,
    EndpointTarget,
    Event,
    InvokeRequest,
    SessionEvent,
    clip,
)

# The extension that registers an endpoint as a Pi provider, and the variable that
# hands it the endpoint (see the module docstring).
ENDPOINT_EXTENSION = Path(__file__).with_name("pi_endpoint.mjs")
ENDPOINT_ENV = "CAIRN_PI_ENDPOINT"
# The extension that refuses tool calls on SSH keys and dotenv files. Pi has no
# permission settings, so ``cairn invoke deny-secrets`` copies it into the extension
# directory of Pi's agent directory, which Pi loads in every session. A round of
# ``cairn invoke pi`` loads it from there too, below ``full`` as well: ``--no-approve``
# drops a repository's extensions, not the user's (seen live on Pi 1.11.0, 2026-12-31).
# Pi finds ``*.ts`` and ``*.js`` there, so the copy gets a ``.ts`` name.
SECRET_EXTENSION = Path(__file__).with_name("pi_deny_secrets.mjs")
SECRET_EXTENSION_NAME = "cairn-deny-secrets.ts"
AGENT_DIR_ENV = "PI_CODING_AGENT_DIR"
# A wire API of cairn's registry, as Pi names it.
PI_API_NAMES: dict[str, str] = {
    "openai-chat": "openai-completions",
    "openai-responses": "openai-responses",
    "anthropic-messages": "anthropic-messages",
}
# What Pi is told of a model whose server states no limit: the window when the endpoint
# has no ``context_tokens``, and the longest answer. Pi asks for almost no output when
# the answer limit does not fit in the window, so the limit is at most a quarter of it.
DEFAULT_CONTEXT_TOKENS = 128_000
DEFAULT_MAX_OUTPUT_TOKENS = 8_192
_OUTPUT_SHARE = 4
# Pi 1.11.0 keeps 4,096 tokens of a window free as a safety margin, so a window of that
# size leaves one token for the answer (seen on all three wire APIs). Below this window
# the margin, Pi's own system prompt and a useful answer do not fit, and the round is
# refused.
MIN_CONTEXT_TOKENS = 16_384

_READ_TOOLS = "read,grep,find,ls"
# ``--no-approve`` and ``--no-mcp``: see the module docstring.
_CLOSED = ("--no-mcp", "--no-approve")
TOOLS_BY_PROFILE: dict[str, tuple[str, ...]] = {
    "review": ("--tools", _READ_TOOLS, *_CLOSED),
    "edit": ("--tools", f"{_READ_TOOLS},edit,write", *_CLOSED),
    "full": ("--tools", f"{_READ_TOOLS},edit,write,bash"),
}
PI_THINKING: tuple[str, ...] = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
# ``stopReason`` of an assistant message that ends a run well. Every other value
# (``error``, ``aborted``, ``length``, ``toolUse``, ``deferred``) leaves no full answer.
_STOP_OK = "stop"


def agent_dir() -> Path:
    """Pi's agent directory: ``$PI_CODING_AGENT_DIR`` if set, else ``~/.pi/agent``."""
    override = os.environ.get(AGENT_DIR_ENV)
    return Path(override).expanduser() if override else Path.home() / ".pi" / "agent"


def _text_of(message: dict) -> str:
    """The text blocks of a Pi message, joined. Thinking and tool calls are left out."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = [
        block["text"]
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    ]
    return "\n".join(part for part in parts if part)


def _assistant(messages: object) -> list[dict]:
    if not isinstance(messages, list):
        return []
    return [m for m in messages if isinstance(m, dict) and m.get("role") == "assistant"]


def _usage(messages: list[dict]) -> dict:
    """Tokens and cost of one agent run: the sum over its assistant messages. A cost
    of zero is left out: Pi reports zero for a model whose price it does not know."""
    totals: dict[str, float] = {"input_tokens": 0, "output_tokens": 0, "total_cost_usd": 0.0}
    for message in messages:
        usage = message.get("usage")
        if not isinstance(usage, dict):
            continue
        cost = usage.get("cost")
        for key, value in (
            ("input_tokens", usage.get("input")),
            ("output_tokens", usage.get("output")),
            ("total_cost_usd", cost.get("total") if isinstance(cost, dict) else None),
        ):
            if isinstance(value, int | float) and not isinstance(value, bool):
                totals[key] += value
    if not totals["total_cost_usd"]:
        del totals["total_cost_usd"]
    return totals


def _agent_end(data: dict) -> list[Event]:
    made = _assistant(data.get("messages"))
    if data.get("willRetry"):
        # Pi runs the turn again and that run's agent_end replaces this verdict. Until
        # then the round has no answer: a stream that stops here did not succeed.
        detail = made[-1].get("errorMessage") if made else None
        return [
            Event(
                "done",
                status="failed",
                error=clip(f"Pi was retrying the run: {detail or 'no reason given'}", 500),
                raw_type="agent_end:retry",
            )
        ]
    if not made:
        return [
            Event(
                "done",
                status="failed",
                error="the run ended with no assistant message",
                raw_type="agent_end",
            )
        ]
    last = made[-1]
    reason = str(last.get("stopReason") or "")
    text = _text_of(last) or None
    if reason == _STOP_OK:
        return [
            Event("done", text=text, status="succeeded", usage=_usage(made), raw_type="agent_end")
        ]
    detail = last.get("errorMessage")
    error = (
        f"{reason or 'no stop reason'}: {detail}"
        if detail
        else f"stop reason {reason or 'missing'}"
    )
    return [
        Event(
            "done",
            text=text,
            status="failed",
            error=clip(error, 500),
            usage=_usage(made),
            raw_type=f"agent_end:{reason}",
        )
    ]


def _tool_start(data: dict) -> list[Event]:
    name = str(data.get("toolName") or "?")
    args = data.get("args")
    command = args.get("command") if isinstance(args, dict) else None
    if name == "bash" and isinstance(command, str):
        return [Event("command", text=clip(command, 200), raw_type="tool_execution_start")]
    arguments = json.dumps(args if isinstance(args, dict) else {}, ensure_ascii=False)
    return [
        Event(
            "progress", text=f"tool: {name} {clip(arguments, 120)}", raw_type="tool_execution_start"
        )
    ]


def _tool_end(data: dict) -> list[Event]:
    if not data.get("isError"):
        return []
    result = data.get("result")
    detail = _text_of(result) if isinstance(result, dict) else ""
    name = str(data.get("toolName") or "?")
    return [
        Event(
            "progress",
            text=f"tool failed: {name} {clip(detail, 120)}".rstrip(),
            raw_type="tool_execution_end",
        )
    ]


class Pi:
    name = "pi"
    executable = "pi"
    manifest_paths: tuple[str, ...] = ()
    update_command = "pi update"
    redirect_env: tuple[str, ...] = ()
    efforts: tuple[str, ...] = PI_THINKING

    def decode(self, payload: object) -> SessionEvent:
        raise ValueError("pi sends cairn no session event; it is a peer of cairn invoke only")

    def current_id(self) -> str | None:
        """Always ``None``: cairn does not treat a Pi session as a caller."""
        return None

    def resume(self, session_id: str, fork: bool = False) -> list[str]:
        return ["pi", "--fork" if fork else "--session", session_id]

    def policy_argv(
        self,
        profile: str,
        native: tuple[str, ...] = (),
        profile_args: tuple[str, ...] | None = None,
    ) -> tuple[str, ...]:
        """The tool allowlist behind ``profile``. Pi takes no native override and no
        config profile, so both must be empty."""
        if native or profile_args:
            raise ValueError("pi takes a built-in profile only: review, edit or full")
        try:
            return TOOLS_BY_PROFILE[profile]
        except KeyError:
            known = ", ".join(TOOLS_BY_PROFILE)
            raise ValueError(f"unknown profile {profile!r}; choose {known}") from None

    def exec_argv(self, request: InvokeRequest) -> list[str]:
        """The ``pi --mode json`` argv: ``--session`` on a resume, ``--fork`` on a fork,
        a new session otherwise (Pi picks the id; the session header reports it)."""
        argv = [self.executable, "--mode", "json"]
        if request.resume:
            argv += ["--fork" if request.fork else "--session", request.resume]
        argv += self.policy_argv(request.profile, request.native_policy, request.profile_args)
        if request.route_argv:
            argv += request.route_argv  # names the provider and the model together
        elif request.model:
            argv += ["--model", request.model]
        if request.effort:
            argv += ["--thinking", request.effort]
        argv += request.extra
        if not request.prompt_via_stdin:
            # ``--`` ends option parsing, so a prompt may start with ``-``.
            argv += ["--", request.prompt]
        return argv

    def stdin_payload(self, prompt: str) -> bytes:
        """With no message argument, Pi takes piped stdin as the whole first prompt."""
        return prompt.encode("utf-8")

    def parse_event(self, line: str) -> list[Event]:
        """Map one ``pi --mode json`` stdout line to zero or more events."""
        line = line.strip()
        if not line:
            return []
        try:
            data = json.loads(line)
        except ValueError:
            return [Event("notice", text=f"non-JSON stdout: {clip(line, 500)}")]
        if not isinstance(data, dict):
            return [Event("notice", text=f"non-JSON stdout: {clip(line, 500)}")]
        kind = str(data.get("type") or "")
        if kind == "agent_start":
            # A new run of the same round: the verdict and the answer of an earlier run
            # no longer stand.
            return [Event("run_started", raw_type=kind)]
        if kind == "session":
            session = data.get("id")
            return [
                Event(
                    "thread_started",
                    thread_id=session if isinstance(session, str) else None,
                    raw_type=kind,
                )
            ]
        if kind == "message_end":
            message = data.get("message")
            if not isinstance(message, dict) or message.get("role") != "assistant":
                return []
            text = _text_of(message)
            return [Event("message", text=text, raw_type=kind)] if text else []
        if kind == "tool_execution_start":
            return _tool_start(data)
        if kind == "tool_execution_end":
            return _tool_end(data)
        if kind == "agent_end":
            return _agent_end(data)
        if kind == "agent_settled":
            if data.get("aborted"):
                return [Event("done", status="failed", error="the run was aborted", raw_type=kind)]
            return []
        if kind == "auto_retry_start":
            return [
                Event(
                    "notice",
                    text=f"retry {data.get('attempt')}/{data.get('maxAttempts')}: "
                    f"{data.get('errorMessage') or ''}".rstrip(),
                    raw_type=kind,
                )
            ]
        if kind == "auto_retry_end" and not data.get("success"):
            return [
                Event(
                    "notice", text=f"retries failed: {data.get('finalError') or ''}", raw_type=kind
                )
            ]
        if kind == "compaction_start":
            return [
                Event("progress", text=f"compaction: {data.get('reason') or ''}", raw_type=kind)
            ]
        if kind == "compaction_end" and data.get("errorMessage"):
            return [
                Event("notice", text=f"compaction failed: {data['errorMessage']}", raw_type=kind)
            ]
        return []

    def transcript_path(self, store: Path, thread_id: str, started: datetime | None) -> Path | None:
        """Always ``None``: no source adapter reads Pi's session files yet."""
        return None

    def self_check(self, model: str | None, effort: str | None, fast: bool) -> list[str]:
        """Problems with an effort/fast choice. Pi resolves the model name itself."""
        problems: list[str] = []
        if effort is not None and effort not in PI_THINKING:
            problems.append(
                f"effort {effort!r} is not a Pi thinking level; supported: {', '.join(PI_THINKING)}"
            )
        if fast:
            problems.append("fast mode is Codex-only")
        return problems

    def endpoint_route(self, target: EndpointTarget) -> EndpointRoute:
        """Load cairn's provider extension, hand it ``target`` and select its model."""
        if target.api not in PI_API_NAMES:
            raise ValueError(f"pi speaks {', '.join(PI_API_NAMES)}, not {target.api}")
        provider = f"cairn-{target.name}"
        window = target.context_tokens or DEFAULT_CONTEXT_TOKENS
        if window < MIN_CONTEXT_TOKENS:
            raise ValueError(
                f"context_tokens {window} is too small for pi: it keeps 4096 tokens free, "
                f"so a window under {MIN_CONTEXT_TOKENS} leaves no room for an answer"
            )
        described = {
            "provider": provider,
            "name": f"{target.name} (cairn endpoint)",
            "baseUrl": target.url,
            "api": PI_API_NAMES[target.api],
            "apiKey": "$" + ENDPOINT_KEY_ENV,  # Pi reads the variable; the key stays out
            "model": target.model,
            "contextWindow": window,
            "maxTokens": min(DEFAULT_MAX_OUTPUT_TOKENS, max(1, window // _OUTPUT_SHARE)),
        }
        return EndpointRoute(
            argv=(
                "-e",
                str(ENDPOINT_EXTENSION),
                "--provider",
                provider,
                "--model",
                f"{provider}/{target.model}",
            ),
            env={ENDPOINT_ENV: json.dumps(described)},
        )
