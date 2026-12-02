"""AI settings and live probes through the normal authenticated BFF boundary."""
from __future__ import annotations

import json
import socket

import httpx
import pytest
from fastapi.testclient import TestClient

from paperscroll import bridge, config, engine, main, security
from tests.mock_academate import MockAcadeMateServer


@pytest.fixture()
def bound_engine(isolated_env):
    mock = MockAcadeMateServer()
    bridge.set_transport_override(mock.transport())
    bridge.bind(username="admin", password=mock.password, api_origin="https://am.test:9443")
    return mock


def test_supported_provider_aliases_rejected_before_saving(bound_engine):
    with TestClient(main.create_app(enable_background=False)) as client:
        before = config.load()
        rejected = client.put("/api/engine/ai", json={"provider": "anthropic", "api_key": "SECRET", "model": "test"})
        assert rejected.status_code == 422 and "UNSUPPORTED_ENGINE_PROVIDER" in rejected.text
        assert "SECRET" not in rejected.text and config.load() == before
        for alias in (" Custom ", "openrouter"):
            response = client.put("/api/engine/ai", json={"provider": alias, "api_key": "SECRET",
                                                         "api_base": "https://gateway.test/v1", "model": "test"})
            assert response.status_code == 200
            assert bound_engine.credential["provider"] == "openai_compatible"
            assert config.load()["llm_judge"]["provider"] == "openai_compatible"
        assert client.put("/api/engine/ai", json={"provider": "anthropic", "sync_to_engine": False,
                                                 "sync_to_judge": False}).status_code == 200


def test_saved_inactive_provider_warning(bound_engine):
    bound_engine._write_credential({"provider": "openai", "api_base": "https://gateway.test/v1", "model": "test", "api_key": "SECRET"})
    def handle(req):
        if req.url.path == "/api/v2/settings/status":
            return httpx.Response(200, json={"llm_configured": False})
        return bound_engine.handle(req)
    bridge.set_transport_override(httpx.MockTransport(handle))
    with TestClient(main.create_app(enable_background=False)) as client:
        ai = client.get("/api/engine/overview").json()["ai"]
        assert ai["supported_providers"] == ["openai_compatible", "openai", "deepseek", "glm"]
        assert "docker compose up -d --build" in ai["engine_status_warning"]
        bound_engine.credential["configured"] = False
        assert client.get("/api/engine/overview").json()["ai"]["engine_status_warning"] is None


def test_probe_saved_encrypted_key_and_explicit_overrides(bound_engine, monkeypatch):
    calls = []
    def probe(api_base, model, key, trusted):
        calls.append((api_base, model, key, trusted))
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})
    monkeypatch.setattr(engine, "_probe_ai", probe)
    with TestClient(main.create_app(enable_background=False)) as client:
        saved = client.put("/api/engine/ai", json={"provider": "openai", "api_key": "SAVED-SECRET",
                                                  "model": "saved-model", "api_base": "https://gateway.test/v1"})
        assert saved.status_code == 200
        body = client.post("/api/engine/ai/test").json()
        assert body["ok"] and body["engine_llm_configured"] and body["engine_provider"] == "openai"
        assert body["model"] == "saved-model" and body["api_base"] == "https://gateway.test/v1"
        assert isinstance(body["latency_ms"], int) and "SECRET" not in json.dumps(body)
        assert calls == [("https://gateway.test/v1", "saved-model", "SAVED-SECRET", [])]
        response = client.post("/api/engine/ai/test", json={"provider": "openai", "api_base": "", "model": "override", "api_key": "OVERRIDE-SECRET"})
        assert response.json()["ok"] and "SECRET" not in response.text
        assert calls[-1] == ("https://api.openai.com/v1", "override", "OVERRIDE-SECRET", [])
        assert config.load()["llm_judge"]["model"] == "saved-model"


def test_probe_engine_metadata_fallback_and_missing_key(bound_engine, monkeypatch):
    bound_engine._write_credential({"provider": "openai", "api_base": "", "model": "engine-model", "api_key": "ENGINE-SECRET"})
    calls = []
    monkeypatch.setattr(engine, "_probe_ai", lambda *args: calls.append(args) or httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]}))
    with TestClient(main.create_app(enable_background=False)) as client:
        response = client.post("/api/engine/ai/test", json={})
        assert not response.json()["ok"] and calls == []
        response = client.post("/api/engine/ai/test", json={"api_key": "SUPPLIED-SECRET"})
        assert response.json()["ok"]
        assert calls[-1][:3] == ("https://api.openai.com/v1", "engine-model", "SUPPLIED-SECRET")


@pytest.mark.parametrize("failure,detail", [("timeout", "超时"), ("network", "无法连接"), ("http", "HTTP 401"),
                                           ("invalid", "有效"), ("empty", "空回复"), ("redirect", "HTTP 307")])
def test_probe_failures_never_echo_secrets(isolated_env, monkeypatch, failure, detail):
    def probe(*args):
        if failure == "timeout":
            raise httpx.ReadTimeout("ECHO-SECRET")
        if failure == "network":
            raise httpx.ConnectError("ECHO-SECRET")
        if failure == "http":
            return httpx.Response(401, text="ECHO-SECRET")
        if failure == "redirect":
            return httpx.Response(307, headers={"Location": "https://evil.test/ECHO-SECRET"})
        if failure == "empty":
            return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})
        return httpx.Response(200, text="ECHO-SECRET")
    monkeypatch.setattr(engine, "_probe_ai", probe)
    with TestClient(main.create_app(enable_background=False)) as client:
        response = client.post("/api/engine/ai/test", json={"provider": "openai", "model": "tiny", "api_key": "ECHO-SECRET"})
        assert response.status_code == 200 and not response.json()["ok"]
        assert detail in response.json()["detail"] and "ECHO-SECRET" not in response.text


@pytest.mark.parametrize("url", ["http://remote.test/v1", "file:///etc/passwd", "https://user:SECRET@host.test/v1",
                                 "https://host.test/v1?key=SECRET", "https://host.test/v1#SECRET",
                                 "https://169.254.169.254/v1", "https://10.0.0.1/v1", "https://host.test:99999/v1"])
def test_probe_rejects_unsafe_urls_without_transport(isolated_env, monkeypatch, url):
    monkeypatch.setattr(engine, "_probe_ai", lambda *args: pytest.fail("Unsafe URL reached transport"))
    with TestClient(main.create_app(enable_background=False)) as client:
        response = client.post("/api/engine/ai/test", json={"api_base": url, "model": "tiny", "api_key": "SECRET"})
    assert response.status_code == 422 and "SECRET" not in response.text


def test_probe_transport_timeout_payload_no_redirects_and_dns_check(monkeypatch):
    original = httpx.Client
    calls = []
    def handle(req):
        calls.append(req)
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})
    def make_client(**kwargs):
        assert kwargs == {"timeout": 15.0, "follow_redirects": False, "trust_env": False}
        return original(transport=httpx.MockTransport(handle), **kwargs)
    monkeypatch.setattr(engine.httpx, "Client", make_client)
    monkeypatch.setattr(engine.socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))])
    engine._probe_ai("https://gateway.test/v1/chat/completions", "tiny", "SECRET", [])
    req = calls[0]
    assert str(req.url) == "https://gateway.test/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer SECRET"
    assert json.loads(req.content) == {"model": "tiny", "messages": [{"role": "user", "content": "Reply OK."}], "max_tokens": 8, "stream": False}
    monkeypatch.setattr(engine.socket, "getaddrinfo", lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))])
    with pytest.raises(bridge.BridgeError, match="内部网络"):
        engine._probe_ai("https://gateway.test/v1", "tiny", "SECRET", [])
    for url, trusted in [("http://localhost:8000/v1", []), ("http://llm.local:8080/v1", ["llm.local"])]:
        engine._validate_ai_base(url, trusted)
        engine._probe_ai(url, "tiny", "SECRET", trusted)
    assert len(calls) == 3


def test_probe_requires_session_and_no_config_returns_failure(isolated_env):
    with TestClient(main.create_app(enable_background=False)) as client:
        response = client.post("/api/engine/ai/test")
        assert response.status_code == 200 and not response.json()["ok"]
    cfg = config.load()
    cfg["auth"].update(mode="authenticated", password_hash=security.hash_password("test-password"))
    config.save(cfg)
    with TestClient(main.create_app(enable_background=False)) as client:
        assert client.post("/api/engine/ai/test", json={"api_key": "SECRET"}).status_code == 401
