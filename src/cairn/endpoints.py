"""Model endpoints: which harness can run on which, and one endpoint resolved for one
round (``cairn invoke <peer> --endpoint <name>``).

Two tables meet here and nowhere else. An endpoint of the config
(:class:`cairn.config.EndpointSpec`) lists the wire APIs its server speaks, each with
its URL. A harness row (:class:`cairn.registry.HarnessSpec`) lists the wire APIs its
CLI can be pointed at. A harness can run on an endpoint when the lists share an API;
the first one the harness names wins. So a new endpoint is a config entry, a new
harness is a registry row and an adapter, and neither names the other.

:func:`target_for` turns the pair into an :class:`cairn.harnesses.EndpointTarget`, the
value an adapter turns into its own flags and variables. :func:`probe` says whether
the server answers: a peer started against a server that is off spends minutes in its
own retries and then fails with an error that names neither the endpoint nor the fix.

Two listings read the same join. :func:`matrix` is every harness against every
endpoint, each pair with what it can do now (``cairn invoke matrix``). :func:`discover`
asks a server that is in no config yet which wire APIs it serves, so that a new
endpoint is written from what the server says (``cairn invoke discover``).
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import secrets
import shutil
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import urlsplit

from .config import (
    INVOKE_PEERS,
    PROFILES,
    ConfigError,
    EndpointSpec,
    InvokePolicy,
    PeerPolicy,
    endpoint_url,
    resolve_profile,
)
from .harnesses import EndpointRoute, EndpointRouter, EndpointTarget, Event, get_harness
from .peer_env import engine_owned
from .registry import HARNESS_BY_NAME

# How long one probe waits for the connection, and again for each read of the answer.
PROBE_TIMEOUT_S = 3.0
# How many servers a listing asks at once.
PROBE_WORKERS = 8
# Statuses that say the server behind a gateway is not there or not ready.
_NOT_SERVING = (502, 503, 504)
_DEFAULT_PORTS = {"http": 80, "https": 443}
# The shortest key cairn takes from an ``api_key_env`` variable. cairn looks for the key
# in what a peer prints, to keep it out of the records, and a shorter string would match
# ordinary text.
MIN_SECRET_CHARS = 8
REDACTED = "<endpoint key>"
WITHHELD = "<withheld: this shell does not hold the key of the round>"
# The shortest start of the key that cairn takes out at the very end of a text: output
# that stopped inside the key.
_MIN_KEY_PART = 4

# What one pair of the matrix (a harness on an endpoint) can do now.
READY = "ready"  # nothing known stops a round
UNCHECKED = "unchecked"  # the pair can run; the server was not asked
BLOCKED = "blocked"  # the pair can run once its notes are dealt with
REFUSED = "refused"  # the harness and the endpoint share no wire API

# Where a client of each wire API sends a request: what the URL it is given adds to the
# server root, and the route below that URL. An Anthropic client is given the root, an
# OpenAI client the URL that ends in /v1.
API_ROUTES: Mapping[str, tuple[str, str]] = {
    "anthropic-messages": ("", "/v1/messages"),
    "openai-responses": ("/v1", "/responses"),
    "openai-chat": ("/v1", "/chat/completions"),
}
MODELS_ROUTE = "/v1/models"
# A route that no server has. Its answer is the control: a server that answers a real
# route the same way says nothing about that route (a gateway that checks the key
# first, a site that answers every path).
CONTROL_ROUTE = "/v1/cairn-no-such-route"
# A model list larger than this is not read to its end.
MODELS_BODY_LIMIT = 1_000_000
# Statuses that say the route is not there, and statuses that say nothing about it
# (a proxy that wants a login, a timeout, a rate limit, a gateway with no server).
_NO_ROUTE = (404, 405)
_SAYS_NOTHING = (407, 408, 429, *_NOT_SERVING)


def wire_api(peer: str, endpoint: EndpointSpec) -> str | None:
    """The wire API ``peer`` uses on ``endpoint``: the first one its registry row names
    that the endpoint serves. ``None`` when they share none."""
    return next((api for api in HARNESS_BY_NAME[peer].endpoint_apis if api in endpoint.apis), None)


def peers_for(endpoint: EndpointSpec) -> tuple[str, ...]:
    """The peers that can run on ``endpoint``, in the order of the peer listings."""
    return tuple(peer for peer in INVOKE_PEERS if wire_api(peer, endpoint) is not None)


def mismatch(peer: str, endpoint: EndpointSpec) -> str:
    """Why ``peer`` cannot run on ``endpoint``, and which peers can."""
    drives = HARNESS_BY_NAME[peer].endpoint_apis
    able = ", ".join(peers_for(endpoint)) or "none"
    if not drives:
        return (
            f"{peer} cannot run on a model endpoint: its CLI has no setting for another "
            f"model server. Peers that can use {endpoint.name}: {able}"
        )
    return (
        f"endpoint {endpoint.name} serves {', '.join(endpoint.apis)}; {peer} needs "
        f"{' or '.join(drives)}. Peers that can use it: {able}"
    )


def resolve_model(endpoint: EndpointSpec, asked: str | None) -> str:
    """The model id for a new choice of model: ``asked``, else the endpoint's default,
    with a short name of ``endpoint.models`` replaced by its id. A model id a thread
    already recorded is not passed through here again: an id can equal a short name.
    Raises ``ValueError`` when neither names a model."""
    name = asked or endpoint.model
    if not name:
        raise ValueError(
            f"endpoint {endpoint.name} has no default model; pass --model or set "
            f"invoke.endpoints.{endpoint.name}.model"
        )
    return endpoint.models.get(name, name)


def _map_strings(value: Any, change: Callable[[str], str]) -> Any:
    """A decoded JSON ``value`` with ``change`` applied to every string in it, the names
    of object members included."""
    if isinstance(value, str):
        return change(value)
    if isinstance(value, list):
        return [_map_strings(item, change) for item in value]
    if isinstance(value, dict):
        return {change(key): _map_strings(item, change) for key, item in value.items()}
    return value


def _saying(event: Event, text: str) -> Event:
    """``event`` with ``text`` in place of what it says. What it is stays."""
    return replace(
        event,
        text=text if event.text else event.text,
        error=text if event.error else event.error,
    )


def _key_fault(key: str) -> str | None:
    """Why cairn cannot take ``key`` as an endpoint key, or ``None``."""
    if len(key) < MIN_SECRET_CHARS:
        return (
            f"is shorter than {MIN_SECRET_CHARS} characters; cairn could not tell it from "
            "ordinary text in the records. A server that needs no key takes no api_key_env"
        )
    if any(char.isspace() or not char.isprintable() for char in key):
        return (
            "holds white space or a control character (a line end from a file, for example); "
            "a server would get another key than the one cairn looks for. Remove it"
        )
    return None


def _digest(salt: str, key: str) -> str:
    return hashlib.sha256(f"{salt}:{key}".encode()).hexdigest()[:4]


def key_mark(key: str) -> str:
    """A check value for ``key`` that a round records, as ``salt:digest``: four hex digits
    of a salted SHA-256. It tells a later reader that its variable holds another key than
    the round used. Sixteen bits cannot give the key back."""
    salt = secrets.token_hex(4)
    return f"{salt}:{_digest(salt, key)}"


def _marked(key: str, mark: str) -> bool:
    salt, _, digest = mark.partition(":")
    return hmac.compare_digest(_digest(salt, key), digest)


@dataclass(frozen=True)
class Redactor:
    """What a reader of a round's output does about the endpoint key. It is the one owner
    of that decision, for the runner and for every later reader, and it has three states.

    - Open: the round had no key variable. Every text passes.
    - Keyed: ``secret`` is the key. It is taken out.
    - Blind: the round had a key variable that does not hold the round's key in this
      process (``blind`` says why). Every text a peer wrote is withheld, because a reader
      that cannot look for the key cannot say that a text is free of it. :attr:`note`
      says so.

    The key is taken out of a stream line before the peer's adapter parses it
    (:meth:`parse`). An adapter gets the line without the key and never the line with it:
    what an adapter cuts, quotes, joins or keeps for a later line cannot hide a part of
    the key, and a new adapter needs no code for this.
    """

    secret: str | None = field(default=None, repr=False)
    blind: str | None = None

    @classmethod
    def of(cls, key_env: str | None, env: Mapping[str, str], mark: str | None = None) -> Redactor:
        """The redactor for a round whose endpoint key is in the variable ``key_env``
        (``None``: the endpoint has no key), read from ``env``. ``mark`` is the check
        value the round recorded for its key (:func:`key_mark`)."""
        if not key_env:
            return cls()
        key = env.get(key_env) or ""
        if not key:
            return cls(blind=f"{key_env} is not set in this shell")
        if _key_fault(key) or (mark and not _marked(key, mark)):
            return cls(blind=f"{key_env} holds another key in this shell than the round used")
        return cls(secret=key)

    @property
    def note(self) -> str | None:
        """What a record or an output says when the text was withheld, else ``None``."""
        if self.blind is None:
            return None
        return (
            f"withheld: {self.blind}, so the text of the peer is not shown; the stream "
            "files of the round keep it"
        )

    @property
    def reach(self) -> int:
        """How many bytes more than its limit a reader takes of a text that it cuts at
        the start, so that the cut cannot leave the end of the key."""
        return max((len(form.encode()) for form in self._forms()), default=0)

    def _forms(self) -> tuple[str, ...]:
        """The key as it is, and as JSON writes it inside a string, longest first."""
        if not self.secret:
            return ()
        escaped = (
            json.dumps(self.secret)[1:-1],
            json.dumps(self.secret, ensure_ascii=False)[1:-1],
        )
        return tuple(sorted({self.secret, *escaped}, key=len, reverse=True))

    def text(self, text: str) -> str:
        """``text`` that a peer wrote, safe for a record: without the key, or withheld.
        The start of the key at the very end of the text goes too: output can stop
        inside the key."""
        if self.blind is not None:
            return WITHHELD if text else text
        for form in self._forms():
            text = text.replace(form, REDACTED)
        if self.secret:
            body = text.rstrip()
            for size in range(len(self.secret) - 1, _MIN_KEY_PART - 1, -1):
                if body.endswith(self.secret[:size]):
                    return body[:-size] + REDACTED + text[len(body) :]
        return text

    def sweep(self, text: str) -> str:
        """``text`` that the engine put together from parts that passed :meth:`text`: the
        key is taken out once more when this process holds it. It is never withheld,
        because the engine's own words carry no key."""
        return text if self.blind is not None else self.text(text)

    def parse(self, parse: Callable[[str], list[Event]], line: str) -> list[Event]:
        """The events an adapter's ``parse`` reads from one stream ``line``, safe for a
        record. The adapter is called once, with the line without the key. A blind
        reader has only the line as it is, so what its events say is replaced."""
        if self.blind is not None:
            return [_saying(event, WITHHELD) for event in parse(line)]
        try:
            clean = self._line(line)
        except RecursionError:
            # Nothing can be said about a line too deep to walk, so no adapter gets it.
            return [Event("notice", text="a stream line was nested too deep to read")]
        return parse(clean)

    def _line(self, line: str) -> str:
        """``line`` without the key. A JSON line is decoded first, so the key is found
        however JSON escaped it, and no cut of an adapter comes before the search. A
        line that does not hold the key comes back as it is."""
        if not self.secret:
            return line
        try:
            data = json.loads(line)
        except ValueError:
            return self.text(line)
        cleaned = _map_strings(data, self._string)
        return line if cleaned == data else json.dumps(cleaned, ensure_ascii=False)

    def _string(self, value: str) -> str:
        """One decoded string without the key. A string that is JSON text itself (tool
        arguments often are) is decoded and cleaned inside, to any depth, so no escape
        of an inner level hides the key."""
        if value.lstrip()[:1] in ("{", "[", '"'):
            try:
                inner = json.loads(value)
            except ValueError:
                pass
            else:
                cleaned = _map_strings(inner, self._string)
                if cleaned != inner:
                    value = json.dumps(cleaned, ensure_ascii=False)
        return self.text(value)


def endpoint_key(key_env: str, env: Mapping[str, str], owner: str) -> str:
    """The key that the variable ``key_env`` holds in ``env``. Raises ``ValueError`` when
    it is not set or holds a key cairn cannot take (:func:`_key_fault`). ``owner`` says
    whose key it is."""
    key = env.get(key_env) or ""
    if not key:
        raise ValueError(f"the variable {key_env} is not set; it holds the key of {owner}")
    fault = _key_fault(key)
    if fault:
        raise ValueError(f"the key in {key_env} {fault}")
    return key


def target_for(
    peer: str, endpoint: EndpointSpec, model: str, env: Mapping[str, str]
) -> EndpointTarget:
    """``endpoint`` resolved for a round of ``peer`` on ``model`` (an id). ``env`` is
    the peer's environment after the engine cleaned it, read for the variable that holds
    the key. Raises ``ValueError`` when the two share no wire API, or when that variable
    is not set or holds a key cairn cannot take (too short, or with white space)."""
    api = wire_api(peer, endpoint)
    if api is None:
        raise ValueError(mismatch(peer, endpoint))
    key = endpoint.name  # a placeholder: a server with no key ignores it
    if endpoint.api_key_env:
        key = endpoint_key(endpoint.api_key_env, env, f"endpoint {endpoint.name}")
    return EndpointTarget(
        name=endpoint.name,
        api=api,
        url=endpoint.apis[api],
        model=model,
        key=key,
        context_tokens=endpoint.context_tokens,
    )


def env_refusal(peer: str, endpoint: EndpointSpec, route: EndpointRoute) -> str | None:
    """Why the ``env`` of ``endpoint`` cannot go with ``route``, the route of ``peer`` to it,
    or ``None``. A variable that the route sets, or that the engine owns
    (:func:`cairn.peer_env.engine_owned`), is not the endpoint's to set."""
    clash = sorted(name for name in endpoint.env if name in route.env or engine_owned(name))
    if not clash:
        return None
    return (
        f"invoke.endpoints.{endpoint.name}.env sets {', '.join(clash)}, which cairn "
        f"or the {peer} route to an endpoint sets itself; remove it from env"
    )


def allowed_profiles(endpoint: EndpointSpec) -> str:
    """The built-in profiles up to the ``max_profile`` of ``endpoint``, for a message."""
    return ", ".join(PROFILES[: PROFILES.index(endpoint.max_profile) + 1])


def profile_refusal(
    endpoint: EndpointSpec,
    profile: str,
    base: str,
    profile_args: tuple[str, ...] | None,
    native: tuple[str, ...] = (),
) -> str | None:
    """Why a round with ``profile`` may not run on ``endpoint``, or ``None``.

    ``base`` is the built-in profile that ``profile`` resolves to, ``profile_args`` the
    config profile's own args and ``native`` a native permission flag of the command. A
    profile above ``max_profile`` is refused. Below ``full`` a round takes a built-in
    profile only: a native permission flag and a config profile's own args can each
    widen what the peer may do, and the cap cannot bound what it cannot read.
    """
    cap = endpoint.max_profile
    allowed = allowed_profiles(endpoint)
    if PROFILES.index(base) > PROFILES.index(cap):
        return (
            f"profile {profile!r} is above max_profile {cap!r} of endpoint "
            f"{endpoint.name}; choose {allowed}, or raise "
            f"invoke.endpoints.{endpoint.name}.max_profile"
        )
    if cap == PROFILES[-1]:
        return None
    unbounded = (
        (" ".join(native), native),
        (f"the config profile {profile!r} (its extra_args)", profile_args),
    )
    for label, given in unbounded:
        if given:
            return (
                f"{label} passes native flags that max_profile {cap!r} of endpoint "
                f"{endpoint.name} cannot bound; use a built-in profile ({allowed}) with "
                f"no native flags, or raise invoke.endpoints.{endpoint.name}.max_profile "
                "to full"
            )
    return None


def _connection(url: str, timeout_s: float) -> http.client.HTTPConnection:
    """A connection to the host of ``url``, not opened yet. Raises for a URL that names no
    usable address, so call it where a failed request is handled."""
    parts = urlsplit(url)
    connect = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    # The port is always given: with none, http.client reads the last group of a bare
    # IPv6 address as the port.
    port = parts.port or _DEFAULT_PORTS[parts.scheme]
    return connect(parts.hostname or "", port, timeout=timeout_s)


def probe(url: str, timeout_s: float = PROBE_TIMEOUT_S) -> str | None:
    """``None`` when a server answers at ``url``, else why none does.

    One GET, sent straight to the host of the URL. Any HTTP response counts, an error
    status and a redirect too: it proves a server is listening, and the probe sends no
    key, so a hosted endpoint may well refuse it. The exceptions are 502, 503 and 504,
    which say the server behind a gateway is not there or not ready. A request that
    gets no response (refused, reset, timed out, unknown host, a listener that does
    not speak HTTP) is a problem. No redirect is followed and no proxy is used: either
    would test another address. A server that only a proxy can reach therefore reads
    as off; ``--skip-self-check`` skips the probe for it. ``timeout_s`` bounds the
    connection and each read, not the whole request: a server that sends its answer
    very slowly holds the probe longer.
    """
    connection = None
    try:
        connection = _connection(url, timeout_s)
        connection.request("GET", urlsplit(url).path or "/")
        status = connection.getresponse().status
    except (http.client.HTTPException, OSError, ValueError, KeyError) as exc:
        return f"no answer at {url} ({exc or type(exc).__name__})"
    finally:
        if connection is not None:
            connection.close()
    return f"HTTP {status} from {url}" if status in _NOT_SERVING else None


def probe_all(urls: Iterable[str], timeout_s: float = PROBE_TIMEOUT_S) -> dict[str, str | None]:
    """:func:`probe` for each distinct URL, :data:`PROBE_WORKERS` at a time: a listing of
    a few dead servers costs one timeout, not one per server."""
    distinct = list(dict.fromkeys(urls))
    if not distinct:
        return {}
    with ThreadPoolExecutor(max_workers=min(PROBE_WORKERS, len(distinct))) as pool:
        return dict(
            zip(distinct, pool.map(lambda url: probe(url, timeout_s), distinct), strict=True)
        )


def describe(endpoint: EndpointSpec, problems: Mapping[str, str | None] | None = None) -> dict:
    """One endpoint for a listing: its data, and each peer that can use it with the API
    and the URL it would use. With ``problems`` (:func:`probe_all` over the endpoint's
    URLs) each peer also says whether its own URL answers, because one server of an
    endpoint can be off while another is up."""
    peers: dict[str, dict] = {}
    for peer in peers_for(endpoint):
        api = wire_api(peer, endpoint)
        assert api is not None  # peers_for kept only the peers that share an API
        entry: dict = {"api": api, "url": endpoint.apis[api]}
        if problems is not None:
            entry["reachable"] = problems.get(entry["url"]) is None
        peers[peer] = entry
    view: dict = {
        "name": endpoint.name,
        "apis": dict(endpoint.apis),
        "peers": peers,
        "model": endpoint.model,
        "models": dict(endpoint.models),
        "context_tokens": endpoint.context_tokens,
        "max_profile": endpoint.max_profile,
        "api_key_env": endpoint.api_key_env,
        "hint": endpoint.hint,
    }
    if problems is not None:
        view["problems"] = {
            url: problems[url] for url in endpoint.apis.values() if problems.get(url)
        }
    return view


def describe_all(endpoints: Mapping[str, EndpointSpec], *, check: bool) -> list[dict]:
    """Every endpoint by name, each as :func:`describe`; with ``check`` every server is
    asked once, all at the same time."""
    specs = [endpoints[name] for name in sorted(endpoints)]
    problems = probe_all(url for spec in specs for url in spec.apis.values()) if check else None
    return [describe(spec, problems) for spec in specs]


# ---------------------------------------------------------------------------
# The matrix: every harness against every endpoint
# ---------------------------------------------------------------------------


def _harness_row(peer: str) -> dict:
    """One harness for the matrix: its CLI, where it is on PATH (``None``: not found)
    and the wire APIs it can drive."""
    executable = get_harness(peer).executable
    return {
        "name": peer,
        "label": HARNESS_BY_NAME[peer].label,
        "executable": executable,
        "path": shutil.which(executable),
        "apis": list(HARNESS_BY_NAME[peer].endpoint_apis),
    }


def _endpoint_row(
    endpoint: EndpointSpec, env: Mapping[str, str], answers: Mapping[str, str | None] | None
) -> dict:
    """One endpoint for the matrix: its data, whether its key variable is set, and per
    URL why no server answers there (``None``: one does). ``servers`` is ``None`` when
    nothing was asked. Who can run on it is in the pairs, once."""
    row = {name: value for name, value in describe(endpoint).items() if name != "peers"}
    row["key_set"] = not endpoint.api_key_env or bool(env.get(endpoint.api_key_env))
    row["servers"] = (
        None
        if answers is None
        else {url: answers[url] for url in dict.fromkeys(endpoint.apis.values())}
    )
    return row


def _route_problem(peer: str, endpoint: EndpointSpec, env: Mapping[str, str]) -> str | None:
    """Why a round of ``peer`` on ``endpoint`` would be refused before it starts, in the
    words of the round (:func:`target_for`, the adapter's own route, then
    :func:`env_refusal`), or ``None``."""
    router = get_harness(peer)
    assert isinstance(router, EndpointRouter)  # its registry row names an endpoint API
    try:
        # No refusal reads the model, so an endpoint with no default model is judged too.
        route = router.endpoint_route(target_for(peer, endpoint, endpoint.model or "MODEL", env))
    except ValueError as exc:
        return str(exc)
    return env_refusal(peer, endpoint, route)


def _profile_flag(peer: str, endpoint: EndpointSpec, policy: PeerPolicy) -> str:
    """The ``--profile`` a command needs on ``endpoint``: none when the endpoint takes the
    default profile of ``peer``, else the lowest built-in one, which every cap allows."""
    base, profile_args = resolve_profile(policy, policy.profile, peer=peer)
    refused = profile_refusal(endpoint, policy.profile, base, profile_args)
    return f" --profile {PROFILES[0]}" if refused else ""


def _pair(
    harness: dict, endpoint: EndpointSpec, row: dict, env: Mapping[str, str], policy: PeerPolicy
) -> dict:
    """One harness on one endpoint: the wire API they share, the state of the pair
    (``ready``, ``unchecked``, ``blocked`` or ``refused``), the notes that explain it, and
    the command that runs it. ``policy`` holds the default profile of the harness."""
    peer = harness["name"]
    pair = {"harness": peer, "endpoint": endpoint.name, "api": None, "url": None, "command": None}
    api = wire_api(peer, endpoint)
    if api is None:
        return {**pair, "state": REFUSED, "notes": [mismatch(peer, endpoint)]}
    url = endpoint.apis[api]
    notes = []
    if harness["path"] is None:
        notes.append(f"the {harness['executable']} CLI is not on PATH")
    if not row["key_set"]:
        notes.append(f"the variable {endpoint.api_key_env} is not set")
    elif problem := _route_problem(peer, endpoint, env):
        notes.append(problem)
    if row["servers"] is not None and row["servers"][url]:
        notes.append(row["servers"][url])
    state = BLOCKED if notes else UNCHECKED if row["servers"] is None else READY
    # An endpoint with no default model takes the model from the command.
    model = "" if endpoint.model else " --model MODEL"
    flags = model + _profile_flag(peer, endpoint, policy)
    command = f"cairn invoke {peer} --endpoint {endpoint.name}{flags} --prompt TEXT"
    return {**pair, "api": api, "url": url, "state": state, "notes": notes, "command": command}


def matrix(invoke: InvokePolicy, env: Mapping[str, str], *, check: bool) -> dict:
    """Every harness against every endpoint of ``invoke``: ``harnesses`` (each with its CLI
    on PATH or not), ``endpoints`` (each with its data and, with ``check``, whether its
    servers answer) and ``pairs`` (one per harness and endpoint, :func:`_pair`). ``env`` is
    the environment a round's peer starts from, read for the key variables; no key leaves
    it."""
    specs = [invoke.endpoints[name] for name in sorted(invoke.endpoints)]
    answers = probe_all(url for spec in specs for url in spec.apis.values()) if check else None
    harnesses = [_harness_row(peer) for peer in INVOKE_PEERS]
    rows = [_endpoint_row(spec, env, answers) for spec in specs]
    pairs = [
        _pair(harness, spec, row, env, invoke.for_peer(harness["name"]))
        for harness in harnesses
        for spec, row in zip(specs, rows, strict=True)
    ]
    return {"checked": check, "harnesses": harnesses, "endpoints": rows, "pairs": pairs}


# ---------------------------------------------------------------------------
# Discovery: what a server that is in no config serves
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Answer:
    """What came back from one request: the HTTP status and the start of the body, or
    (``status`` is ``None``) why nothing came back."""

    status: int | None
    body: bytes = b""
    problem: str = ""

    @property
    def wants_key(self) -> bool:
        return self.status in (401, 403)

    def why(self) -> str:
        """The answer in words, for a problem line."""
        return self.problem if self.status is None else f"HTTP {self.status}"


def _read(response: http.client.HTTPResponse, limit: int, deadline: float) -> bytes:
    """Up to ``limit`` bytes of a body, and no later than ``deadline``: a server that
    sends a byte at a time cannot hold the command."""
    body = b""
    while len(body) < limit and time.monotonic() < deadline:
        chunk = response.read1(min(65536, limit - len(body)))
        if not chunk:
            break
        body += chunk
    return body


def _request(
    method: str, url: str, *, key: str | None, body: bytes | None, timeout_s: float, keep: int = 0
) -> _Answer:
    """One request sent straight to the host of ``url``, as :func:`probe` does: no proxy
    of the environment is used and no redirect is followed, so a key goes to the host
    the caller named and to no other. ``keep`` is how many bytes of the body to read."""
    headers = {"content-type": "application/json"}
    if key:
        headers |= {"authorization": f"Bearer {key}", "x-api-key": key}
    connection = None
    deadline = time.monotonic() + timeout_s
    try:
        connection = _connection(url, timeout_s)
        connection.request(method, urlsplit(url).path or "/", body=body, headers=headers)
        response = connection.getresponse()
        return _Answer(response.status, _read(response, keep, deadline))
    except (http.client.HTTPException, OSError, ValueError, KeyError) as exc:
        return _Answer(None, problem=str(exc) or type(exc).__name__)
    finally:
        if connection is not None:
            connection.close()


def server_root(url: str) -> str:
    """``url`` as the root of a model server: a valid endpoint URL
    (:func:`cairn.config.endpoint_url`) with no trailing ``/v1``, so the same server is
    found from either form. Raises ``ValueError`` for a text that is no such URL."""
    try:
        return endpoint_url("URL", url).removesuffix("/v1")
    except ConfigError as exc:
        raise ValueError(str(exc)) from None


def _serves(answer: _Answer, control: _Answer) -> bool:
    """Whether an answer proves its route. A request the server understood and refused
    (a bad body, a missing key) proves it. 404 and 405 say there is none; a redirect, a
    gateway status and the answer the control route also got prove nothing."""
    status = answer.status
    if status is None or status in (*_NO_ROUTE, *_SAYS_NOTHING) or 300 <= status < 400:
        return False
    return status != control.status


def _echo_note(answer: _Answer, control: _Answer) -> str:
    """What to add to the problem of a route that got the control route's answer, when
    that answer is not plain "no such route": the server says the same to every path."""
    echoed = answer.status is not None and answer.status == control.status
    if not echoed or answer.status in _NO_ROUTE:
        return ""
    return " (a route that does not exist gets the same answer)"


def _model_ids(listing: _Answer) -> tuple[list[str] | None, str]:
    """The ids of a model list in the OpenAI shape (``{"data": [{"id": ...}]}``), which
    Anthropic's list shares, and why there is none. A character that is not printable
    is replaced: an id is shown on a terminal."""
    if listing.status != 200:
        return None, listing.why()
    if len(listing.body) > MODELS_BODY_LIMIT:
        return None, f"the list is larger than {MODELS_BODY_LIMIT} bytes"
    try:
        rows = json.loads(listing.body)["data"]
        ids = [str(row["id"]) for row in rows]
    except (ValueError, LookupError, TypeError, RecursionError):  # the last: nested too deep
        return None, "the answer is not a model list"
    return sorted("".join(c if c.isprintable() else "?" for c in name) for name in ids), ""


def discover(url: str, key: str | None = None, timeout_s: float = PROBE_TIMEOUT_S) -> dict:
    """What the model server at ``url`` serves, found by asking it.

    Each wire API gets one POST of an empty object to its route (:data:`API_ROUTES`),
    and so does a route that cannot exist (:data:`CONTROL_ROUTE`). No request names a
    model, so nothing is generated and nothing is billed. ``apis`` maps each API whose
    route the server proved (:func:`_serves`) to the URL a client of it is given: the
    ``apis`` object of an endpoint entry. ``absent`` lists each API whose route the server
    said is not there (404 or 405); an API in neither gave no clear answer. ``needs_key``
    says the server answered 401 or 403 and no key was sent; ``key_refused`` says it did
    so to the key that was sent.
    ``models`` lists what the server names at :data:`MODELS_ROUTE` (``None``: no list).
    ``answers`` is false when no request got an HTTP answer, or each got a 502, 503 or 504
    (as :func:`probe` reads them). ``problems`` names each API that was not proved and a
    missing model list, each with the reason. ``key`` is taken out of what the server sent
    (:class:`Redactor`).

    Raises ``ValueError`` for a ``url`` that is no endpoint URL, and for a ``key`` that
    cairn cannot take (:func:`_key_fault`) or that a header cannot carry. The text of the
    key is in no message.
    """
    root = server_root(url)
    if key is not None:
        fault = _key_fault(key)
        if fault:
            raise ValueError(f"the key {fault}")
        if not key.isascii():
            raise ValueError("the key holds a character that a header cannot carry")
    redactor = Redactor(secret=key)
    routes = {api: f"{root}{base}{route}" for api, (base, route) in API_ROUTES.items()}

    def post(at: str) -> _Answer:
        return _request("POST", at, key=key, body=b"{}", timeout_s=timeout_s)

    with ThreadPoolExecutor(max_workers=len(routes) + 2) as pool:
        listed = pool.submit(
            _request,
            "GET",
            f"{root}{MODELS_ROUTE}",
            key=key,
            body=None,
            timeout_s=timeout_s,
            keep=MODELS_BODY_LIMIT + 1,
        )
        controlled = pool.submit(post, f"{root}{CONTROL_ROUTE}")
        asked = dict(zip(routes, pool.map(post, routes.values()), strict=True))
    control, listing = controlled.result(), listed.result()
    models, no_list = _model_ids(listing)
    every = (*asked.values(), control, listing)
    wants_key = any(answer.wants_key for answer in every)
    problems = [
        f"{api}: POST {routes[api]}: {answer.why()}{_echo_note(answer, control)}"
        for api, answer in asked.items()
        if not _serves(answer, control)
    ]
    if models is None:
        problems.append(f"models: GET {root}{MODELS_ROUTE}: {no_list}")
    else:
        models = [redactor.text(name) for name in models]
    return {
        "url": root,
        "answers": any(answer.status not in (None, *_NOT_SERVING) for answer in every),
        "apis": {
            api: root + API_ROUTES[api][0]
            for api, answer in asked.items()
            if _serves(answer, control)
        },
        # The APIs whose route the server said is not there. Any other API that was not
        # proved gave no clear answer (a timeout, a rate limit, a gateway status).
        "absent": [api for api, answer in asked.items() if answer.status in _NO_ROUTE],
        "needs_key": wants_key and key is None,
        "key_refused": wants_key and key is not None,
        "models": models,
        "problems": [redactor.text(problem) for problem in problems],
    }


__all__ = [
    "API_ROUTES",
    "BLOCKED",
    "MIN_SECRET_CHARS",
    "PROBE_TIMEOUT_S",
    "READY",
    "REDACTED",
    "REFUSED",
    "UNCHECKED",
    "WITHHELD",
    "Redactor",
    "allowed_profiles",
    "describe",
    "describe_all",
    "discover",
    "endpoint_key",
    "env_refusal",
    "key_mark",
    "matrix",
    "mismatch",
    "peers_for",
    "probe",
    "probe_all",
    "profile_refusal",
    "resolve_model",
    "server_root",
    "target_for",
    "wire_api",
]
