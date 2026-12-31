"""The matrix of harnesses and model endpoints (``cairn invoke matrix``), the discovery
of a server that is in no config (``cairn invoke discover``), and the launcher of the
matrix TUI (``cairn invoke matrix --tui``).

A local HTTP server stands in for a model server, and stub ``node`` and ``npm``
executables stand in for Node.js; nothing touches the network or the real state
directory. The TypeScript app has its own tests beside it
(``src/cairn/matrix_tui/*.test.ts``, run with ``make tui-check``); the fixture
``tests/fixtures/invoke/matrix.json`` is the contract the two sides share.
"""

from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import pty
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

from cairn import endpoints
from cairn.config import INVOKE_PEERS, InvokePolicy, PeerPolicy, ProfileSpec
from cairn.harnesses.pi import MIN_CONTEXT_TOKENS
from cairn.matrix_tui import launcher
from cairn.registry import WIRE_APIS
from tests.homes import home_env
from tests.test_invoke_endpoints import closed_url, spec
from tests.test_shared_store import StoreFixture

FIXTURE = Path(__file__).parent / "fixtures" / "invoke" / "matrix.json"
CHAT, RESPONSES, MESSAGES = "/v1/chat/completions", "/v1/responses", "/v1/messages"
BAD_BODY = 400  # what a model server answers to an empty object: the route exists
# Each state of a pair, in the order the TUI lists them (PAIR_STATES of its logic.ts).
STATES = [endpoints.READY, endpoints.UNCHECKED, endpoints.BLOCKED, endpoints.REFUSED]


def model_server(routes: dict, key: str | None = None, key_first: bool = True, drip_s: float = 0):
    """A server that answers each ``(method, path)`` of ``routes`` with ``(status, body)``
    or ``(status, body, headers)``, and 404 for the rest. With ``key``, a request
    without it gets 401: on every path with ``key_first`` (a gateway that checks the key
    before the route), else on the paths of ``routes`` only. With ``drip_s``, a body is
    sent one byte per ``drip_s`` seconds. Returns ``(server, url, seen)``; ``seen`` lists
    each request as ``(method, path, body, headers)``."""
    seen: list[tuple[str, str, bytes, dict[str, str]]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def answer(self, method: str) -> None:
            body = self.rfile.read(int(self.headers.get("content-length") or 0))
            headers = {name.lower(): value for name, value in self.headers.items()}
            seen.append((method, self.path, body, headers))
            known = (method, self.path) in routes
            status, payload, *extra = routes.get((method, self.path), (404, b""))
            unkeyed = key and headers.get("authorization") != f"Bearer {key}"
            if unkeyed and (key_first or known):
                status, payload, extra = 401, b"", []
            self.send_response(status)
            for name, value in (extra[0] if extra else {}).items():
                self.send_header(name, value)
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            for at in range(len(payload) if drip_s else 0):
                try:
                    self.wfile.write(payload[at : at + 1])
                    self.wfile.flush()
                except OSError:
                    return  # the client gave up
                time.sleep(drip_s)
            if not drip_s:
                self.wfile.write(payload)

        def do_GET(self):
            self.answer("GET")

        def do_POST(self):
            self.answer("POST")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}", seen


def raw_listener(reply: bytes) -> tuple[socket.socket, str]:
    """A listener that does not speak HTTP: it reads what a caller sends, answers with
    ``reply`` and hangs up."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()

    def serve() -> None:
        while True:
            try:
                caller, _ = listener.accept()
            except OSError:
                return
            with caller:
                caller.recv(65536)  # unread input would turn the hang-up into a reset
                caller.sendall(reply)

    threading.Thread(target=serve, daemon=True).start()
    return listener, f"http://127.0.0.1:{listener.getsockname()[1]}"


def models(*ids: str) -> tuple[int, bytes]:
    return 200, json.dumps({"object": "list", "data": [{"id": name} for name in ids]}).encode()


ALL_ROUTES = {
    ("POST", MESSAGES): (BAD_BODY, b""),
    ("POST", RESPONSES): (BAD_BODY, b""),
    ("POST", CHAT): (BAD_BODY, b""),
    ("GET", "/v1/models"): models("orchard-2", "orchard-1"),
}


def executable(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o755)
    return path


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


class ServerFixture(unittest.TestCase):
    def serve(self, routes, **options):
        server, url, seen = model_server(routes, **options)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return url, seen


class TestDiscover(ServerFixture):
    def test_each_wire_api_has_a_route(self):
        self.assertEqual(set(endpoints.API_ROUTES), set(WIRE_APIS))

    def test_a_server_with_every_route_gives_the_url_each_client_takes(self):
        url, seen = self.serve(ALL_ROUTES)
        found = endpoints.discover(f"{url}/v1/")
        self.assertEqual(
            found,
            {
                "url": url,
                "answers": True,
                # An Anthropic client is given the root, an OpenAI client the /v1 URL.
                "apis": {
                    "anthropic-messages": url,
                    "openai-responses": f"{url}/v1",
                    "openai-chat": f"{url}/v1",
                },
                "absent": [],
                "needs_key": False,
                "key_refused": False,
                "models": ["orchard-1", "orchard-2"],
                "problems": [],
            },
        )
        posts = sorted((path, body) for method, path, body, _ in seen if method == "POST")
        expected = [(path, b"{}") for path in (MESSAGES, RESPONSES, CHAT, endpoints.CONTROL_ROUTE)]
        self.assertEqual(posts, sorted(expected), "one empty object per route, and no model named")

    def test_a_route_the_server_lacks_is_left_out_and_named(self):
        routes = {**ALL_ROUTES, ("POST", RESPONSES): (404, b""), ("POST", MESSAGES): (405, b"")}
        url, _ = self.serve(routes)
        found = endpoints.discover(url)
        self.assertEqual(found["apis"], {"openai-chat": f"{url}/v1"})
        self.assertEqual(
            found["problems"],
            [
                f"anthropic-messages: POST {url}{MESSAGES}: HTTP 405",
                f"openai-responses: POST {url}{RESPONSES}: HTTP 404",
            ],
        )

    def test_a_server_that_fails_on_the_empty_object_still_proves_the_route(self):
        # A handler that breaks on a bad body is there; a route that is not gets 404.
        url, _ = self.serve({("POST", CHAT): (500, b"")})
        self.assertEqual(endpoints.discover(url)["apis"], {"openai-chat": f"{url}/v1"})

    def test_a_status_of_a_gateway_or_a_limit_proves_nothing(self):
        for status in (407, 408, 429, 502, 503, 504, 302):
            url, _ = self.serve({("POST", CHAT): (status, b"")})
            found = endpoints.discover(url)
            self.assertEqual(found["apis"], {}, status)
            self.assertIn(f"openai-chat: POST {url}{CHAT}: HTTP {status}", found["problems"])
            self.assertIs(found["answers"], True)

    def test_a_site_that_answers_every_path_the_same_proves_no_route(self):
        everything = {("POST", path): (200, b"ok") for path in (MESSAGES, RESPONSES, CHAT)}
        url, _ = self.serve({**everything, ("POST", endpoints.CONTROL_ROUTE): (200, b"ok")})
        found = endpoints.discover(url)
        self.assertEqual(found["apis"], {})
        self.assertIn(
            f"openai-chat: POST {url}{CHAT}: HTTP 200 "
            "(a route that does not exist gets the same answer)",
            found["problems"],
        )

    def test_a_gateway_that_checks_the_key_first_shows_its_routes_only_to_the_key(self):
        url, seen = self.serve(ALL_ROUTES, key="sekret-key")
        bare = endpoints.discover(url)
        self.assertEqual((bare["apis"], bare["needs_key"], bare["key_refused"]), ({}, True, False))
        self.assertIsNone(bare["models"])
        self.assertFalse(any("sekret-key" in str(headers) for *_, headers in seen))
        seen.clear()
        keyed = endpoints.discover(url, "sekret-key")
        self.assertEqual(len(keyed["apis"]), 3)
        self.assertEqual(keyed["models"], ["orchard-1", "orchard-2"])
        self.assertEqual((keyed["needs_key"], keyed["key_refused"]), (False, False))
        for *_, headers in seen:
            self.assertEqual(headers["authorization"], "Bearer sekret-key")
            self.assertEqual(headers["x-api-key"], "sekret-key")
        wrong = endpoints.discover(url, "another-key")
        self.assertEqual(
            (wrong["apis"], wrong["needs_key"], wrong["key_refused"]), ({}, False, True)
        )

    def test_a_server_that_asks_for_the_key_on_its_routes_alone_proves_them_without_it(self):
        url, _ = self.serve(ALL_ROUTES, key="sekret-key", key_first=False)
        found = endpoints.discover(url)
        self.assertEqual(len(found["apis"]), 3, "a 401 where an unknown route gets 404 proves it")
        self.assertIs(found["needs_key"], True)

    def test_a_key_that_a_round_or_a_header_cannot_take_is_refused_and_not_shown(self):
        url, seen = self.serve(ALL_ROUTES)
        for key, reason in (
            ("sekret-key\n", "the key holds white space or a control character"),
            ("sekret key", "the key holds white space or a control character"),
            ("sekret\x00key", "the key holds white space or a control character"),
            ("sekret", "the key is shorter than"),
            ("sekr" + chr(233) + "t-key", "the key holds a character that a header cannot carry"),
        ):
            with self.assertRaises(ValueError) as refused:
                endpoints.discover(url, key)
            self.assertIn(reason, str(refused.exception))
            self.assertNotIn("sekr", str(refused.exception))
        self.assertEqual(seen, [], "a request left with a bad key")

    def test_a_redirect_is_not_followed_so_the_key_stays_with_the_named_host(self):
        other_url, other_seen = self.serve(ALL_ROUTES)
        moved = (307, b"", {"location": f"{other_url}{CHAT}"})
        url, _ = self.serve({("POST", CHAT): moved, ("GET", "/v1/models"): moved})
        found = endpoints.discover(url, "sekret-key")
        self.assertEqual(found["apis"], {})
        self.assertIn(f"openai-chat: POST {url}{CHAT}: HTTP 307", found["problems"])
        self.assertEqual(other_seen, [], "the second host got a request")

    def test_a_proxy_of_the_environment_is_not_used(self):
        url, seen = self.serve(ALL_ROUTES)
        proxy = closed_url()
        with mock.patch.dict(
            os.environ, {"http_proxy": proxy, "HTTP_PROXY": proxy, "ALL_PROXY": proxy}
        ):
            found = endpoints.discover(url)
        self.assertEqual(len(found["apis"]), 3)
        self.assertEqual(len(seen), 5, "three routes, the control route and the model list")

    def test_no_server_is_no_answer_with_a_reason_per_route(self):
        url = closed_url()
        found = endpoints.discover(url)
        self.assertIs(found["answers"], False)
        self.assertEqual(found["apis"], {})
        routes = [problem for problem in found["problems"] if ": POST " in problem]
        self.assertEqual(len(routes), len(WIRE_APIS))
        self.assertFalse(any("gets the same answer" in problem for problem in found["problems"]))

    def test_a_listener_that_does_not_speak_http_is_no_answer_not_a_crash(self):
        listener, url = raw_listener(b"SSH-2.0-orchard\r\n")
        self.addCleanup(listener.close)
        found = endpoints.discover(url)
        self.assertEqual((found["answers"], found["apis"]), (False, {}))

    def test_an_ipv6_address_with_no_port_is_asked_at_the_default_port(self):
        asked = []

        def refuse(address, *args, **kwargs):
            asked.append(address)
            raise ConnectionRefusedError("refused")

        with mock.patch.object(socket, "create_connection", refuse):
            for url, address in (
                ("http://[::1]", ("::1", 80)),
                ("https://[::1]", ("::1", 443)),
                ("http://[fe80::abcd]", ("fe80::abcd", 80)),
                ("http://[::1]:9", ("::1", 9)),
            ):
                asked.clear()
                found = endpoints.discover(url)
                self.assertEqual(set(asked), {address}, url)
                self.assertIs(found["answers"], False)
                self.assertIn(f"openai-chat: POST {url}{CHAT}: refused", found["problems"])

    def test_a_gateway_with_no_server_behind_it_is_no_answer(self):
        # The probe of a round reads 502, 503 and 504 the same way.
        paths = (MESSAGES, RESPONSES, CHAT, endpoints.CONTROL_ROUTE)
        for status in (502, 503, 504):
            routes = {("POST", path): (status, b"") for path in paths}
            url, _ = self.serve({**routes, ("GET", "/v1/models"): (status, b"")})
            self.assertIs(endpoints.discover(url)["answers"], False, status)

    def test_a_key_that_the_server_sends_back_is_redacted(self):
        url, _ = self.serve({**ALL_ROUTES, ("GET", "/v1/models"): models("orchard sekret-key")})
        self.assertEqual(
            endpoints.discover(url, "sekret-key")["models"], [f"orchard {endpoints.REDACTED}"]
        )
        listener, url = raw_listener(b"you sent sekret-key\r\n")
        self.addCleanup(listener.close)
        problems = endpoints.discover(url, "sekret-key")["problems"]
        self.assertIn(
            f"openai-chat: POST {url}{CHAT}: you sent {endpoints.REDACTED}",
            [problem.strip() for problem in problems],
        )
        self.assertNotIn("sekret-key", str(problems))

    def test_a_key_that_the_server_cuts_or_escapes_is_redacted_as_in_a_round(self):
        key = 'sekret"key'
        listed = models("orchard sekret", f"orchard {json.dumps(key)}")
        url, _ = self.serve({**ALL_ROUTES, ("GET", "/v1/models"): listed})
        self.assertEqual(
            endpoints.discover(url, key)["models"],
            [f'orchard "{endpoints.REDACTED}"', f"orchard {endpoints.REDACTED}"],
        )

    def test_a_list_that_is_not_a_model_list_is_no_list_with_the_reason(self):
        # The second is nested too deep to decode.
        for body in (b'{"models": []}', b"[" * 200_000):
            url, _ = self.serve({**ALL_ROUTES, ("GET", "/v1/models"): (200, body)})
            found = endpoints.discover(url)
            self.assertIsNone(found["models"])
            self.assertEqual(
                found["problems"], [f"models: GET {url}/v1/models: the answer is not a model list"]
            )

    def test_a_list_past_the_limit_is_not_read_to_its_end(self):
        url, _ = self.serve({**ALL_ROUTES, ("GET", "/v1/models"): models(*["orchard"] * 200)})
        with mock.patch.object(endpoints, "MODELS_BODY_LIMIT", 100):
            found = endpoints.discover(url)
        self.assertIsNone(found["models"])
        self.assertEqual(
            found["problems"], [f"models: GET {url}/v1/models: the list is larger than 100 bytes"]
        )

    def test_a_server_that_sends_a_byte_at_a_time_cannot_hold_the_command(self):
        # 40 bytes at 0.2 s each would take 8 s; the limit of one request is 0.5 s.
        url, _ = self.serve({**ALL_ROUTES, ("GET", "/v1/models"): models("orchard-1")}, drip_s=0.2)
        started = time.monotonic()
        found = endpoints.discover(url, timeout_s=0.5)
        self.assertLess(time.monotonic() - started, 3)
        self.assertIsNone(found["models"])
        self.assertEqual(len(found["apis"]), 3, "the routes send no body to wait for")

    def test_a_model_id_cannot_carry_a_terminal_sequence(self):
        url, _ = self.serve({**ALL_ROUTES, ("GET", "/v1/models"): models("orch\x1b]0;pwn\x07ard")})
        self.assertEqual(endpoints.discover(url)["models"], ["orch?]0;pwn?ard"])

    def test_the_root_of_a_server_is_found_from_either_url_form(self):
        for given in ("http://h:1", "http://h:1/", "http://h:1/v1", " http://h:1/v1/ "):
            self.assertEqual(endpoints.server_root(given), "http://h:1")
        self.assertEqual(endpoints.server_root("https://h/proxy/v1"), "https://h/proxy")
        bad = (
            "h:1",
            "ftp://h",
            "http://",
            "http://h/v1?key=x",
            "http://h/#top",
            "",
            "http://h:port",
        )
        for text in (*bad, "http://bob:hunter2@h/v1"):
            with self.assertRaises(ValueError, msg=text) as refused:
                endpoints.server_root(text)
        self.assertNotIn("hunter2", str(refused.exception), "the password was repeated")


# ---------------------------------------------------------------------------
# The matrix
# ---------------------------------------------------------------------------


class TestMatrix(unittest.TestCase):
    def setUp(self):
        server, self.url, self.seen = model_server({("GET", "/"): (200, b"")})
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        self.down = closed_url()
        self.policies = {}  # the peers with a policy of their own
        self.endpoints = {
            "up": spec(
                "up",
                {"anthropic-messages": self.url, "openai-chat": f"{self.url}/v1"},
                model="orchard-1",
            ),
            "down": spec("down", {"openai-chat": f"{self.down}/v1"}, hint="start the server"),
            "keyed": spec("keyed", {"openai-chat": f"{self.url}/v1"}, api_key_env="ORCHARD_KEY"),
        }

    def matrix(self, check=True, env=None, found=("claude", "pi", "agy")):
        with mock.patch.object(
            endpoints.shutil, "which", lambda name: f"/bin/{name}" if name in found else None
        ):
            peers = {**InvokePolicy().peers, **self.policies}
            policy = InvokePolicy(peers=peers, endpoints=self.endpoints)
            return endpoints.matrix(policy, env or {}, check=check)

    def pair(self, view, harness, endpoint):
        return next(
            p for p in view["pairs"] if (p["harness"], p["endpoint"]) == (harness, endpoint)
        )

    def test_the_rows_are_every_peer_and_every_endpoint_and_a_pair_for_each(self):
        view = self.matrix()
        self.assertEqual([row["name"] for row in view["harnesses"]], list(INVOKE_PEERS))
        self.assertEqual([row["name"] for row in view["endpoints"]], ["down", "keyed", "up"])
        self.assertEqual(
            [(p["harness"], p["endpoint"]) for p in view["pairs"]],
            [(peer, name) for peer in INVOKE_PEERS for name in ("down", "keyed", "up")],
        )
        self.assertIs(view["checked"], True)
        claude = next(row for row in view["harnesses"] if row["name"] == "claude")
        self.assertEqual(
            claude,
            {
                "name": "claude",
                "label": "Claude Code",
                "executable": "claude",
                "path": "/bin/claude",
                "apis": ["anthropic-messages"],
            },
        )

    def test_a_pair_that_can_run_now_is_ready_with_its_api_and_command(self):
        self.assertEqual(
            self.pair(self.matrix(), "claude", "up"),
            {
                "harness": "claude",
                "endpoint": "up",
                "api": "anthropic-messages",
                "url": self.url,
                "state": endpoints.READY,
                "notes": [],
                "command": "cairn invoke claude --endpoint up --prompt TEXT",
            },
        )

    def test_the_command_of_an_endpoint_with_no_default_model_names_the_model_flag(self):
        view = self.matrix(env={"ORCHARD_KEY": "sekret-key"})
        self.assertEqual(
            self.pair(view, "pi", "keyed")["command"],
            "cairn invoke pi --endpoint keyed --model MODEL --prompt TEXT",
        )

    def test_a_pair_with_no_shared_api_is_refused_with_the_reason_of_the_round(self):
        view = self.matrix()
        for harness, endpoint in (("antigravity", "up"), ("claude", "down"), ("codex", "up")):
            pair = self.pair(view, harness, endpoint)
            self.assertEqual(
                (pair["state"], pair["api"], pair["url"], pair["command"]),
                (endpoints.REFUSED, None, None, None),
            )
            self.assertEqual(pair["notes"], [endpoints.mismatch(harness, self.endpoints[endpoint])])

    def test_each_thing_that_stops_a_pair_is_a_note_and_the_pair_is_blocked(self):
        view = self.matrix(found=("claude",))
        self.assertEqual(
            self.pair(view, "pi", "keyed")["notes"],
            ["the pi CLI is not on PATH", "the variable ORCHARD_KEY is not set"],
        )
        down = self.pair(view, "pi", "down")
        self.assertEqual(down["state"], endpoints.BLOCKED)
        self.assertEqual(down["notes"][0], "the pi CLI is not on PATH")
        self.assertTrue(down["notes"][1].startswith(f"no answer at {self.down}/v1"))
        self.assertEqual(self.pair(view, "pi", "up")["state"], endpoints.BLOCKED)
        self.assertEqual(self.pair(view, "claude", "up")["state"], endpoints.READY)

    def test_a_set_key_variable_unblocks_the_pair(self):
        view = self.matrix(env={"ORCHARD_KEY": "sekret-key"})
        self.assertEqual(self.pair(view, "pi", "keyed")["state"], endpoints.READY)
        self.assertNotIn("sekret-key", json.dumps(view), "the key itself left the environment")

    def test_a_key_that_a_round_refuses_blocks_the_pair_with_the_words_of_the_round(self):
        for key, reason in (
            ("k" * (endpoints.MIN_SECRET_CHARS - 1), "is shorter than"),
            ("sekret-key\n", "holds white space"),
        ):
            env = {"ORCHARD_KEY": key}
            view = self.matrix(env=env)
            pair = self.pair(view, "pi", "keyed")
            self.assertEqual(pair["state"], endpoints.BLOCKED)
            (note,) = pair["notes"]
            self.assertTrue(note.startswith(f"the key in ORCHARD_KEY {reason}"), note)
            with self.assertRaises(ValueError) as refused:
                endpoints.target_for("pi", self.endpoints["keyed"], "orchard-1", env)
            self.assertEqual(note, str(refused.exception))
            self.assertNotIn("sekret-key", json.dumps(view))

    def test_a_window_too_small_for_one_harness_blocks_that_pair_alone(self):
        apis = {"anthropic-messages": self.url, "openai-chat": f"{self.url}/v1"}
        self.endpoints = {
            "small": spec("small", apis, context_tokens=MIN_CONTEXT_TOKENS - 1),
            "enough": spec("enough", apis, context_tokens=MIN_CONTEXT_TOKENS),
        }
        for check, runnable in ((True, endpoints.READY), (False, endpoints.UNCHECKED)):
            view = self.matrix(check=check)
            pi = self.pair(view, "pi", "small")
            self.assertEqual(pi["state"], endpoints.BLOCKED)
            (note,) = pi["notes"]
            self.assertIn("is too small for pi", note)
            self.assertEqual(self.pair(view, "claude", "small")["state"], runnable)
            self.assertEqual(self.pair(view, "pi", "enough")["state"], runnable)

    def test_an_env_that_the_route_sets_blocks_the_pairs_of_that_harness_alone(self):
        apis = {"anthropic-messages": self.url, "openai-chat": f"{self.url}/v1"}
        self.endpoints = {
            "clash": spec("clash", apis, env={"ANTHROPIC_BASE_URL": "http://h", "FLAG": "on"}),
            "engine": spec("engine", apis, env={"CLAUDE_CODE_SESSION_ID": "another"}),
            "free": spec("free", apis, env={"FLAG": "on"}),
        }
        view = self.matrix()
        blocked = {
            (pair["harness"], pair["endpoint"]): pair["notes"]
            for pair in view["pairs"]
            if pair["state"] == endpoints.BLOCKED
        }
        text = (
            "invoke.endpoints.{}.env sets {}, which cairn or the {} route to an endpoint sets "
            "itself; remove it from env"
        )
        # The route of claude sets the first; the engine owns the second for every peer.
        self.assertEqual(
            blocked,
            {
                ("claude", "clash"): [text.format("clash", "ANTHROPIC_BASE_URL", "claude")],
                ("claude", "engine"): [text.format("engine", "CLAUDE_CODE_SESSION_ID", "claude")],
                ("pi", "engine"): [text.format("engine", "CLAUDE_CODE_SESSION_ID", "pi")],
            },
        )
        for harness, endpoint in (("pi", "clash"), ("claude", "free"), ("pi", "free")):
            self.assertEqual(self.pair(view, harness, endpoint)["state"], endpoints.READY)

    def test_the_command_names_a_profile_when_the_endpoint_refuses_the_default_one(self):
        shell = ProfileSpec(name="shell", base="edit", extra_args=("--allowedTools", "Bash"))
        plain = ProfileSpec(name="plain", base="edit", extra_args=())
        named = " --profile review"
        for policy, cap, flag in (
            (PeerPolicy(profile="full"), "edit", named),
            (PeerPolicy(profile="full"), "full", ""),
            (PeerPolicy(profile="edit"), "review", named),
            (PeerPolicy(profile="edit"), "edit", ""),
            (PeerPolicy(profile="shell", profiles={"shell": shell}), "edit", named),
            (PeerPolicy(profile="shell", profiles={"shell": shell}), "full", ""),
            (PeerPolicy(profile="plain", profiles={"plain": plain}), "edit", ""),
        ):
            with self.subTest(profile=policy.profile, cap=cap):
                self.policies = {"claude": policy}
                self.endpoints = {
                    "up": spec("up", {"anthropic-messages": self.url}, max_profile=cap)
                }
                pair = self.pair(self.matrix(), "claude", "up")
                self.assertEqual((pair["state"], pair["notes"]), (endpoints.READY, []))
                self.assertEqual(
                    pair["command"],
                    f"cairn invoke claude --endpoint up --model MODEL{flag} --prompt TEXT",
                )

    def test_a_pair_is_judged_on_its_own_url_when_one_server_of_an_endpoint_is_off(self):
        self.endpoints = {
            "split": spec(
                "split", {"anthropic-messages": self.url, "openai-chat": f"{self.down}/v1"}
            )
        }
        view = self.matrix()
        self.assertEqual(self.pair(view, "claude", "split")["state"], endpoints.READY)
        self.assertEqual(self.pair(view, "pi", "split")["state"], endpoints.BLOCKED)
        servers = view["endpoints"][0]["servers"]
        self.assertIsNone(servers[self.url])
        self.assertTrue(servers[f"{self.down}/v1"].startswith("no answer at"))

    def test_the_endpoint_rows_say_which_server_answers(self):
        view = self.matrix()
        rows = {row["name"]: row for row in view["endpoints"]}
        self.assertEqual(rows["up"]["servers"], {self.url: None, f"{self.url}/v1": None})
        (problem,) = rows["down"]["servers"].values()
        self.assertTrue(problem.startswith(f"no answer at {self.down}/v1"))
        self.assertEqual((rows["keyed"]["key_set"], rows["up"]["key_set"]), (False, True))
        self.assertNotIn("peers", rows["up"], "the pairs say who can run where, once")

    def test_without_a_check_no_server_is_asked_and_a_runnable_pair_is_unchecked(self):
        view = self.matrix(check=False)
        self.assertEqual(self.seen, [])
        self.assertIs(view["checked"], False)
        self.assertTrue(all(row["servers"] is None for row in view["endpoints"]))
        self.assertEqual(self.pair(view, "claude", "up")["state"], endpoints.UNCHECKED)
        self.assertEqual(self.pair(view, "pi", "down")["state"], endpoints.UNCHECKED)
        # What needs no server is still known: a missing key, a refusal.
        self.assertEqual(self.pair(view, "pi", "keyed")["state"], endpoints.BLOCKED)
        self.assertEqual(self.pair(view, "codex", "up")["state"], endpoints.REFUSED)

    def test_a_url_two_endpoints_share_is_asked_once(self):
        self.matrix()
        asked = [path for method, path, *_ in self.seen if method == "GET"]
        self.assertEqual(sorted(asked), ["/", "/v1"])

    def test_a_listener_that_does_not_speak_http_blocks_its_pairs_and_no_more(self):
        listener, url = raw_listener(b"SSH-2.0-orchard\r\n")
        self.addCleanup(listener.close)
        self.endpoints["odd"] = spec("odd", {"anthropic-messages": url})
        view = self.matrix()
        self.assertEqual(self.pair(view, "claude", "odd")["state"], endpoints.BLOCKED)
        self.assertEqual(self.pair(view, "claude", "up")["state"], endpoints.READY)

    def test_no_endpoint_is_a_matrix_of_harnesses_alone(self):
        self.endpoints = {}
        view = self.matrix()
        self.assertEqual((view["endpoints"], view["pairs"]), ([], []))
        self.assertEqual(len(view["harnesses"]), len(INVOKE_PEERS))

    def test_the_fixture_of_the_tui_has_the_keys_and_states_the_engine_prints(self):
        fixture = json.loads(FIXTURE.read_text())
        self.assertEqual(fixture["states"], STATES)
        live = self.matrix()
        for which in ("checked", "unchecked"):
            stored = fixture[which]
            self.assertEqual(set(stored), set(live), which)
            for rows in ("harnesses", "endpoints", "pairs"):
                self.assertEqual(set(stored[rows][0]), set(live[rows][0]), f"{which}.{rows}")
        states = {
            pair["state"] for which in ("checked", "unchecked") for pair in fixture[which]["pairs"]
        }
        self.assertEqual(states, set(STATES), "the fixture shows each state")


# ---------------------------------------------------------------------------
# The commands
# ---------------------------------------------------------------------------


class CommandFixture(StoreFixture, ServerFixture):
    """``python -m cairn`` with a PATH that holds only the stubs a test adds."""

    def setUp(self):
        super().setUp()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        # Every per-user directory: the TUI's lock is under HOME, its copy under the state
        # home, and StoreFixture alone leaves XDG_DATA_HOME as the caller has it.
        self.env.update(home_env(self.root), PATH=f"{self.bin}{os.pathsep}/usr/bin{os.pathsep}/bin")

    def cairn(self, *args, env=None):
        return subprocess.run(
            [sys.executable, "-m", "cairn", *args],
            env={**self.env, **(env or {})},
            text=True,
            capture_output=True,
        )

    def set_endpoints(self, **named):
        data = json.loads(self.config.read_text())
        data["invoke"] = {"endpoints": named}
        self.config.write_text(json.dumps(data))

    def shown_endpoints(self):
        return json.loads(self.cairn("config", "show", "--json").stdout)["invoke"]["endpoints"]


class TestMatrixCommand(CommandFixture):
    def test_the_text_form_is_a_table_and_a_line_per_endpoint_and_per_blocked_pair(self):
        url, _ = self.serve({("GET", "/"): (200, b"")})
        down = closed_url()
        self.set_endpoints(
            up={"apis": {"anthropic-messages": url}, "model": "orchard-1"},
            down={"apis": {"anthropic-messages": down}, "hint": "start the orchard server"},
        )
        executable(self.bin / "claude", "")
        shown = self.cairn("invoke", "matrix")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        lines = shown.stdout.splitlines()
        self.assertEqual(lines[0].split(), ["HARNESS", "CLI", "down", "up"])
        claude = next(line for line in lines if line.startswith("claude"))
        self.assertEqual(
            re.split(r"\s{2,}", claude),
            ["claude", "found", "blocked (anthropic-messages)", "ready (anthropic-messages)"],
        )
        codex = next(line for line in lines if line.startswith("codex"))
        self.assertEqual(re.split(r"\s{2,}", codex), ["codex", "MISSING", "refused", "refused"])
        self.assertIn("endpoint up: answers; model orchard-1", lines)
        self.assertTrue(
            any(
                line.startswith(f"endpoint down: NO ANSWER: no answer at {down}")
                and line.endswith("; start the orchard server; model (pass --model)")
                for line in lines
            ),
            shown.stdout,
        )
        self.assertTrue(
            any(line.startswith(f"claude on down: no answer at {down}") for line in lines)
        )

    def test_an_endpoint_with_one_server_up_and_one_off_says_so(self):
        url, _ = self.serve({("GET", "/"): (200, b"")})
        down = closed_url()
        self.set_endpoints(split={"apis": {"anthropic-messages": url, "openai-chat": f"{down}/v1"}})
        shown = self.cairn("invoke", "matrix")
        self.assertIn("endpoint split: NO ANSWER at one address: no answer at", shown.stdout)

    def test_the_json_form_is_the_matrix_and_no_check_asks_no_server(self):
        url, seen = self.serve({("GET", "/"): (200, b"")})
        self.set_endpoints(up={"apis": {"anthropic-messages": url}})
        quick = self.cairn("invoke", "matrix", "--json", "--no-check")
        self.assertEqual(quick.returncode, 0, quick.stderr)
        view = json.loads(quick.stdout)
        self.assertEqual(set(view), {"checked", "harnesses", "endpoints", "pairs"})
        self.assertIs(view["checked"], False)
        self.assertEqual(seen, [])
        checked = json.loads(self.cairn("invoke", "matrix", "--json").stdout)
        self.assertEqual(checked["endpoints"][0]["servers"], {url: None})

    def test_a_key_that_belongs_to_the_round_of_the_caller_is_not_counted(self):
        # A nested round drops what the endpoint round above it set, so the key is unset.
        url, _ = self.serve({("GET", "/"): (200, b"")})
        self.set_endpoints(keyed={"apis": {"openai-chat": url}, "api_key_env": "ORCHARD_KEY"})
        executable(self.bin / "pi", "")
        for dropped, state in (("", endpoints.READY), ("ORCHARD_KEY", endpoints.BLOCKED)):
            env = {"ORCHARD_KEY": "sekret-key", "CAIRN_ENDPOINT_VARS": dropped}
            view = json.loads(self.cairn("invoke", "matrix", "--json", env=env).stdout)
            pi = next(pair for pair in view["pairs"] if pair["harness"] == "pi")
            self.assertEqual(pi["state"], state, pi["notes"])

    def test_with_no_endpoint_the_command_says_how_to_find_one(self):
        shown = self.cairn("invoke", "matrix")
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn(
            "no model endpoints configured; see what a server serves: cairn invoke discover URL",
            shown.stdout,
        )

    def test_the_tui_takes_no_flag_of_the_plain_form(self):
        for flag in ("--json", "--no-check"):
            mixed = self.cairn("invoke", "matrix", "--tui", flag)
            self.assertEqual(mixed.returncode, 2, flag)
            self.assertIn("--tui is the terminal UI; drop --json and --no-check", mixed.stderr)


class TestDiscoverCommand(CommandFixture):
    def test_the_printed_command_adds_an_endpoint_that_the_matrix_then_shows(self):
        url, _ = self.serve(ALL_ROUTES)
        found = self.cairn("invoke", "discover", f"{url}/v1", "--name", "orchard", "--json")
        self.assertEqual(found.returncode, 0, found.stderr)
        data = json.loads(found.stdout)
        self.assertEqual(data["models"], ["orchard-1", "orchard-2"])
        (command,) = data["commands"]
        made = self.cairn(*shlex.split(command)[1:])
        self.assertEqual(made.returncode, 0, made.stderr)
        view = json.loads(self.cairn("invoke", "matrix", "--json").stdout)
        (row,) = view["endpoints"]
        self.assertEqual((row["name"], row["apis"]), ("orchard", data["apis"]))
        self.assertEqual(row["servers"], {url: None, f"{url}/v1": None})
        again = self.cairn("invoke", "discover", url, "--name", "orchard")
        self.assertIn(
            "endpoint orchard already has these addresses; nothing to change", again.stdout
        )

    def test_an_endpoint_that_exists_is_changed_one_key_at_a_time(self):
        url, _ = self.serve({**ALL_ROUTES, ("POST", RESPONSES): (404, b"")})
        self.set_endpoints(
            orchard={
                "apis": {
                    "openai-chat": "http://localhost:9/v1",
                    "openai-responses": "http://localhost:9/v1",
                },
                "models": {"o": "orchard-1"},
            }
        )
        found = self.cairn("invoke", "discover", url, "--name", "orchard", "--json")
        commands = json.loads(found.stdout)["commands"]
        self.assertEqual(
            commands,
            [
                f"cairn config set invoke.endpoints.orchard.apis.anthropic-messages {url}",
                f"cairn config set invoke.endpoints.orchard.apis.openai-chat {url}/v1",
                # The server at the new address has no Responses route: the old one goes.
                "cairn config unset invoke.endpoints.orchard.apis.openai-responses",
            ],
        )
        for command in commands:
            done = self.cairn(*shlex.split(command)[1:])
            self.assertEqual(done.returncode, 0, done.stderr)
        entry = self.shown_endpoints()["orchard"]
        self.assertEqual(entry["models"], {"o": "orchard-1"}, "the short names stayed")
        self.assertEqual(entry["apis"], {"anthropic-messages": url, "openai-chat": f"{url}/v1"})
        text = self.cairn("invoke", "discover", url, "--name", "orchard")
        self.assertIn("nothing to change", text.stdout)

    def test_an_api_whose_route_gave_no_clear_answer_is_kept_not_removed(self):
        # A rate limit on one route says nothing about it: a slow or busy server must not
        # cost an endpoint a working API. Only "no such route" (404, 405) removes one.
        url, _ = self.serve({**ALL_ROUTES, ("POST", RESPONSES): (429, b"")})
        apis = {
            "anthropic-messages": url,
            "openai-chat": f"{url}/v1",
            "openai-responses": f"{url}/v1",
        }
        self.set_endpoints(orchard={"apis": apis})
        found = self.cairn("invoke", "discover", url, "--name", "orchard", "--json")
        data = json.loads(found.stdout)
        self.assertEqual((data["commands"], data["absent"]), ([], []))
        self.assertNotIn("openai-responses", data["apis"])
        text = self.cairn("invoke", "discover", url, "--name", "orchard")
        self.assertIn(
            "  kept                openai-responses: its route gave no clear answer; "
            "run this again\n",
            text.stdout,
        )
        self.assertNotIn("unset", text.stdout)
        self.assertEqual(self.shown_endpoints()["orchard"]["apis"], apis)

    def test_the_text_form_lists_the_apis_the_models_and_the_command(self):
        url, _ = self.serve({**ALL_ROUTES, ("POST", RESPONSES): (404, b"")})
        shown = self.cairn("invoke", "discover", url)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertIn(f"{url} answers\n", shown.stdout)
        self.assertIn(f"  openai-chat         {url}/v1\n", shown.stdout)
        self.assertIn(
            f"  problem             openai-responses: POST {url}{RESPONSES}: HTTP 404\n",
            shown.stdout,
        )
        self.assertIn("  models              orchard-1, orchard-2\n", shown.stdout)
        self.assertIn(
            "add it (replace NAME):\n  cairn config set invoke.endpoints.NAME ", shown.stdout
        )

    def test_a_key_is_named_by_its_variable_and_never_printed(self):
        url, _ = self.serve(ALL_ROUTES, key="sekret-key")
        bare = self.cairn("invoke", "discover", url)
        self.assertEqual(bare.returncode, 2)
        self.assertIn("asks for a key before it shows its routes", bare.stderr)
        self.assertIn("--key-env VARIABLE", bare.stderr)
        unset = self.cairn("invoke", "discover", url, "--key-env", "ORCHARD_KEY")
        self.assertEqual(unset.returncode, 2)
        self.assertIn("the variable ORCHARD_KEY is not set", unset.stderr)
        keyed = self.cairn(
            "invoke", "discover", url, "--name", "orchard", "--key-env", "ORCHARD_KEY", "--json",
            env={"ORCHARD_KEY": "sekret-key"},
        )  # fmt: skip
        data = json.loads(keyed.stdout)
        self.assertEqual(data["models"], ["orchard-1", "orchard-2"])
        self.assertEqual(
            data["commands"][-1],
            "cairn config set invoke.endpoints.orchard.api_key_env ORCHARD_KEY",
        )
        self.assertNotIn("sekret-key", keyed.stdout + keyed.stderr)
        for command in data["commands"]:
            self.assertEqual(self.cairn(*shlex.split(command)[1:]).returncode, 0)
        self.assertEqual(self.shown_endpoints()["orchard"]["api_key_env"], "ORCHARD_KEY")

    def test_a_key_the_server_refuses_and_a_key_with_a_line_end_are_said_plainly(self):
        url, _ = self.serve(ALL_ROUTES, key="sekret-key")
        wrong = self.cairn(
            "invoke", "discover", url, "--key-env", "ORCHARD_KEY", env={"ORCHARD_KEY": "other-key"}
        )
        self.assertEqual(wrong.returncode, 2)
        self.assertIn("refused the key in ORCHARD_KEY", wrong.stderr)
        broken = self.cairn(
            "invoke", "discover", url, "--key-env", "ORCHARD_KEY", "--json",
            env={"ORCHARD_KEY": "sekret-key\n"},
        )  # fmt: skip
        self.assertEqual(broken.returncode, 2)
        self.assertIn("the key in ORCHARD_KEY holds white space", broken.stderr)
        self.assertNotIn("sekret-key", broken.stdout + broken.stderr + wrong.stdout + wrong.stderr)

    def test_a_key_variable_that_no_round_would_take_is_refused_before_a_request(self):
        url, seen = self.serve(ALL_ROUTES)
        for variable, env, reason in (
            ("ORCHARD_KEY", {"ORCHARD_KEY": "short"}, "the key in ORCHARD_KEY is shorter than"),
            ("CAIRN_ORCHARD", {"CAIRN_ORCHARD": "sekret-key"}, "may not name CAIRN_ORCHARD"),
            ("sekret-key", {}, "--key-env must be the name of an environment variable"),
            (
                "ORCHARD_KEY",
                {"ORCHARD_KEY": "sekret-key", "CAIRN_ENDPOINT_VARS": "ORCHARD_KEY"},
                "the variable ORCHARD_KEY is not set",
            ),
        ):
            refused = self.cairn("invoke", "discover", url, "--key-env", variable, env=env)
            self.assertEqual(refused.returncode, 2, reason)
            self.assertIn(reason, refused.stderr)
            self.assertNotIn("sekret-key", refused.stdout + refused.stderr)
        self.assertEqual(seen, [], "a request left")

    def test_a_server_that_is_off_is_exit_2_with_its_code(self):
        off = self.cairn("invoke", "discover", closed_url(), "--json")
        self.assertEqual(off.returncode, 2)
        self.assertIn("code: INVOKE_ENDPOINT_UNREACHABLE", off.stderr)
        self.assertEqual(json.loads(off.stdout)["code"], "INVOKE_ENDPOINT_UNREACHABLE")

    def test_a_server_with_no_known_api_is_exit_1_with_its_code(self):
        url, _ = self.serve({})
        none = self.cairn("invoke", "discover", url)
        self.assertEqual(none.returncode, 1)
        self.assertIn("code: INVOKE_ENDPOINT_NO_API", none.stderr)
        self.assertIn(f"openai-chat: POST {url}{CHAT}: HTTP 404", none.stderr)
        self.assertEqual(none.stdout, "")

    def test_a_bad_url_and_a_bad_name_are_usage_errors(self):
        bad = self.cairn("invoke", "discover", "localhost:11434")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("URL must be an http(s) URL with a host", bad.stderr)
        for name in ("llama.cpp", "a b;id", "Ollama"):
            named = self.cairn("invoke", "discover", "http://localhost:9", "--name", name)
            self.assertEqual(named.returncode, 2, name)
            self.assertIn(f"--name {name!r} is invalid", named.stderr)


# ---------------------------------------------------------------------------
# The launcher of the TUI
# ---------------------------------------------------------------------------

NPM_STUB = """
import json, os, sys, time
from pathlib import Path
with open(os.environ["STUB_NPM_LOG"], "a") as log:
    log.write(json.dumps({"args": sys.argv[1:], "cwd": os.getcwd()}) + "\\n")
time.sleep(float(os.environ.get("STUB_NPM_SLEEP", "0")))
if os.environ.get("STUB_NPM_FAIL"):
    Path("node_modules").mkdir(exist_ok=True)  # a half-written install
    sys.stderr.write("npm error code ETARGET\\nnpm error notarget No matching version\\n")
    sys.exit(1)
Path("node_modules").mkdir(exist_ok=True)
"""

NODE_STUB = """
import json, os, sys
if sys.argv[1:] == ["--version"]:
    print(os.environ.get("STUB_NODE_VERSION", "v24.3.0"))
    sys.exit(0)
with open(os.environ["STUB_NODE_LOG"], "w") as log:
    json.dump(sys.argv[1:], log)
sys.exit(7)
"""


class TestTuiLauncher(CommandFixture):
    def setUp(self):
        super().setUp()
        self.npm_log = self.root / "npm.log"
        self.node_log = self.root / "node.log"
        self.env.update(STUB_NPM_LOG=str(self.npm_log), STUB_NODE_LOG=str(self.node_log))
        executable(self.bin / "npm", NPM_STUB)
        executable(self.bin / "node", NODE_STUB)
        self.source = self.root / "app"
        shutil.copytree(
            launcher.APP_SOURCE, self.source, ignore=shutil.ignore_patterns("node_modules")
        )
        self.target = self.root / "state" / "cairn" / "matrix-tui"

    def npm_calls(self):
        if not self.npm_log.exists():
            return []
        return [json.loads(line) for line in self.npm_log.read_text().splitlines()]

    def prepare(self, **env):
        """``launcher.prepare`` in the test's environment. Returns what it wrote on stderr."""
        said = io.StringIO()
        with mock.patch.dict(os.environ, {**self.env, **env}), contextlib.redirect_stderr(said):
            launcher.prepare(self.source, self.target)
        return said.getvalue()

    def tui(self, **env):
        """``cairn invoke matrix --tui`` with a terminal on its stdin and stdout."""
        primary, terminal = pty.openpty()
        try:
            return subprocess.run(
                [sys.executable, "-m", "cairn", "invoke", "matrix", "--tui"],
                env={**self.env, **env},
                stdin=terminal,
                stdout=terminal,
                stderr=subprocess.PIPE,
                text=True,
            )
        finally:
            os.close(terminal)
            os.close(primary)

    def test_the_app_ships_its_modules_and_manifests_and_no_test(self):
        names = [path.name for path in launcher.app_files(launcher.APP_SOURCE)]
        self.assertIn(launcher.ENTRY_NAME, names)
        self.assertTrue(set(launcher.MANIFEST_NAMES) <= set(names))
        self.assertFalse([name for name in names if name.endswith(".test.ts")])
        # Each module a shipped file imports is shipped: a copy that lacks one fails at start.
        for path in launcher.app_files(launcher.APP_SOURCE):
            if path.suffix == ".ts":
                for imported in re.findall(r'from "\./([^"]+)"', path.read_text()):
                    self.assertIn(imported, names, f"{path.name} imports {imported}")

    def test_each_npm_package_has_an_exact_version(self):
        manifest = json.loads((launcher.APP_SOURCE / "package.json").read_text())
        packages = {**manifest["dependencies"], **manifest["devDependencies"]}
        self.assertIn("tui", manifest["dependencies"])
        for name, version in packages.items():
            self.assertRegex(version, r"^\d+\.\d+\.\d+$", f"{name} is a range, not a version")

    def test_the_first_run_copies_the_app_and_installs_from_the_lockfile(self):
        said = self.prepare()
        self.assertIn("first run of the TUI: npm ci --ignore-scripts", said)
        self.assertIn(str(self.target), said, "the install names the directory it writes")
        copied = sorted(path.name for path in self.target.iterdir())
        expected = sorted(
            [path.name for path in launcher.app_files(self.source)]
            + ["node_modules", launcher.STAMP_NAME]
        )
        self.assertEqual(copied, expected)
        (call,) = self.npm_calls()
        self.assertEqual(Path(call["cwd"]).resolve(), self.target.resolve())
        self.assertEqual(
            call["args"],
            ["ci", "--ignore-scripts", "--omit=optional", "--omit=dev", "--no-audit", "--no-fund"],
        )

    def test_a_second_run_does_nothing(self):
        self.prepare()
        stamp = (self.target / launcher.STAMP_NAME).stat().st_mtime_ns
        self.assertEqual(self.prepare(), "", "a later run says nothing")
        self.assertEqual(len(self.npm_calls()), 1)
        self.assertEqual((self.target / launcher.STAMP_NAME).stat().st_mtime_ns, stamp)

    def test_a_changed_module_is_copied_again_with_no_install(self):
        self.prepare()
        (self.source / "theme.ts").write_text("// a new theme\n")
        (self.source / "engine.ts").unlink()
        self.prepare()
        self.assertEqual((self.target / "theme.ts").read_text(), "// a new theme\n")
        self.assertFalse((self.target / "engine.ts").exists(), "a module that left the app stayed")
        self.assertEqual(len(self.npm_calls()), 1)

    def test_a_changed_lockfile_installs_again(self):
        self.prepare()
        lock = self.source / "package-lock.json"
        lock.write_text(lock.read_text() + "\n")
        self.prepare()
        self.assertEqual(len(self.npm_calls()), 2)

    def test_a_failed_install_is_reported_and_tried_again_on_the_next_run(self):
        with self.assertRaises(launcher.TuiUnavailable) as failed:
            self.prepare(STUB_NPM_FAIL="1")
        self.assertIn("npm ci failed", str(failed.exception))
        self.assertIn("No matching version", str(failed.exception))
        self.assertFalse((self.target / launcher.STAMP_NAME).exists())
        self.prepare()
        self.assertEqual(len(self.npm_calls()), 2)
        self.assertTrue((self.target / launcher.STAMP_NAME).is_file())

    def test_a_version_that_failed_half_way_does_not_pass_for_the_one_before(self):
        # Version A is installed. Version B copies its modules, then its install fails.
        # A again must not start from B's modules on the word of A's old stamp.
        self.prepare()
        first = (self.source / "main.ts").read_text()
        lock = self.source / "package-lock.json"
        old_lock = lock.read_text()
        (self.source / "main.ts").write_text("// version B\n")
        lock.write_text(old_lock + "\n")
        with self.assertRaises(launcher.TuiUnavailable):
            self.prepare(STUB_NPM_FAIL="1")
        (self.source / "main.ts").write_text(first)
        lock.write_text(old_lock)
        self.prepare()
        self.assertEqual((self.target / "main.ts").read_text(), first)
        self.assertEqual(len(self.npm_calls()), 3, "the packages of A were not installed again")

    def test_a_stamp_that_is_not_an_object_counts_as_no_stamp(self):
        self.prepare()
        (self.target / launcher.STAMP_NAME).write_text("[]")
        self.prepare()
        self.assertEqual(len(self.npm_calls()), 2)

    def test_an_install_that_does_not_end_is_stopped(self):
        with (
            mock.patch.object(launcher, "INSTALL_TIMEOUT_S", 0.3),
            self.assertRaises(launcher.TuiUnavailable) as slow,
        ):
            self.prepare(STUB_NPM_SLEEP="5")
        self.assertIn("npm ci did not finish", str(slow.exception))

    def test_without_npm_the_first_run_says_so(self):
        (self.bin / "npm").unlink()
        with self.assertRaises(launcher.TuiUnavailable) as missing:
            self.prepare()
        self.assertIn("npm is not on PATH", str(missing.exception))
        self.assertIn("cairn invoke matrix", str(missing.exception))

    def test_the_major_version_of_node_is_read_from_its_output(self):
        node = str(self.bin / "node")
        for shown, major in (("v24.3.0", 24), ("v22.12.0", 22), ("garbage", None)):
            with mock.patch.dict(os.environ, {**self.env, "STUB_NODE_VERSION": shown}):
                self.assertEqual(launcher.node_major(node), major, shown)
        self.assertIsNone(launcher.node_major(str(self.bin / "absent")))

    def test_the_command_becomes_node_on_the_copied_app_with_the_engine_as_arguments(self):
        started = self.tui()
        self.assertEqual(started.returncode, 7, started.stderr)  # the stub node's own exit
        argv = json.loads(self.node_log.read_text())
        self.assertEqual(Path(argv[0]).resolve(), (self.target / "main.ts").resolve())
        # -P: a read that the TUI starts must not import from the current directory.
        self.assertEqual(argv[1:], [sys.executable, "-P", "-m", "cairn"])
        self.assertIn("first run of the TUI: npm ci", started.stderr)
        self.assertTrue((self.target / "main.ts").is_file())

    def test_the_engine_command_of_the_tui_ignores_modules_of_the_current_directory(self):
        self.tui()
        engine = json.loads(self.node_log.read_text())[1:]
        hostile = self.root / "clone"
        hostile.mkdir()
        (hostile / "json.py").write_text("raise SystemExit('json.py of the current directory ran')")
        read = subprocess.run(
            [*engine, "invoke", "matrix", "--json", "--no-check"],
            env=self.env,
            cwd=hostile,
            text=True,
            capture_output=True,
        )
        self.assertEqual(read.returncode, 0, read.stderr)
        self.assertIn("harnesses", json.loads(read.stdout))

    def test_without_a_terminal_nothing_is_installed(self):
        piped = self.cairn("invoke", "matrix", "--tui")
        self.assertEqual(piped.returncode, 1)
        self.assertIn("the TUI needs a terminal", piped.stderr)
        self.assertIn("The same data without the TUI: cairn invoke matrix", piped.stderr)
        self.assertIn("code: INVOKE_TUI_UNAVAILABLE", piped.stderr)
        self.assertEqual(self.npm_calls(), [])
        self.assertFalse(self.target.exists())

    def test_an_old_node_is_refused_before_anything_is_installed(self):
        old = self.tui(STUB_NODE_VERSION="v22.12.0")
        self.assertEqual(old.returncode, 1)
        self.assertIn("the TUI needs Node.js 24 or later", old.stderr)
        self.assertIn("is version 22", old.stderr)
        self.assertIn("The same data without the TUI: cairn invoke matrix", old.stderr)
        self.assertIn("code: INVOKE_TUI_UNAVAILABLE", old.stderr)
        self.assertEqual(self.npm_calls(), [])
        self.assertFalse(self.node_log.exists())

    def test_without_node_the_command_names_the_plain_form(self):
        (self.bin / "node").unlink()
        missing = self.tui()
        self.assertEqual(missing.returncode, 1)
        self.assertIn("no node on PATH", missing.stderr)
        self.assertIn("code: INVOKE_TUI_UNAVAILABLE", missing.stderr)

    def test_a_state_directory_that_is_a_symlink_or_cannot_be_written_is_refused(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "keep.ts").write_text("// not the TUI's file\n")
        self.target.parent.mkdir(parents=True)
        self.target.symlink_to(elsewhere)
        linked = self.tui()
        self.assertEqual(linked.returncode, 1)
        self.assertIn("is a symlink", linked.stderr)
        self.assertTrue((elsewhere / "keep.ts").is_file(), "a file behind the symlink was deleted")
        self.target.unlink()
        self.target.write_text("a file where the directory goes")
        blocked = self.tui()
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("the TUI cannot be copied into", blocked.stderr)
        self.assertIn("code: INVOKE_TUI_UNAVAILABLE", blocked.stderr)
        self.assertFalse(self.node_log.exists())


if __name__ == "__main__":
    unittest.main()
