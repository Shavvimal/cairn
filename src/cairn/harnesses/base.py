"""What every harness adapter shares: the event and request types, the adapter
protocol, and the checks on a hook payload and on an error text."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

# The variable that holds the endpoint's key in the environment of a peer that runs on
# a model endpoint. A route names the variable; the key itself never goes into an argv.
ENDPOINT_KEY_ENV = "CAIRN_ENDPOINT_KEY"

# Substrings in a peer's stderr or error text that mark a request the service
# rejected (bad model, bad auth). Retrying the same request cannot succeed.
CLIENT_ERROR_MARKERS: tuple[str, ...] = (
    '"status":400',
    '"status":401',
    '"status":403',
    '"status":422',
    "invalid_request_error",
    "model is not support",
    "authentication",
    # An OpenAI- or Anthropic-style error body of a model server (seen from Ollama
    # through Pi 1.11.0: an unknown model).
    "not_found_error",
    # agy: an unknown --model, or no cached login (verified live on 1.4.6)
    "invalid model selection",
    "not logged into antigravity",
)


def is_client_error(text: str) -> bool:
    """Whether ``text`` carries one of :data:`CLIENT_ERROR_MARKERS` (case-insensitive)."""
    low = text.lower()
    return any(marker.lower() in low for marker in CLIENT_ERROR_MARKERS)


def clip(text: str, limit: int) -> str:
    """``text`` on one line, cut to ``limit`` characters with a trailing ``...``."""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


@dataclass(frozen=True)
class SessionEvent:
    harness: str
    source: str
    session_id: str
    transcript_path: str | None
    cwd: str
    event: str


@dataclass(frozen=True)
class InvokeRequest:
    """One headless peer run, fully resolved (no config lookups left to do).

    ``native_policy`` holds explicit native permission flags (for example
    ``("-s", "read-only")`` or ``("--permission-mode", "plan")``); empty means
    derive them from ``profile``. ``resume`` is the thread id to continue, or
    ``None`` for a fresh run. ``session_id`` is the id chosen up front (Claude
    only). With ``prompt_via_stdin`` the prompt is not put on the command line.
    ``log_path`` is where the peer writes its own diagnostic log when its CLI can
    be told to (agy ``--log-file``); ``None`` leaves the peer's default.
    ``profile`` is always a built-in base. ``profile_args`` is ``None`` for a
    built-in profile, else the config profile's native ``extra_args`` (rendered).
    ``fork`` continues ``resume`` in a new thread. ``route_argv`` holds the flags of
    the round's :class:`EndpointRoute`, empty on the peer's own service.
    """

    peer: str
    prompt: str
    cwd: Path
    profile: str
    native_policy: tuple[str, ...]
    model: str | None
    effort: str | None
    fast: bool
    timeout_s: int
    resume: str | None
    session_id: str | None
    output_schema: Path | None
    last_message_path: Path | None
    prompt_via_stdin: bool
    extra: tuple[str, ...]
    log_path: Path | None = None
    profile_args: tuple[str, ...] | None = None
    fork: bool = False
    route_argv: tuple[str, ...] = ()


@dataclass(frozen=True)
class Event:
    """One normalised event from a peer's JSON stream.

    ``kind`` is ``thread_started`` | ``run_started`` | ``message`` | ``progress`` |
    ``command`` | ``file_written`` | ``denied`` | ``notice`` | ``done``. ``status``
    (``succeeded`` | ``failed``) is set on ``done`` only. ``run_started`` says that the
    peer began the round's work again, so an earlier verdict and answer no longer stand.
    ``raw_type`` keeps the native event type for logs and status lines.
    """

    kind: str
    text: str | None = None
    thread_id: str | None = None
    status: str | None = None
    error: str | None = None
    usage: dict | None = None
    raw_type: str = ""


@dataclass(frozen=True)
class EndpointTarget:
    """A model endpoint resolved for one round of one harness: the wire API the two
    share (``api``, one of :data:`cairn.registry.WIRE_APIS`), the URL a client of that
    API is given, the model id, and the key. ``key`` is the endpoint's own name when
    the server needs none. It knows nothing of any CLI: a harness adapter turns it
    into an :class:`EndpointRoute`."""

    name: str
    api: str
    url: str
    model: str
    key: str = field(repr=False)
    context_tokens: int | None = None


@dataclass(frozen=True)
class EndpointRoute:
    """How one harness reaches one :class:`EndpointTarget`: flags for its argv and
    variables for its environment. The variables can hold the key, so a route is
    never recorded; the round keeps the endpoint's name, API and URL."""

    argv: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict, repr=False)


@runtime_checkable
class EndpointRouter(Protocol):
    """The part of an adapter that turns a model endpoint into its own CLI's form.
    A harness has it when its registry row names an ``endpoint_apis`` entry.

    ``redirect_env`` names the variables that send the CLI to another server when the
    shell sets them (``ANTHROPIC_BASE_URL`` for Claude Code). The runner warns when a
    round on the peer's own service starts with one of them set, because that round
    runs elsewhere while its record says it did not. ``efforts`` holds the effort
    values the CLI itself takes, whatever the model; empty means the CLI takes any
    value and the model decides.
    """

    redirect_env: tuple[str, ...]
    efforts: tuple[str, ...]

    def endpoint_route(self, target: EndpointTarget) -> EndpointRoute:
        """The route to ``target``. The runner puts ``target.key`` in the peer's
        environment as :data:`ENDPOINT_KEY_ENV`, so a route names that variable and
        never holds the key in its argv. Raises ``ValueError`` for a target it cannot
        route: a wire API outside its registry row, a context window its CLI cannot
        use. The adapter's own ``exec_argv`` must put
        ``InvokeRequest.route_argv`` in every argv it builds (fresh, resume, fork); a
        route may name the model, and ``exec_argv`` then leaves out its own model flag.
        """
        ...


class Harness(Protocol):
    name: str
    manifest_paths: tuple[str, ...]
    update_command: str
    executable: str

    def decode(self, payload: object) -> SessionEvent: ...
    def current_id(self) -> str | None: ...
    def resume(self, session_id: str, fork: bool = False) -> list[str]: ...
    def exec_argv(self, request: InvokeRequest) -> list[str]: ...
    def stdin_payload(self, prompt: str) -> bytes: ...
    def policy_argv(
        self,
        profile: str,
        native: tuple[str, ...] = (),
        profile_args: tuple[str, ...] | None = None,
    ) -> tuple[str, ...]: ...
    def parse_event(self, line: str) -> list[Event]: ...
    def transcript_path(
        self, store: Path, thread_id: str, started: datetime | None
    ) -> Path | None: ...
    def self_check(self, model: str | None, effort: str | None, fast: bool) -> list[str]: ...


def decode_event(name: str, payload: object) -> SessionEvent:
    if not isinstance(payload, dict):
        raise ValueError("hook input must be an object")
    if payload.get("hook_event_name") != "SessionEnd":
        raise ValueError("expected a SessionEnd event")
    for key in ("session_id", "cwd"):
        if not isinstance(payload.get(key), str) or not payload[key].strip():
            raise ValueError(f"hook requires a nonempty {key}")
        if any(ord(c) < 32 for c in payload[key]):
            raise ValueError(f"invalid {key}")
    transcript = payload.get("transcript_path")
    if transcript is not None and (
        not isinstance(transcript, str) or not Path(transcript).is_absolute()
    ):
        raise ValueError("transcript_path must be an absolute path or null")
    if not Path(payload["cwd"]).is_absolute():
        raise ValueError("cwd must be absolute")
    return SessionEvent(name, name, payload["session_id"], transcript, payload["cwd"], "SessionEnd")


__all__ = [
    "CLIENT_ERROR_MARKERS",
    "ENDPOINT_KEY_ENV",
    "EndpointRoute",
    "EndpointRouter",
    "EndpointTarget",
    "Event",
    "Harness",
    "InvokeRequest",
    "SessionEvent",
    "clip",
    "decode_event",
    "is_client_error",
]
