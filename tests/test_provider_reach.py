"""Tests for the LiteLLM proxy hook that bounds provider connect time and reports an unreachable provider (#7806).

Needs litellm and Linux listen-backlog semantics, so run it in pylon_indexer with the LiteLLM venv:
    /data/litellm/venv/bin/python3 tests/test_provider_reach.py
"""

import asyncio
import http.server
import importlib.util
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

import httpx
import litellm
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK_PATH = os.path.join(PLUGIN_ROOT, "proxy_hooks", "provider_reach.py")
sys.path.insert(0, os.path.dirname(HOOK_PATH))
import provider_reach  # pylint: disable=C0413,E0401
sys.path.pop(0)

MESSAGES = [{"role": "user", "content": "hi"}]


def _timeout_seen_by_transport(client_timeout):
    seen = {}

    def handler(request):
        seen.update(request.extensions["timeout"])
        return httpx.Response(200)

    async def call():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=client_timeout) as client:
            await client.get("http://provider.test/v1/chat/completions")

    asyncio.run(call())
    return seen


class StalledListener:
    """A listener whose accept queue is full, so further connects get no SYN-ACK."""

    def __enter__(self):
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(0)
        self.fillers = []
        for _ in range(2):
            filler = socket.socket()
            filler.setblocking(False)
            filler.connect_ex(self.server.getsockname())
            self.fillers.append(filler)
        time.sleep(0.2)
        self.url = "http://%s:%s" % self.server.getsockname()
        return self

    def __exit__(self, *_):
        for sock in [self.server, *self.fillers]:
            sock.close()


class StatusProvider:
    """A provider that answers every request with one HTTP status and counts the requests."""

    def __init__(self, status):
        self.status = status
        self.requests = 0

    def __enter__(self):
        provider = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # pylint: disable=C0103
                provider.requests += 1
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = json.dumps({"error": {"message": "upstream down", "type": "error"}}).encode()
                self.send_response(provider.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%s" % self.server.server_address[1]
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.server.server_close()


def _engine_log_level(proxy_output_line):
    """The level the engine's process watcher forwards one line of LiteLLM output at."""
    pylon_tools = types.ModuleType("pylon.core.tools")
    pylon_tools.log = mock.MagicMock()
    pylon_tools.web = mock.MagicMock()
    stubs = {"pylon": types.ModuleType("pylon"), "pylon.core": types.ModuleType("pylon.core"),
             "pylon.core.tools": pylon_tools}
    with mock.patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location("watcher", os.path.join(PLUGIN_ROOT, "tools", "watcher.py"))
        watcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(watcher)
    return watcher._line_level(proxy_output_line)  # pylint: disable=W0212


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _litellm_failure(**call):
    """The exception LiteLLM itself raises for one provider call, with its real cause chain."""
    async def attempt():
        await litellm.acompletion(messages=MESSAGES, api_key="sk-test", num_retries=0, max_retries=0, **call)

    try:
        asyncio.run(attempt())
    except Exception as error:  # pylint: disable=W0718
        return error
    raise AssertionError("the provider call was expected to fail")


class TestConnectBound(unittest.TestCase):
    """Provider calls get a bounded connect phase; every other timeout is left as LiteLLM resolved it."""

    def test_long_connect_is_capped_and_read_kept(self):
        seen = _timeout_seen_by_transport(httpx.Timeout(6000.0))
        #
        self.assertEqual(seen["connect"], 5.0)
        self.assertEqual(seen["read"], 6000.0)
        self.assertEqual(seen["pool"], 6000.0)

    def test_unlimited_connect_is_capped_and_read_stays_unlimited(self):
        seen = _timeout_seen_by_transport(httpx.Timeout(None))
        #
        self.assertEqual(seen["connect"], 5.0)
        self.assertIsNone(seen["read"])

    def test_shorter_connect_is_kept(self):
        seen = _timeout_seen_by_transport(httpx.Timeout(42.0, connect=2.0))
        #
        self.assertEqual(seen["connect"], 2.0)
        self.assertEqual(seen["read"], 42.0)

    def _assert_stalled_connect_fails_fast(self, make_transport):
        async def call(url):
            async with httpx.AsyncClient(transport=make_transport(), timeout=30.0) as client:
                await client.get(url)

        started = time.monotonic()
        with StalledListener() as provider, self.assertRaises(httpx.ConnectTimeout):
            asyncio.run(call(provider.url))
        #
        self.assertLess(time.monotonic() - started, 15)

    def test_unreachable_provider_fails_fast_on_httpx_transport(self):
        self._assert_stalled_connect_fails_fast(httpx.AsyncHTTPTransport)

    def test_unreachable_provider_fails_fast_on_litellm_aiohttp_transport(self):
        self._assert_stalled_connect_fails_fast(AsyncHTTPHandler._create_aiohttp_transport)  # pylint: disable=W0212


class TestUnreachableClassification(unittest.TestCase):
    """Only a provider that never answered the connect, or whose host does not exist, counts as unreachable."""

    def test_silent_azure_provider_is_unreachable(self):
        with StalledListener() as provider:
            failure = _litellm_failure(model="azure/gpt-4o", api_base=provider.url, api_version="2024-02-01")
        #
        self.assertTrue(provider_reach.is_provider_unreachable(failure))

    def test_silent_anthropic_provider_is_unreachable(self):
        with StalledListener() as provider:
            failure = _litellm_failure(model="anthropic/claude-3-5-haiku-latest", api_base=provider.url)
        #
        self.assertTrue(provider_reach.is_provider_unreachable(failure))

    def test_missing_host_is_unreachable(self):
        for call in (
                {"model": "azure/gpt-4o", "api_base": "https://provider-7806.invalid", "api_version": "2024-02-01"},
                {"model": "anthropic/claude-3-5-haiku-latest", "api_base": "https://provider-7806.invalid"},
        ):
            with self.subTest(model=call["model"]):
                self.assertTrue(provider_reach.is_provider_unreachable(_litellm_failure(**call)))

    def test_refused_connection_stays_retriable(self):
        refused_url = "http://127.0.0.1:%s" % _free_port()
        for call in (
                {"model": "azure/gpt-4o", "api_base": refused_url, "api_version": "2024-02-01"},
                {"model": "anthropic/claude-3-5-haiku-latest", "api_base": refused_url},
        ):
            with self.subTest(model=call["model"]):
                self.assertFalse(provider_reach.is_provider_unreachable(_litellm_failure(**call)))

    def test_provider_error_status_is_not_unreachable(self):
        with StatusProvider(503) as provider:
            failure = _litellm_failure(model="azure/gpt-4o", api_base=provider.url, api_version="2024-02-01")
        #
        self.assertFalse(provider_reach.is_provider_unreachable(failure))

    def test_reply_reached_after_a_failed_lookup_is_not_unreachable(self):
        real_send = provider_reach._httpx_async_send  # pylint: disable=W0212
        sends = []

        async def first_lookup_fails(client, request, **kwargs):
            sends.append(request)
            if len(sends) == 1:
                try:
                    raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
                except socket.gaierror as lookup_error:
                    raise httpx.ConnectError("lookup failed", request=request) from lookup_error
            return await real_send(client, request, **kwargs)

        with StatusProvider(429) as provider, \
                mock.patch.object(provider_reach, "_httpx_async_send", first_lookup_fails):
            failure = _litellm_failure(model="anthropic/claude-3-5-haiku-latest", api_base=provider.url)
        #
        self.assertEqual(provider.requests, 1)
        self.assertIn("upstream down", str(failure))
        self.assertFalse(provider_reach.is_provider_unreachable(failure))

    def test_temporary_dns_failure_stays_retriable(self):
        try:
            try:
                raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
            except socket.gaierror as lookup_error:
                raise httpx.ConnectError("lookup failed") from lookup_error
        except httpx.ConnectError as connect_error:
            self.assertFalse(provider_reach.is_provider_unreachable(connect_error))

    def test_error_that_deliberately_hides_a_connect_timeout_is_not_unreachable(self):
        try:
            try:
                raise httpx.ConnectTimeout("no answer")
            except httpx.ConnectTimeout:
                raise RuntimeError("provider adapter gave up") from None
        except RuntimeError as adapter_error:
            self.assertFalse(provider_reach.is_provider_unreachable(adapter_error))

    def test_read_timeout_is_not_unreachable(self):
        self.assertFalse(provider_reach.is_provider_unreachable(httpx.ReadTimeout("slow model")))


class TestProxyResponses(unittest.TestCase):
    """What a client of the LiteLLM proxy receives, per route, with the hook loaded the way the engine loads it."""

    @classmethod
    def setUpClass(cls):
        cls.base_path = tempfile.mkdtemp()
        cls.silent = StalledListener().__enter__()
        cls.failing = StatusProvider(503).__enter__()
        shutil.copyfile(HOOK_PATH, os.path.join(cls.base_path, "provider_reach.py"))
        config_path = os.path.join(cls.base_path, "config.yml")
        with open(config_path, "w", encoding="utf-8") as file:
            json.dump({
                "model_list": [
                    {"model_name": "silent-azure", "litellm_params": {
                        "model": "azure/gpt-4o", "api_base": cls.silent.url,
                        "api_key": "sk-test", "api_version": "2024-02-01"}},
                    {"model_name": "silent-anthropic", "litellm_params": {
                        "model": "anthropic/claude-3-5-haiku-latest", "api_base": cls.silent.url,
                        "api_key": "sk-test"}},
                    {"model_name": "failing-azure", "litellm_params": {
                        "model": "azure/gpt-4o", "api_base": cls.failing.url,
                        "api_key": "sk-test", "api_version": "2024-02-01"}},
                ],
                "litellm_settings": {"callbacks": ["provider_reach.provider_reach"]},
            }, file)
        cls.port = _free_port()
        environment = {key: value for key, value in os.environ.items() if key != "DATABASE_URL"}
        environment["LITELLM_MASTER_KEY"] = "sk-test-master"
        cls.proxy_output_path = os.path.join(cls.base_path, "proxy.log")
        with open(cls.proxy_output_path, "w", encoding="utf-8") as proxy_output:
            cls.proxy = subprocess.Popen(  # pylint: disable=R1732
                [sys.executable, os.path.join(os.path.dirname(sys.executable), "litellm"),
                 "--host", "127.0.0.1", "--port", str(cls.port), "--config", config_path],
                cwd=cls.base_path, env=environment, stdout=proxy_output, stderr=subprocess.STDOUT,
            )
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen("http://127.0.0.1:%s/health/liveliness" % cls.port, timeout=2):
                    return
            except OSError:
                time.sleep(1)
        cls.tearDownClass()
        raise AssertionError("LiteLLM proxy did not start")

    @classmethod
    def tearDownClass(cls):
        cls.proxy.terminate()
        cls.proxy.wait(timeout=30)
        cls.silent.__exit__()
        cls.failing.__exit__()
        shutil.rmtree(cls.base_path, ignore_errors=True)

    def _post(self, path, body):
        request = urllib.request.Request(
            "http://127.0.0.1:%s%s" % (self.port, path), data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer sk-test-master",
                     "anthropic-version": "2023-06-01"},
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return response.status, response.headers, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, error.headers, json.load(error)

    def test_chat_completions_gets_status_message_and_no_retry_header(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                status, headers, body = self._post(
                    "/v1/chat/completions", {"model": "silent-azure", "messages": MESSAGES, "stream": stream},
                )
                #
                self.assertEqual(status, 503)
                self.assertEqual(headers.get("x-should-retry"), "false")
                self.assertEqual(body["error"]["message"], provider_reach.UNREACHABLE_MESSAGE)

    def test_anthropic_model_over_chat_completions_gets_the_no_retry_header(self):
        status, headers, body = self._post(
            "/v1/chat/completions", {"model": "silent-anthropic", "messages": MESSAGES},
        )
        #
        self.assertEqual(status, 503)
        self.assertEqual(headers.get("x-should-retry"), "false")
        self.assertEqual(body["error"]["message"], provider_reach.UNREACHABLE_MESSAGE)

    def test_messages_route_gets_status_and_message(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                status, _, body = self._post(
                    "/v1/messages",
                    {"model": "silent-anthropic", "messages": MESSAGES, "max_tokens": 16, "stream": stream},
                )
                #
                self.assertEqual(status, 503)
                self.assertEqual(body["error"]["message"], provider_reach.UNREACHABLE_MESSAGE)

    def test_replaced_provider_error_reaches_the_engine_log_as_a_warning(self):
        self._post("/v1/messages", {"model": "silent-anthropic", "messages": MESSAGES, "max_tokens": 16})
        with open(self.proxy_output_path, encoding="utf-8") as proxy_output:
            hook_lines = [line for line in proxy_output if "Model provider unreachable" in line]
        #
        self.assertTrue(hook_lines)
        self.assertNotIn(provider_reach.UNREACHABLE_MESSAGE, hook_lines[-1])
        self.assertEqual(_engine_log_level(hook_lines[-1]), logging.WARNING)

    def test_provider_503_keeps_its_own_error_and_stays_retriable(self):
        status, headers, body = self._post("/v1/chat/completions", {"model": "failing-azure", "messages": MESSAGES})
        #
        self.assertEqual(status, 503)
        self.assertIsNone(headers.get("x-should-retry"))
        self.assertIn("upstream down", body["error"]["message"])


if __name__ == "__main__":
    unittest.main()
