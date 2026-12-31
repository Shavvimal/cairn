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

import hashlib
import hmac
import http.client
import json
import secrets
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any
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
WITHHELD = "<withheld: this shell does not hold the key of the round>"
# The shortest start of the key that cairn takes out at the very end of a text: output
# that stopped inside the key.
_MIN_KEY_PART = 4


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
        key = env.get(endpoint.api_key_env) or ""
        if not key:
            raise ValueError(
                f"the variable {endpoint.api_key_env} is not set; it holds the key of "
                f"endpoint {endpoint.name}"
            )
        fault = _key_fault(key)
        if fault:
            raise ValueError(f"the key in {endpoint.api_key_env} {fault}")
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
    "WITHHELD",
    "Redactor",
    "describe",
    "describe_all",
    "key_mark",
    "mismatch",
    "peers_for",
    "probe",
    "probe_all",
    "resolve_model",
    "target_for",
    "wire_api",
]
