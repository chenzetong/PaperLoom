"""Tests for Phase 3 notifications & scheduler:
- Real py_vapid Vapid.from_pem signing, normalized WebPush endpoint deduplication, 410 auto-disable
- Real ntfy UTF-8 JSON publish serialization with Chinese action labels & signed HMAC POST action
- Strict privacy boundary: Judge explanations NEVER leak into public_summary/outbound channels/Atom
- Concurrent receipt claim safety (zero duplicate deliveries), DND suppression & release
- Retryable due-window scheduled_runs & Telegram Long Polling chat-ID allowlist
"""
from __future__ import annotations

import concurrent.futures
import json
import threading
import time
from datetime import UTC, datetime

import httpx
import pytest

from paperscroll import arxiv, bridge, config, db, embed, jobs, notify, rank, security
from tests.mock_academate import MockAcadeMateServer


def test_vapid_real_pem_signing_endpoint_dedup_ntfy_json_and_privacy(isolated_env):
    now = db.now_iso()
    arxiv.upsert_paper_record({
        "id": "2611.55555", "version": 1,
        "title": "Exact Answer to Long CoT KV Eviction",
        "abstract": "We propose sparse attention eviction for long chain of thought reasoning. Outperforms baselines by 18%.",
        "published": now,
    })
    embed.embed_pending(None, None)
    embed.INDEX.reload()
    rank.set_profile("long chain of thought reasoning", "", {})

    # M16: Exercise real Vapid.from_pem key parsing & VAPID header signing!
    keys = notify.ensure_vapid_keys()
    signer = notify.build_vapid_signer(keys)
    signed_hdrs = signer.sign({"sub": "mailto:test@example.com", "aud": "https://web.push.apple.com"})
    assert "Authorization" in signed_hdrs

    # M3: Corrupted VAPID blob MUST fail explicitly instead of silently regenerating!
    orig_enc = db.bridge_get("vapid_keys_enc")
    db.bridge_set("vapid_keys_enc", "enc:v1:corrupted")
    with pytest.raises(security.SecurityConfigError):
        notify.ensure_vapid_keys()
    db.bridge_set("vapid_keys_enc", orig_enc)

    # Minor 2: Nested `{subscription: {endpoint: ...}}` registration (as sent by app.js) deduplicates!
    ep_p1 = notify.upsert_endpoint(
        channel="webpush",
        label="iPhone",
        endpoint_config={"subscription": {"endpoint": "https://push.apple.test/iphone", "keys": {"p256dh": "a", "auth": "b"}}},
    )
    ep_p2 = notify.upsert_endpoint(
        channel="webpush",
        label="iPhone Renamed",
        endpoint_config={"subscription": {"endpoint": "https://push.apple.test/iphone", "keys": {"p256dh": "a", "auth": "b"}}},
    )
    assert ep_p1["endpoint_id"] == ep_p2["endpoint_id"]

    # Bind mock AcadeMate + public_origin so ntfy includes signed POST action capability!
    mock_am = MockAcadeMateServer()
    bridge.set_transport_override(mock_am.transport())
    bridge.bind(username="admin", password=mock_am.password, api_origin="https://am.test:9443")
    cfg = config.load()
    cfg["public_origin"] = "https://feed.example.com"
    config.save(cfg)

    wp_deliveries: list[tuple[str, str]] = []
    http_deliveries: list[tuple[str, str, dict]] = []

    def _mock_wp(sub, payload, vapid_obj, _claims):
        # Verify real Vapid signer object (NOT raw PEM string!) was constructed and passed!
        from py_vapid import Vapid01

        assert isinstance(vapid_obj, Vapid01)
        if sub["endpoint"].endswith("/stale"):
            from pywebpush import WebPushException
            resp = type("R", (), {"status_code": 410})()
            raise WebPushException("gone", response=resp)
        wp_deliveries.append((sub["endpoint"], payload))

    def _mock_http(req: httpx.Request) -> httpx.Response:
        http_deliveries.append((str(req.url), req.content.decode("utf-8"), dict(req.headers)))
        return httpx.Response(200, json={"ok": True})

    notify.set_test_overrides(http_transport=httpx.MockTransport(_mock_http), webpush_sender=_mock_wp)

    ep_stale = notify.upsert_endpoint(channel="webpush", label="Old iPad", endpoint_config={"endpoint": "https://push.apple.test/stale"})
    notify.upsert_endpoint(channel="bark", label="My Bark", endpoint_config={"server_url": "https://bark.test", "device_key": "dev123"})
    notify.upsert_endpoint(channel="ntfy", label="Self ntfy", endpoint_config={"server_url": "https://ntfy.test", "topic": "papers"})
    notify.upsert_endpoint(channel="feishu", label="Feishu", endpoint_config={"webhook_url": "https://feishu.test/hook"})

    # Enqueue S-tier with Chinese title during DND (23:30 Asia/Shanghai = 15:30 UTC) -> suppressed_dnd!
    dnd_utc = datetime(2026, 11, 30, 15, 30, 0, tzinfo=UTC)
    seq = notify.enqueue_digest(
        dedup_key="S:test:55555",
        tier="S",
        reason_kind="question_match",
        arxiv_id="2611.55555",
        title="中文标题：Exact Answer to Long CoT KV Eviction",
        public_summary="Public method summary only",
        private_context="TOP_SECRET_USER_ANNOTATION_NEVER_LEAK",
        action_url="/p/2611.55555",
        now_dt=dnd_utc,
    )
    assert seq is not None
    r_dnd = notify.process_pending_deliveries(now_dt=dnd_utc)
    assert r_dnd["sent"] == 0
    assert len(wp_deliveries) == 0 and len(http_deliveries) == 0

    # After DND ends (08:05 Asia/Shanghai next morning = 00:05 UTC Dec 1) -> delivers to all endpoints!
    morning_utc = datetime(2026, 12, 1, 0, 5, 0, tzinfo=UTC)
    r_ok = notify.process_pending_deliveries(now_dt=morning_utc)
    assert r_ok["sent"] == 4      # iPhone + Bark + ntfy + Feishu accepted!
    assert r_ok["failed"] == 1    # Old iPad returned 410 and got auto-disabled!

    # M17: Verify ntfy sent UTF-8 JSON body with Chinese action labels + signed POST capability!
    ntfy_reqs = [json.loads(body) for url, body, _ in http_deliveries if url == "https://ntfy.test"]
    assert len(ntfy_reqs) == 1
    assert ntfy_reqs[0]["topic"] == "papers"
    assert "中文标题" in ntfy_reqs[0]["title"]
    assert any(a["label"] == "送去精读" and a["action"] == "http" for a in ntfy_reqs[0]["actions"])

    eps = {e["endpoint_id"]: e["enabled"] for e in notify.list_endpoints()}
    assert eps[ep_p1["endpoint_id"]] is True
    assert eps[ep_stale["endpoint_id"]] is False

    # HARD PRIVACY INVARIANT: private_context MUST NOT appear in ANY outbound push or Atom RSS!
    for _, payload in wp_deliveries:
        assert "TOP_SECRET_USER_ANNOTATION_NEVER_LEAK" not in payload
    for _, body, _ in http_deliveries:
        assert "TOP_SECRET_USER_ANNOTATION_NEVER_LEAK" not in body
    atom = notify.build_atom_feed("https://feed.example.com")
    assert "TOP_SECRET_USER_ANNOTATION_NEVER_LEAK" not in atom
    assert "Public method summary only" in atom

    assert notify.list_inbox(include_private=True)["items"][0]["private_context"] == "TOP_SECRET_USER_ANNOTATION_NEVER_LEAK"
    assert notify.list_inbox(include_private=False)["items"][0]["private_context"] is None


def test_judge_explanation_never_leaks_into_public_summary_and_concurrent_delivery_once(isolated_env, monkeypatch):
    now = db.now_iso()
    arxiv.upsert_paper_record({
        "id": "2611.66666", "version": 1,
        "title": "Public Transformer Paper",
        "abstract": "We present a fast public algorithm for matrix multiplication.",
        "published": now,
    })
    embed.embed_pending(None, None)
    embed.INDEX.reload()
    rank.set_profile("fast algorithm matrix multiplication", "", {})

    # C4: Even when LLM Judge returns a reason quoting a private user note, public_summary MUST NOT contain it!
    monkeypatch.setattr(
        "paperscroll.taste.judge_candidates",
        lambda _cands, _snap: {
            "2611.66666": {
                "score": 9.5,
                "reason_zh": "高度契合你的私密批注 SECRET_PRIVATE_JUDGE_NOTE",
                "tags": ["algo"],
                "cached": False,
            }
        },
    )

    sent_bodies: list[str] = []
    send_lock = threading.Lock()

    def _slow_http(req: httpx.Request) -> httpx.Response:
        time.sleep(0.05)
        with send_lock:
            sent_bodies.append(req.content.decode("utf-8"))
        return httpx.Response(200, json={"ok": True})

    notify.set_test_overrides(http_transport=httpx.MockTransport(_slow_http))
    notify.upsert_endpoint(channel="bark", label="Bark", endpoint_config={"server_url": "https://bark.test", "device_key": "k1"})

    enqueued = notify.generate_daily_digest()
    assert len(enqueued) == 1

    # Verify ZERO `seen` writes!
    con = db.connect()
    try:
        assert con.execute("SELECT COUNT(*) c FROM seen").fetchone()["c"] == 0
    finally:
        con.close()

    # M18: Concurrent delivery callers MUST send the receipt strictly ONCE!
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: notify.process_pending_deliveries(), range(4)))
    assert sum(r["sent"] for r in results) == 1
    assert len(sent_bodies) == 1
    assert "SECRET_PRIVATE_JUDGE_NOTE" not in sent_bodies[0]

    # Atom & token-only inbox MUST NOT leak Judge explanation; authenticated inbox DOES include it in private_context!
    assert "SECRET_PRIVATE_JUDGE_NOTE" not in notify.build_atom_feed("https://feed.example.com")
    assert notify.list_inbox(include_private=False)["items"][0]["private_context"] is None
    assert "SECRET_PRIVATE_JUDGE_NOTE" in (notify.list_inbox(include_private=True)["items"][0]["private_context"] or "")


def test_scheduler_retries_failed_due_slot_and_completes(isolated_env, monkeypatch):
    # M19: If daily_digest fails on first attempt, subsequent tick MUST retry & complete (not permanently skip)!
    attempts = {"n": 0}

    def _flaky_digest(**_kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise RuntimeError("transient db hiccup")
        return []

    monkeypatch.setattr("paperscroll.notify.generate_daily_digest", _flaky_digest)
    monkeypatch.setattr("paperscroll.bridge.check_version_updates", lambda: [])
    monkeypatch.setattr("paperscroll.jobs.trigger", lambda **_kw: True)

    # 12:50 Asia/Shanghai (after 12:45 digest_time!) -> 04:50 UTC
    due_utc = datetime(2026, 12, 1, 4, 50, 0, tzinfo=UTC)
    jobs.run_scheduler_tick(now_utc=due_utc)
    assert attempts["n"] == 1

    # Second tick retries the failed slot and completes it!
    jobs.run_scheduler_tick(now_utc=due_utc)
    assert attempts["n"] == 2

    # Third tick sees status='completed' and does NOT double-fire!
    jobs.run_scheduler_tick(now_utc=due_utc)
    assert attempts["n"] == 2


def test_telegram_long_polling_enforces_allowed_chat_id(isolated_env):
    mock_am = MockAcadeMateServer()
    bridge.set_transport_override(mock_am.transport())
    bridge.bind(username="admin", password=mock_am.password, api_origin="https://am.test:9443")

    answers: list[dict] = []

    def _mock_tg(req: httpx.Request) -> httpx.Response:
        if "getUpdates" in str(req.url):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": [
                        {
                            "update_id": 10,
                            "callback_query": {
                                "id": "cq-bad",
                                "from": {"id": 999999},
                                "message": {"chat": {"id": 999999}},
                                "data": "import:2611.77777",
                            },
                        },
                        {
                            "update_id": 11,
                            "callback_query": {
                                "id": "cq-ok",
                                "from": {"id": 12345},
                                "message": {"chat": {"id": 12345}},
                                "data": "import:2611.88888",
                            },
                        },
                    ],
                },
            )
        answers.append(json.loads(req.content))
        return httpx.Response(200, json={"ok": True})

    notify.set_test_overrides(http_transport=httpx.MockTransport(_mock_tg))
    notify.upsert_endpoint(
        channel="telegram",
        label="Owner TG",
        endpoint_config={"bot_token": "bot123", "chat_id": "12345", "allowed_chat_ids": ["12345"], "enable_long_polling": True},
    )

    handled = notify.poll_telegram_once()
    assert handled == 1
    assert len(answers) == 1 and answers[0]["callback_query_id"] == "cq-ok"
    assert "2611.88888" in bridge.links_for_arxiv_ids(["2611.88888"])
    assert "2611.77777" not in bridge.links_for_arxiv_ids(["2611.77777"])
