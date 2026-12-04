from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
import time

import pytest

import llm_config_manager as providers
from agents.llm_provider import LLMProvider
from seraj_llm_service import SerajLLMService


class _LoopbackServer(ThreadingHTTPServer):
    def server_bind(self):
        socket.socket.bind(self.socket, self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name, self.server_port = self.server_address


@contextmanager
def serve(reply, wrap_socket=None):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.handle_provider()

        def do_POST(self):
            self.handle_provider()

        def handle_provider(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            requests.append((self.command, self.path, self.headers.get("Authorization")))
            status, location, body = reply()
            self.send_response(status)
            if location:
                self.send_header("Location", location)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def log_message(self, *_):
            return

    with _LoopbackServer(("127.0.0.1", 0), Handler) as server:
        if wrap_socket:
            server.socket = wrap_socket(server.socket)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", requests
        finally:
            server.shutdown()
            thread.join()


def normal_reply():
    return 200, None, b'{"choices":[{"message":{"content":"fixture"}}],"data":[{"id":"fixture-model"}]}'


def config(base, key="only-fixture"):
    return {"mode": "manual", "active_provider": "cloud", "fallback_enabled": False,
            "cloud": {"base_url": base, "provider": "custom", "model": "fixture-model", "api_key": key, "timeout": 5},
            "local": {"base_url": "http://127.0.0.1:11434/v1", "model": "qwen3.5:9b"}}


def test_direct_inference_status_and_discovery_use_the_guarded_origin(monkeypatch):
    with serve(normal_reply) as (base, received):
        monkeypatch.setattr(providers, "load_llm_config", lambda: config(base))
        assert providers.discover_provider_models(base, "only-fixture") == {
            "choices": [{"message": {"content": "fixture"}}], "data": [{"id": "fixture-model"}]}
        assert providers.check_cloud_health()["available"]
        messages = [{"role": "user", "content": "Synthetic"}]
        assert SerajLLMService()._call_llm("fixture-model", messages)["content"] == "fixture"
        assert LLMProvider(provider="cloud").call(messages)["content"] == "fixture"
        assert received == [
            ("GET", "/v1/models", "Bearer only-fixture"),
            ("POST", "/v1/chat/completions", "Bearer only-fixture"),
            ("POST", "/v1/chat/completions", "Bearer only-fixture"),
            ("POST", "/v1/chat/completions", "Bearer only-fixture"),
        ]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("destination", ["same-origin", "port", "hostname", "malformed"])
def test_no_redirect_is_dispatched_for_discovery_or_inference(status, destination):
    with serve(normal_reply) as (sink, received):
        location = {
            "same-origin": "/v1/redirected",
            "port": sink + "/redirected",
            "hostname": sink.replace("127.0.0.1", "localhost") + "/redirected",
            "malformed": "http://[not-ip]/hidden-destination",
        }[destination]
        with serve(lambda: (status, location, b"private upstream response")) as (origin, sent):
            with pytest.raises(providers.ProviderRedirectError, match="^Provider redirect blocked$"):
                providers.discover_provider_models(origin, "only-fixture")
            with pytest.raises(providers.ProviderRedirectError, match="^Provider redirect blocked$"):
                providers.open_provider_request(origin, origin + "/chat/completions", "only-fixture", data=b"{}", timeout=1)
            assert [method for method, _, _ in sent] == ["GET", "POST"]
            assert not received


def test_unexpected_redirect_without_location_is_sanitized(monkeypatch, caplog):
    with serve(lambda: (302, None, b"private-upstream-marker")) as (base, received):
        monkeypatch.setattr(providers, "load_llm_config", lambda: config(base))
        assert providers.check_cloud_health()["status"] == "probe_error"
        messages = [{"role": "user", "content": "Synthetic"}]
        assert SerajLLMService()._call_llm("fixture-model", messages) is None
        failure = LLMProvider(provider="cloud")._call_cloud(messages, None, 0.1)
        assert failure["provider"] == "cloud_error"
        assert "private-upstream-marker" not in caplog.text + failure["content"]
        assert "only-fixture" not in caplog.text + failure["content"]
        assert len(received) == 3


@pytest.mark.parametrize("source", [
    "ftp://127.0.0.1/v1", "http://user:dummy@127.0.0.1/v1", "http://127.0.0.1:70000/v1",
    "http://127.0.0.1:/v1", "http://127.0.0.1:0/v1",
    "https://example.invalid/v1?secret=dummy", "https://example.invalid/v1#fragment",
    "https://exa\tmple.invalid/v1", "https://example.invalid\\unexpected/v1",
    "http://[broken/v1", "http://example.invalid/v1",
])
def test_invalid_provider_configuration_never_opens_a_request(source, monkeypatch):
    def unopened(*args, **kwargs):
        pytest.fail("invalid configuration reached the network boundary")
    monkeypatch.setattr(providers._provider_opener, "open", unopened)
    with pytest.raises(ValueError) as error:
        providers.open_provider_request(source, source, "test-key", timeout=1)
    assert source not in str(error.value)


@pytest.mark.parametrize("variant", ["changed-host", "changed-port", "https-downgrade"])
def test_origin_mismatch_rejected_before_credential_dispatch(variant):
    with serve(normal_reply) as (sink, received):
        pinned = {
            "changed-host": sink.replace("127.0.0.1", "localhost"),
            "changed-port": "http://127.0.0.1/v1",
            "https-downgrade": sink.replace("http://", "https://"),
        }[variant]
        with pytest.raises(ValueError, match="configured origin"):
            providers.open_provider_request(pinned, sink + "/models", "test-key", timeout=1)
        assert not received


def test_origin_uses_effective_default_port(monkeypatch):
    from io import BytesIO

    monkeypatch.setattr(providers._provider_opener, "open", lambda request, timeout: BytesIO(b"{}"))
    with providers.open_provider_request("https://fixture.invalid/v1", "https://fixture.invalid:443/v1/models",
                                         "test-key", timeout=1) as response:
        assert json.load(response) == {}


def test_provider_credentials_remain_isolated_on_switch(monkeypatch):
    with serve(normal_reply) as (first, a), serve(normal_reply) as (second, b):
        selected = config(first, "first-fixture")
        monkeypatch.setattr(providers, "load_llm_config", lambda: selected)
        service = SerajLLMService()
        messages = [{"role": "user", "content": "Synthetic"}]
        assert service._call_llm("fixture-model", messages)
        selected["cloud"].update(base_url=second, api_key="second-fixture")
        assert service._call_llm("fixture-model", messages)
        assert a == [("POST", "/v1/chat/completions", "Bearer first-fixture")]
        assert b == [("POST", "/v1/chat/completions", "Bearer second-fixture")]


def test_named_environment_credentials_are_origin_bound(tmp_path, monkeypatch):
    monkeypatch.setattr(providers, "CONFIG_PATH", tmp_path / "isolated-settings.json")
    for name, value in {"GEMINI_API_KEY": "gemini-fixture", "APINEX_API_KEY": "apinex-fixture",
                        "OPENROUTER_API_KEY": "openrouter-fixture"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    for name, base, expected in (
        ("gemini", "https://generativelanguage.googleapis.com:443/v1beta/openai", "gemini-fixture"),
        ("gemini", "https://custom.invalid/v1", ""),
        ("gemini", "https://generativelanguage.googleapis.com:444/v1beta/openai", ""),
        ("custom", "https://api.apinex.bond/v1", "apinex-fixture"),
        ("custom", "https://custom.invalid/v1", ""),
        ("openrouter", "https://openrouter.ai/api/v1", "openrouter-fixture"),
    ):
        providers.CONFIG_PATH.write_text(json.dumps({"cloud": {"provider": name, "base_url": base}}))
        assert providers.load_llm_config()["cloud"]["api_key"] == expected
    monkeypatch.delenv("APINEX_API_KEY")
    monkeypatch.setenv("LLM_API_KEY", "generic-fixture")
    providers.CONFIG_PATH.write_text(json.dumps({"cloud": {"provider": "custom", "base_url": "https://api.apinex.bond/v1"}}))
    assert providers.load_llm_config()["cloud"]["api_key"] == ""


def test_timeout_and_retry_boundaries(monkeypatch, caplog):
    def delayed():
        time.sleep(0.15)
        return normal_reply()

    with serve(delayed) as (base, received):
        with pytest.raises(TimeoutError, match="^Provider request timed out$"):
            providers.discover_provider_models(base, "only-fixture", timeout=0.05)
        assert len(received) == 1

    with serve(lambda: (503, None, b"private-upstream-marker")) as (base, received):
        monkeypatch.setattr(providers, "load_llm_config", lambda: config(base))
        monkeypatch.setattr("seraj_llm_service.time.sleep", lambda _: None)
        assert SerajLLMService()._call_llm("fixture-model", [{"role": "user", "content": "Synthetic"}]) is None
        assert len(received) == 2
        assert "private-upstream-marker" not in caplog.text

