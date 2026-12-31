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
"""

from __future__ import annotations

import http.client
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from urllib.parse import urlsplit

from .config import INVOKE_PEERS, EndpointSpec
from .harnesses import EndpointTarget, Event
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


def secret_of(key_env: str | None, env: Mapping[str, str]) -> str | None:
    """The endpoint key that the variable ``key_env`` holds in ``env``, for redaction.
    ``None`` when the round had no key variable or the variable is not set here."""
    if not key_env:
        return None
    key = env.get(key_env) or ""
    return key if len(key) >= MIN_SECRET_CHARS else None


def redact(text: str, secret: str | None) -> str:
    """``text`` with each copy of ``secret`` replaced by :data:`REDACTED`."""
    return text.replace(secret, REDACTED) if secret else text


def redact_events(events: list[Event], secret: str | None) -> list[Event]:
    """``events`` with ``secret`` redacted in their text and error. The parsed fields are
    redacted, not the raw line: a replacement in the raw JSON could change a field name
    or miss a key that JSON wrote with an escape."""
    if not secret:
        return events
    return [
        replace(
            event,
            text=redact(event.text, secret) if event.text else event.text,
            error=redact(event.error, secret) if event.error else event.error,
        )
        for event in events
    ]


def target_for(
    peer: str, endpoint: EndpointSpec, model: str, env: Mapping[str, str]
) -> EndpointTarget:
    """``endpoint`` resolved for a round of ``peer`` on ``model`` (an id). ``env`` is
    the peer's environment after the engine cleaned it, read for the variable that holds
    the key. Raises ``ValueError`` when the two share no wire API, or when that variable
    is not set or holds too short a key."""
    api = wire_api(peer, endpoint)
    if api is None:
        raise ValueError(mismatch(peer, endpoint))
    key = endpoint.name  # a placeholder: a server with no key ignores it
    if endpoint.api_key_env:
        key = env.get(endpoint.api_key_env) or ""
        if not key:
            raise ValueError(
                f"the variable {endpoint.api_key_env} is not set; it holds the key of "
                f"endpoint {endpoint.name}"
            )
        if len(key) < MIN_SECRET_CHARS:
            raise ValueError(
                f"the key in {endpoint.api_key_env} is shorter than {MIN_SECRET_CHARS} "
                "characters; cairn could not tell it from ordinary text in the records. "
                "A server that needs no key takes no api_key_env"
            )
    return EndpointTarget(
        name=endpoint.name,
        api=api,
        url=endpoint.apis[api],
        model=model,
        key=key,
        context_tokens=endpoint.context_tokens,
    )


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
    parts = urlsplit(url)
    connect = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    connection = None
    try:
        # The port is always given: with none, http.client reads the last group of a
        # bare IPv6 address as the port.
        port = parts.port or _DEFAULT_PORTS[parts.scheme]
        connection = connect(parts.hostname or "", port, timeout=timeout_s)
        connection.request("GET", parts.path or "/")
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


__all__ = [
    "MIN_SECRET_CHARS",
    "PROBE_TIMEOUT_S",
    "REDACTED",
    "describe",
    "describe_all",
    "mismatch",
    "peers_for",
    "probe",
    "probe_all",
    "redact",
    "redact_events",
    "resolve_model",
    "secret_of",
    "target_for",
    "wire_api",
]
