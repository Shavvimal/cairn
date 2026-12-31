from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

from ..jsonl import find_session_jsonl
from .base import (
    EndpointRoute,
    EndpointTarget,
    Event,
    InvokeRequest,
    SessionEvent,
    clip,
    decode_event,
)

# Shared profile -> Claude permission flags. These are tool-permission guarantees
# only, not an OS sandbox: Claude's own sandbox settings govern process isolation.
PERMISSIONS_BY_PROFILE: dict[str, tuple[str, ...]] = {
    "review": ("--permission-mode", "plan", "--disallowedTools", "Edit,Write,NotebookEdit"),
    "edit": ("--permission-mode", "acceptEdits"),
    "full": ("--permission-mode", "bypassPermissions"),
}
CLAUDE_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
# Deny rules that keep Claude's file tools away from SSH keys and dotenv files, for the
# user settings file. ``~/`` anchors at the home directory and ``//`` at the filesystem
# root, so each rule holds in every project (code.claude.com/docs/en/permissions, "How
# path patterns match", read 2026-12-31). ``.env.*`` also covers ``.env.example``.
SECRET_DENY_RULES: tuple[str, ...] = (
    "Read(~/.ssh/**)",
    "Edit(~/.ssh/**)",
    "Read(//**/.env)",
    "Read(//**/.env.*)",
    "Edit(//**/.env)",
    "Edit(//**/.env.*)",
)

# Config-profile ``extra_args`` rules (docs/routine-spec.md section 4.3). Flags checked
# against ``claude --help`` 2.1.312.
# The --permission-mode values each base may switch to: never a looser mode.
PROFILE_MODES: dict[str, tuple[str, ...] | None] = {
    "review": ("plan",),
    "edit": ("plan", "dontAsk", "acceptEdits"),
    "full": None,  # any value the CLI accepts
}
# Flags cairn invoke sets itself; a profile must not repeat or contradict them.
PROFILE_RESERVED_FLAGS = frozenset(
    {
        "-p",
        "--print",
        "--output-format",
        "--input-format",
        "--verbose",
        "--resume",
        "-r",
        "--continue",
        "-c",
        "--session-id",
        "--fork-session",
        "--model",
        "--effort",
        "--json-schema",
        "--",
    }
)
# Flags that skip every permission prompt, or that can add allow rules, hooks or an
# approval tool behind the base's back: only a ``full`` base may carry them.
PROFILE_FULL_ONLY_FLAGS = frozenset(
    {
        "--dangerously-skip-permissions",
        "--allow-dangerously-skip-permissions",
        "--settings",
        "--mcp-config",
        "--strict-mcp-config",
        "--permission-prompt-tool",
    }
)
_TOOL_LIST_FLAGS = ("--allowedTools", "--allowed-tools", "--disallowedTools", "--disallowed-tools")
_DISALLOWED_FLAGS = ("--disallowedTools", "--disallowed-tools")
_PAIRED_FLAGS = ("--permission-mode", *_TOOL_LIST_FLAGS)

# Model endpoints (``invoke.endpoints``): the variables that send Claude Code to another
# server that speaks the Anthropic Messages API. The set follows Ollama's own launcher
# (``ollama/ollama cmd/launch/claude.go``, read 2026-12-31) and ran live on Claude Code
# 2.1.358 against Ollama 0.40.26 that day.
# Other providers a shell or a settings file may have switched on: an empty value
# switches each off for this run.
ENDPOINT_PROVIDER_SWITCHES: tuple[str, ...] = (
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD",
    "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_USE_GATEWAY",
)
# Claude Code asks for a model per tier (a small one for titles and summaries, one for
# subagents). The endpoint serves none of Anthropic's, so every tier gets the round's.
# The names are those the 2.1.358 binary reads.
ENDPOINT_MODEL_TIERS: tuple[str, ...] = (
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)

# Inside the Codex macOS sandbox ``claude -p`` cannot read its login keychain and
# reports one of these. The runner matches them in stderr or the result text.
KEYCHAIN_MARKERS: tuple[str, ...] = ("Not logged in", "not authenticated")
KEYCHAIN_GUIDANCE = (
    "claude cannot reach its login keychain inside the Codex sandbox; "
    "rerun with escalated permissions or from the Claude host"
)


def claude_home() -> Path:
    """``$CLAUDE_CONFIG_DIR`` if set and non-empty, else ``~/.claude``.

    Claude Code 2.1.314 resolves its config directory the same way and reads the
    user instruction file from ``<config dir>/CLAUDE.md``.
    """
    home = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(home).expanduser() if home else Path.home() / ".claude"


def user_settings_path() -> Path:
    """The user settings file, which every Claude Code session of this user loads."""
    return claude_home() / "settings.json"


# Claude Code names a project directory after the working directory: every character
# outside ``[A-Za-z0-9]`` becomes ``-``. A name longer than this is cut and gets a hash
# of the full path (the hash is undocumented, so a reader globs the cut prefix).
PROJECT_DIR_NAME_LIMIT = 200
_PROJECT_DIR_NAME_ENV_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def claude_project_dir_name(path: Path | str) -> str:
    """The ``<config dir>/projects/<name>`` directory name for project root ``path``.

    ``CLAUDE_CODE_PROJECT_DIR_NAME`` replaces the name only when ``CLAUDE_CONFIG_DIR``
    is also set and the value is 1 to 64 letters, digits, ``-`` or ``_``, as Claude
    Code documents. Otherwise each character outside ``[A-Za-z0-9]`` becomes ``-``.
    The result can be longer than :data:`PROJECT_DIR_NAME_LIMIT`; the caller then
    matches the cut prefix. :func:`cairn.config.claude_slug` is a different rule (it
    replaces only ``/`` and ``.``) and stays as it is for the prefix derivation.
    """
    named = os.environ.get("CLAUDE_CODE_PROJECT_DIR_NAME") or ""
    if os.environ.get("CLAUDE_CONFIG_DIR") and _PROJECT_DIR_NAME_ENV_RE.match(named):
        return named
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def projects_root(store: Path) -> Path:
    """Where Claude Code keeps per-project directories (transcripts and auto memory).

    ``claude_home()/projects`` when ``CLAUDE_CONFIG_DIR`` is set, as Claude Code does;
    otherwise ``store``, the configured ``claude-code-sessions`` store the exporter reads.
    """
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        return claude_home() / "projects"
    return store


def check_profile_args(base: str, args: tuple[str, ...]) -> None:
    """Validate a config profile's ``extra_args`` for base ``base``.

    Raises ``ValueError`` with the reason.
    """
    if base not in PROFILE_MODES:
        raise ValueError(f"unknown base {base!r}; choose {', '.join(PROFILE_MODES)}")
    seen_mode = False
    index = 0
    while index < len(args):
        token = args[index]
        name = token.split("=", 1)[0] if token.startswith("--") else token
        if name in PROFILE_RESERVED_FLAGS:
            raise ValueError(f"{name} is set by cairn invoke; remove it")
        if name == "--max-budget-usd":
            raise ValueError(
                "--max-budget-usd is set from the routine's budget_usd_per_day; remove it"
            )
        if name in PROFILE_FULL_ONLY_FLAGS and base != "full":
            raise ValueError(f"{name} needs base 'full'")
        if name in _PAIRED_FLAGS and name != token:
            raise ValueError(f"write {name} and its value as two argv elements")
        if token in _PAIRED_FLAGS:
            if index + 1 >= len(args) or args[index + 1].startswith("-"):
                raise ValueError(f"{token} needs a value")
            value = args[index + 1]
            if token == "--permission-mode":
                if seen_mode:
                    raise ValueError("--permission-mode appears twice; keep one")
                seen_mode = True
                allowed = PROFILE_MODES[base]
                if allowed is not None and value not in allowed:
                    raise ValueError(
                        f"--permission-mode {value!r} would loosen base {base!r}; "
                        f"allowed: {', '.join(allowed)}"
                    )
                index += 2
                continue
            following = []
            cursor = index + 2
            while cursor < len(args) and not args[cursor].startswith("-"):
                following.append(args[cursor])
                cursor += 1
            if following:
                parts = ", ".join(repr(part) for part in (value, *following))
                raise ValueError(f"{token} takes one comma-joined string; join {parts} with ','")
            index += 2
            continue
        index += 1


def merge_profile_args(base_argv: tuple[str, ...], args: tuple[str, ...]) -> tuple[str, ...]:
    """The base's native flags merged with a profile's ``extra_args``.

    Rule A: a ``--permission-mode X`` in ``args`` replaces the base's mode value in
    place. Rule B: a ``--disallowedTools V`` is appended to the base's own
    ``--disallowedTools`` list when it has one. Everything else follows in order.
    """
    merged = list(base_argv)
    index = 0
    while index < len(args):
        token = args[index]
        value = args[index + 1] if index + 1 < len(args) else None
        if token == "--permission-mode" and value is not None and token in merged:
            merged[merged.index(token) + 1] = value
            index += 2
            continue
        if token in _DISALLOWED_FLAGS and value is not None:
            present = next((flag for flag in _DISALLOWED_FLAGS if flag in merged), None)
            if present is not None:
                at = merged.index(present) + 1
                merged[at] = f"{merged[at]},{value}"
                index += 2
                continue
        merged.append(token)
        index += 1
    return tuple(merged)


def _with_mode(argv: tuple[str, ...], native: tuple[str, ...]) -> tuple[str, ...]:
    """``argv`` with its ``--permission-mode`` value replaced by ``native``'s."""
    if "--permission-mode" not in native:
        return argv
    mode = native[native.index("--permission-mode") + 1]
    merged = list(argv)
    if "--permission-mode" in merged:
        merged[merged.index("--permission-mode") + 1] = mode
    else:
        merged[:0] = ["--permission-mode", mode]
    return tuple(merged)


def _assistant_events(message: object) -> list[Event]:
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    texts: list[str] = []
    tools: list[Event] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif block.get("type") == "tool_use":
            arguments = json.dumps(block.get("input") or {}, ensure_ascii=False)
            tools.append(
                Event(
                    "progress",
                    text=f"tool: {block.get('name', '?')} {clip(arguments, 120)}",
                    raw_type="assistant:tool_use",
                )
            )
    events = [Event("message", text="\n".join(texts), raw_type="assistant")] if texts else []
    return events + tools


class Claude:
    name = "claude"
    executable = "claude"
    manifest_paths: tuple[str, ...] = (".claude-plugin/plugin.json",)
    update_command = "/plugin update cairn@cairn, then /reload-plugins"
    redirect_env: tuple[str, ...] = ("ANTHROPIC_BASE_URL",)
    efforts: tuple[str, ...] = CLAUDE_EFFORTS

    def decode(self, payload: object) -> SessionEvent:
        return decode_event(self.name, payload)

    def current_id(self) -> str | None:
        # Claude Code exports CLAUDE_CODE_SESSION_ID to every child process (2.1.x);
        # CLAUDE_SESSION_ID is only a template variable substituted into skill text,
        # so it is accepted for callers that export it by hand.
        native = os.environ.get("CLAUDE_CODE_SESSION_ID")
        manual = os.environ.get("CLAUDE_SESSION_ID")
        if native and manual and native != manual:
            raise ValueError("conflicting Claude session hints; pass --session-id")
        return native or manual or None

    def resume(self, session_id: str, fork: bool = False) -> list[str]:
        return ["claude", "--resume", session_id, *(["--fork-session"] if fork else [])]

    def policy_argv(
        self,
        profile: str,
        native: tuple[str, ...] = (),
        profile_args: tuple[str, ...] | None = None,
    ) -> tuple[str, ...]:
        """The exact native permission flags.

        ``profile`` is a built-in base. ``profile_args`` is ``None`` for a built-in
        profile, else a config profile's ``extra_args``. For a built-in, ``native``
        replaces the whole tuple. For a config profile, the base is merged with the
        args and ``native`` replaces only the ``--permission-mode`` value, so the
        profile's allow and deny rules survive an explicit mode.
        """
        if native and profile_args is None:
            return native
        try:
            base = PERMISSIONS_BY_PROFILE[profile]
        except KeyError:
            known = ", ".join(PERMISSIONS_BY_PROFILE)
            raise ValueError(f"unknown profile {profile!r}; choose {known}") from None
        if profile_args is None:
            return base
        return _with_mode(merge_profile_args(base, profile_args), native)

    def exec_argv(self, request: InvokeRequest) -> list[str]:
        """The ``claude -p`` argv: ``--session-id`` for a fresh run, ``--resume`` otherwise
        (with ``--fork-session`` for a fork).

        A resume re-sends the permission flags, because ``claude -p`` does not keep
        them with the session.
        """
        if request.resume:
            identity = ["--resume", request.resume]
        elif request.session_id:
            identity = ["--session-id", request.session_id]
        else:
            raise ValueError("a fresh claude run needs a session_id chosen up front")
        argv = [
            self.executable,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            *identity,
            *self.policy_argv(request.profile, request.native_policy, request.profile_args),
        ]
        if request.model:
            argv += ["--model", request.model]
        if request.effort:
            argv += ["--effort", request.effort]
        if request.output_schema is not None:
            argv += ["--json-schema", request.output_schema.read_text(encoding="utf-8")]
        if request.fork:
            argv += ["--fork-session"]
        argv += request.extra
        if not request.prompt_via_stdin:
            # ``--disallowedTools`` (and any variadic flag in ``extra``) would swallow a
            # bare trailing prompt; ``--`` ends option parsing. Verified live on 2.1.301.
            argv += ["--", request.prompt]
        return argv

    def stdin_payload(self, prompt: str) -> bytes:
        """``claude -p`` with no prompt argument reads the raw prompt from stdin."""
        return prompt.encode("utf-8")

    def parse_event(self, line: str) -> list[Event]:
        """Map one ``claude -p --output-format stream-json`` line to zero or more events."""
        line = line.strip()
        if not line:
            return []
        try:
            data = json.loads(line)
        except ValueError:
            return [Event("notice", text=f"non-JSON stdout: {clip(line, 500)}")]
        if not isinstance(data, dict):
            return [Event("notice", text=f"non-JSON stdout: {clip(line, 500)}")]
        event_type = str(data.get("type") or "")
        if event_type == "system":
            if data.get("subtype") == "init":
                return [
                    Event(
                        "thread_started",
                        thread_id=data.get("session_id"),
                        text=data.get("model"),
                        raw_type="system:init",
                    )
                ]
            return []
        if event_type == "assistant":
            return _assistant_events(data.get("message"))
        if event_type == "result":
            subtype = str(data.get("subtype") or "")
            result = data.get("result")
            text = result if isinstance(result, str) else None
            succeeded = subtype == "success" and not data.get("is_error")
            usage = {key: data.get(key) for key in ("duration_ms", "total_cost_usd", "num_turns")}
            return [
                Event(
                    "done",
                    text=text,
                    status="succeeded" if succeeded else "failed",
                    error=None if succeeded else f"{subtype}: {(text or '')[:500]}",
                    usage=usage,
                    raw_type=f"result:{subtype}",
                )
            ]
        return []

    def transcript_path(self, store: Path, thread_id: str, started: datetime | None) -> Path | None:
        """The session's JSONL under the Claude projects store (``started`` is unused)."""
        return find_session_jsonl(store, thread_id)

    def self_check(self, model: str | None, effort: str | None, fast: bool) -> list[str]:
        """Problems with an effort/fast choice. Any model name is passed through."""
        problems: list[str] = []
        if effort is not None and effort not in CLAUDE_EFFORTS:
            problems.append(
                f"effort {effort!r} is not supported by claude; supported: "
                f"{', '.join(CLAUDE_EFFORTS)}"
            )
        if fast:
            problems.append("fast mode is Codex-only")
        return problems

    def endpoint_route(self, target: EndpointTarget) -> EndpointRoute:
        """The environment that sends ``claude -p`` to ``target`` and nowhere else.

        ``CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST`` keeps a base URL or a credential in a
        Claude settings file from replacing the route. Headers the shell adds to every
        Anthropic request (``ANTHROPIC_CUSTOM_HEADERS``, a gateway token for example) are
        cleared: they were written for another server. The claude.ai connectors and
        error reports stay off: neither belongs in a run on another party's model. The
        attribution header changes with each request, which defeats the prompt cache
        of a local server. Claude Code assumes its own context window for a model name
        it does not know, so the endpoint's ``context_tokens`` replaces that.
        """
        if target.api != "anthropic-messages":
            raise ValueError(f"claude speaks anthropic-messages, not {target.api}")
        env = {
            "ANTHROPIC_BASE_URL": target.url,
            "ANTHROPIC_AUTH_TOKEN": target.key,
            "ANTHROPIC_API_KEY": "",
            "ANTHROPIC_CUSTOM_HEADERS": "",
            "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
            **dict.fromkeys(ENDPOINT_PROVIDER_SWITCHES, ""),
            **dict.fromkeys(ENDPOINT_MODEL_TIERS, target.model),
            "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
            "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
            "DISABLE_ERROR_REPORTING": "1",
        }
        if target.context_tokens:
            env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(target.context_tokens)
        return EndpointRoute(env=env)


def keychain_failure(text: str) -> bool:
    """Whether ``text`` (stderr or a result) shows the keychain-unreachable login failure."""
    low = text.lower()
    return any(marker.lower() in low for marker in KEYCHAIN_MARKERS)
