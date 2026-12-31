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
import json
import socket
import subprocess
import sys
import threading
import unittest
from pathlib import Path

from cairn import config, endpoints
from cairn.config import INVOKE_PEERS, ConfigError, EndpointSpec
from cairn.harnesses import (
    ENDPOINT_KEY_ENV,
    EndpointTarget,
    InvokeRequest,
    endpoint_router,
    get_harness,
)
from cairn.harnesses.claude import ENDPOINT_MODEL_TIERS
from cairn.harnesses.pi import ENDPOINT_ENV, ENDPOINT_EXTENSION, PI_API_NAMES, STDIN_MESSAGE
from cairn.invoke import replay_file
from cairn.registry import HARNESS_BY_NAME, HARNESSES, HOOK_NAMES, WIRE_APIS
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
            endpoints.target_for("claude", keyed, "m", {"ORCHARD_KEY": "sekret"}).key, "sekret"
        )
        with self.assertRaisesRegex(ValueError, "the variable ORCHARD_KEY is not set"):
            endpoints.target_for("claude", keyed, "m", {"ORCHARD_KEY": ""})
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
                    route = endpoint_router(harness.name).endpoint_route(target(api))
                    self.assertTrue(route.argv or route.env)

    def test_a_row_with_no_api_has_no_router(self):
        self.assertEqual(HARNESS_BY_NAME["antigravity"].endpoint_apis, ())
        with self.assertRaisesRegex(ValueError, "antigravity cannot run on a model endpoint"):
            endpoint_router("antigravity")

    def test_pi_names_each_api_of_its_row_in_its_own_words(self):
        self.assertEqual(set(PI_API_NAMES), set(HARNESS_BY_NAME["pi"].endpoint_apis))

    def test_pi_has_no_hook_and_is_no_hook_choice(self):
        self.assertNotIn("pi", HOOK_NAMES)
        self.assertEqual(HOOK_NAMES, ("claude", "codex", "antigravity"))
        with self.assertRaisesRegex(ValueError, "pi sends cairn no session event"):
            get_harness("pi").decode({})


class TestProbe(unittest.TestCase):
    def test_a_server_that_answers_is_reachable_whatever_its_status(self):
        for handler in (_Answering, _Refusing):
            server, url = serve(handler)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            with self.subTest(handler.status):
                self.assertIsNone(endpoints.probe(url))

    def test_no_listener_is_a_problem_that_names_the_url(self):
        url = closed_url()
        problem = endpoints.probe(url, timeout_s=1.0) or ""
        self.assertTrue(problem.startswith(f"no answer at {url} ("), problem)


# ---------------------------------------------------------------------------
# Each adapter's route
# ---------------------------------------------------------------------------


class TestRoutes(unittest.TestCase):
    def test_claude_gets_the_environment_of_the_endpoint(self):
        route = endpoint_router("claude").endpoint_route(target("anthropic-messages"))
        self.assertEqual(route.argv, ())
        self.assertEqual(route.env["ANTHROPIC_BASE_URL"], "http://localhost:11434")
        self.assertEqual(route.env["ANTHROPIC_AUTH_TOKEN"], "sekret-key")
        self.assertEqual(route.env["ANTHROPIC_API_KEY"], "")
        self.assertEqual(route.env["CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST"], "1")
        self.assertEqual(route.env["CLAUDE_CODE_USE_BEDROCK"], "")
        self.assertEqual(route.env["ENABLE_CLAUDEAI_MCP_SERVERS"], "false")
        for tier in ENDPOINT_MODEL_TIERS:
            self.assertEqual(route.env[tier], "orchard-1")
        self.assertNotIn("CLAUDE_CODE_MAX_CONTEXT_TOKENS", route.env)

    def test_claude_is_told_the_context_window_of_the_endpoint(self):
        route = endpoint_router("claude").endpoint_route(
            target("anthropic-messages", context_tokens=262144)
        )
        self.assertEqual(route.env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "262144")

    def test_codex_gets_one_provider_defined_on_the_command_line(self):
        codex = get_harness("codex")
        route = endpoint_router("codex").endpoint_route(
            target("openai-responses", context_tokens=4096)
        )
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
        route = endpoint_router("pi").endpoint_route(target("openai-chat", context_tokens=4096))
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
                "contextWindow": 4096,
                "maxTokens": 8192,
            },
        )

    def test_pi_names_the_api_the_target_chose(self):
        pi = endpoint_router("pi")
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
                    route = endpoint_router(harness.name).endpoint_route(target(api))
                    self.assertNotIn("sekret-key", " ".join(route.argv))

    def test_only_claude_holds_the_key_itself_the_others_name_the_variable(self):
        self.assertNotIn(
            "sekret-key", json.dumps(dict(endpoint_router("pi").endpoint_route(target()).env))
        )
        codex = endpoint_router("codex").endpoint_route(target("openai-responses"))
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

    def test_a_large_prompt_goes_through_stdin_before_a_fixed_message(self):
        argv = self.pi.exec_argv(request("pi", prompt_via_stdin=True))
        self.assertEqual(argv[-2:], ["--", STDIN_MESSAGE])
        self.assertNotIn("Review the orchard plan", argv)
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

    def test_a_run_that_pi_retries_is_not_the_verdict(self):
        failed = {"role": "assistant", "content": [], "stopReason": "error"}
        self.assertEqual(
            self.parse({"type": "agent_end", "messages": [failed], "willRetry": True}), []
        )

    def test_a_run_with_no_assistant_message_fails(self):
        (done,) = self.parse({"type": "agent_end", "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(done.error, "the run ended with no assistant message")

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
                    "context_tokens": 4096,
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
            data["endpoint"], {"name": "local", "api": "anthropic-messages", "url": self.url}
        )
        (call,) = self.stub_calls()
        self.assertEqual(call["argv"][call["argv"].index("--model") + 1], "orchard-1:cloud")
        env = call["env"]
        self.assertEqual(env["ANTHROPIC_BASE_URL"], self.url)
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "local")
        self.assertEqual(env[ENDPOINT_KEY_ENV], "local")
        self.assertEqual(env["ANTHROPIC_DEFAULT_HAIKU_MODEL"], "orchard-1:cloud")
        self.assertEqual(env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "4096")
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
        self.assertEqual(self.stub_calls(), [])

    def test_codex_runs_on_the_endpoint_without_its_model_catalogue(self):
        result, data = self.run_peer("codex", "--endpoint", "local")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            data["endpoint"], {"name": "local", "api": "openai-responses", "url": f"{self.url}/v1"}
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
        native, data = self.run_peer("claude", "--endpoint", "local", "--permission-mode", "plan")
        self.assertEqual(native.returncode, 2)
        self.assertIn(
            "--permission-mode plan replaces the profile's permission flags", data["error"]
        )
        self.assertEqual(self.stub_calls(), [])
        at_cap, _ = self.run_peer("claude", "--endpoint", "local", "--profile", "edit")
        self.assertEqual(at_cap.returncode, 0, at_cap.stderr)
        raised, _ = self.run_peer("claude", "--endpoint", "open", "--profile", "full")
        self.assertEqual(raised.returncode, 0, raised.stderr)

    def test_an_env_entry_that_fights_the_route_is_refused(self):
        result, data = self.run_peer("claude", "--endpoint", "clash")
        self.assertEqual(result.returncode, 2)
        self.assertIn("invoke.endpoints.clash.env sets ANTHROPIC_BASE_URL", data["error"])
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
            {"codex": "openai-responses", "claude": "anthropic-messages", "pi": "openai-chat"},
        )
        self.assertEqual(
            (local["model"], local["models"]), ("orchard", {"orchard": "orchard-1:cloud"})
        )
        self.assertIs(local["reachable"], True)
        self.assertEqual(listed["chat"]["peers"], {"pi": "openai-chat"})
        self.assertIs(listed["down"]["reachable"], False)
        self.assertEqual(listed["down"]["hint"], "start the orchard server")
        quick, _ = self.invoke("endpoints", "--json", "--no-check", check_json=False)
        self.assertNotIn("reachable", json.loads(quick.stdout)["endpoints"][0])
        text, _ = self.invoke("endpoints", check_json=False)
        self.assertIn("down [NO ANSWER]\n", text.stdout)
        self.assertIn("  --model orchard = orchard-1:cloud\n", text.stdout)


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
        bad = self.cairn("config", "set", "invoke.endpoints.ollama.apis.openai-chat", "not a url")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("Rejected: that change made the config invalid", bad.stderr)
        self.assertEqual(self.shown()["ollama"]["apis"], {"openai-chat": "http://h/v1"})
        unknown = self.cairn("config", "set", "invoke.endpoints.ollama.base_url", "http://h")
        self.assertEqual(unknown.returncode, 1)
        self.assertIn("unknown endpoint field 'base_url'", unknown.stderr)
        missing = self.cairn("config", "set", "invoke.endpoints.nowhere.model", "x")
        self.assertIn("endpoint 'nowhere' does not exist", missing.stderr)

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

    def test_a_harness_with_no_hook_is_no_choice_of_the_hook_commands(self):
        for command in (("hook", "install"), ("hook", "uninstall"), ("doctor",)):
            with self.subTest(command):
                refused = self.cairn(*command, "--harness", "pi")
                self.assertEqual(refused.returncode, 2)
                self.assertIn("invalid choice: 'pi'", refused.stderr)


if __name__ == "__main__":
    unittest.main()
