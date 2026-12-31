"""Model endpoints (``invoke.endpoints``, ``cairn invoke <peer> --endpoint``) and the
Pi peer.

Two tables decide which harness can run on which endpoint: the wire APIs an endpoint
serves and the wire APIs a harness row names. The unit tests hold that rule, the
config parser, and each adapter's route. The round tests run stub ``claude``, ``codex``
and ``pi`` executables against a local HTTP server that stands in for the model
server; nothing touches the network.
"""

from __future__ import annotations

import http.server
import io
import json
import socket
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from cairn import config, endpoints, invoke
from cairn.config import INVOKE_PEERS, ConfigError, EndpointSpec
from cairn.exchange import ThreadState, _round_lines
from cairn.harnesses import (
    ENDPOINT_KEY_ENV,
    EndpointRouter,
    EndpointTarget,
    InvokeRequest,
    get_harness,
)
from cairn.harnesses.pi import ENDPOINT_ENV, ENDPOINT_EXTENSION, PI_API_NAMES
from cairn.invoke import ENDPOINT_VARS_ENV, Replay, replay_file
from cairn.registry import HARNESS_BY_NAME, HARNESSES, HOOK_NAMES, WIRE_APIS
from cairn.resume import native_resume_argv
from cairn.storage import lock_path, locked
from tests.test_invoke import FIXTURES, InvokeFixture
from tests.test_shared_store import StoreFixture

PI_STREAM = Path(__file__).parent / "fixtures" / "pi" / "stream.jsonl"
ALL_APIS = {
    "anthropic-messages": "http://localhost:11434",
    "openai-responses": "http://localhost:11434/v1",
    "openai-chat": "http://localhost:11434/v1",
}


def spec(name="local", apis=None, **fields) -> EndpointSpec:
    return EndpointSpec(name=name, apis=dict(ALL_APIS if apis is None else apis), **fields)


def target(api="openai-chat", **fields) -> EndpointTarget:
    values = {
        "name": "local",
        "api": api,
        "url": ALL_APIS[api],
        "model": "orchard-1",
        "key": "sekret-key",
    }
    return EndpointTarget(**{**values, **fields})


def router(name: str) -> EndpointRouter:
    """The adapter of ``name``, which must be able to route to an endpoint."""
    adapter = get_harness(name)
    assert isinstance(adapter, EndpointRouter), name
    return adapter


def request(peer: str, **fields) -> InvokeRequest:
    values = {
        "peer": peer,
        "prompt": "Review the orchard plan",
        "cwd": Path("/tmp/project"),
        "profile": "review",
        "native_policy": (),
        "model": None,
        "effort": None,
        "fast": False,
        "timeout_s": 60,
        "resume": None,
        "session_id": None,
        "output_schema": None,
        "last_message_path": None,
        "prompt_via_stdin": False,
        "extra": (),
    }
    return InvokeRequest(**{**values, **fields})


class _Answering(http.server.BaseHTTPRequestHandler):
    status = 200

    def do_GET(self):
        self.send_response(self.status)
        self.end_headers()

    def log_message(self, *args):
        pass


class _Refusing(_Answering):
    status = 401


def serve(handler=_Answering) -> tuple[http.server.ThreadingHTTPServer, str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def closed_url() -> str:
    """A loopback URL that nothing listens on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


# ---------------------------------------------------------------------------
# The config table
# ---------------------------------------------------------------------------


class TestEndpointConfig(StoreFixture):
    def load(self, **named):
        data = json.loads(self.config.read_text())
        data["invoke"] = {"endpoints": named}
        self.config.write_text(json.dumps(data))
        return config.load_config_from(self.config).invoke.endpoints

    def test_an_endpoint_parses_with_its_defaults(self):
        loaded = self.load(
            ollama={
                "apis": {
                    "anthropic-messages": "http://localhost:11434/",
                    "openai-chat": ALL_APIS["openai-chat"],
                },
                "model": "kimi",
                "models": {"kimi": "kimi-k2.7-code:cloud"},
            }
        )["ollama"]
        self.assertEqual(
            loaded,
            EndpointSpec(
                name="ollama",
                apis={
                    "anthropic-messages": "http://localhost:11434",  # the trailing / is dropped
                    "openai-chat": "http://localhost:11434/v1",
                },
                model="kimi",
                models={"kimi": "kimi-k2.7-code:cloud"},
            ),
        )
        self.assertEqual(loaded.max_profile, "edit")
        self.assertIsNone(loaded.api_key_env)

    def test_no_endpoints_is_an_empty_table(self):
        self.assertEqual(config.load_config_from(self.config).invoke.endpoints, {})

    def test_a_bad_endpoint_is_refused_with_the_key_that_is_wrong(self):
        good = {"apis": {"openai-chat": "http://localhost:1/v1"}}
        cases = {
            "apis is required": {"model": "x"},
            "unknown APIs: openai-completions": {"apis": {"openai-completions": "http://h/v1"}},
            r"apis\.openai-chat must be an http\(s\) URL with a host": {
                "apis": {"openai-chat": "localhost:1"}
            },
            "must not hold credentials": {"apis": {"openai-chat": "http://user:pw@h/v1"}},
            "must not have a query": {"apis": {"openai-chat": "http://h/v1?key=1"}},
            "unknown keys: base_url": {**good, "base_url": "http://h"},
            "api_key_env must be the name of an environment variable": {
                **good,
                "api_key_env": "sk-123-abc",
            },
            "max_profile must be one of review, edit, full": {**good, "max_profile": "root"},
            "context_tokens must be a positive integer": {**good, "context_tokens": True},
            r"models\.kimi must be a non-empty string": {**good, "models": {"kimi": ""}},
            "env name '1X' is invalid": {**good, "env": {"1X": "1"}},
            r"env\.X must be a string": {**good, "env": {"X": 1}},
            "env may not set CAIRN_INVOKE_DEPTH": {**good, "env": {"CAIRN_INVOKE_DEPTH": "0"}},
            "env may not set PATH": {**good, "env": {"PATH": "/tmp/bin"}},
            "api_key_env may not name CAIRN_ENDPOINT_KEY": {
                **good,
                "api_key_env": "CAIRN_ENDPOINT_KEY",
            },
            "must be plain ASCII with no space": {"apis": {"openai-chat": "http://bad host/v1"}},
            r"apis\.openai-chat must be a non-empty string with no control": {
                "apis": {"openai-chat": "http://h/v1\x00"}
            },
            "model must be a non-empty string with no control character": {
                **good,
                "model": "a\x00b",
            },
        }
        for message, entry in cases.items():
            with self.subTest(message), self.assertRaisesRegex(ConfigError, message):
                self.load(bad=entry)

    def test_an_endpoint_name_follows_the_name_rule(self):
        with self.assertRaisesRegex(ConfigError, "name 'My Server' is invalid"):
            self.load(**{"My Server": {"apis": {"openai-chat": "http://h/v1"}}})

    def test_an_unknown_peer_is_pointed_at_the_endpoints_key(self):
        data = json.loads(self.config.read_text())
        data["invoke"] = {"ollama": {"apis": {}}}
        self.config.write_text(json.dumps(data))
        with self.assertRaisesRegex(ConfigError, "model endpoints go under endpoints"):
            config.load_config_from(self.config)


# ---------------------------------------------------------------------------
# Which harness can use which endpoint
# ---------------------------------------------------------------------------


class TestCompatibility(unittest.TestCase):
    def test_each_peer_takes_the_first_api_it_names_that_the_endpoint_serves(self):
        everything = spec()
        self.assertEqual(endpoints.wire_api("claude", everything), "anthropic-messages")
        self.assertEqual(endpoints.wire_api("codex", everything), "openai-responses")
        self.assertEqual(endpoints.wire_api("pi", everything), "openai-chat")
        self.assertIsNone(endpoints.wire_api("antigravity", everything))
        # Pi falls back along its own list; Codex has one API and no fallback.
        messages_only = spec(apis={"anthropic-messages": ALL_APIS["anthropic-messages"]})
        self.assertEqual(endpoints.wire_api("pi", messages_only), "anthropic-messages")
        self.assertIsNone(endpoints.wire_api("codex", messages_only))

    def test_the_peers_of_an_endpoint_follow_from_the_two_tables(self):
        self.assertEqual(endpoints.peers_for(spec()), ("codex", "claude", "pi"))
        chat_only = spec(apis={"openai-chat": ALL_APIS["openai-chat"]})
        self.assertEqual(endpoints.peers_for(chat_only), ("pi",))
        for peer in INVOKE_PEERS:
            with self.subTest(peer):
                expected = any(api in ALL_APIS for api in HARNESS_BY_NAME[peer].endpoint_apis)
                self.assertEqual(peer in endpoints.peers_for(spec()), expected)

    def test_a_mismatch_says_what_each_side_has_and_who_can_use_it(self):
        chat_only = spec(name="muse", apis={"openai-chat": ALL_APIS["openai-chat"]})
        self.assertEqual(
            endpoints.mismatch("codex", chat_only),
            "endpoint muse serves openai-chat; codex needs openai-responses. "
            "Peers that can use it: pi",
        )
        self.assertEqual(
            endpoints.mismatch("antigravity", chat_only),
            "antigravity cannot run on a model endpoint: its CLI has no setting for another "
            "model server. Peers that can use muse: pi",
        )

    def test_a_short_model_name_becomes_its_id(self):
        named = spec(model="kimi", models={"kimi": "kimi-k2.7-code:cloud"})
        self.assertEqual(endpoints.resolve_model(named, None), "kimi-k2.7-code:cloud")
        self.assertEqual(endpoints.resolve_model(named, "kimi"), "kimi-k2.7-code:cloud")
        self.assertEqual(endpoints.resolve_model(named, "glm-5.3-flash"), "glm-5.3-flash")
        with self.assertRaisesRegex(ValueError, "endpoint local has no default model"):
            endpoints.resolve_model(spec(), None)

    def test_a_target_carries_the_shared_api_its_url_and_the_key(self):
        resolved = endpoints.target_for("codex", spec(context_tokens=4096), "orchard-1", {})
        self.assertEqual(
            resolved,
            EndpointTarget(
                name="local",
                api="openai-responses",
                url="http://localhost:11434/v1",
                model="orchard-1",
                key="local",  # no api_key_env: the endpoint's name stands in
                context_tokens=4096,
            ),
        )
        keyed = spec(api_key_env="ORCHARD_KEY")
        self.assertEqual(
            endpoints.target_for("claude", keyed, "m", {"ORCHARD_KEY": "sekret-key-01"}).key,
            "sekret-key-01",
        )
        with self.assertRaisesRegex(ValueError, "the variable ORCHARD_KEY is not set"):
            endpoints.target_for("claude", keyed, "m", {"ORCHARD_KEY": ""})
        with self.assertRaisesRegex(ValueError, "shorter than 8 characters"):
            endpoints.target_for("claude", keyed, "m", {"ORCHARD_KEY": "sekret"})
        with self.assertRaisesRegex(ValueError, "antigravity cannot run on a model endpoint"):
            endpoints.target_for("antigravity", spec(), "m", {})


class TestHarnessRowsAndRouters(unittest.TestCase):
    """The guard for a new harness: a row that names a wire API has a router, and a
    row that names none is refused."""

    def test_every_row_names_known_wire_apis(self):
        for harness in HARNESSES:
            with self.subTest(harness.name):
                self.assertLessEqual(set(harness.endpoint_apis), set(WIRE_APIS))
                self.assertEqual(len(set(harness.endpoint_apis)), len(harness.endpoint_apis))

    def test_a_row_with_an_api_has_a_router_that_handles_each(self):
        for harness in HARNESSES:
            for api in harness.endpoint_apis:
                with self.subTest(harness.name, api=api):
                    route = router(harness.name).endpoint_route(target(api))
                    self.assertTrue(route.argv or route.env)

    def test_a_row_with_no_api_has_no_router(self):
        self.assertEqual(HARNESS_BY_NAME["antigravity"].endpoint_apis, ())
        self.assertNotIsInstance(get_harness("antigravity"), EndpointRouter)

    def test_every_argv_an_adapter_builds_carries_its_route(self):
        """A route that ``exec_argv`` leaves out sends the peer to its own service while
        the record names the endpoint. Fresh, resumed and forked runs all carry it."""
        cases: dict[str, dict[str, object]] = {
            "fresh": {"session_id": "s-1"},
            "resume": {"resume": "t-1"},
            "fork": {"resume": "t-1", "fork": True},
        }
        for harness in HARNESSES:
            for api in harness.endpoint_apis:
                route = router(harness.name).endpoint_route(target(api))
                if not route.argv:
                    continue  # the route is environment only
                for label, fields in cases.items():
                    with self.subTest(harness.name, api=api, run=label):
                        argv = get_harness(harness.name).exec_argv(
                            request(
                                harness.name, model="orchard-1", route_argv=route.argv, **fields
                            )
                        )
                        self.assertIn("\x00".join(route.argv), "\x00".join(argv))

    def test_pi_names_each_api_of_its_row_in_its_own_words(self):
        self.assertEqual(set(PI_API_NAMES), set(HARNESS_BY_NAME["pi"].endpoint_apis))

    def test_pi_has_no_hook_and_is_no_hook_choice(self):
        self.assertNotIn("pi", HOOK_NAMES)
        self.assertEqual(HOOK_NAMES, ("claude", "codex", "antigravity"))
        with self.assertRaisesRegex(ValueError, "pi sends cairn no session event"):
            get_harness("pi").decode({})

    def test_every_peer_has_a_policy_and_a_subcommand_from_its_row(self):
        """A harness is a registry row and an adapter: its policy and its subcommand
        follow from the row. A row named like a management command would clash."""
        defaults = config.InvokePolicy()
        choices = next(
            action.choices
            for action in invoke.build_parser()._actions
            if isinstance(action.choices, dict)
        )
        for harness in HARNESSES:
            with self.subTest(harness.name):
                self.assertIsInstance(defaults.for_peer(harness.name), config.PeerPolicy)
                self.assertIn(harness.name, choices)
        management = set(choices) - {harness.name for harness in HARNESSES}
        self.assertEqual(
            management,
            {
                "status",
                "tail",
                "wait",
                "cancel",
                "publish",
                "list-models",
                "endpoints",
                "matrix",
                "discover",
                "deny-secrets",
            },
        )


class TestProbe(unittest.TestCase):
    def test_a_server_that_answers_is_reachable_whatever_its_status(self):
        for handler in (_Answering, _Refusing):
            server, url = serve(handler)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            with self.subTest(handler.status):
                self.assertIsNone(endpoints.probe(url))

    def test_a_redirect_is_an_answer_and_is_not_followed(self):
        dead = closed_url()

        class _Redirecting(_Answering):
            status = 302

            def end_headers(self):
                self.send_header("Location", dead)
                super().end_headers()

        server, url = serve(_Redirecting)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertIsNone(endpoints.probe(url))

    def test_a_gateway_error_means_the_server_behind_it_is_not_there(self):
        for status in (502, 503, 504):
            handler = type("_Gateway", (_Answering,), {"status": status})
            server, url = serve(handler)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            with self.subTest(status):
                self.assertEqual(endpoints.probe(url), f"HTTP {status} from {url}")

    def test_a_listener_that_does_not_speak_http_is_a_problem_not_a_crash(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)

        def banner():
            connection, _ = listener.accept()
            connection.sendall(b"SSH-2.0-OpenSSH_9.9\r\n")
            connection.close()

        threading.Thread(target=banner, daemon=True).start()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        problem = endpoints.probe(url, timeout_s=2.0) or ""
        self.assertTrue(problem.startswith(f"no answer at {url} ("), problem)

    def test_a_listener_that_never_answers_costs_one_timeout(self):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        self.addCleanup(listener.close)
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        problem = endpoints.probe(url, timeout_s=0.3) or ""
        self.assertTrue(problem.startswith(f"no answer at {url} ("), problem)

    def test_many_servers_are_asked_once_each(self):
        server, up = serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        down = closed_url()
        asked = endpoints.probe_all([up, down, up])
        self.assertEqual(
            {url: problem is None for url, problem in asked.items()}, {up: True, down: False}
        )
        self.assertEqual(endpoints.probe_all([]), {})

    def test_no_listener_is_a_problem_that_names_the_url(self):
        url = closed_url()
        problem = endpoints.probe(url, timeout_s=1.0) or ""
        self.assertTrue(problem.startswith(f"no answer at {url} ("), problem)

    def test_an_ipv6_url_with_no_port_is_a_problem_at_worst_never_a_crash(self):
        """With no port, http.client reads the last group of a bare IPv6 address as the
        port. The probe gives the default port, and keeps every failure inside."""
        for url in ("http://[::1]/v1", "https://[2001:db8::abcd]/v1"):
            with self.subTest(url):
                problem = endpoints.probe(url, timeout_s=0.5)
                self.assertTrue(problem is None or problem.startswith(f"no answer at {url} ("))

    def test_the_probe_names_the_default_port_of_the_scheme(self):
        """A URL with no port gets the port of its scheme, never one read from the host."""
        asked: list[tuple[str, int]] = []

        class _Recording:
            def __init__(self, host, port, timeout):
                asked.append((host, port))

            def request(self, method, path):
                raise OSError("not sent")

            def close(self):
                pass

        with (
            patch.object(endpoints.http.client, "HTTPConnection", _Recording),
            patch.object(endpoints.http.client, "HTTPSConnection", _Recording),
        ):
            endpoints.probe("http://[::1]/v1")
            endpoints.probe("https://[2001:db8::abcd]/v1")
            endpoints.probe("http://[::1]:8443/v1")
        self.assertEqual(asked, [("::1", 80), ("2001:db8::abcd", 443), ("::1", 8443)])

    def test_an_ipv6_loopback_server_answers(self):
        class _V6(http.server.ThreadingHTTPServer):
            address_family = socket.AF_INET6

        try:
            server = _V6(("::1", 0), _Answering)
        except OSError:
            self.skipTest("no IPv6 loopback on this machine")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.assertIsNone(endpoints.probe(f"http://[::1]:{server.server_address[1]}/v1"))


# ---------------------------------------------------------------------------
# The endpoint key in what cairn reads back
# ---------------------------------------------------------------------------


def pieces(key: str, size: int = 6) -> list[str]:
    """Every run of ``size`` characters of ``key``: a text that holds one holds a part
    of the key."""
    return [key[start : start + size] for start in range(len(key) - size + 1)]


def said(events) -> str:
    return "\n".join(f"{event.text or ''}\n{event.error or ''}" for event in events)


class TestRedactor(unittest.TestCase):
    """``endpoints.Redactor``: the one owner of the endpoint key in what cairn reads back
    from a peer. It works on the stream line, before any adapter formats it."""

    KEY = "sekret-key-0123456789"

    def keyed(self, key: str | None = None) -> endpoints.Redactor:
        return endpoints.Redactor.of("ORCHARD_KEY", {"ORCHARD_KEY": key or self.KEY})

    def tool_lines(self, text: str) -> dict[str, str]:
        """One tool call per harness whose argument is ``text``. Each adapter cuts the
        argument, at 120 or 200 characters."""
        return {
            "claude": json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {"type": "tool_use", "name": "Bash", "input": {"command": text}}
                        ]
                    },
                }
            ),
            "codex": json.dumps(
                {"type": "item.started", "item": {"type": "command_execution", "command": text}}
            ),
            "pi": json.dumps(
                {"type": "tool_execution_start", "toolName": "read", "args": {"path": text}}
            ),
        }

    def test_the_three_states_follow_from_the_variable(self):
        none = endpoints.Redactor.of(None, {"ORCHARD_KEY": self.KEY})
        self.assertEqual((none.secret, none.blind, none.note), (None, None, None))
        self.assertEqual(none.text(f"a {self.KEY}"), f"a {self.KEY}")
        keyed = self.keyed()
        self.assertEqual((keyed.secret, keyed.blind, keyed.note), (self.KEY, None, None))
        self.assertNotIn(self.KEY, repr(keyed))
        unset = "ORCHARD_KEY is not set in this shell"
        other = "ORCHARD_KEY holds another key in this shell than the round used"
        mark = endpoints.key_mark(self.KEY)
        self.assertRegex(mark, r"^[0-9a-f]{8}:[0-9a-f]{4}$")
        self.assertNotEqual(mark, endpoints.key_mark(self.KEY))  # salted
        cases = [
            ({}, None, unset),
            ({"ORCHARD_KEY": ""}, None, unset),
            ({"ORCHARD_KEY": "short"}, None, other),
            ({"ORCHARD_KEY": self.KEY + "\r"}, None, other),
            ({"ORCHARD_KEY": "brand-new-key-987654"}, mark, other),
        ]
        for env, check, why in cases:
            with self.subTest(env=env):
                blind = endpoints.Redactor.of("ORCHARD_KEY", env, check)
                self.assertEqual((blind.secret, blind.blind), (None, why))
                assert blind.note is not None
                self.assertTrue(blind.note.startswith(f"withheld: {why}, so the text"))
        same = endpoints.Redactor.of("ORCHARD_KEY", {"ORCHARD_KEY": self.KEY}, mark)
        self.assertEqual(same.secret, self.KEY)

    def test_a_key_that_an_adapter_would_cut_never_reaches_the_adapter(self):
        """An adapter cuts a tool argument to 120 or 200 characters. A key that lies
        across the cut must not leave its first part in the text."""
        for pad in range(80, 210):
            lines = self.tool_lines("x" * pad + " " + self.KEY + " tail")
            for peer, line in lines.items():
                events = self.keyed().parse(get_harness(peer).parse_event, line)
                self.assertTrue(events, peer)
                text = said(events)
                for piece in pieces(self.KEY):
                    self.assertNotIn(piece, text, f"{peer} at {pad}")

    def test_a_key_that_json_escapes_is_found(self):
        """An adapter writes a tool argument as JSON, and JSON writes a quote or a
        letter outside ASCII with an escape. A peer can also print JSON text inside a
        string. The key is found in each form."""
        for key in ('quo"ted-key-0123456789', "bäck\\slash-key-01234"):
            with self.subTest(key):
                redactor = self.keyed(key)
                for peer, line in self.tool_lines(f"use {key} now").items():
                    events = redactor.parse(get_harness(peer).parse_event, line)
                    for piece in pieces(key):
                        self.assertNotIn(piece, said(events), peer)
                    self.assertIn(endpoints.REDACTED, said(events), peer)
                for inner in (
                    json.dumps({"token": key}),
                    json.dumps({"token": key}, ensure_ascii=False),
                ):
                    self.assertNotIn("key-0", redactor.text(f"request was {inner}"))

    def test_an_adapter_gets_each_line_once_and_never_with_the_key(self):
        """An adapter can keep state from one line for the next, so it must not see a
        line twice, and it must not see the key at all. A line without the key reaches
        it as it is."""
        calls: list[str] = []

        def parse(line: str):
            calls.append(line)
            return get_harness("claude").parse_event(line)

        plain = self.tool_lines("ls -la")["claude"]
        events = self.keyed().parse(parse, plain)
        self.assertEqual(calls, [plain])
        self.assertEqual(events, get_harness("claude").parse_event(plain))
        calls.clear()
        self.keyed().parse(parse, self.tool_lines(f"curl -H {self.KEY}")["claude"])
        self.assertEqual(len(calls), 1)
        self.assertNotIn(self.KEY, calls[0])
        # A key that is a word of the protocol: the adapter still gets no line with it.
        calls.clear()
        said_it = json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "an assistant"}]},
            }
        )
        self.keyed("assistant").parse(parse, said_it)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("assistant", calls[0])

    def test_json_text_inside_a_string_is_searched_at_every_depth(self):
        """Tool arguments are often JSON text inside a string, and that text can hold
        JSON text again. Each level has its own escapes: a quote, a slash, an ampersand
        written by its code point."""
        for key in ('quo"ted-key-0123456789', "path/key&0123456789", "bäck\\slash-key-01234"):
            inner = json.dumps({"token": key}).replace("/", "\\/").replace("&", "\\u0026")
            twice = json.dumps({"request": inner})
            for nested in (inner, twice, json.dumps({"deep": twice})):
                line = json.dumps(
                    {"type": "item.completed", "item": {"type": "agent_message", "text": nested}}
                )
                events = self.keyed(key).parse(get_harness("codex").parse_event, line)
                self.assertEqual([event.kind for event in events], ["message"])
                for piece in pieces(key):
                    self.assertNotIn(piece, said(events), key)

    def test_output_that_stops_inside_the_key_loses_the_part_it_wrote(self):
        keyed = self.keyed()
        self.assertEqual(keyed.text("401 bad key sekret-key-0123"), "401 bad key <endpoint key>")
        self.assertEqual(keyed.text("bad key sekr\n"), "bad key <endpoint key>\n")
        self.assertEqual(keyed.text("the word sek"), "the word sek")  # too short to be told
        cut_line = '{"type":"message_end","message":{"role":"assistant","text":"key sekret-key-0123'
        events = keyed.parse(get_harness("pi").parse_event, cut_line)
        for piece in pieces(self.KEY):
            self.assertNotIn(piece, said(events))

    def test_a_line_too_deep_to_walk_is_left_out_not_a_crash(self):
        deep = '{"type":"x","v":' + "[" * 5000 + f'"{self.KEY}"' + "]" * 5000 + "}"
        events = self.keyed().parse(get_harness("claude").parse_event, deep)
        self.assertEqual(
            [(event.kind, event.text) for event in events],
            [("notice", "a stream line was nested too deep to read")],
        )

    def test_a_reader_that_cannot_see_the_key_withholds_what_the_events_say(self):
        blind = endpoints.Redactor.of("ORCHARD_KEY", {})
        line = self.tool_lines(f"curl -H {self.KEY}")["codex"]
        events = blind.parse(get_harness("codex").parse_event, line)
        self.assertEqual(
            [(event.kind, event.text) for event in events], [("progress", endpoints.WITHHELD)]
        )
        self.assertEqual(blind.text("anything a peer wrote"), endpoints.WITHHELD)
        self.assertEqual(blind.text(""), "")
        # The engine's own words are not a peer's text: they pass.
        self.assertEqual(blind.sweep("wall-clock timeout after 5s"), "wall-clock timeout after 5s")
        self.assertEqual(self.keyed().sweep(f"x {self.KEY}"), "x <endpoint key>")

    def test_a_non_json_line_loses_the_key_too(self):
        events = self.keyed().parse(get_harness("pi").parse_event, f"Bearer {self.KEY} rejected")
        self.assertEqual(said(events).strip(), "non-JSON stdout: Bearer <endpoint key> rejected")

    def test_the_exchange_document_says_when_text_was_withheld(self):
        lines = _round_lines({"round": 1, "redaction": "withheld: ORCHARD_KEY is not set"})
        self.assertIn("- redaction: withheld: ORCHARD_KEY is not set", lines)
        self.assertFalse(any(line.startswith("- redaction") for line in _round_lines({"round": 1})))


# ---------------------------------------------------------------------------
# Each adapter's route
# ---------------------------------------------------------------------------


class TestRoutes(unittest.TestCase):
    def test_claude_gets_the_environment_of_the_endpoint_and_nothing_else(self):
        route = router("claude").endpoint_route(target("anthropic-messages"))
        self.assertEqual(route.argv, ())
        self.assertEqual(
            dict(route.env),
            {
                "ANTHROPIC_BASE_URL": "http://localhost:11434",
                "ANTHROPIC_AUTH_TOKEN": "sekret-key",
                "ANTHROPIC_API_KEY": "",
                "ANTHROPIC_CUSTOM_HEADERS": "",
                "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
                "CLAUDE_CODE_USE_BEDROCK": "",
                "CLAUDE_CODE_USE_VERTEX": "",
                "CLAUDE_CODE_USE_FOUNDRY": "",
                "CLAUDE_CODE_USE_ANTHROPIC_AWS": "",
                "CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD": "",
                "CLAUDE_CODE_USE_MANTLE": "",
                "CLAUDE_CODE_USE_GATEWAY": "",
                "ANTHROPIC_DEFAULT_FABLE_MODEL": "orchard-1",
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "orchard-1",
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "orchard-1",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "orchard-1",
                "ANTHROPIC_SMALL_FAST_MODEL": "orchard-1",
                "CLAUDE_CODE_SUBAGENT_MODEL": "orchard-1",
                "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
                "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
                "DISABLE_ERROR_REPORTING": "1",
            },
        )

    def test_a_target_and_a_route_do_not_print_the_key(self):
        self.assertNotIn("sekret-key", repr(target()))
        route = router("claude").endpoint_route(target("anthropic-messages"))
        self.assertNotIn("sekret-key", repr(route))

    def test_claude_is_told_the_context_window_of_the_endpoint(self):
        route = router("claude").endpoint_route(target("anthropic-messages", context_tokens=262144))
        self.assertEqual(route.env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "262144")

    def test_codex_gets_one_provider_defined_on_the_command_line(self):
        codex = get_harness("codex")
        route = router("codex").endpoint_route(target("openai-responses", context_tokens=4096))
        self.assertEqual(route.env, {})
        self.assertEqual(
            route.argv,
            (
                "-c",
                'model_provider="cairn-local"',
                "-c",
                'model_providers.cairn-local.name="local (cairn endpoint)"',
                "-c",
                'model_providers.cairn-local.base_url="http://localhost:11434/v1"',
                "-c",
                'model_providers.cairn-local.wire_api="responses"',
                "-c",
                'model_providers.cairn-local.env_key="CAIRN_ENDPOINT_KEY"',
                "-c",
                "model_context_window=4096",
            ),
        )
        fresh = codex.exec_argv(request("codex", model="orchard-1", route_argv=route.argv))
        resumed = codex.exec_argv(
            request("codex", model="orchard-1", route_argv=route.argv, resume="thread-1")
        )
        for argv in (fresh, resumed):
            with self.subTest(argv[:3]):
                at = argv.index('model_provider="cairn-local"')
                self.assertLess(at, argv.index("-m"))
                self.assertEqual(argv[argv.index("-m") + 1], "orchard-1")

    def test_pi_gets_the_extension_and_the_endpoint_as_data(self):
        route = router("pi").endpoint_route(target("openai-chat", context_tokens=20000))
        self.assertEqual(
            route.argv,
            (
                "-e",
                str(ENDPOINT_EXTENSION),
                "--provider",
                "cairn-local",
                "--model",
                "cairn-local/orchard-1",
            ),
        )
        self.assertTrue(ENDPOINT_EXTENSION.is_file())
        self.assertEqual(
            json.loads(route.env[ENDPOINT_ENV]),
            {
                "provider": "cairn-local",
                "name": "local (cairn endpoint)",
                "baseUrl": "http://localhost:11434/v1",
                "api": "openai-completions",
                "apiKey": "$CAIRN_ENDPOINT_KEY",
                "model": "orchard-1",
                "contextWindow": 20000,
                "maxTokens": 5000,  # a quarter of the window, below the 8192 default
            },
        )

    def test_pi_refuses_a_window_it_cannot_use(self):
        """Pi keeps 4096 tokens of a window free; a 4096-token window leaves one token
        for the answer (seen on Pi 1.11.0), so the round is refused, not started."""
        with self.assertRaisesRegex(ValueError, "context_tokens 4096 is too small for pi"):
            router("pi").endpoint_route(target("openai-chat", context_tokens=4096))
        with self.assertRaisesRegex(ValueError, "context_tokens 16383 is too small for pi"):
            router("pi").endpoint_route(target("openai-chat", context_tokens=16383))
        self.assertIsNotNone(router("pi").endpoint_route(target(context_tokens=16384)))

    def test_an_adapter_refuses_a_wire_api_outside_its_row(self):
        """A row that names an API its adapter does not speak must not route in silence
        (Codex would send the Responses API to a chat URL)."""
        for harness in HARNESSES:
            if not harness.endpoint_apis:
                continue
            for api in WIRE_APIS:
                if api in harness.endpoint_apis:
                    continue
                with (
                    self.subTest(harness.name, api=api),
                    self.assertRaisesRegex(ValueError, f"{harness.name} speaks .*, not {api}"),
                ):
                    router(harness.name).endpoint_route(target(api))

    def test_pi_keeps_the_default_answer_limit_in_a_large_window(self):
        described = json.loads(router("pi").endpoint_route(target()).env[ENDPOINT_ENV])
        self.assertEqual((described["contextWindow"], described["maxTokens"]), (128000, 8192))

    def test_pi_names_the_api_the_target_chose(self):
        pi = router("pi")
        named = {
            api: json.loads(pi.endpoint_route(target(api)).env[ENDPOINT_ENV])["api"]
            for api in HARNESS_BY_NAME["pi"].endpoint_apis
        }
        self.assertEqual(
            named,
            {
                "openai-chat": "openai-completions",
                "openai-responses": "openai-responses",
                "anthropic-messages": "anthropic-messages",
            },
        )

    def test_no_route_puts_the_key_in_an_argv(self):
        for harness in HARNESSES:
            for api in harness.endpoint_apis:
                with self.subTest(harness.name, api=api):
                    route = router(harness.name).endpoint_route(target(api))
                    self.assertNotIn("sekret-key", " ".join(route.argv))

    def test_only_claude_holds_the_key_itself_the_others_name_the_variable(self):
        self.assertNotIn("sekret-key", json.dumps(dict(router("pi").endpoint_route(target()).env)))
        codex = router("codex").endpoint_route(target("openai-responses"))
        self.assertIn(f'env_key="{ENDPOINT_KEY_ENV}"', codex.argv[-1])


# ---------------------------------------------------------------------------
# The Pi adapter
# ---------------------------------------------------------------------------


class TestPiArgv(unittest.TestCase):
    def setUp(self):
        self.pi = get_harness("pi")

    def test_a_fresh_run(self):
        self.assertEqual(
            self.pi.exec_argv(request("pi", model="sonnet", effort="high", extra=("--offline",))),
            [
                "pi",
                "--mode",
                "json",
                "--tools",
                "read,grep,find,ls",
                "--no-mcp",
                "--no-approve",
                "--model",
                "sonnet",
                "--thinking",
                "high",
                "--offline",
                "--",
                "Review the orchard plan",
            ],
        )

    def test_a_resume_names_the_session_and_a_fork_forks_it(self):
        resumed = self.pi.exec_argv(request("pi", resume="session-1"))
        self.assertEqual(resumed[3:5], ["--session", "session-1"])
        forked = self.pi.exec_argv(request("pi", resume="session-1", fork=True))
        self.assertEqual(forked[3:5], ["--fork", "session-1"])
        self.assertEqual(self.pi.resume("session-1"), ["pi", "--session", "session-1"])
        self.assertEqual(self.pi.resume("session-1", fork=True), ["pi", "--fork", "session-1"])

    def test_a_route_names_the_model_so_the_plain_flag_is_left_out(self):
        argv = self.pi.exec_argv(
            request(
                "pi", model="orchard-1", route_argv=("--provider", "p", "--model", "p/orchard-1")
            )
        )
        self.assertEqual(argv.count("--model"), 1)
        self.assertEqual(argv[argv.index("--model") + 1], "p/orchard-1")

    def test_a_large_prompt_goes_through_stdin_with_no_message_argument(self):
        argv = self.pi.exec_argv(request("pi", prompt_via_stdin=True))
        self.assertNotIn("--", argv)
        self.assertNotIn("Review the orchard plan", argv)
        self.assertEqual(argv[-2:], ["--no-mcp", "--no-approve"])
        self.assertEqual(self.pi.stdin_payload("größer"), "größer".encode())

    def test_a_profile_is_a_tool_allowlist(self):
        self.assertEqual(
            self.pi.policy_argv("review"),
            ("--tools", "read,grep,find,ls", "--no-mcp", "--no-approve"),
        )
        self.assertEqual(
            self.pi.policy_argv("edit"),
            ("--tools", "read,grep,find,ls,edit,write", "--no-mcp", "--no-approve"),
        )
        self.assertEqual(
            self.pi.policy_argv("full"), ("--tools", "read,grep,find,ls,edit,write,bash")
        )
        with self.assertRaisesRegex(ValueError, "unknown profile 'root'"):
            self.pi.policy_argv("root")
        with self.assertRaisesRegex(ValueError, "pi takes a built-in profile only"):
            self.pi.policy_argv("review", ("--tools", "bash"))

    def test_the_self_check_knows_the_thinking_levels(self):
        self.assertEqual(self.pi.self_check("any-model", "max", False), [])
        self.assertIn(
            "'ultra' is not a Pi thinking level", self.pi.self_check(None, "ultra", False)[0]
        )
        self.assertEqual(self.pi.self_check(None, None, True), ["fast mode is Codex-only"])


class TestPiEvents(unittest.TestCase):
    def setUp(self):
        self.pi = get_harness("pi")

    def parse(self, record: dict):
        return self.pi.parse_event(json.dumps(record))

    def test_the_recorded_stream_replays_to_the_answer(self):
        replay = replay_file(self.pi, PI_STREAM)
        self.assertEqual(replay.thread_id, "01a2cc63-0000-7000-8000-000000000001")
        self.assertEqual(
            replay.progress,
            [
                "message: Looking.",
                'tool: read {"path": "notes.txt"}',
                "message: 4417-KESTREL",
            ],
        )
        self.assertEqual(replay.last_message, "4417-KESTREL")
        done = replay.done
        assert done is not None
        self.assertEqual(done.status, "succeeded")
        self.assertEqual(done.text, "4417-KESTREL")
        # Both assistant messages of the run count: 73 + 120 in, 10 + 8 out, 0.25 each.
        self.assertEqual(
            done.usage, {"input_tokens": 193, "output_tokens": 18, "total_cost_usd": 0.5}
        )
        self.assertEqual(replay.notices, [])

    def test_a_failed_answer_is_read_from_the_stream(self):
        failed = {
            "role": "assistant",
            "content": [],
            "stopReason": "error",
            "errorMessage": "404: no model",
        }
        (done,) = self.parse({"type": "agent_end", "messages": [failed], "willRetry": False})
        self.assertEqual((done.kind, done.status), ("done", "failed"))
        self.assertEqual(done.error, "error: 404: no model")
        self.assertEqual(done.raw_type, "agent_end:error")

    def test_every_stop_reason_but_stop_fails(self):
        for reason in ("error", "aborted", "length", "toolUse", "deferred", ""):
            with self.subTest(reason):
                message = {"role": "assistant", "content": [], "stopReason": reason}
                (done,) = self.parse({"type": "agent_end", "messages": [message]})
                self.assertEqual(done.status, "failed")
        ok = {
            "role": "assistant",
            "content": [{"type": "text", "text": "yes"}],
            "stopReason": "stop",
        }
        (done,) = self.parse({"type": "agent_end", "messages": [ok]})
        self.assertEqual((done.status, done.text), ("succeeded", "yes"))

    def test_a_run_that_pi_retries_fails_until_the_next_run_replaces_it(self):
        failed = {"role": "assistant", "content": [], "stopReason": "error", "errorMessage": "529"}
        (done,) = self.parse({"type": "agent_end", "messages": [failed], "willRetry": True})
        self.assertEqual((done.kind, done.status), ("done", "failed"))
        self.assertEqual(done.error, "Pi was retrying the run: 529")
        # A success before it does not survive: the last verdict of the stream stands.
        ok = {"role": "assistant", "content": [{"type": "text", "text": "y"}], "stopReason": "stop"}
        replay = Replay()
        replay.feed(self.parse({"type": "agent_end", "messages": [ok]}))
        replay.feed(self.parse({"type": "agent_end", "messages": [failed], "willRetry": True}))
        assert replay.done is not None
        self.assertEqual(replay.done.status, "failed")

    def test_a_cost_of_zero_is_unknown_and_is_left_out(self):
        free = {
            "role": "assistant",
            "content": [{"type": "text", "text": "yes"}],
            "stopReason": "stop",
            "usage": {"input": 5, "output": 2, "cost": {"total": 0}},
        }
        (done,) = self.parse({"type": "agent_end", "messages": [free]})
        self.assertEqual(done.usage, {"input_tokens": 5, "output_tokens": 2})

    def test_a_run_with_no_assistant_message_fails(self):
        (done,) = self.parse({"type": "agent_end", "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(done.error, "the run ended with no assistant message")

    def test_a_new_run_withdraws_the_verdict_and_the_answer_of_the_run_before(self):
        """Pi can start the work again after an agent_end. A stream that stops inside
        the later run did not succeed, and an earlier answer is not this round's."""
        ok = {
            "role": "assistant",
            "content": [{"type": "text", "text": "draft"}],
            "stopReason": "stop",
        }
        replay = Replay()
        for record in (
            {"type": "agent_start"},
            {"type": "message_end", "message": ok},
            {"type": "agent_end", "messages": [ok]},
        ):
            replay.feed(self.parse(record))
        assert replay.done is not None
        self.assertEqual((replay.done.status, replay.last_message), ("succeeded", "draft"))
        replay.feed(self.parse({"type": "agent_start"}))
        self.assertIsNone(replay.done)
        self.assertIsNone(replay.last_message)

    def test_an_aborted_stream_fails_and_a_settled_one_adds_nothing(self):
        (done,) = self.parse({"type": "agent_settled", "aborted": True})
        self.assertEqual((done.status, done.error), ("failed", "the run was aborted"))
        self.assertEqual(self.parse({"type": "agent_settled", "aborted": False}), [])

    def test_a_shell_call_is_a_command_and_a_failed_tool_is_named(self):
        (command,) = self.parse(
            {"type": "tool_execution_start", "toolName": "bash", "args": {"command": "ls -la"}}
        )
        self.assertEqual((command.kind, command.text), ("command", "ls -la"))
        (failed,) = self.parse(
            {
                "type": "tool_execution_end",
                "toolName": "read",
                "isError": True,
                "result": {"content": [{"type": "text", "text": "no such file"}]},
            }
        )
        self.assertEqual(failed.text, "tool failed: read no such file")
        self.assertEqual(
            self.parse({"type": "tool_execution_end", "toolName": "read", "isError": False}), []
        )

    def test_deltas_and_other_roles_are_silent_and_noise_is_a_notice(self):
        self.assertEqual(self.parse({"type": "message_update", "assistantMessageEvent": {}}), [])
        self.assertEqual(
            self.parse({"type": "message_end", "message": {"role": "user", "content": "x"}}), []
        )
        (notice,) = self.pi.parse_event("warming up")
        self.assertEqual((notice.kind, notice.text), ("notice", "non-JSON stdout: warming up"))
        (retry,) = self.parse(
            {
                "type": "auto_retry_start",
                "attempt": 1,
                "maxAttempts": 3,
                "errorMessage": "529 overloaded",
            }
        )
        self.assertEqual(retry.text, "retry 1/3: 529 overloaded")


class TestForkThroughTheRequest(unittest.TestCase):
    """The runner used to patch the argv per peer; the request now carries ``fork``."""

    def test_claude_forks_with_its_flag_before_the_extra_args(self):
        argv = get_harness("claude").exec_argv(
            request("claude", resume="s-1", fork=True, extra=("--add-dir", "/tmp/x"))
        )
        self.assertEqual(argv[argv.index("--fork-session") + 1 :][:2], ["--add-dir", "/tmp/x"])
        plain = get_harness("claude").exec_argv(request("claude", resume="s-1"))
        self.assertNotIn("--fork-session", plain)

    def test_codex_forks_with_its_subcommand(self):
        codex = get_harness("codex")
        self.assertEqual(
            codex.exec_argv(request("codex", resume="t-1", fork=True))[:3],
            ["codex", "exec", "fork"],
        )
        self.assertEqual(
            codex.exec_argv(request("codex", resume="t-1"))[:3], ["codex", "exec", "resume"]
        )


# ---------------------------------------------------------------------------
# Rounds on an endpoint, with stub CLIs
# ---------------------------------------------------------------------------


class TestEndpointRounds(InvokeFixture):
    def setUp(self):
        super().setUp()
        stub = self.bin / "pi"
        stub.write_text(f"#!{sys.executable}\n" + (FIXTURES / "pi_stub.py").read_text())
        stub.chmod(0o755)
        server, self.url = serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.down = closed_url()
        every = {
            "anthropic-messages": self.url,
            "openai-responses": f"{self.url}/v1",
            "openai-chat": f"{self.url}/v1",
        }
        self.write_config(
            endpoints={
                "local": {
                    "apis": every,
                    "model": "orchard",
                    "models": {"orchard": "orchard-1:cloud"},
                    "context_tokens": 32768,
                    "env": {"ORCHARD_FLAG": "on"},
                },
                "keyed": {"apis": every, "model": "orchard-1", "api_key_env": "ORCHARD_KEY"},
                "open": {"apis": every, "model": "orchard-1", "max_profile": "full"},
                "chat": {"apis": {"openai-chat": f"{self.url}/v1"}, "model": "orchard-1"},
                "down": {
                    "apis": {"anthropic-messages": self.down},
                    "model": "orchard-1",
                    "hint": "start the orchard server",
                },
                "clash": {
                    "apis": every,
                    "model": "orchard-1",
                    "env": {"ANTHROPIC_BASE_URL": "http://elsewhere"},
                },
            }
        )

    def run_peer(self, peer, *args, env=None):
        return self.invoke(
            peer,
            "--json",
            "--no-index",
            "--cd",
            self.cwd,
            "--prompt",
            "Review the orchard plan",
            *args,
            env=env,
        )

    def thread_state(self, peer, thread_id):
        return json.loads(
            (self.root / "data/logs/invoke" / peer / thread_id / "thread.json").read_text()
        )

    def test_claude_runs_on_the_endpoint_with_its_default_model(self):
        result, data = self.run_peer("claude", "--endpoint", "local")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(data["status"], "succeeded")
        self.assertEqual(data["model"], "orchard-1:cloud")  # the short name, resolved
        self.assertEqual(
            data["endpoint"],
            {"name": "local", "api": "anthropic-messages", "url": self.url, "key_env": None},
        )
        (call,) = self.stub_calls()
        self.assertEqual(call["argv"][call["argv"].index("--model") + 1], "orchard-1:cloud")
        env = call["env"]
        self.assertEqual(env["ANTHROPIC_BASE_URL"], self.url)
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "local")
        self.assertEqual(env[ENDPOINT_KEY_ENV], "local")
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "orchard-1:cloud")
        self.assertEqual(env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "32768")
        self.assertEqual(env["ORCHARD_FLAG"], "on")  # the endpoint's own env
        state = self.thread_state("claude", data["thread_id"])
        self.assertEqual(state["endpoint"], "local")
        self.assertEqual(state["rounds"][0]["endpoint"], data["endpoint"])

    def test_a_peer_on_its_own_service_gets_none_of_it(self):
        result, data = self.run_peer("claude")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(data["endpoint"])
        (call,) = self.stub_calls()
        for name in (
            "ANTHROPIC_BASE_URL",
            "ANTHROPIC_AUTH_TOKEN",
            ENDPOINT_KEY_ENV,
            "ORCHARD_FLAG",
        ):
            self.assertNotIn(name, call["env"])
        self.assertIsNone(self.thread_state("claude", data["thread_id"])["endpoint"])

    def test_a_nested_round_drops_what_its_callers_endpoint_round_set(self):
        """A peer on an endpoint that starts another peer passes its environment on. The
        nested round is on the peer's own service, so it must not inherit the route."""
        first, _ = self.run_peer("claude", "--endpoint", "local")
        self.assertEqual(first.returncode, 0, first.stderr)
        parent = self.stub_calls()[0]["env"]
        inherited = {
            name: value
            for name, value in parent.items()
            if name in parent[ENDPOINT_VARS_ENV].split(",") or name == ENDPOINT_VARS_ENV
        }
        self.assertIn("ANTHROPIC_BASE_URL", inherited)
        self.assertIn(ENDPOINT_KEY_ENV, inherited)
        self.assertIn("ORCHARD_FLAG", inherited)
        nested, data = self.run_peer("claude", env=inherited)
        self.assertEqual(nested.returncode, 0, nested.stderr)
        self.assertIsNone(data["endpoint"])
        child = self.stub_calls()[1]["env"]
        for name in inherited:
            self.assertNotIn(name, child)
        # The base URL was the caller's route, not the user's own: no warning about it.
        self.assertEqual([w for w in data["warnings"] if "ANTHROPIC_BASE_URL" in w], [])

    def test_a_nested_endpoint_round_does_not_take_its_callers_key(self):
        """Endpoint B names as its key variable one that the caller's round on endpoint A
        set. The nested round must not send A's key to B's server."""
        inherited = {"ORCHARD_KEY": "key-of-endpoint-a-0123", ENDPOINT_VARS_ENV: "ORCHARD_KEY"}
        result, data = self.run_peer("claude", "--endpoint", "keyed", env=inherited)
        self.assertEqual(result.returncode, 2)
        self.assertIn("the variable ORCHARD_KEY is not set", data["error"])
        self.assertEqual(self.stub_calls(), [])

    def test_a_base_url_of_the_shell_is_kept_and_named_in_a_warning(self):
        """A user's own gateway is theirs to set; the round says that its record cannot
        name where it ran."""
        result, data = self.run_peer("claude", env={"ANTHROPIC_BASE_URL": "http://gateway.test"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.stub_calls()[0]["env"]["ANTHROPIC_BASE_URL"], "http://gateway.test")
        (warning,) = [w for w in data["warnings"] if "ANTHROPIC_BASE_URL" in w]
        self.assertIn("claude may run on another server than its own service", warning)
        _, data = self.run_peer("claude")
        self.assertEqual([w for w in data["warnings"] if "ANTHROPIC_BASE_URL" in w], [])

    def test_headers_of_the_shell_do_not_reach_the_endpoint(self):
        result, _ = self.run_peer(
            "claude", "--endpoint", "local", env={"ANTHROPIC_CUSTOM_HEADERS": "X-Corp-Token: s3"}
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.stub_calls()[0]["env"]["ANTHROPIC_CUSTOM_HEADERS"], "")

    def test_the_key_comes_from_its_variable_and_is_never_recorded(self):
        result, data = self.run_peer(
            "claude", "--endpoint", "keyed", env={"ORCHARD_KEY": "sekret-9"}
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        (call,) = self.stub_calls()
        self.assertEqual(call["env"]["ANTHROPIC_AUTH_TOKEN"], "sekret-9")
        self.assertEqual(call["env"][ENDPOINT_KEY_ENV], "sekret-9")
        run_dir = self.root / "data/logs/invoke/claude" / data["thread_id"]
        for path in run_dir.iterdir():
            with self.subTest(path.name):
                self.assertNotIn("sekret-9", path.read_text())
        self.assertNotIn("sekret-9", result.stdout + result.stderr)

    def test_a_missing_key_variable_refuses_before_anything_starts(self):
        result, data = self.run_peer("claude", "--endpoint", "keyed")
        self.assertEqual(result.returncode, 2)
        self.assertIn("the variable ORCHARD_KEY is not set", data["error"])
        short, data = self.run_peer("claude", "--endpoint", "keyed", env={"ORCHARD_KEY": "abc"})
        self.assertEqual(short.returncode, 2)
        self.assertIn("the key in ORCHARD_KEY is shorter than 8 characters", data["error"])
        self.assertEqual(self.stub_calls(), [])

    def test_codex_runs_on_the_endpoint_without_its_model_catalogue(self):
        result, data = self.run_peer("codex", "--endpoint", "local")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            data["endpoint"],
            {"name": "local", "api": "openai-responses", "url": f"{self.url}/v1", "key_env": None},
        )
        (call,) = self.stub_calls()
        argv = call["argv"]
        self.assertIn('model_provider="cairn-local"', argv)
        self.assertIn(f'model_providers.cairn-local.base_url="{self.url}/v1"', argv)
        self.assertEqual(argv[argv.index("-m") + 1], "orchard-1:cloud")
        self.assertEqual(call["env"][ENDPOINT_KEY_ENV], "local")
        # The same model on Codex's own service fails the catalogue check.
        refused, own = self.run_peer("codex", "--model", "orchard-1:cloud")
        self.assertEqual(refused.returncode, 2)
        self.assertIn("is not in this machine's Codex model cache", own["error"])

    def test_pi_runs_resumes_and_stays_on_the_endpoint(self):
        result, data = self.run_peer("pi", "--endpoint", "local")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(data["status"], "succeeded")
        self.assertEqual(data["last_message"], "PONG")
        self.assertEqual(data["endpoint"]["api"], "openai-chat")
        self.assertEqual(
            data["native_policy"], ["--tools", "read,grep,find,ls", "--no-mcp", "--no-approve"]
        )
        again, second = self.invoke(
            "pi", "--json", "--no-index", "--resume", data["thread_id"], "--prompt", "And again"
        )
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(second["thread_id"], data["thread_id"])
        self.assertEqual(second["endpoint"], data["endpoint"])
        first_call, second_call = self.stub_calls()
        self.assertEqual(first_call["thread"], data["thread_id"])  # from the session header
        self.assertEqual(second_call["argv"][3:5], ["--session", data["thread_id"]])
        for call in (first_call, second_call):
            argv = call["argv"]
            self.assertEqual(argv[argv.index("--provider") + 1], "cairn-local")
            self.assertEqual(argv[argv.index("--model") + 1], "cairn-local/orchard-1:cloud")
            self.assertEqual(json.loads(call["env"][ENDPOINT_ENV])["baseUrl"], f"{self.url}/v1")

    def test_pi_on_its_own_providers_needs_no_endpoint(self):
        result, _ = self.run_peer("pi", "--model", "sonnet")
        self.assertEqual(result.returncode, 0, result.stderr)
        (call,) = self.stub_calls()
        self.assertNotIn("-e", call["argv"])
        self.assertNotIn(ENDPOINT_ENV, call["env"])
        self.assertEqual(call["argv"][call["argv"].index("--model") + 1], "sonnet")

    def test_pi_refuses_an_output_schema_it_cannot_pass_on(self):
        schema = self.root / "schema.json"
        schema.write_text("{}")
        result, data = self.run_peer("pi", "--output-schema", str(schema))
        self.assertEqual(result.returncode, 2)
        self.assertIn("pi takes no --output-schema", data["error"])
        self.assertEqual(self.stub_calls(), [])

    def test_a_failed_pi_answer_fails_the_round_though_pi_exits_0(self):
        result, data = self.run_peer("pi", "--endpoint", "local", env={"STUB_MODE": "error"})
        self.assertEqual(result.returncode, 1)
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["error"], "error: 404: model 'orchard-9' not found")

    def test_a_run_pi_retried_ends_on_the_second_verdict(self):
        result, data = self.run_peer("pi", "--endpoint", "local", env={"STUB_MODE": "retry"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((data["status"], data["last_message"]), ("succeeded", "PONG"))

    def test_a_thread_stays_on_the_service_it_started_on(self):
        _, on_endpoint = self.run_peer("claude", "--endpoint", "local")
        _, on_own = self.run_peer("claude")
        moved, data = self.invoke(
            "claude",
            "--json",
            "--resume",
            on_endpoint["thread_id"],
            "--endpoint",
            "open",
            "--prompt",
            "x",
        )
        self.assertEqual(moved.returncode, 2)
        self.assertIn("runs on endpoint 'local'; a thread stays on the service", data["error"])
        added, data = self.invoke(
            "claude",
            "--json",
            "--resume",
            on_own["thread_id"],
            "--endpoint",
            "local",
            "--prompt",
            "x",
        )
        self.assertEqual(added.returncode, 2)
        self.assertIn("runs on claude's own service", data["error"])
        self.assertEqual(len(self.stub_calls()), 2)  # neither refusal started a peer
        kept, data = self.invoke(
            "claude", "--json", "--no-index", "--resume", on_endpoint["thread_id"], "--prompt", "x"
        )
        self.assertEqual(kept.returncode, 0, kept.stderr)
        self.assertEqual(data["endpoint"]["name"], "local")
        self.assertEqual(self.stub_calls()[-1]["env"]["ANTHROPIC_BASE_URL"], self.url)

    def test_a_fork_stays_on_the_endpoint_of_its_thread(self):
        _, first = self.run_peer("claude", "--endpoint", "local")
        forked, data = self.invoke(
            "claude",
            "--json",
            "--no-index",
            "--resume",
            first["thread_id"],
            "--fork",
            "--prompt",
            "x",
        )
        self.assertEqual(forked.returncode, 0, forked.stderr)
        self.assertNotEqual(data["thread_id"], first["thread_id"])
        self.assertEqual(data["endpoint"], first["endpoint"])
        call = self.stub_calls()[-1]
        self.assertIn("--fork-session", call["argv"])
        self.assertEqual(call["env"]["ANTHROPIC_BASE_URL"], self.url)
        self.assertEqual(self.thread_state("claude", data["thread_id"])["endpoint"], "local")

    def test_an_endpoint_that_moved_needs_one_explicit_yes(self):
        """The config can point an endpoint at another server between rounds. The
        thread's history must not follow it there silently."""
        _, first = self.run_peer("claude", "--endpoint", "local")
        other, elsewhere = serve()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        endpoints_now = json.loads(self.config.read_text())["invoke"]["endpoints"]
        endpoints_now["local"]["apis"]["anthropic-messages"] = elsewhere
        self.write_config(endpoints=endpoints_now)
        silent, data = self.invoke(
            "claude", "--json", "--no-index", "--resume", first["thread_id"], "--prompt", "x"
        )
        self.assertEqual(silent.returncode, 2)
        self.assertIn(
            f"endpoint local now resolves to anthropic-messages at {elsewhere}", data["error"]
        )
        self.assertIn(f"used anthropic-messages at {self.url}", data["error"])
        self.assertEqual(len(self.stub_calls()), 1)
        stated, data = self.invoke(
            "claude",
            "--json",
            "--no-index",
            "--resume",
            first["thread_id"],
            "--endpoint",
            "local",
            "--prompt",
            "x",
        )
        self.assertEqual(stated.returncode, 0, stated.stderr)
        self.assertEqual(data["endpoint"]["url"], elsewhere)

    def test_a_fork_does_not_follow_a_moved_endpoint_either(self):
        _, first = self.run_peer("claude", "--endpoint", "local")
        other, elsewhere = serve()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        endpoints_now = json.loads(self.config.read_text())["invoke"]["endpoints"]
        endpoints_now["local"]["apis"]["anthropic-messages"] = elsewhere
        self.write_config(endpoints=endpoints_now)
        forked, data = self.invoke(
            "claude",
            "--json",
            "--no-index",
            "--resume",
            first["thread_id"],
            "--fork",
            "--prompt",
            "x",
        )
        self.assertEqual(forked.returncode, 2)
        self.assertIn(f"now resolves to anthropic-messages at {elsewhere}", data["error"])
        self.assertEqual(len(self.stub_calls()), 1)

    def test_a_last_round_that_names_no_server_needs_the_endpoint_stated(self):
        """A record whose last round names the endpoint but no URL cannot show that the
        server is the same one, so the resume needs ``--endpoint``."""
        _, first = self.run_peer("claude", "--endpoint", "local")
        path = self.root / "data/logs/invoke/claude" / first["thread_id"] / "thread.json"
        state = json.loads(path.read_text())
        state["rounds"][0]["endpoint"] = {"name": "local"}
        path.write_text(json.dumps(state))
        silent, data = self.invoke(
            "claude", "--json", "--no-index", "--resume", first["thread_id"], "--prompt", "x"
        )
        self.assertEqual(silent.returncode, 2)
        self.assertIn("used a server its record does not name", data["error"])
        self.assertEqual(len(self.stub_calls()), 1)
        stated, _ = self.invoke(
            "claude",
            "--json",
            "--no-index",
            "--resume",
            first["thread_id"],
            "--endpoint",
            "local",
            "--prompt",
            "x",
        )
        self.assertEqual(stated.returncode, 0, stated.stderr)

    def test_a_recorded_model_id_is_not_read_as_a_short_name_again(self):
        endpoints_now = json.loads(self.config.read_text())["invoke"]["endpoints"]
        endpoints_now["local"]["models"] = {"orchard": "v1", "v1": "v2"}
        self.write_config(endpoints=endpoints_now)
        _, first = self.run_peer("claude", "--endpoint", "local")
        self.assertEqual(first["model"], "v1")
        again, data = self.invoke(
            "claude", "--json", "--no-index", "--resume", first["thread_id"], "--prompt", "x"
        )
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(data["model"], "v1")
        # A thread that chose another model keeps it, not the endpoint's default.
        _, other = self.run_peer("claude", "--endpoint", "local", "--model", "glm-5.3-flash")
        kept, data = self.invoke(
            "claude", "--json", "--no-index", "--resume", other["thread_id"], "--prompt", "x"
        )
        self.assertEqual(kept.returncode, 0, kept.stderr)
        self.assertEqual(data["model"], "glm-5.3-flash")
        # A model named again on the resume is a new choice, and a short name resolves.
        _, data = self.invoke(
            "claude",
            "--json",
            "--no-index",
            "--resume",
            first["thread_id"],
            "--model",
            "v1",
            "--prompt",
            "x",
        )
        self.assertEqual(data["model"], "v2")

    def test_the_peers_default_model_and_effort_stay_with_its_own_service(self):
        self.write_config(
            endpoints=json.loads(self.config.read_text())["invoke"]["endpoints"],
            claude={"model": "opus", "effort": "high"},
        )
        result, data = self.run_peer("claude", "--endpoint", "local")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((data["model"], data["effort"]), ("orchard-1:cloud", None))
        self.assertNotIn("--effort", self.stub_calls()[0]["argv"])
        _, data = self.run_peer("claude")
        self.assertEqual((data["model"], data["effort"]), ("opus", "high"))

    def test_a_key_the_peer_echoes_is_redacted_in_what_cairn_derives(self):
        """cairn puts the key in no record. A server or a tool can still print it; then
        the raw stream holds it, and everything cairn reads from the stream does not."""
        key = "sekret-key-0123456789"
        result, data = self.run_peer(
            "claude",
            "--endpoint",
            "keyed",
            env={"ORCHARD_KEY": key, "STUB_ANSWER": f"401: bad key {key}"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(data["last_message"], "401: bad key <endpoint key>")
        self.assertEqual(data["endpoint"]["key_env"], "ORCHARD_KEY")
        self.assertNotIn(key, result.stdout + result.stderr)
        run_dir = self.root / "data/logs/invoke/claude" / data["thread_id"]
        for name in ("thread.json", "result-01.json", "answer-01.md"):
            with self.subTest(name):
                self.assertNotIn(key, (run_dir / name).read_text())
        self.assertIn(key, (run_dir / "events-01.jsonl").read_text())  # the peer's own output
        self.assertEqual((run_dir / "events-01.jsonl").stat().st_mode & 0o777, 0o600)
        self.assertEqual((run_dir / "stderr-01.log").stat().st_mode & 0o777, 0o600)
        # A later reader redacts too, when its own shell holds the key variable.
        status, _ = self.invoke(
            "status", data["thread_id"], "--json", check_json=False, env={"ORCHARD_KEY": key}
        )
        self.assertNotIn(key, status.stdout)
        self.assertIn("401: bad key <endpoint key>", status.stdout)

    def test_a_key_in_the_answer_file_of_codex_is_redacted(self):
        """Codex writes its answer to a file itself; that file is the published answer."""
        key = "sekret-key-0123456789"
        result, data = self.run_peer(
            "codex",
            "--endpoint",
            "keyed",
            env={"ORCHARD_KEY": key, "STUB_ANSWER": f"the key is {key}"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(data["last_message"], "the key is <endpoint key>")
        run_dir = self.root / "data/logs/invoke/codex" / data["thread_id"]
        for name in ("thread.json", "result-01.json", "answer-01.md"):
            with self.subTest(name):
                self.assertNotIn(key, (run_dir / name).read_text())

    def test_a_key_in_stderr_is_redacted_in_the_error(self):
        key = "sekret-key-0123456789"
        result, data = self.run_peer(
            "pi",
            "--endpoint",
            "keyed",
            env={"ORCHARD_KEY": key, "STUB_MODE": "crash", "STUB_STDERR": f"401 bad key {key}"},
        )
        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["error"], "401 bad key <endpoint key>")
        self.assertNotIn(key, result.stdout + result.stderr)

    def test_a_key_with_a_quote_is_redacted_and_the_stream_still_parses(self):
        """JSON writes a quote with an escape, and a key can equal a word of the
        protocol (a role). The round still gets its verdict in both cases. For the
        protocol word, the whole text of the event is replaced."""
        key = 'quo"ted-key-0123456789'
        result, data = self.run_peer(
            "pi", "--endpoint", "keyed", env={"ORCHARD_KEY": key, "STUB_ANSWER": f"saw {key}"}
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(data["status"], "succeeded")
        self.assertEqual(data["last_message"], "saw <endpoint key>")
        self.assertRegex(data["endpoint"]["key_check"], r"^[0-9a-f]{8}:[0-9a-f]{4}$")
        # A key that is a word of Pi's protocol (the role of a message). The adapter
        # gets no line with the key, so it does not find the answer: the round fails,
        # and nothing of the key's use is recorded.
        self.stub_log.unlink(missing_ok=True)
        result, data = self.run_peer(
            "pi",
            "--endpoint",
            "keyed",
            env={"ORCHARD_KEY": "assistant", "STUB_ANSWER": "saw assistant"},
        )
        self.assertEqual(data["status"], "failed")
        run_dir = self.root / "data/logs/invoke/pi" / data["thread_id"]
        self.assertNotIn("saw assistant", (run_dir / "thread.json").read_text())

    def test_a_key_with_white_space_is_refused_before_anything_starts(self):
        """A line end from a file is the common case. A server gets the key without
        it, and cairn would look for the key with it."""
        for key in ("sekret-key-0123456789\r", "sekret-key-0123456789\n", " sekret-key-0123456789"):
            with self.subTest(key=key):
                refused, data = self.run_peer(
                    "claude", "--endpoint", "keyed", env={"ORCHARD_KEY": key}
                )
                self.assertEqual(refused.returncode, 2)
                self.assertIn("the key in ORCHARD_KEY holds white space", data["error"])
        self.assertEqual(self.stub_calls(), [])

    def test_a_key_at_the_start_of_the_stderr_tail_is_not_recorded(self):
        """The error keeps the last 2,000 characters of stderr. The key can lie across
        that cut, or across the start of what cairn reads of the file."""
        key = "sekret-key-0123456789"
        for filler in (1985, 1995, 2005, 2015, 2100):
            with self.subTest(filler):
                result, data = self.run_peer(
                    "pi",
                    "--endpoint",
                    "keyed",
                    env={
                        "ORCHARD_KEY": key,
                        "STUB_MODE": "crash",
                        "STUB_STDERR": f"401 bad key {key} " + "z" * filler,
                    },
                )
                self.assertEqual(data["status"], "failed")
                self.assertTrue(data["error"].endswith("zzz"))
                for piece in pieces(key):
                    self.assertNotIn(piece, data["error"])
                    self.assertNotIn(piece, result.stdout + result.stderr)
        # The read starts one character into a first copy of the key, and two whole
        # copies follow. Taking those out makes the text shorter, so a cut that counts
        # from the end alone would reach back into the first copy.
        head, rest = "401 bad key ", f" again {key} and {key} zzz"
        filler = 2000 + 1 - len(rest) - 2  # one space after the first copy, one newline
        result, data = self.run_peer(
            "pi",
            "--endpoint",
            "keyed",
            env={
                "ORCHARD_KEY": key,
                "STUB_MODE": "crash",
                "STUB_STDERR": head + key + " " + "z" * filler + rest,
            },
        )
        self.assertTrue(data["error"].endswith("<endpoint key> and <endpoint key> zzz"))
        for piece in pieces(key):
            self.assertNotIn(piece, data["error"])

    def test_a_reader_without_the_key_never_prints_it(self):
        """``status`` and ``tail`` in a shell that does not hold the key variable. A
        finished round shows its record, which its runner wrote with the key in hand.
        A replay of the stream is withheld, and the output says so."""
        key = "sekret-key-0123456789"
        _, data = self.run_peer(
            "claude",
            "--endpoint",
            "keyed",
            env={"ORCHARD_KEY": key, "STUB_ANSWER": f"401: bad key {key}"},
        )
        status, shown = self.invoke("status", data["thread_id"], "--json")
        self.assertNotIn(key, status.stdout)
        self.assertEqual(shown["last_message"], "401: bad key <endpoint key>")
        self.assertIn("message: 401: bad key <endpoint key>", shown["progress"])
        self.assertIn("401: bad key <endpoint key>", shown["last_event"] + str(shown["progress"]))
        self.assertIsNone(shown["redaction"])
        for flags in (("--no-follow",), ("--no-follow", "--json")):
            with self.subTest(flags):
                tail, _ = self.invoke("tail", data["thread_id"], *flags, check_json=False)
                self.assertNotIn(key, tail.stdout)
                self.assertIn(
                    "redaction: withheld: ORCHARD_KEY is not set in this shell", tail.stdout
                )
                self.assertIn(endpoints.WITHHELD, tail.stdout)
        # A shell whose variable holds another key (a new one, after a change) is blind too.
        stale, _ = self.invoke(
            "tail",
            data["thread_id"],
            "--no-follow",
            check_json=False,
            env={"ORCHARD_KEY": "brand-new-key-987654"},
        )
        self.assertNotIn(key, stale.stdout)
        self.assertIn(
            "ORCHARD_KEY holds another key in this shell than the round used", stale.stdout
        )
        # With the key in the shell, the same replay shows the text without it.
        tail, _ = self.invoke(
            "tail", data["thread_id"], "--no-follow", check_json=False, env={"ORCHARD_KEY": key}
        )
        self.assertIn("MSG 401: bad key <endpoint key>", tail.stdout)
        self.assertNotIn("redaction:", tail.stdout)

    def test_a_finisher_without_the_key_withholds_the_text_and_says_so(self):
        """The runner died before it wrote the record. A reader in a shell without the
        key variable finishes the round: the record holds no text of the peer, and says
        why."""
        key = "sekret-key-0123456789"
        _, data = self.run_peer(
            "claude",
            "--endpoint",
            "keyed",
            env={"ORCHARD_KEY": key, "STUB_ANSWER": f"401: bad key {key}"},
        )
        path = self.root / "data/logs/invoke/claude" / data["thread_id"] / "thread.json"
        state = json.loads(path.read_text())
        for name in (
            "finished_at",
            "outcome",
            "exit_code",
            "progress",
            "last_message",
            "last_event",
        ):
            state["rounds"][0].pop(name, None)
        path.write_text(json.dumps(state))
        # Before anybody finished it: a view of the running round is withheld too.
        with patch.dict("os.environ", {}, clear=False):
            obs = invoke.observe(config.get_config(), path.parent, settle=False)
        self.assertEqual(obs.replay.last_message, endpoints.WITHHELD)
        assert obs.redaction is not None
        self.assertIn("withheld: ORCHARD_KEY", obs.redaction)
        status, shown = self.invoke("status", data["thread_id"], "--json")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertNotIn(key, status.stdout)
        round_ = json.loads(path.read_text())["rounds"][0]
        self.assertTrue(round_["adopted_at"])
        self.assertEqual(round_["outcome"], "succeeded")
        self.assertEqual(round_["last_message"], endpoints.WITHHELD)
        self.assertIn("withheld: ORCHARD_KEY is not set in this shell", round_["redaction"])
        self.assertEqual(shown["redaction"], round_["redaction"])
        self.assertNotIn(key, path.read_text())
        self.assertNotIn(key, (path.parent / "answer-01.md").read_text())

    def test_a_tail_does_not_take_the_verdict_of_a_run_that_started_again(self):
        """Pi answered and then started the round's work again. A tail of that stream,
        before any record, has no verdict yet."""
        _, data = self.run_peer("pi", "--endpoint", "local")
        run_dir = self.root / "data/logs/invoke/pi" / data["thread_id"]
        state = json.loads((run_dir / "thread.json").read_text())
        for name in ("finished_at", "outcome", "exit_code"):
            state["rounds"][0].pop(name, None)
        (run_dir / "thread.json").write_text(json.dumps(state))
        before, _ = self.invoke("tail", data["thread_id"], "--no-follow", check_json=False)
        self.assertEqual(before.stdout.splitlines()[-1], "RESULT succeeded")
        with (run_dir / "events-01.jsonl").open("a") as stream:
            stream.write(json.dumps({"type": "agent_start"}) + "\n")
        after, _ = self.invoke("tail", data["thread_id"], "--no-follow", check_json=False)
        self.assertEqual(after.stdout.splitlines()[-1], "RESULT running")

    def test_the_resume_command_of_an_endpoint_thread_is_the_cairn_one(self):
        _, on_endpoint = self.run_peer("claude", "--endpoint", "local")
        _, on_own = self.run_peer("claude")
        self.assertEqual(
            self.thread_state("claude", on_endpoint["thread_id"])["resume_command"],
            f"cairn invoke claude --resume {on_endpoint['thread_id']} --prompt '...'",
        )
        self.assertEqual(
            self.thread_state("claude", on_own["thread_id"])["resume_command"],
            f"claude --resume {on_own['thread_id']}",
        )

    def test_a_native_resume_of_an_endpoint_thread_is_refused(self):
        _, on_endpoint = self.run_peer("claude", "--endpoint", "local")
        _, on_own = self.run_peer("claude")
        cfg = config.load_config_from(self.config)
        with self.assertRaisesRegex(
            ValueError, "ran on the model endpoint 'local'; a native resume"
        ):
            native_resume_argv(cfg, "claude", on_endpoint["thread_id"], False)
        self.assertEqual(
            native_resume_argv(cfg, "claude", on_own["thread_id"], False),
            ["claude", "--resume", on_own["thread_id"]],
        )
        self.assertEqual(
            native_resume_argv(cfg, "claude", "no-such-session", True),
            ["claude", "--resume", "no-such-session", "--fork-session"],
        )

    def test_a_thread_record_that_cannot_be_read_refuses_the_native_resume(self):
        """Not knowing the service is not the same as the peer's own service."""
        _, on_endpoint = self.run_peer("claude", "--endpoint", "local")
        record = self.root / "data/logs/invoke/claude" / on_endpoint["thread_id"] / "thread.json"
        cfg = config.load_config_from(self.config)
        record.write_text("{ not json")
        with self.assertRaisesRegex(ValueError, "unreadable"):
            native_resume_argv(cfg, "claude", on_endpoint["thread_id"], False)
        # A record whose top-level endpoint is gone still knows where its round ran.
        state = {
            "peer": "claude",
            "cwd": self.cwd,
            "profile": "review",
            "thread_id": on_endpoint["thread_id"],
            "rounds": [{"round": 1, "endpoint": {"name": "local", "url": self.url}}],
        }
        record.write_text(json.dumps(state))
        with self.assertRaisesRegex(ValueError, "ran on the model endpoint 'local'"):
            native_resume_argv(cfg, "claude", on_endpoint["thread_id"], False)
        refused, data = self.invoke(
            "claude", "--json", "--resume", on_endpoint["thread_id"], "--prompt", "x"
        )
        self.assertEqual(refused.returncode, 2)
        self.assertIn("names no endpoint, but its last round ran on 'local'", data["error"])

    def test_a_round_that_another_round_overtook_is_refused(self):
        """The checks run before the thread lock. A round that finished in between
        changes what they were made against, so this round does not start."""
        _, first = self.run_peer("claude", "--endpoint", "local")
        acquire = invoke.ThreadLock.acquire

        def overtaken(lock, run_dir):
            state = ThreadState.load(run_dir / "thread.json")
            state.rounds.append({**state.rounds[-1], "round": 2})
            state.save()
            return acquire(lock, run_dir)

        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(invoke.ThreadLock, "acquire", overtaken),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = invoke.main(
                ["claude", "--json", "--no-index", "--resume", first["thread_id"], "--prompt", "x"]
            )
        self.assertEqual(code, 2)
        self.assertIn("got another round while this one was starting", err.getvalue())
        self.assertEqual(len(self.stub_calls()), 1)

    def test_an_effort_the_cli_does_not_take_is_refused_on_an_endpoint(self):
        for peer in ("pi", "claude"):
            with self.subTest(peer):
                result, data = self.run_peer(peer, "--endpoint", "local", "--effort", "ultra")
                self.assertEqual(result.returncode, 2)
                self.assertIn(f"effort 'ultra' is not a value {peer} takes", data["error"])
        self.assertEqual(self.stub_calls(), [])
        # Codex takes any effort string; the endpoint's model decides.
        codex, _ = self.run_peer("codex", "--endpoint", "local", "--effort", "ultra")
        self.assertEqual(codex.returncode, 0, codex.stderr)

    def test_a_second_pi_run_withdraws_the_answer_of_the_first(self):
        """Pi answered "draft", started the work again and ended with an empty answer.
        The draft is not the answer of the round."""
        result, data = self.run_peer("pi", "--endpoint", "local", env={"STUB_MODE": "second"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(data["last_message"])
        self.assertIn("empty answer: the peer ended without a final message", data["warnings"])

    def test_a_pi_round_with_no_caller_says_that_it_leaves_no_document(self):
        result, data = self.run_peer("pi", "--endpoint", "local")
        self.assertEqual(result.returncode, 0, result.stderr)
        (warning,) = [w for w in data["warnings"] if "no document" in w]
        self.assertIn("pi sessions are not exported and no caller is known", warning)
        self.assertIsNone(data["exchange_doc"])
        _, data = self.run_peer("claude", "--endpoint", "local")
        self.assertEqual([w for w in data["warnings"] if "no document" in w], [])

    def test_a_large_pi_prompt_is_the_whole_stdin(self):
        big = "Review the orchard plan. " + "x" * 70_000
        result, _ = self.invoke(
            "pi", "--json", "--no-index", "--cd", self.cwd, "--endpoint", "local", "--prompt", big
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        (call,) = self.stub_calls()
        self.assertNotIn("--", call["argv"])
        self.assertEqual(call["prompt"], "")
        self.assertTrue(call["stdin"].endswith(big), call["stdin"][-80:])

    def test_a_server_that_is_off_refuses_with_the_hint_and_starts_nothing(self):
        result, data = self.run_peer("claude", "--endpoint", "down")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(data["code"], "INVOKE_ENDPOINT_UNREACHABLE")
        self.assertTrue(
            data["error"].startswith(f"endpoint down is not reachable: no answer at {self.down} ("),
            data["error"],
        )
        self.assertTrue(data["error"].endswith("; start the orchard server"), data["error"])
        self.assertEqual(self.stub_calls(), [])
        skipped, _ = self.run_peer("claude", "--endpoint", "down", "--skip-self-check")
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        self.assertEqual(len(self.stub_calls()), 1)

    def test_a_peer_that_shares_no_api_is_refused(self):
        cases = {
            "antigravity": ("local", "antigravity cannot run on a model endpoint"),
            "codex": ("chat", "endpoint chat serves openai-chat; codex needs openai-responses"),
        }
        for peer, (endpoint, message) in cases.items():
            with self.subTest(peer):
                result, data = self.run_peer(peer, "--endpoint", endpoint)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, data["error"])
        self.assertEqual(self.stub_calls(), [])

    def test_an_unknown_endpoint_lists_the_configured_ones(self):
        result, data = self.run_peer("claude", "--endpoint", "nowhere")
        self.assertEqual(result.returncode, 2)
        self.assertIn(
            "unknown endpoint 'nowhere'; configured: chat, clash, down, keyed, local, open",
            data["error"],
        )

    def test_the_profile_cap_of_an_endpoint_holds(self):
        over, data = self.run_peer("claude", "--endpoint", "local", "--profile", "full")
        self.assertEqual(over.returncode, 2)
        self.assertIn("profile 'full' is above max_profile 'edit' of endpoint local", data["error"])
        self.assertEqual(self.stub_calls(), [])
        at_cap, _ = self.run_peer("claude", "--endpoint", "local", "--profile", "edit")
        self.assertEqual(at_cap.returncode, 0, at_cap.stderr)
        raised, _ = self.run_peer("claude", "--endpoint", "open", "--profile", "full")
        self.assertEqual(raised.returncode, 0, raised.stderr)

    def test_below_full_a_round_takes_nothing_native(self):
        """A native flag and a config profile's own args can each widen what the peer
        may do, and the cap cannot read them."""
        self.write_config(
            endpoints=json.loads(self.config.read_text())["invoke"]["endpoints"],
            claude={
                "profiles": {
                    "shell": {"base": "edit", "extra_args": ["--allowedTools", "Bash"]},
                    "plain": {"base": "edit"},
                }
            },
        )
        cases = {
            "--permission-mode plan passes native flags": ("--permission-mode", "plan"),
            "the config profile 'shell' (its extra_args) passes native flags": (
                "--profile",
                "shell",
            ),
        }
        for message, flags in cases.items():
            with self.subTest(message):
                result, data = self.run_peer("claude", "--endpoint", "local", *flags)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, data["error"])
                self.assertIn("max_profile 'edit' of endpoint local cannot bound", data["error"])
        self.assertEqual(self.stub_calls(), [])
        # A config profile with no args of its own is its base, and passes.
        plain, _ = self.run_peer("claude", "--endpoint", "local", "--profile", "plain")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        # With the cap raised to full, the same flags run.
        for flags in cases.values():
            with self.subTest(open=flags):
                result, _ = self.run_peer("claude", "--endpoint", "open", *flags)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_extra_is_never_taken_on_an_endpoint(self):
        """Raw native flags can name another provider or model, so the round would run
        elsewhere than its record says. No cap gives that right."""
        for endpoint in ("local", "open"):
            for peer, flags in (
                ("pi", ("--provider", "other", "--model", "other/model")),
                ("claude", ("--allowedTools", "Bash")),
            ):
                with self.subTest(endpoint, peer=peer):
                    result, data = self.run_peer(peer, "--endpoint", endpoint, "--extra", *flags)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("--extra is not taken on an endpoint", data["error"])
        self.assertEqual(self.stub_calls(), [])
        own, _ = self.run_peer("claude", "--extra", "--add-dir", self.cwd)
        self.assertEqual(own.returncode, 0, own.stderr)

    def test_an_env_entry_that_fights_the_route_or_the_engine_is_refused(self):
        result, data = self.run_peer("claude", "--endpoint", "clash")
        self.assertEqual(result.returncode, 2)
        self.assertIn("invoke.endpoints.clash.env sets ANTHROPIC_BASE_URL", data["error"])
        endpoints_now = json.loads(self.config.read_text())["invoke"]["endpoints"]
        endpoints_now["clash"]["env"] = {"CLAUDE_CODE_SESSION_ID": "another-session"}
        self.write_config(endpoints=endpoints_now)
        result, data = self.run_peer("claude", "--endpoint", "clash")
        self.assertEqual(result.returncode, 2)
        self.assertIn("invoke.endpoints.clash.env sets CLAUDE_CODE_SESSION_ID", data["error"])
        self.assertEqual(self.stub_calls(), [])

    def test_fast_is_refused_on_an_endpoint(self):
        result, data = self.run_peer("codex", "--endpoint", "local", "--fast")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--fast is a tier of Codex's own service", data["error"])

    def test_the_listing_gives_a_skill_what_it_needs(self):
        result, _ = self.invoke("endpoints", "--json", check_json=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        listed = {view["name"]: view for view in json.loads(result.stdout)["endpoints"]}
        self.assertEqual(sorted(listed), ["chat", "clash", "down", "keyed", "local", "open"])
        local = listed["local"]
        self.assertEqual(
            local["peers"],
            {
                "codex": {"api": "openai-responses", "url": f"{self.url}/v1", "reachable": True},
                "claude": {"api": "anthropic-messages", "url": self.url, "reachable": True},
                "pi": {"api": "openai-chat", "url": f"{self.url}/v1", "reachable": True},
            },
        )
        self.assertEqual(
            (local["model"], local["models"]), ("orchard", {"orchard": "orchard-1:cloud"})
        )
        self.assertEqual(local["problems"], {})
        self.assertEqual(list(listed["chat"]["peers"]), ["pi"])
        down = listed["down"]
        self.assertIs(down["peers"]["claude"]["reachable"], False)
        self.assertEqual(list(down["problems"]), [self.down])
        self.assertEqual(down["hint"], "start the orchard server")
        quick, _ = self.invoke("endpoints", "--json", "--no-check", check_json=False)
        first = json.loads(quick.stdout)["endpoints"][0]
        self.assertNotIn("problems", first)
        self.assertNotIn("reachable", next(iter(first["peers"].values())))
        text, _ = self.invoke("endpoints", check_json=False)
        self.assertIn(
            f"  peer        claude on anthropic-messages at {self.down}  [NO ANSWER]\n", text.stdout
        )
        self.assertIn(f"  peer        pi on openai-chat at {self.url}/v1  [answers]\n", text.stdout)
        self.assertIn("  --model orchard = orchard-1:cloud\n", text.stdout)

    def test_one_dead_server_does_not_hide_a_live_one(self):
        """An endpoint whose OpenAI URL is off still runs a peer that uses its other URL."""
        endpoints_now = json.loads(self.config.read_text())["invoke"]["endpoints"]
        endpoints_now["split"] = {
            "apis": {"anthropic-messages": self.url, "openai-chat": f"{self.down}/v1"},
            "model": "orchard-1",
        }
        self.write_config(endpoints=endpoints_now)
        listing, _ = self.invoke("endpoints", "--json", check_json=False)
        split = next(v for v in json.loads(listing.stdout)["endpoints"] if v["name"] == "split")
        self.assertIs(split["peers"]["claude"]["reachable"], True)
        self.assertIs(split["peers"]["pi"]["reachable"], False)
        result, _ = self.run_peer("claude", "--endpoint", "split")
        self.assertEqual(result.returncode, 0, result.stderr)
        refused, data = self.run_peer("pi", "--endpoint", "split")
        self.assertEqual(refused.returncode, 2)
        self.assertEqual(data["code"], "INVOKE_ENDPOINT_UNREACHABLE")


class TestEndpointCommands(StoreFixture):
    """``cairn config set|unset|show`` for an endpoint, and the hook choices."""

    def cairn(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "cairn", *args], env=self.env, text=True, capture_output=True
        )

    def shown(self):
        return json.loads(self.cairn("config", "show", "--json").stdout)["invoke"]["endpoints"]

    def test_an_endpoint_is_set_edited_and_removed_from_the_command_line(self):
        made = self.cairn(
            "config",
            "set",
            "invoke.endpoints.ollama",
            '{"apis": {"openai-chat": "http://localhost:11434/v1"}}',
        )
        self.assertEqual(made.returncode, 0, made.stderr)
        for key, value in (
            ("apis.anthropic-messages", "http://localhost:11434"),
            ("models.kimi", "kimi-k2.7-code:cloud"),
            ("model", "kimi"),
            ("context_tokens", "262144"),
            ("env.ORCHARD_FLAG", "on"),
        ):
            done = self.cairn("config", "set", f"invoke.endpoints.ollama.{key}", value)
            self.assertEqual(done.returncode, 0, done.stderr)
        ollama = self.shown()["ollama"]
        self.assertEqual(
            ollama["apis"],
            {
                "openai-chat": "http://localhost:11434/v1",
                "anthropic-messages": "http://localhost:11434",
            },
        )
        self.assertEqual(ollama["models"], {"kimi": "kimi-k2.7-code:cloud"})
        self.assertEqual((ollama["model"], ollama["context_tokens"]), ("kimi", 262144))
        self.assertEqual(ollama["env"], {"ORCHARD_FLAG": "on"})
        self.assertEqual(
            self.cairn("config", "unset", "invoke.endpoints.ollama.models.kimi").returncode, 0
        )
        self.assertEqual(self.shown()["ollama"]["models"], {})
        self.assertEqual(self.cairn("config", "unset", "invoke.endpoints.ollama").returncode, 0)
        self.assertEqual(self.shown(), {})

    def test_a_bad_edit_is_refused_and_the_config_restored(self):
        self.cairn(
            "config", "set", "invoke.endpoints.ollama", '{"apis": {"openai-chat": "http://h/v1"}}'
        )
        before = self.config.read_text()
        bad = self.cairn("config", "set", "invoke.endpoints.ollama.apis.openai-chat", "not a url")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("Rejected: that change made the config invalid", bad.stderr)
        self.assertEqual(self.config.read_text(), before)
        self.assertEqual(
            sorted(p.name for p in self.config.parent.iterdir() if "draft" in p.name), []
        )
        unknown = self.cairn("config", "set", "invoke.endpoints.ollama.base_url", "http://h")
        self.assertEqual(unknown.returncode, 1)
        self.assertIn("unknown endpoint field 'base_url'", unknown.stderr)
        missing = self.cairn("config", "set", "invoke.endpoints.nowhere.model", "x")
        self.assertIn("endpoint 'nowhere' does not exist", missing.stderr)

    def test_a_short_model_name_may_hold_a_dot(self):
        self.cairn(
            "config", "set", "invoke.endpoints.ollama", '{"apis": {"openai-chat": "http://h/v1"}}'
        )
        made = self.cairn(
            "config", "set", "invoke.endpoints.ollama.models.k2.7", "kimi-k2.7-code:cloud"
        )
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(self.shown()["ollama"]["models"], {"k2.7": "kimi-k2.7-code:cloud"})
        gone = self.cairn("config", "unset", "invoke.endpoints.ollama.models.k2.7")
        self.assertEqual(gone.returncode, 0, gone.stderr)
        self.assertEqual(self.shown()["ollama"]["models"], {})

    def test_an_endpoint_can_be_added_to_a_config_whose_invoke_is_null(self):
        data = json.loads(self.config.read_text())
        data["invoke"] = None
        self.config.write_text(json.dumps(data))
        made = self.cairn(
            "config", "set", "invoke.endpoints.ollama", '{"apis": {"openai-chat": "http://h/v1"}}'
        )
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(list(self.shown()), ["ollama"])

    def test_a_null_block_is_filled_in_by_an_edit(self):
        data = json.loads(self.config.read_text())
        data["invoke"] = None
        self.config.write_text(json.dumps(data))
        peer = self.cairn("config", "set", "invoke.pi.model", "sonnet")
        self.assertEqual(peer.returncode, 0, peer.stderr)
        data = json.loads(self.config.read_text())
        data["invoke"]["endpoints"] = {
            "ollama": {"apis": {"openai-chat": "http://h/v1"}, "models": None}
        }
        self.config.write_text(json.dumps(data))
        named = self.cairn(
            "config", "set", "invoke.endpoints.ollama.models.kimi", "kimi-k2.7-code:cloud"
        )
        self.assertEqual(named.returncode, 0, named.stderr)
        self.assertEqual(self.shown()["ollama"]["models"], {"kimi": "kimi-k2.7-code:cloud"})

    def test_an_edit_does_not_overwrite_a_change_made_meanwhile(self):
        """Two editors read the same file. The second to write must not drop the first
        one's edit in silence."""
        from cairn import admin

        def apply(data: dict) -> str:
            other = json.loads(self.config.read_text())
            other["qmd_binary"] = "/somebody/else"
            self.config.write_text(json.dumps(other))
            data["qmd_binary"] = "/mine"
            return "set"

        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = admin._edit_config(apply)
        self.assertEqual(code, 1)
        self.assertIn("changed while this edit was being made", err.getvalue())
        self.assertEqual(json.loads(self.config.read_text())["qmd_binary"], "/somebody/else")

    def test_a_config_with_crlf_line_ends_can_be_edited(self):
        """The edit compares the file with the bytes it read. A text read turns CRLF
        into LF, and the comparison then fails for ever."""
        text = json.dumps(json.loads(self.config.read_text()), indent=2)
        self.config.write_bytes(text.replace("\n", "\r\n").encode())
        made = self.cairn(
            "config", "set", "invoke.endpoints.ollama", '{"apis": {"openai-chat": "http://h/v1"}}'
        )
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(list(self.shown()), ["ollama"])

    def test_two_cairn_editors_wait_for_each_other(self):
        """Each cairn edit holds one lock from its read to its replace, so the second
        editor reads what the first one wrote."""
        from cairn import admin

        def apply(data: dict) -> str:
            data["qmd_binary"] = "/mine"
            return "set"

        codes: list[int] = []

        def edit() -> None:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                codes.append(admin._edit_config(apply))

        editor = threading.Thread(target=edit)
        with locked(lock_path(self.config, "config-edit")):
            editor.start()
            time.sleep(0.4)
            self.assertEqual(codes, [])  # it waits for the lock
            self.assertNotEqual(json.loads(self.config.read_text()).get("qmd_binary"), "/mine")
        editor.join(timeout=20)
        self.assertEqual(codes, [0])
        self.assertEqual(json.loads(self.config.read_text())["qmd_binary"], "/mine")

    def test_an_odd_config_gets_a_message_not_a_traceback(self):
        base = json.loads(self.config.read_text())
        cases = [
            ({**base, "invoke": "x"}, ("unset", "invoke.endpoints.a"), "no endpoint 'a'"),
            ({**base, "invoke": "x"}, ("unset", "invoke.claude.profiles.p"), "no profile 'p'"),
            (
                {**base, "invoke": "x"},
                ("set", "invoke.pi.model", "m"),
                "'invoke' in the config is not an object",
            ),
            (
                {**base, "invoke": {"pi": 7}},
                ("set", "invoke.pi.model", "m"),
                "invoke.pi in the config is not an object",
            ),
            ([1, 2], ("set", "invoke.pi.model", "m"), "is not a JSON object"),
            ([1, 2], ("unset", "invoke.endpoints.a"), "is not a JSON object"),
        ]
        for data, command, message in cases:
            with self.subTest(command=command, data=type(data).__name__):
                self.config.write_text(json.dumps(data))
                done = self.cairn("config", *command)
                self.assertEqual(done.returncode, 1)
                self.assertIn(message, done.stderr)
                self.assertNotIn("Traceback", done.stderr)

    def test_a_null_peer_block_is_filled_in_by_an_edit(self):
        data = json.loads(self.config.read_text())
        data["invoke"] = {"pi": None}
        self.config.write_text(json.dumps(data))
        made = self.cairn("config", "set", "invoke.pi.model", "sonnet")
        self.assertEqual(made.returncode, 0, made.stderr)
        self.assertEqual(json.loads(self.config.read_text())["invoke"]["pi"], {"model": "sonnet"})

    def test_an_edit_never_leaves_the_config_file_in_effect(self):
        """With $CAIRN_CONFIG set, an edit goes to that file or nowhere. A file that does
        not load, or does not exist, must not send the edit to the per-user config."""
        user = Path(self.env["XDG_CONFIG_HOME"]) / "cairn" / "config.json"
        user.parent.mkdir(parents=True)
        user.write_text(self.config.read_text())
        untouched = user.read_text()
        broken = self.root / "broken.json"
        broken.write_text('{"data_root": "/tmp/x"}')  # the required keys are missing
        for override in (broken, self.root / "absent.json"):
            with self.subTest(override.name):
                result = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "cairn",
                        "config",
                        "set",
                        "invoke.endpoints.x",
                        '{"apis": {"openai-chat": "http://h/v1"}}',
                    ],
                    env={**self.env, "CAIRN_CONFIG": str(override)},
                    text=True,
                    capture_output=True,
                )
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(user.read_text(), untouched)
        self.assertEqual(broken.read_text(), '{"data_root": "/tmp/x"}')

    def test_the_text_view_shows_each_endpoint(self):
        self.cairn(
            "config",
            "set",
            "invoke.endpoints.ollama",
            '{"apis": {"openai-chat": "http://h/v1"}, "model": "kimi"}',
        )
        text = self.cairn("config", "show").stdout
        self.assertIn(
            "  endpoint ollama        openai-chat=http://h/v1 model=kimi max_profile=edit\n", text
        )
        self.assertIn("  pi                     model=(peer default)", text)

    def test_doctor_reports_each_endpoint_by_the_peers_it_answers_for(self):
        server, url = serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        down = closed_url()
        self.cairn(
            "config",
            "set",
            "invoke.endpoints.up",
            json.dumps({"apis": {"anthropic-messages": url, "openai-chat": url + "/v1"}}),
        )
        self.cairn(
            "config",
            "set",
            "invoke.endpoints.half",
            json.dumps(
                {
                    "apis": {"anthropic-messages": url, "openai-chat": down + "/v1"},
                    "hint": "start it",
                }
            ),
        )
        report = self.cairn("doctor").stdout
        up = next(line for line in report.splitlines() if "endpoint up" in line)
        half = next(line for line in report.splitlines() if "endpoint half" in line)
        self.assertIn("answers for claude, pi", up)
        self.assertIn("answers for claude; no answer at", half)
        self.assertIn("; start it (no answer for pi)", half)

    def test_a_harness_with_no_hook_is_no_choice_of_the_hook_commands(self):
        for command in (("hook", "install"), ("hook", "uninstall"), ("doctor",)):
            with self.subTest(command):
                refused = self.cairn(*command, "--harness", "pi")
                self.assertEqual(refused.returncode, 2)
                self.assertIn("invalid choice: 'pi'", refused.stderr)


if __name__ == "__main__":
    unittest.main()
