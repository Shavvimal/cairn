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

import urllib.error
import urllib.request
from collections.abc import Mapping

from .config import INVOKE_PEERS, EndpointSpec
from .harnesses import EndpointTarget
from .registry import HARNESS_BY_NAME

PROBE_TIMEOUT_S = 3.0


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
    """The model id for a round: ``asked``, else the endpoint's default, with a short
    name of ``endpoint.models`` replaced by its id. Raises ``ValueError`` when neither
    names a model."""
    name = asked or endpoint.model
    if not name:
        raise ValueError(
            f"endpoint {endpoint.name} has no default model; pass --model or set "
            f"invoke.endpoints.{endpoint.name}.model"
        )
    return endpoint.models.get(name, name)


def target_for(
    peer: str, endpoint: EndpointSpec, model: str, env: Mapping[str, str]
) -> EndpointTarget:
    """``endpoint`` resolved for a round of ``peer`` on ``model`` (an id). ``env`` is
    read for the variable that holds the key. Raises ``ValueError`` when the two share
    no wire API, or when that variable is not set."""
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

    Any HTTP response counts, an error status too: it proves a server is listening,
    and the probe sends no key, so a hosted endpoint may well refuse it. Only a
    request that gets no response (refused, reset, timed out, unknown host) is a
    problem.
    """
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout_s):
            return None
    except urllib.error.HTTPError:
        return None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None) or exc
        return f"no answer at {url} ({reason})"


def describe(endpoint: EndpointSpec, *, check: bool) -> dict:
    """One endpoint for a listing: its data, the peers that can use it with the API
    each would use, and (with ``check``) whether each of its servers answers."""
    view: dict = {
        "name": endpoint.name,
        "apis": dict(endpoint.apis),
        "peers": {peer: wire_api(peer, endpoint) for peer in peers_for(endpoint)},
        "model": endpoint.model,
        "models": dict(endpoint.models),
        "context_tokens": endpoint.context_tokens,
        "max_profile": endpoint.max_profile,
        "api_key_env": endpoint.api_key_env,
        "hint": endpoint.hint,
    }
    if check:
        problems = {url: probe(url) for url in dict.fromkeys(endpoint.apis.values())}
        view["problems"] = [problem for problem in problems.values() if problem]
        view["reachable"] = not view["problems"]
    return view


__all__ = [
    "PROBE_TIMEOUT_S",
    "describe",
    "mismatch",
    "peers_for",
    "probe",
    "resolve_model",
    "target_for",
    "wire_api",
]
