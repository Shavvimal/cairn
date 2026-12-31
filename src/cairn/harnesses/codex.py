import json
import os
import selectors
import subprocess
import time
import tomllib
from datetime import datetime, timedelta
from pathlib import Path

from .base import (
    ENDPOINT_KEY_ENV,
    EndpointRoute,
    EndpointTarget,
    Event,
    InvokeRequest,
    SessionEvent,
    clip,
    decode_event,
)
from .codex_models import (
    check_codex_invocation,
    codex_home,
    load_codex_model_catalog,
    models_cache_path,
)

# Shared profile -> Codex sandbox mode. Every run also gets approval_policy="never",
# so no approval prompt can stall a headless run.
SANDBOX_BY_PROFILE: dict[str, str] = {
    "review": "read-only",
    "edit": "workspace-write",
    "full": "danger-full-access",
}
_APPROVAL_NEVER = ("-c", 'approval_policy="never"')

# Config-profile ``extra_args`` rules (docs/routine-spec.md section 4.3), checked against
# ``codex exec --help`` and ``codex exec resume --help`` 0.164.0. Only extra writable
# directories and config overrides; never a key cairn sets or one that loosens the sandbox.
PROFILE_CONFIG_FLAGS = ("-c", "--config")
PROFILE_FORBIDDEN_KEYS = frozenset(
    {
        "sandbox_mode",
        "approval_policy",
        "model",
        "model_provider",
        "model_reasoning_effort",
        "service_tier",
        "profile",
        # The permission profile is cairn's to choose: see SECRET_PROFILES.
        "default_permissions",
        "permissions",
    }
)
# A Codex sandbox mode (``-s``) has no file deny rule; a permission profile has. So
# ``cairn invoke deny-secrets`` writes one profile per base into Codex's config, and a
# round names it in place of ``-s`` when the config defines it. Checked live on codex
# 0.180.0 (macOS, 2026-12-31): ``-c default_permissions="NAME"`` holds for a fresh run
# and a resume, also when ``sandbox_mode`` is set elsewhere, and ``-s`` switches the
# profile off. ``full`` has no profile: Codex lets none extend ``:danger-full-access``.
SECRET_PROFILES: dict[str, str] = {"review": "cairn-review", "edit": "cairn-edit"}
SECRET_PROFILE_PARENTS: dict[str, str] = {"cairn-review": ":read-only", "cairn-edit": ":workspace"}
_PROGRESS_ITEMS = ("mcp_tool_call", "web_search", "collab_tool_call")


def _sandbox_mode(profile: str, native: tuple[str, ...]) -> str:
    """The sandbox mode a request runs under: an explicit ``-s``/``--sandbox`` wins."""
    for index, arg in enumerate(native):
        if arg in ("-s", "--sandbox") and index + 1 < len(native):
            return native[index + 1]
        if arg.startswith("--sandbox="):
            return arg.split("=", 1)[1]
    try:
        return SANDBOX_BY_PROFILE[profile]
    except KeyError:
        known = ", ".join(SANDBOX_BY_PROFILE)
        raise ValueError(f"unknown profile {profile!r}; choose {known}") from None


def config_path() -> Path:
    """Codex's user config file."""
    return codex_home() / "config.toml"


def secret_profile(profile: str) -> str | None:
    """The permission profile that holds the secret deny rules for built-in ``profile``,
    when Codex's config defines it; else ``None`` (no such base, no config, no profile)."""
    name = SECRET_PROFILES.get(profile)
    if name is None:
        return None
    try:
        data = tomllib.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    permissions = data.get("permissions")
    return (
        name if isinstance(permissions, dict) and isinstance(permissions.get(name), dict) else None
    )


def _sandbox_policy(
    profile: str, native: tuple[str, ...], profile_args: tuple[str, ...] | None
) -> tuple[str, str]:
    """The flag pair that sets the sandbox of a round: the secret permission profile
    when one is installed, else the sandbox mode. An explicit ``--sandbox`` is the
    caller's choice and keeps the mode. So does a config profile with ``--add-dir``:
    that flag and a permission profile have no run on record together."""
    mode = _sandbox_mode(profile, native)
    explicit = any(arg in ("-s", "--sandbox") or arg.startswith("--sandbox=") for arg in native)
    if not explicit and "--add-dir" not in (profile_args or ()):
        name = secret_profile(profile)
        if name is not None:
            return ("-c", f'default_permissions="{name}"')
    return ("-s", mode)


def check_profile_args(base: str, args: tuple[str, ...]) -> None:
    """Validate a config profile's ``extra_args``: ``--add-dir DIR`` and ``-c KEY=VALUE``
    pairs only. Raises ``ValueError`` with the reason."""
    if base not in SANDBOX_BY_PROFILE:
        raise ValueError(f"unknown base {base!r}; choose {', '.join(SANDBOX_BY_PROFILE)}")
    index = 0
    while index < len(args):
        token = args[index]
        if token not in ("--add-dir", *PROFILE_CONFIG_FLAGS):
            raise ValueError(
                f"codex extra_args allow only --add-dir DIR and -c KEY=VALUE; got {token!r}"
            )
        if index + 1 >= len(args):
            raise ValueError(f"{token} needs a value")
        value = args[index + 1]
        if token in PROFILE_CONFIG_FLAGS:
            key = value.split("=", 1)[0].strip()
            if "=" not in value or not key:
                raise ValueError(f"{token} takes KEY=VALUE; got {value!r}")
            if key.split(".", 1)[0] in PROFILE_FORBIDDEN_KEYS:
                raise ValueError(
                    f"-c {key}=... is set by cairn invoke or would loosen the sandbox; remove it"
                )
        index += 2


def split_profile_args(args: tuple[str, ...]) -> tuple[tuple[str, ...], list[str]]:
    """``(config pairs, add-dir directories)`` of a profile's args, for a resume."""
    config: list[str] = []
    dirs: list[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        value = args[index + 1] if index + 1 < len(args) else ""
        if token == "--add-dir":
            dirs.append(value)
        else:
            config += [token, value]
        index += 2
    return tuple(config), dirs


def resume_warnings(profile_args: tuple[str, ...] | None) -> list[str]:
    """One warning per ``--add-dir`` a ``codex exec resume`` round cannot take."""
    if not profile_args:
        return []
    return [
        f"codex resume cannot take --add-dir; {folder} is not writable this round"
        for folder in split_profile_args(profile_args)[1]
    ]


def _codex_item_events(event_type: str, item: dict) -> list[Event]:
    item_type = str(item.get("type") or "")
    raw = f"{event_type}:{item_type}"
    completed = event_type == "item.completed"
    if item_type == "agent_message":
        if completed:
            return [Event("message", text=str(item.get("text") or ""), raw_type=raw)]
        return []
    if item_type == "error":
        if completed:
            # Not a failure: codex 0.160 emits hooks-deprecation errors at the start
            # of every stream. Only turn.failed or a top-level error fail a run.
            return [Event("notice", text=str(item.get("message") or ""), raw_type=raw)]
        return []
    if item_type == "command_execution":
        command = clip(str(item.get("command") or ""), 200)
        if event_type == "item.started":
            return [Event("progress", text=f"run: {command}", raw_type=raw)]
        if completed:
            return [
                Event("progress", text=f"exit {item.get('exit_code')}: {command}", raw_type=raw)
            ]
        return []
    if item_type == "file_change":
        if not completed:
            return []
        changes = item.get("changes") or []
        parts = [
            f"{change.get('kind', 'update')} {change.get('path', '?')}"
            for change in changes
            if isinstance(change, dict)
        ]
        return [Event("progress", text=f"edit: {clip(', '.join(parts), 200)}", raw_type=raw)]
    if item_type == "todo_list":
        if event_type not in ("item.updated", "item.completed"):
            return []
        steps = [
            f"[{'x' if step.get('completed') else ' '}] {step.get('text', '')}"
            for step in item.get("items") or []
            if isinstance(step, dict)
        ]
        return [Event("progress", text=f"plan: {'; '.join(steps)}", raw_type=raw)]
    if item_type == "reasoning":
        if not completed:
            return []
        return [
            Event(
                "progress",
                text=f"thinking: {clip(str(item.get('text') or ''), 200)}",
                raw_type=raw,
            )
        ]
    if item_type in _PROGRESS_ITEMS:
        if not completed:
            return []
        detail = item.get("query") or item.get("tool") or item.get("prompt") or ""
        server = item.get("server")
        if server:
            detail = f"{server}.{detail}"
        return [Event("progress", text=f"{item_type}: {clip(str(detail), 200)}", raw_type=raw)]
    return []


class Codex:
    name = "codex"
    executable = "codex"
    manifest_paths: tuple[str, ...] = ("plugin.json", ".codex-plugin/plugin.json")
    update_command = (
        "codex plugin marketplace upgrade cairn; codex plugin add cairn@cairn; restart Codex"
    )
    # No variable is named: none was checked on a live Codex.
    redirect_env: tuple[str, ...] = ()
    # Codex takes any effort string; the model's own catalogue names the valid ones.
    efforts: tuple[str, ...] = ()

    def decode(self, payload: object) -> SessionEvent:
        # Event identity is authoritative. Nested client processes can inherit
        # stale CODEX_* IDs; never substitute those for the payload's session_id.
        return decode_event(self.name, payload)

    def current_id(self) -> str | None:
        thread = os.environ.get("CODEX_THREAD_ID")
        session = os.environ.get("CODEX_SESSION_ID")
        if thread and session and thread != session:
            raise ValueError("conflicting Codex session hints; pass --session-id")
        return thread or session or None

    def resume(self, session_id: str, fork: bool = False) -> list[str]:
        return ["codex", "fork" if fork else "resume", session_id]

    def policy_argv(
        self,
        profile: str,
        native: tuple[str, ...] = (),
        profile_args: tuple[str, ...] | None = None,
    ) -> tuple[str, ...]:
        """The exact native sandbox flags: ``native`` when given, else the profile's.

        With a config profile (``profile_args`` not ``None``) an explicit ``-s`` only
        replaces the sandbox mode; the profile's ``--add-dir`` and ``-c`` pairs follow.
        A ``review`` or ``edit`` round names the secret permission profile in place of
        ``-s`` when Codex's config defines it (:func:`secret_profile`).
        """
        if profile_args is None:
            if native:
                return native
            return _sandbox_policy(profile, (), None)
        return (*_sandbox_policy(profile, native, profile_args), *profile_args)

    def exec_argv(self, request: InvokeRequest) -> list[str]:
        """The ``codex exec`` argv for a fresh run, or ``codex exec resume`` for a resume
        (``codex exec fork`` for a fork, which takes exactly the options of a resume).

        Resume has no ``-C`` and no ``-s``: the runner starts it in the recorded cwd,
        and the sandbox is re-asserted with ``-c sandbox_mode=...`` (or the secret
        permission profile) so a resume can never silently widen it.
        """
        options: list[str] = [*request.route_argv]
        if request.model:
            options += ["-m", request.model]
        if request.effort:
            # json.dumps quotes it as a TOML string, so no value can end the string early.
            options += ["-c", f"model_reasoning_effort={json.dumps(request.effort)}"]
        if request.fast:
            options += ["--enable", "fast_mode", "-c", 'service_tier="priority"']
        outputs: list[str] = []
        if request.output_schema is not None:
            outputs += ["--output-schema", str(request.output_schema)]
        if request.last_message_path is not None:
            outputs += ["-o", str(request.last_message_path)]
        prompt = "-" if request.prompt_via_stdin else request.prompt
        if request.resume:
            flag, value = _sandbox_policy(
                request.profile, request.native_policy, request.profile_args
            )
            # A resume takes no ``-s``: the mode goes in as a config key.
            sandbox = value if flag == "-c" else f'sandbox_mode="{value}"'
            return [
                self.executable,
                "exec",
                "fork" if request.fork else "resume",
                "--json",
                "--skip-git-repo-check",
                "-c",
                sandbox,
                *_APPROVAL_NEVER,
                *split_profile_args(request.profile_args or ())[0],
                *options,
                *outputs,
                *request.extra,
                request.resume,
                prompt,
            ]
        return [
            self.executable,
            "exec",
            "--json",
            "--skip-git-repo-check",
            *self.policy_argv(request.profile, request.native_policy, request.profile_args),
            *_APPROVAL_NEVER,
            *options,
            "-C",
            str(request.cwd),
            *outputs,
            *request.extra,
            prompt,
        ]

    def stdin_payload(self, prompt: str) -> bytes:
        """A ``-`` prompt makes ``codex exec`` read the raw prompt from stdin."""
        return prompt.encode("utf-8")

    def parse_event(self, line: str) -> list[Event]:
        """Map one ``codex exec --json`` stdout line to zero or more events."""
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
        if event_type == "thread.started":
            return [Event("thread_started", thread_id=data.get("thread_id"), raw_type=event_type)]
        if event_type in ("item.started", "item.updated", "item.completed"):
            item = data.get("item")
            return _codex_item_events(event_type, item) if isinstance(item, dict) else []
        if event_type == "turn.completed":
            usage = data.get("usage")
            return [
                Event(
                    "done",
                    status="succeeded",
                    usage=usage if isinstance(usage, dict) else None,
                    raw_type=event_type,
                )
            ]
        if event_type == "turn.failed":
            error = data.get("error")
            message = error.get("message") if isinstance(error, dict) else error
            return [Event("done", status="failed", error=str(message or ""), raw_type=event_type)]
        if event_type == "error":
            message = data.get("message") or data.get("error") or ""
            return [Event("done", status="failed", error=str(message), raw_type=event_type)]
        return []

    def transcript_path(self, store: Path, thread_id: str, started: datetime | None) -> Path | None:
        """The rollout file for ``thread_id``: the start day's folder, the day before, then a scan."""
        pattern = f"rollout-*-{thread_id}.jsonl"
        day = (started.astimezone() if started else datetime.now().astimezone()).date()
        for candidate_day in (day, day - timedelta(days=1)):
            folder = store / f"{candidate_day:%Y}" / f"{candidate_day:%m}" / f"{candidate_day:%d}"
            matches = sorted(folder.glob(pattern), key=lambda p: p.stat().st_mtime)
            if matches:
                return matches[-1]
        if not store.is_dir():
            return None
        matches = sorted(store.rglob(pattern), key=lambda p: p.stat().st_mtime)
        return matches[-1] if matches else None

    def self_check(self, model: str | None, effort: str | None, fast: bool) -> list[str]:
        """Problems with the model/effort/fast choice against the live Codex model cache."""
        catalog = load_codex_model_catalog()
        if not catalog:
            return [
                f"no Codex model cache at {models_cache_path()}; run `codex` once "
                "or pass --skip-self-check"
            ]
        return check_codex_invocation(model, effort, fast, catalog)

    def endpoint_route(self, target: EndpointTarget) -> EndpointRoute:
        """``-c`` overrides that define one model provider for this run and select it.

        Codex speaks the Responses API to a provider (``wire_api``), and reads the key
        from the variable ``env_key`` names. The provider is named after the endpoint
        with a ``cairn-`` prefix, so it never replaces one of the user's own. Nothing
        is written to the Codex config. The shape follows Ollama's own launcher
        (``ollama/ollama cmd/launch/codex.go``, read 2026-12-31) and ran live on Codex
        0.180.0 against Ollama 0.40.26 that day. Codex has no metadata for a model it
        does not know and says so in a warning; ``context_tokens`` gives it the window.
        """
        if target.api != "openai-responses":
            raise ValueError(f"codex speaks openai-responses, not {target.api}")
        provider = f"cairn-{target.name}"
        table = f"model_providers.{provider}"
        pairs = [
            f"model_provider={json.dumps(provider)}",
            f"{table}.name={json.dumps(f'{target.name} (cairn endpoint)')}",
            f"{table}.base_url={json.dumps(target.url)}",
            f'{table}.wire_api="responses"',
            f"{table}.env_key={json.dumps(ENDPOINT_KEY_ENV)}",
        ]
        if target.context_tokens:
            pairs.append(f"model_context_window={target.context_tokens}")
        return EndpointRoute(argv=tuple(arg for pair in pairs for arg in ("-c", pair)))

    def plugin_enabled(self, cwd: str) -> bool:
        """Conservative guard for our user-level fallback after disable/removal."""
        home = codex_home()
        enabled = False
        layers = [
            home / "config.toml",
            *[p / ".codex/config.toml" for p in reversed((Path(cwd), *Path(cwd).parents))],
        ]
        for path in layers:
            if path.is_file():
                data = tomllib.loads(path.read_text())
                value = data.get("plugins", {}).get("cairn@cairn", {}).get("enabled")
                if value is not None:
                    enabled = value is True
        cache = home / "plugins/cache/cairn/cairn"
        return enabled and any(cache.glob("*/.codex-plugin/plugin.json"))

    def inspect_hooks(self, cwd: str) -> list[dict]:
        """Read the client's actual loaded hooks and trust state via its local API."""
        process = subprocess.Popen(
            ["codex", "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=False,
        )
        assert process.stdin is not None and process.stdout is not None
        stdin, stdout = process.stdin, process.stdout
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        buffer = b""

        def call(identifier: int, method: str, params: dict) -> dict:
            nonlocal buffer
            stdin.write(
                (json.dumps({"id": identifier, "method": method, "params": params}) + "\n").encode()
            )
            stdin.flush()
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    response = json.loads(line)
                    if response.get("id") == identifier:
                        if "error" in response:
                            raise RuntimeError(str(response["error"]))
                        return response["result"]
                if selector.select(max(0, deadline - time.monotonic())):
                    chunk = os.read(stdout.fileno(), 65536)
                    if not chunk:
                        raise RuntimeError("Codex app-server closed before answering")
                    buffer += chunk
            raise RuntimeError("Codex hook inspection timed out; no registration changed")

        try:
            call(1, "initialize", {"clientInfo": {"name": "cairn", "version": "1"}})
            result = call(2, "hooks/list", {"cwds": [cwd]})
            items = result.get("data", [])
            if not items or any(item.get("errors") for item in items):
                raise RuntimeError(f"Cannot inspect Codex hooks: {items}")
            return [hook for item in items for hook in item.get("hooks", [])]
        finally:
            selector.close()
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            process.stdin.close()
            process.stdout.close()
