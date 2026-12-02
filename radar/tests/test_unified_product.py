"""Unified product contracts through the real BFF, auth middleware and v2 transport."""
from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from paperscroll import arxiv, bridge, config, db, jobs, main, notify, security
from tests.mock_academate import MockAcadeMateServer


@pytest.fixture()
def mock_engine(isolated_env):
    mock = MockAcadeMateServer()
    bridge.set_transport_override(mock.transport())
    return mock


def _bind(mock):
    bridge.bind(username="admin", password=mock.password, api_origin="https://am.test:9443")


def _paper(mock, aid="2611.10001", *, version="v1", title="Sparse Attention", library="lib-default"):
    arxiv.upsert_paper_record({
        "id": aid, "title": title, "version": int(version[1:]), "abstract": "An attention method.",
        "authors": ["Alice Chen"], "published": db.now_iso(), "categories": ["cs.AI"],
    })
    with db.writer() as con:
        con.execute("UPDATE papers SET fig_state=1 WHERE id=?", (aid,))
    pid, iid = mock.add_paper(aid, version=version, title=title, library_id=library)
    bridge._upsert_paper_link(identity=bridge.bound_identity(), item=mock.items[iid],
                              source_origin="academate_manual", library_id=library)
    return pid, iid


def _anchor(pid, aid, kind="highlight", identity=None, active=1):
    with db.writer() as con:
        con.execute(
            "INSERT INTO taste_anchors(id,bound_identity,kind,arxiv_id,academate_paper_id,text,active,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (f"{identity or 'self'}:{kind}:{pid}:{active}", identity or bridge.bound_identity(), kind, aid, pid,
             "Private anchor", active, db.now_iso()),
        )


def _authenticated():
    cfg = config.load()
    cfg["auth"].update(mode="authenticated", password_hash=security.hash_password("test-password"))
    config.save(cfg)


def test_briefing_enrichment_filters_and_private_boundary(mock_engine):
    _bind(mock_engine)
    pid, _ = _paper(mock_engine)
    now = db.now_iso()
    with db.writer() as con:
        con.execute("INSERT INTO interactions(id,liked,saved,comment) VALUES(?,1,1,?)", ("2611.10001", "PRIVATE-NOTE"))
        for date, reason in (("2026-11-01", "old judgment"), (now, "PRIVATE-JUDGE")):
            con.execute("INSERT INTO llm_judgments VALUES(?,1,'openai_compatible','model',?, 'taste',9.2,?, ?,?)",
                        ("2611.10001", date, reason, '["attention"]', date))
    seq = notify.enqueue_digest(dedup_key="S:one", tier="S", reason_kind="match", arxiv_id="2611.10001",
                                title="Paper one", public_summary="Public", private_context="PRIVATE-CONTEXT", action_url="/p/2611.10001")
    notify.enqueue_digest(dedup_key="A:two", tier="A", reason_kind="daily", arxiv_id="2611.10002",
                          title="Paper two", public_summary="Public")
    system = notify.enqueue_digest(dedup_key="SYSTEM:one", tier="SYSTEM", reason_kind="health",
                                   title="Health", public_summary="Engine health")
    with db.writer() as con:
        for index, status in enumerate(["accepted_by_provider", "failed", "pending", "sending", "suppressed_dnd"]):
            con.execute("INSERT INTO delivery_receipts(digest_seq,endpoint_id,status) VALUES(?,?,?)", (seq, str(index), status))
    with TestClient(main.create_app(enable_background=False)) as client:
        result = client.get("/api/briefing").json()
        assert result["unread"] == 3 and result["latest_seq"] == system
        assert result["counts_by_tier"] == {"S": 1, "A": 1, "SYSTEM": 1, "unread": 3}
        assert result["schedule"] == {"digest_time": "12:45", "dnd_start": "23:00", "dnd_end": "08:00", "tz": "Asia/Shanghai"}
        items = {it["tier"]: it for it in result["items"]}
        item = items["S"]
        assert item["paper"]["saved"] and item["paper"]["note"] == "PRIVATE-NOTE"
        assert item["reading"]["academate_paper_id"] == pid and item["reading"]["ready"]
        assert item["private_context"] == "PRIVATE-CONTEXT"
        assert item["judge"] == {"score": 9.2, "reason_zh": "PRIVATE-JUDGE", "tags": ["attention"], "model": "model", "created_at": now}
        assert item["action_url"] == "/p/2611.10001"
        assert item["deliveries"] == {"accepted": 1, "failed": 1, "pending": 2, "suppressed_dnd": 1}
        assert items["A"]["reading"] == {"linked": False, "app_reader_url": "/read/2611.10002"}
        assert items["A"]["paper"] is None and items["SYSTEM"]["reading"] is None
        assert len(client.get("/api/briefing?tier=S").json()["items"]) == 1
        assert client.get("/api/briefing?tier=unknown").status_code == 400
        assert len(client.get(f"/api/briefing?after_seq={seq}&limit=1").json()["items"]) == 1
        notify.mark_read(seq)
        assert len(client.get("/api/briefing?unread_only=true").json()["items"]) == 2

    _authenticated()
    token = security.create_api_token("briefing", "digest:read")["token"]
    with TestClient(main.create_app(enable_background=False)) as client:
        assert client.get("/api/briefing").status_code == 401
        response = client.get("/api/briefing", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        for secret in ("PRIVATE-JUDGE", "PRIVATE-CONTEXT", "PRIVATE-NOTE"):
            assert secret not in response.text
        assert all("private_context" not in it and "judge" not in it for it in response.json()["items"])
        client.cookies.set(security.SESSION_COOKIE, security.issue_session_token())
        response = client.get("/api/briefing")
        assert "PRIVATE-CONTEXT" in response.text and "PRIVATE-JUDGE" in response.text


def test_briefing_scopes_links_to_identity_and_deliveries_hide_secrets(mock_engine):
    _bind(mock_engine)
    _paper(mock_engine)
    with db.writer() as con:
        con.execute("UPDATE paper_links SET bound_identity='foreign-identity'")
    endpoint = notify.upsert_endpoint(channel="ntfy", label="Phone", endpoint_config={"server_url": "https://ntfy.test", "topic": "SECRET-TOPIC", "token": "SECRET-TOKEN"})
    seq = notify.enqueue_digest(dedup_key="S:private", tier="S", reason_kind="match", arxiv_id="2611.10001",
                                title="Private boundaries", public_summary="Public")
    with db.writer() as con:
        con.execute("UPDATE delivery_receipts SET status='failed',last_error=? WHERE digest_seq=?",
                    ("https://ntfy.test/SECRET-TOPIC Bearer SECRET-TOKEN", seq))
    with TestClient(main.create_app(enable_background=False)) as client:
        result = client.get("/api/briefing").json()
        assert result["items"][0]["reading"]["linked"] is False
        assert result["items"][0]["paper"]["academate"] is None
        assert result["channels_summary"]["enabled"] == 1
        receipts = client.get("/api/notify/deliveries?limit=1")
        receipt = receipts.json()["items"][0]
        assert receipt["endpoint_id"] == endpoint["endpoint_id"]
        assert receipt["label"] == "Phone" and receipt["channel"] == "ntfy" and receipt["tier"] == "S"
        assert "SECRET" not in receipts.text and "config" not in receipts.text and "last_error" not in receipt


def test_engine_overview_unbound_setup_and_bootstrap_auto_bind_judge(mock_engine):
    cfg = config.load()
    cfg["bridge"]["api_origin"] = "https://am.test:9443"
    config.save(cfg)
    mock_engine.owner_required = True
    mock_engine.setup_state_version = 17
    with TestClient(main.create_app(enable_background=False)) as client:
        overview = client.get("/api/engine/overview").json()
        assert overview["connection"]["reachable"] and overview["connection"]["setup"]["owner_required"]
        assert overview["libraries"] == [] and overview["paper_map_questions"] == []
        assert overview["ai"]["engine_credential"] is None
        response = client.post("/api/engine/bootstrap", json={
            "bootstrap_token": mock_engine.bootstrap_token, "password": "new-owner-password",
            "llm_credential": {"provider": "openai", "api_base": "https://llm.test/v1", "model": "model-a", "api_key": "bootstrap-private-key"},
        })
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["connection"]["bound"] and result["connection"]["reachable"]
        assert result["default_library_id"] == "lib-default" and result["selected_library_ids"] == ["lib-default"]
        assert result["ai"]["judge"]["has_api_key"] and result["ai"]["judge"]["model"] == "model-a"
        assert result["ai"]["engine_credential"]["credential"]["provider"] == "openai"
        assert mock_engine.installation_mode == "SINGLE_USER"
        assert mock_engine.setup_state_version == 18
        assert "bootstrap-private-key" not in response.text and "api_key_enc" not in response.text
    calls = [c for c in mock_engine.detailed_calls if c["path"].startswith("/api/v2/setup/") or c["path"] == "/api/v2/auth/sessions"]
    assert calls and all(c["authorization"] is None for c in calls)
    stored = config.config_path().read_text()
    assert "new-owner-password" not in stored and "bootstrap-private-key" not in stored and mock_engine.bootstrap_token not in stored
    assert security.decrypt_secret(config.load()["llm_judge"]["api_key_enc"], aad="llm_judge_key") == "bootstrap-private-key"


def test_engine_overview_offline_and_bootstrap_failure_preserve_config(mock_engine):
    cfg = config.load()
    cfg["bridge"]["api_origin"] = "https://am.test:9443"
    config.save(cfg)
    original = config.config_path().read_text()
    mock_engine.owner_required = True
    with TestClient(main.create_app(enable_background=False)) as client:
        response = client.post("/api/engine/bootstrap", json={"api_origin": "https://candidate.test", "bootstrap_token": "WRONG-SECRET", "password": "PRIVATE-PASSWORD"})
        assert response.status_code == 401 and "SECRET" not in response.text and "PASSWORD" not in response.text
        assert config.config_path().read_text() == original and not bridge.status()["bound"]
        def offline(req):
            raise httpx.ConnectError("unreachable", request=req)
        bridge.set_transport_override(httpx.MockTransport(offline))
        result = client.get("/api/engine/overview").json()
        assert result["connection"]["reachable"] is False and result["connection"]["setup"] is None


def test_unified_ai_sync_preserves_keys_and_overrides(mock_engine):
    _bind(mock_engine)
    with TestClient(main.create_app(enable_background=False)) as client:
        result = client.put("/api/engine/ai", json={
            "provider": "openai", "api_base": "https://llm.test/v1", "model": "shared", "api_key": "SHARED-SECRET",
            "judge_model": "judge-only", "judge_enabled": True, "judge_manifesto": "Research taste",
            "judge_max_candidates": 12, "judge_max_daily_calls": 18, "judge_allow_private_notes": True,
            "judge_trusted_local_hosts": [" LOCALHOST "], "automatic_translation_enabled": True,
            "automatic_ai_repair_enabled": False, "translation_system_prompt": "Translate the following paper carefully. " * 3,
        })
        assert result.status_code == 200, result.text
        body = result.json()
        assert body["ai"]["judge"]["model"] == "judge-only"
        assert body["ai"]["judge"]["enabled"] and body["ai"]["judge"]["trusted_local_hosts"] == ["localhost"]
        assert body["ai"]["engine_settings"]["automatic_translation_enabled"] is True
        assert body["ai"]["engine_settings"]["automatic_ai_repair_enabled"] is False
        assert body["ai"]["engine_credential"]["credential"]["model"] == "shared"
        assert "SHARED-SECRET" not in result.text and "api_key_enc" not in result.text
        enc = config.load()["llm_judge"]["api_key_enc"]
        assert security.decrypt_secret(enc, aad="llm_judge_key") == "SHARED-SECRET"
        writes = mock_engine.calls.count(("PUT", "/api/v2/credentials/default"))
        assert client.put("/api/engine/ai", json={"api_key": "", "model": "changed"}).status_code == 200
        assert config.load()["llm_judge"]["api_key_enc"] == enc
        assert mock_engine.calls.count(("PUT", "/api/v2/credentials/default")) == writes
        assert client.put("/api/engine/ai", json={"sync_to_engine": False, "judge_api_key": "JUDGE-SECRET"}).status_code == 200
        assert security.decrypt_secret(config.load()["llm_judge"]["api_key_enc"], aad="llm_judge_key") == "JUDGE-SECRET"
        judge_before = config.load()["llm_judge"]
        assert client.put("/api/engine/ai", json={"sync_to_judge": False, "automatic_translation_enabled": False}).status_code == 200
        assert config.load()["llm_judge"] == judge_before


def test_ai_remote_failure_does_not_commit_local_config_or_echo_secret(mock_engine):
    _bind(mock_engine)
    before = config.load()["llm_judge"]
    def reject(req):
        if req.method == "PUT" and req.url.path == "/api/v2/credentials/default":
            return httpx.Response(503, json={"detail": "REMOTE-ECHO-SECRET"})
        return mock_engine.handle(req)
    bridge.set_transport_override(httpx.MockTransport(reject))
    with TestClient(main.create_app(enable_background=False)) as client:
        response = client.put("/api/engine/ai", json={"provider": "openai", "api_key": "REMOTE-ECHO-SECRET", "judge_enabled": True})
        assert response.status_code == 503 and "REMOTE-ECHO-SECRET" not in response.text
        assert config.load()["llm_judge"] == before
        response = client.put("/api/engine/ai", json={"judge_max_candidates": 999, "api_key": "VALIDATION-SECRET"})
        assert response.status_code == 422 and "VALIDATION-SECRET" not in response.text


def test_engine_settings_questions_and_library_crud(mock_engine):
    _bind(mock_engine)
    with TestClient(main.create_app(enable_background=False)) as client:
        prompt = client.post("/api/engine/translation-prompt/reset")
        assert prompt.json() == {"system_prompt": mock_engine.default_translation_prompt}
        response = client.post("/api/engine/paper-map-questions", json={"text": "What is the key assumption?"})
        assert response.status_code == 201
        question = response.json()["questions"][0]
        assert question["user_defined"] is True
        assert client.get("/api/engine/overview").json()["paper_map_questions"] == [question]
        assert client.delete(f'/api/engine/paper-map-questions/{question["key"]}').json() == {"questions": []}
        assert client.delete(f'/api/engine/paper-map-questions/{question["key"]}').status_code == 404
        assert client.post("/api/engine/paper-map-questions", json={"text": "tiny"}).status_code == 422
        response = client.post("/api/engine/libraries", json={"name": "New library"})
        assert response.status_code == 201 and response.headers["etag"] == '"1"'
        lib = response.json()
        renamed = client.patch(f'/api/engine/libraries/{lib["id"]}', json={"name": "Renamed", "revision": 1})
        assert renamed.status_code == 200 and renamed.json()["name"] == "Renamed" and renamed.headers["etag"] == '"2"'
        assert client.patch(f'/api/engine/libraries/{lib["id"]}', json={"name": "Stale", "revision": 1}).status_code == 409
        assert mock_engine.libraries[lib["id"]]["name"] == "Renamed"
        listing = client.get("/api/engine/libraries").json()
        assert listing["default_library_id"] == "lib-default" and len(listing["items"]) == 2
        patch_call = next(c for c in mock_engine.detailed_calls if c["method"] == "PATCH")
        assert patch_call["if_match"] == '"1"'


def test_library_item_delete_preserves_other_membership_then_purges_taste(mock_engine):
    _bind(mock_engine)
    pid, iid = _paper(mock_engine)
    _anchor(pid, "2611.10001")
    mock_engine.add_library("extra")
    mock_engine.lib_entries["extra"].append(iid)
    with db.writer() as con:
        con.execute("INSERT INTO paper_link_libraries VALUES(?,?,?)", (bridge.bound_identity(), iid, "extra"))
    with TestClient(main.create_app(enable_background=False)) as client:
        assert client.delete(f"/api/engine/libraries/extra/items/{iid}").status_code == 204
        assert client.get("/api/reader/desk").json()["taste_summary"]["linked_papers"] == 1
        assert client.delete(f"/api/engine/libraries/lib-default/items/{iid}").status_code == 204
        summary = client.get("/api/reader/desk").json()["taste_summary"]
        assert summary["linked_papers"] == 0 and summary["synced_anchors"] == 0
    assert not mock_engine.lib_entries["extra"] and not mock_engine.lib_entries["lib-default"]
    calls = [c for c in mock_engine.detailed_calls if c["method"] == "DELETE"]
    assert all(c["path"] == f"/api/v2/library-items/{iid}" and c["if_match"] == '"1"' for c in calls)


def test_auto_bind_once_password_not_persisted_and_reauth_not_retried(mock_engine, monkeypatch, caplog):
    monkeypatch.setenv("ACADEMATE_API_ORIGIN", "https://am.test:9443")
    monkeypatch.setenv("ACADEMATE_AUTO_PASSWORD", mock_engine.password)
    assert bridge.maybe_auto_bind_from_env() is True
    assert bridge.maybe_auto_bind_from_env() is False
    assert mock_engine.calls.count(("POST", "/api/v2/auth/sessions")) == 1
    assert mock_engine.password not in config.config_path().read_text()
    state = bridge._load_session()
    state["reauth_required"] = True
    bridge._save_session(state)
    assert bridge.maybe_auto_bind_from_env() is False
    assert mock_engine.calls.count(("POST", "/api/v2/auth/sessions")) == 1
    bridge._save_session(None)
    monkeypatch.setenv("ACADEMATE_AUTO_PASSWORD", "DO-NOT-LOG")
    assert bridge.maybe_auto_bind_from_env() is False
    assert "Startup engine binding failed" in caplog.text and "DO-NOT-LOG" not in caplog.text


def test_startup_auto_bind_runs_only_with_background(mock_engine, monkeypatch):
    monkeypatch.setenv("ACADEMATE_API_ORIGIN", "https://am.test:9443")
    monkeypatch.setenv("ACADEMATE_AUTO_PASSWORD", mock_engine.password)
    monkeypatch.setattr(jobs, "start", lambda **kwargs: None)
    with TestClient(main.create_app(enable_background=False)):
        assert not bridge.status()["bound"]
    with TestClient(main.create_app(enable_background=True)):
        assert bridge.status()["bound"]


def test_reader_desk_filters_summaries_document_editions_versions_upgrade(mock_engine):
    _bind(mock_engine)
    pid, iid = _paper(mock_engine)
    old, _ = _paper(mock_engine, version="v2")
    other, _ = _paper(mock_engine, "2611.10002", title="Robotic control")
    mock_engine.add_library("extra", "Robotics")
    with db.writer() as con:
        con.execute("INSERT INTO paper_link_libraries VALUES(?,?,?)", (bridge.bound_identity(), iid, "extra"))
        con.execute("UPDATE paper_links SET progress=.4,progress_observed=1 WHERE academate_paper_id=?", (pid,))
    for kind in ("highlight", "comment", "ai_question"):
        _anchor(pid, "2611.10001", kind)
    _anchor(pid, "2611.10001", identity="foreign")
    _anchor(pid, "2611.10001", active=0)
    notify.enqueue_digest(dedup_key="reader:one", tier="A", reason_kind="daily", title="Daily", public_summary="Summary")
    mock_engine.latest_arxiv_versions["2611.10001"] = "v3"
    with TestClient(main.create_app(enable_background=False)) as client:
        desk = client.get("/api/reader/desk").json()
        assert desk["taste_summary"] == {"linked_papers": 3, "ready_papers": 3, "synced_anchors": 3, "unread_briefings": 1}
        assert len(desk["libraries"]) == 2
        assert len(client.get("/api/reader/desk?q=ATTENTION").json()["items"]) == 2
        assert len(client.get("/api/reader/desk?q=ALICE").json()["items"]) == 3
        assert client.get("/api/reader/desk?q=2611.10002").json()["items"][0]["academate_paper_id"] == other
        filtered = client.get("/api/reader/desk?library_id=extra").json()
        assert len(filtered["items"]) == 1 and filtered["items"][0]["library_ids"] == ["extra", "lib-default"]
        assert client.get("/api/reader/desk?q=no-match").json()["items"] == []
        doc = client.get(f"/api/reader/doc/{pid}").json()
        assert doc["taste_impact"] == {"anchor_count": 3, "highlight_count": 1, "comment_count": 1, "qa_count": 1,
                                       "progress_observed": True, "progress": .4}
        assert doc["library_ids"] == ["extra", "lib-default"]
        assert [d["academate_paper_id"] for d in doc["editions"]] == [old, pid]
        assert doc["editions"][1]["is_current"] and not doc["editions"][0]["is_current"]
        # Make extra a genuine upstream membership as well before checking its editions.
        mock_engine.lib_entries["extra"].append(iid)
        versions = client.get(f"/api/reader/papers/{pid}/versions?check=true")
        assert versions.status_code == 200
        assert versions.json()["current_version"] == "v1" and versions.json()["has_update"]
        call = next(c for c in reversed(mock_engine.detailed_calls) if c["path"].endswith("arxiv-versions"))
        assert call["query"]["check"] == ["true"] and "/libraries/extra/" in call["path"]
        response = client.post(f"/api/reader/papers/{pid}/upgrade", json={"version": "v3", "force": False})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["source_paper_id"] == pid and result["target_paper_id"] == "p-2611.10001-v3"
        assert result["app_reader_url"] == "/read/p-2611.10001-v3"
        assert client.post(f"/api/reader/papers/{pid}/upgrade", json={"version": "../v0"}).status_code == 422
        assert client.get("/api/reader/papers/not-linked/versions").status_code == 404
        shell = client.get("/briefing")
        assert shell.status_code == 200 and "text/html" in shell.headers["content-type"]


NEW_ROUTES = [
    ("GET", "/api/briefing"), ("GET", "/api/notify/deliveries"), ("GET", "/api/engine/overview"),
    ("POST", "/api/engine/bootstrap"), ("PUT", "/api/engine/ai"),
    ("POST", "/api/engine/translation-prompt/reset"), ("POST", "/api/engine/paper-map-questions"),
    ("DELETE", "/api/engine/paper-map-questions/question"), ("GET", "/api/engine/libraries"),
    ("POST", "/api/engine/libraries"), ("PATCH", "/api/engine/libraries/library"),
    ("DELETE", "/api/engine/libraries/library/items/item"), ("GET", "/api/reader/desk"),
    ("GET", "/api/reader/doc/paper"), ("GET", "/api/reader/papers/paper/versions"),
    ("POST", "/api/reader/papers/paper/upgrade"),
]


@pytest.mark.parametrize("method,path", NEW_ROUTES)
def test_unified_routes_require_auth_and_mutations_require_csrf(isolated_env, method, path):
    _authenticated()
    with TestClient(main.create_app(enable_background=False)) as client:
        assert client.request(method, path).status_code == 401
        token = security.create_api_token("feed-only", "feed:read")["token"]
        assert client.request(method, path, headers={"Authorization": f"Bearer {token}"}).status_code == 401
        if method != "GET":
            client.cookies.set(security.SESSION_COOKIE, security.issue_session_token())
            assert client.request(method, path, json={}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403


@pytest.mark.parametrize("method,path,body", [
    ("DELETE", "/api/engine/paper-map-questions/bad%3Fkey", None),
    ("PATCH", "/api/engine/libraries/bad%3Fid", {"name": "New", "revision": 1}),
    ("DELETE", "/api/engine/libraries/library/items/bad%3Fid", None),
    ("DELETE", "/api/engine/libraries/bad%3Fid/items/item", None),
    ("GET", "/api/reader/desk?library_id=../escape", None),
    ("GET", "/api/reader/papers/bad%3Fid/versions", None),
    ("POST", "/api/reader/papers/bad%3Fid/upgrade", {"version": "v2"}),
])
def test_identifiers_rejected_before_remote_requests(mock_engine, method, path, body):
    _bind(mock_engine)
    count = len(mock_engine.calls)
    with TestClient(main.create_app(enable_background=False)) as client:
        assert client.request(method, path, json=body).status_code == 400
    assert len(mock_engine.calls) == count


@pytest.mark.parametrize("path,body,secret", [
    ("/api/engine/bootstrap", {"password": "MISSING-TOKEN-SECRET"}, "MISSING-TOKEN-SECRET"),
    ("/api/engine/ai", {"api_key": {"invalid_type": "API-KEY-SECRET"}}, "API-KEY-SECRET"),
])
def test_engine_validation_does_not_echo_credentials(isolated_env, path, body, secret):
    with TestClient(main.create_app(enable_background=False)) as client:
        response = client.request("PUT" if path.endswith("ai") else "POST", path, json=body)
        assert response.status_code == 422 and secret not in response.text
        assert all("input" not in e for e in response.json()["detail"])


def test_reader_preview_fallback_versions_and_library_failure(mock_engine):
    _bind(mock_engine)
    pid, iid = _paper(mock_engine)
    with db.writer() as con:
        con.execute("DELETE FROM paper_link_libraries")
    with TestClient(main.create_app(enable_background=False)) as client:
        response = client.get(f"/api/reader/papers/{pid}/versions")
        assert response.status_code == 200
        assert response.json()["has_update"] is False and response.json()["current_version"] == "v1"
        call = mock_engine.detailed_calls[-1]
        assert "/libraries/lib-default/" in call["path"] and call["query"]["check"] == ["false"]
        with db.writer() as con:
            con.execute("INSERT INTO paper_link_libraries VALUES(?,?,?)", (bridge.bound_identity(), iid, "lib-default"))
        def conflict(req):
            if req.method == "DELETE":
                return httpx.Response(409, json={"code": "REVISION_CONFLICT"})
            return mock_engine.handle(req)
        bridge.set_transport_override(httpx.MockTransport(conflict))
        assert client.delete(f"/api/engine/libraries/lib-default/items/{iid}").status_code == 409
        desk = client.get("/api/reader/desk").json()
        assert desk["items"][0]["library_ids"] == ["lib-default"]
        assert desk["taste_summary"]["linked_papers"] == 1
        bridge._save_session(None)
        preview = client.get("/api/reader/doc/2611.10001").json()
        assert preview["mode"] == "local_preview" and preview["editions"] == [] and preview["library_ids"] == []
        assert preview["taste_impact"] == {"anchor_count": 0, "highlight_count": 0, "comment_count": 0, "qa_count": 0,
                                           "progress_observed": False, "progress": None}
        desk = client.get("/api/reader/desk").json()
        assert desk["libraries"] == [] and desk["taste_summary"]["linked_papers"] == 0


def test_auto_bind_configured_origin_and_missing_env(mock_engine, monkeypatch):
    assert bridge.maybe_auto_bind_from_env() is False
    monkeypatch.setenv("ACADEMATE_AUTO_PASSWORD", mock_engine.password)
    assert bridge.maybe_auto_bind_from_env() is False
    cfg = config.load()
    cfg["bridge"]["api_origin"] = "https://am.test:9443"
    config.save(cfg)
    assert bridge.maybe_auto_bind_from_env() is True


def test_ai_later_setting_failure_leaves_local_judge_unchanged(mock_engine):
    _bind(mock_engine)
    original = config.load()["llm_judge"]
    def fail_setting(req):
        if req.method == "PUT" and req.url.path.endswith("automatic-ai-repair"):
            return httpx.Response(503, json={"detail": "unavailable"})
        return mock_engine.handle(req)
    bridge.set_transport_override(httpx.MockTransport(fail_setting))
    with TestClient(main.create_app(enable_background=False)) as client:
        response = client.put("/api/engine/ai", json={
            "provider": "openai", "api_key": "new-key", "automatic_ai_repair_enabled": False,
            "judge_enabled": True,
        })
        assert response.status_code == 503
        assert config.load()["llm_judge"] == original
