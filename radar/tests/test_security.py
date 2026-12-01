"""Tests for security boundary: frozen startup policy, DNS rebinding Host validation, auth/CSRF,
scoped tokens, HMAC nonces, master-key atomicity/corruption fail-closed, process lock, log redaction, SSRF guard.
"""
from __future__ import annotations

import concurrent.futures
import logging

import pytest
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

from paperscroll import bridge, config, db, figures, main, security
from tests.mock_academate import MockAcadeMateServer


def test_startup_security_invariants(isolated_env):
    cfg = config.load()
    security.validate_startup_security(cfg)

    bad_host = {**cfg, "host": "0.0.0.0"}
    with pytest.raises(security.SecurityConfigError):
        security.validate_startup_security(bad_host)

    bad_proxy = {**cfg, "trust_proxy": True}
    with pytest.raises(security.SecurityConfigError):
        security.validate_startup_security(bad_proxy)

    bad_auth = {**cfg, "auth": {**cfg["auth"], "mode": "authenticated", "password_hash": ""}}
    with pytest.raises(security.SecurityConfigError):
        security.validate_startup_security(bad_auth)

    bad_mode = {**cfg, "auth": {**cfg["auth"], "mode": "bogus_mode"}}
    with pytest.raises(security.SecurityConfigError):
        security.validate_startup_security(bad_mode)

    good_auth = {
        **cfg,
        "host": "0.0.0.0",
        "trust_proxy": True,
        "auth": {**cfg["auth"], "mode": "authenticated", "password_hash": security.hash_password("strongpass123")},
    }
    pol = security.validate_startup_security(good_auth)
    assert pol.mode == "authenticated"


def test_frozen_auth_policy_survives_live_config_corruption_and_dns_rebinding_blocked(isolated_env):
    # 1) trusted_loopback MUST reject foreign Host headers even with matching Origin & Sec-Fetch-Site (DNS rebinding!).
    loop_app = main.create_app(enable_background=False)
    with TestClient(loop_app) as client:
        r_rebind = client.post(
            "/api/reset_seen",
            headers={
                "Host": "attacker.example:8765",
                "Origin": "http://attacker.example:8765",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        assert r_rebind.status_code == 403
        assert r_rebind.json()["error"] == "HOST_NOT_ALLOWED"

    # 2) Frozen authenticated policy MUST NEVER downgrade if config.json is corrupted or edited to invalid mode at runtime!
    cfg = config.load()
    cfg["auth"]["mode"] = "authenticated"
    cfg["auth"]["password_hash"] = security.hash_password("super-secret-pass")
    cfg["allowed_origins"] = ["http://testserver"]
    config.save(cfg)

    app = main.create_app(enable_background=False)
    with TestClient(app) as client:
        assert client.get("/api/profile").status_code == 401
        # Corrupt config.json on disk AFTER startup!
        config.config_path().write_text("{corrupt json", encoding="utf-8")
        # Config reload now raises ConfigError instead of silently falling back to trusted_loopback!
        with pytest.raises(config.ConfigError):
            config.load()
        # Running listener STILL enforces frozen authenticated policy -> 401!
        assert client.get("/api/profile").status_code == 401


def test_master_key_atomic_and_corruption_fail_closed_and_redaction(isolated_env):
    # Concurrent first-time master key creation produces ONE identical key.
    security.reset_master_key_cache()
    if config.master_key_path().exists():
        config.master_key_path().unlink()
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        keys = list(pool.map(lambda _: security.ensure_master_key(), range(6)))
    assert len(set(keys)) == 1

    ct = security.encrypt_secret("top-secret-token", aad="scope-a")
    assert ct.startswith("enc:v1:")
    assert "top-secret" not in ct
    assert security.decrypt_secret(ct, aad="scope-a") == "top-secret-token"
    with pytest.raises(InvalidTag):
        security.decrypt_secret(ct, aad="wrong-aad")

    # Corrupted master key file MUST fail explicitly instead of silently overwriting!
    config.master_key_path().write_text("short-corrupt-key", encoding="utf-8")
    security.reset_master_key_cache()
    with pytest.raises(security.SecurityConfigError):
        security.ensure_master_key()

    # Log redaction covers ap2a_/ap2r_, webhook paths, AND formatted exception tracebacks!
    fmt = security.RedactingFormatter("%(message)s")
    ap2a = "ap2a_" + "A" * 43
    ap2r = "ap2r_" + "R" * 43
    hook = "https://open.feishu.cn/open-apis/bot/v2/hook/secret-hook-999999"
    try:
        raise RuntimeError(f"leaked {ap2a} and {ap2r} via {hook}")
    except RuntimeError:
        import sys

        rec = logging.LogRecord("test", logging.ERROR, __file__, 1, "boom %s", (ap2a,), sys.exc_info())
        rendered = fmt.format(rec)
    assert ap2a not in rendered
    assert ap2r not in rendered
    assert "secret-hook-999999" not in rendered


def test_auth_csrf_cors_scoped_tokens_and_hhmm_validation(isolated_env):
    cfg = config.load()
    cfg["auth"]["mode"] = "authenticated"
    cfg["auth"]["password_hash"] = security.hash_password("super-secret-pass")
    cfg["allowed_origins"] = ["http://testserver"]
    config.save(cfg)

    app = main.create_app(enable_background=False)
    with TestClient(app) as client:
        assert client.get("/api/profile").status_code == 401
        assert client.get("/api/digest/feed.atom").status_code == 401
        assert client.get("/api/auth/status").json() == {"mode": "authenticated", "authenticated": False}
        assert client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401

        r = client.post("/api/auth/login", json={"password": "super-secret-pass"})
        assert r.status_code == 200
        assert client.get("/api/profile").status_code == 200

        # Invalid HH:MM (24:00) MUST be rejected with 400!
        assert client.put("/api/config", json={"dnd_start": "24:00"}).status_code == 400
        assert client.put("/api/config", json={"dnd_start": "23:15"}).status_code == 200

        # Cross-origin CSRF blocked on state-changing routes
        r_csrf = client.post(
            "/api/reset_seen",
            headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        )
        assert r_csrf.status_code == 403

        tok_resp = client.post("/api/auth/tokens", json={"label": "NetNewsWire", "scope": "feed:read"})
        assert tok_resp.status_code == 201
        tok_id = tok_resp.json()["token_id"]
        raw_tok = tok_resp.json()["token"]

        with TestClient(app) as anon:
            assert anon.get(f"/api/digest/feed.atom?token={raw_tok}").status_code == 200
            assert anon.get("/api/digest/inbox", headers={"Authorization": f"Bearer {raw_tok}"}).status_code == 401
            assert anon.get("/api/profile", headers={"Authorization": f"Bearer {raw_tok}"}).status_code == 401

        assert client.delete(f"/api/auth/tokens/{tok_id}").status_code == 204
        with TestClient(app) as anon:
            assert anon.get(f"/api/digest/feed.atom?token={raw_tok}").status_code == 401


def test_single_use_hmac_action_capability(isolated_env):
    mock = MockAcadeMateServer()
    bridge.set_transport_override(mock.transport())
    bridge.bind(
        username="admin",
        password=mock.password,
        api_origin="https://academate.test:9443",
        web_origin="https://academate.test:8443",
    )
    ident = bridge.bound_identity()
    assert ident is not None

    app = main.create_app(enable_background=False)
    cap = security.sign_action_capability(bound_identity=ident, op="import", arxiv_id="2611.99999", version="v1")

    with TestClient(app) as client:
        bad = {**cap, "sig": "0" * 64}
        assert client.post("/api/actions/import", json=bad).status_code == 401

        ok = client.post("/api/actions/import", json=cap)
        assert ok.status_code == 200
        assert ok.json()["arxiv_id"] == "2611.99999"

        replay = client.post("/api/actions/import", json=cap)
        assert replay.status_code == 409


def test_figures_ssrf_guard_and_wal_backup_and_process_lock(isolated_env, tmp_path):
    assert figures._is_safe_arxiv_url("https://arxiv.org/html/2611.00001/x1.png") is True
    assert figures._is_safe_arxiv_url("https://export.arxiv.org/pdf/2611.00001") is True
    assert figures._is_safe_arxiv_url("http://127.0.0.1:9443/internal") is False
    assert figures._is_safe_arxiv_url("https://evil.example/img.png") is False
    assert figures._is_safe_arxiv_url("file:///etc/passwd") is False

    db.kv_set("backup_marker", "ok-42")
    dst = db.backup_to(tmp_path / "snap.db")
    import sqlite3

    con = sqlite3.connect(dst)
    try:
        val = con.execute("SELECT v FROM kv WHERE k='backup_marker'").fetchone()[0]
    finally:
        con.close()
    assert val == "ok-42"

    assert security.acquire_process_lock() is True
    assert security.acquire_process_lock() is False  # idempotent within same process
    security.release_process_lock()
