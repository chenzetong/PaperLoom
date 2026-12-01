"""Tests for Phase 1: AcadeMate native auth, origin pinning, unbind/rebind data isolation,
crash-safe refresh + SYSTEM alert, budget-gated prewarm, crash-safe pending import resume, re-add & migrations.
"""
from __future__ import annotations

import httpx
import pytest

from paperscroll import bridge, config, db, notify
from tests.mock_academate import MockAcadeMateServer


def test_bind_fetches_family_expiry_omits_password_and_failed_rebind_never_leaks_credentials(isolated_env):
    mock_a = MockAcadeMateServer(server_id="srv-A")
    mock_b = MockAcadeMateServer(server_id="srv-B", password="different-password")

    def _route(req: httpx.Request) -> httpx.Response:
        if req.url.host == "am-b.test":
            return mock_b.handle(req)
        return mock_a.handle(req)

    bridge.set_transport_override(httpx.MockTransport(_route))
    st = bridge.bind(
        username="admin",
        password=mock_a.password,
        api_origin="https://am-a.test:9443",
        web_origin="https://am-a.test:8443",
    )
    assert st["bound"] is True
    assert st["family_expires_at"] is not None
    assert st["library_id"] == "lib-default"

    raw_session = db.bridge_get("session_enc")
    assert mock_a.password not in raw_session
    assert mock_a.password not in config.config_path().read_text(encoding="utf-8")

    # Failed rebind to new origin MUST NOT overwrite api_origin or send old tokens to am-b.test!
    with pytest.raises(bridge.BridgeAuthError):
        bridge.bind(username="admin", password="wrong-password", api_origin="https://am-b.test:9443")

    assert config.load()["bridge"]["api_origin"] == "https://am-a.test:9443"
    # Subsequent API call MUST still go ONLY to am-a.test, NEVER leaking old Bearer token to am-b.test!
    assert len(bridge.list_libraries()) == 1
    assert not any(c["authorization"] is not None for c in mock_b.detailed_calls)


def test_crash_safe_refresh_never_replays_and_emits_system_reauth_alert(isolated_env):
    mock = MockAcadeMateServer()
    bridge.set_transport_override(mock.transport())
    bridge.bind(
        username="admin",
        password=mock.password,
        api_origin="https://academate.test:9443",
        web_origin="https://academate.test:8443",
    )

    old_st = bridge._load_session()
    cfg = config.load()
    tok, new_st, _, _ = bridge._valid_access_token(cfg, force_refresh=True)
    assert tok != old_st["access_token"]
    assert new_st["refresh_token"] != old_st["refresh_token"]
    assert new_st["refresh_pending"] is False

    # Simulate timeout AFTER server rotated token: refresh_pending stays True -> next call MUST NOT replay!
    mock.fail_next_refresh_network = True
    with pytest.raises(bridge.BridgeAuthError) as exc1:
        bridge._valid_access_token(cfg, force_refresh=True)
    assert exc1.value.code == "REFRESH_NETWORK_AMBIGUOUS"

    # Centralized reauth transition MUST emit a deduplicated SYSTEM digest alert!
    inbox = notify.list_inbox()
    assert any(it["tier"] == "SYSTEM" and it["reason_kind"] == "reauth_required" for it in inbox["items"])

    refresh_calls_before = sum(1 for _, p in mock.calls if p == "/api/v2/auth/refresh")
    with pytest.raises(bridge.BridgeAuthError):
        bridge._valid_access_token(cfg)
    refresh_calls_after = sum(1 for _, p in mock.calls if p == "/api/v2/auth/refresh")
    assert refresh_calls_after == refresh_calls_before
    assert mock.sessions[new_st["session_id"]]["revoked"] is False


def test_unbind_without_clear_still_requires_rebind_confirm_and_wipes_old_data(isolated_env):
    mock1 = MockAcadeMateServer(server_id="srv-A", user_id="u1", workspace_id="w1")
    bridge.set_transport_override(mock1.transport())
    bridge.bind(username="admin", password=mock1.password, api_origin="https://am.test:9443")
    mock1.add_paper("2611.00001", stage="READING_READY")
    bridge.run_reset_recovery()
    notify.enqueue_digest(
        dedup_key="test:priv", tier="A", reason_kind="daily_top", title="T", public_summary="Pub", private_context="SECRET NOTE"
    )
    assert bridge.status()["linked_papers"] == 1

    # Unbind WITHOUT clearing data: data_owner_identity MUST survive!
    bridge.unbind(clear_data=False)
    assert bridge.status()["bound"] is False
    assert bridge.data_owner_identity() == "srv-A:u1:w1"

    # Now bind to a DIFFERENT identity -> MUST STILL require force_rebind=True!
    mock2 = MockAcadeMateServer(server_id="srv-B", user_id="u2", workspace_id="w2")
    bridge.set_transport_override(mock2.transport())
    with pytest.raises(bridge.BridgeError) as ex:
        bridge.bind(username="admin", password=mock2.password, api_origin="https://am.test:9443", force_rebind=False)
    assert ex.value.code == "REBIND_CONFIRMATION_REQUIRED"

    st = bridge.bind(username="admin", password=mock2.password, api_origin="https://am.test:9443", force_rebind=True)
    assert st["bound_identity"] == "srv-B:u2:w2"
    assert st["linked_papers"] == 0
    con = db.connect()
    try:
        priv = con.execute("SELECT private_context FROM digest_items WHERE dedup_key='test:priv'").fetchone()[0]
    finally:
        con.close()
    assert priv is None


def test_forward_prewarm_budget_crash_resume_readd_and_migration_route(isolated_env):
    mock = MockAcadeMateServer()
    mock.add_library("lib-second", name="Second Collection")
    mock.add_paper("2611.11111", version="v1", title="Already Ready Paper", stage="READING_READY")
    bridge.set_transport_override(mock.transport())
    bridge.bind(username="admin", password=mock.password, api_origin="https://am.test:9443", web_origin="https://am.test:8443")

    cfg = config.load()
    cfg["bridge"]["max_prewarm_per_day"] = 1
    cfg["bridge"]["auto_prewarm_translation"] = True
    cfg["bridge"]["auto_prewarm_visual_map"] = True
    config.save(cfg)

    # First paper: explicitly sent -> READING_READY immediately queues BOTH translation & visual-map!
    res1 = bridge.send_to_academate("2611.11111", version=1)
    assert "translation_queued" in res1["reconcile"]["actions"]
    assert "visual_map_queued" in res1["reconcile"]["actions"]
    assert res1["reader_url"] == "https://am.test:8443/papers/p-2611.11111-v1"

    # Map finishes during downtime -> reconcile MUST still check visual-map & mark map_ready=1!
    mock.maps["p-2611.11111-v1"] = {"id": "map-1", "status": "READY"}
    rec_done = bridge.reconcile_paper_link("p-2611.11111-v1")
    assert "map_ready" in rec_done["actions"]
    assert bridge.links_for_arxiv_ids(["2611.11111"])["2611.11111"]["map_ready"] is True

    # Second paper hits daily budget limit (1/1) -> raises BudgetExceededError
    with pytest.raises(bridge.BudgetExceededError):
        bridge.send_to_academate("2611.22222", version=1)

    # Ambiguous timeout on import: keeps status='pending' + single budget reservation; startup recovery resumes cleanly!
    mock.fail_next_import_network = True
    used_before = bridge.get_budget_status("prewarm", 1)["used"]
    with pytest.raises(httpx.ReadTimeout):
        bridge.send_to_academate("2611.22222", version=1, force=True)
    assert bridge.get_budget_status("prewarm", 1)["used"] == used_before + 1
    assert bridge.recover_pending_operations() >= 1
    # Budget NOT double-charged on recovery, and link is now created!
    assert bridge.get_budget_status("prewarm", 1)["used"] == used_before + 1
    assert "2611.22222" in bridge.links_for_arxiv_ids(["2611.22222"])

    # Removing item from lib-default and re-sending MUST restore membership with a NEW attempt key!
    mock.lib_entries["lib-default"].remove("li-2611.11111-v1")
    res_readd = bridge.send_to_academate("2611.11111", version=1, force=True)
    assert res_readd["already_linked"] is False
    assert "li-2611.11111-v1" in mock.lib_entries["lib-default"]

    # Sending to a NEW target library adds membership to that library!
    bridge.send_to_academate("2611.11111", version=1, library_id="lib-second", force=True)
    assert "li-2611.11111-v1" in mock.lib_entries["lib-second"]

    # Invalid arXiv ID refunds budget definitively on 422.
    used_now = bridge.get_budget_status("prewarm", 1)["used"]
    with pytest.raises(bridge.BridgeError):
        bridge.send_to_academate("invalid-id", force=True)
    assert bridge.get_budget_status("prewarm", 1)["used"] == used_now

    # Annotation migration copy uses exact upstream route POST /api/v2/papers/{source}/annotation-migrations!
    mig = bridge.annotation_migration_copy("p-2611.11111-v1", "p-2611.22222-v1", ["ann-1"])
    assert mig["copied"] == 1
    assert any(m == "POST" and p == "/api/v2/papers/p-2611.11111-v1/annotation-migrations" for m, p in mock.calls)
