"""Tests for Phase 2 reverse bridge:
- Watermark-first reset, selected-library boundaries, zero unbudgeted paid work on passive discovery
- Anti-loop annotations, AI_RESPONSE exclusion, rotating sweep for older papers, failed hydration cursor protection
- Placeholder metadata completion, upstream `persons` bibliography parsing, unobserved reading-state
- Pruning exemptions (including hidden-only interactions) & independent version watcher
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from paperscroll import arxiv, bridge, config, db, jobs, notify
from tests.mock_academate import MockAcadeMateServer


def test_watermark_first_reset_captures_concurrent_writes_and_zero_unbudgeted_paid_work(isolated_env):
    mock = MockAcadeMateServer()
    mock.add_library("lib-unselected", name="Ignored Collection")
    p1, li1 = mock.add_paper("2611.10001", title="Paper One", stage="READING_READY")
    p2, li2 = mock.add_paper("2611.10002", title="Paper Two", stage="READING_READY")
    p3, li3 = mock.add_paper("2611.10003", title="Paper Three", stage="READING_READY")
    # Paper in unselected library MUST NOT be admitted during incremental sync!
    p_ign, li_ign = mock.add_paper("2611.10099", title="Ignored Paper", stage="READING_READY", library_id="lib-unselected")

    # Upstream-shaped bibliography using `persons` with author vs editor roles!
    mock.bibliographies[p1] = [
        {
            "citation_key": "ref1",
            "persons": [
                {"role": "author", "display_name": "Kaiming He"},
                {"role": "editor", "display_name": "Should Ignore Editor"},
            ],
        }
    ]

    bridge.set_transport_override(mock.transport())
    bridge.bind(username="admin", password=mock.password, api_origin="https://am.test:9443")

    # Set budget to 0 and keep prewarm toggles ON: passive discovery + startup recovery MUST issue ZERO paid POSTs!
    cfg = config.load()
    cfg["bridge"]["max_prewarm_per_day"] = 0
    cfg["bridge"]["selected_library_ids"] = ["lib-default"]
    config.save(cfg)

    injected = {"done": False}

    def _inject(_lib_id):
        if not injected["done"]:
            injected["done"] = True
            mock.items[li1]["is_favorite"] = True
            mock.append_change("library_item", li1, "update")
            mock.append_change("library_item", li_ign, "create")

    mock.on_library_items_hook = _inject
    res = bridge.run_reset_recovery()
    assert res["items"] == 3
    assert res["replayed"] >= 2
    bridge.recover_pending_operations()

    # ZERO paid translation or visual-map POSTs triggered by passive sync/recovery!
    paid_posts = [
        (m, p) for m, p in mock.calls
        if m == "POST" and (p.endswith("/translations/remaining") or p.endswith("/visual-map"))
    ]
    assert paid_posts == []
    assert bridge.get_budget_status("prewarm", 0)["used"] == 0

    con = db.connect()
    try:
        fav = con.execute("SELECT is_favorite FROM paper_links WHERE library_item_id=?", (li1,)).fetchone()[0]
        hydrated = con.execute("SELECT COUNT(*) c FROM papers WHERE id IN ('2611.10001','2611.10002','2611.10003')").fetchone()["c"]
        ign_link = con.execute("SELECT 1 FROM paper_links WHERE library_item_id=?", (li_ign,)).fetchone()
        cited = {
            r["display_name"]
            for r in con.execute("SELECT display_name FROM paper_author_edges WHERE edge_kind='cited_author'")
        }
    finally:
        con.close()
    assert fav == 1
    assert hydrated == 3
    assert ign_link is None  # Unselected collection excluded!
    assert "Kaiming He" in cited
    assert "Should Ignore Editor" not in cited

    # Remove li2 from AcadeMate & verify reset recovery purges link + cached private_context.
    notify.enqueue_digest(
        dedup_key="priv:2", tier="A", reason_kind="daily_top", arxiv_id="2611.10002",
        title="Paper Two", public_summary="Pub", private_context="private highlight"
    )
    del mock.items[li2]
    mock.lib_entries["lib-default"].remove(li2)
    res2 = bridge.run_reset_recovery()
    assert res2["removed"] == 1
    con = db.connect()
    try:
        gone = con.execute("SELECT 1 FROM paper_links WHERE library_item_id=?", (li2,)).fetchone()
        priv = con.execute("SELECT private_context FROM digest_items WHERE dedup_key='priv:2'").fetchone()[0]
    finally:
        con.close()
    assert gone is None
    assert priv is None


def test_placeholder_metadata_completed_on_paper_event_and_failed_hydration_holds_cursor(isolated_env):
    mock = MockAcadeMateServer()
    pid, li = mock.add_paper("2611.40001", version="v1", title="arXiv:2611.40001", abstract="", stage="FETCHING")
    bridge.set_transport_override(mock.transport())
    bridge.bind(username="admin", password=mock.password, api_origin="https://am.test:9443")
    bridge.run_reset_recovery()

    # Placeholder stored initially
    con = db.connect()
    try:
        before = con.execute("SELECT title, abstract FROM papers WHERE id='2611.40001'").fetchone()
    finally:
        con.close()
    assert before["title"] == "arXiv:2611.40001"

    # Upstream finishes FETCH_METADATA at SAME version v1 -> paper event MUST refresh placeholder!
    mock.papers[pid]["title"] = "Real Completed Title"
    mock.papers[pid]["abstract"] = "Full informative abstract describing novel method."
    mock.items[li]["title"] = "Real Completed Title"
    mock.items[li]["processing_stage"] = "READING_READY"
    mock.append_change("paper", pid, "update")
    bridge.poll_changes_once()

    con = db.connect()
    try:
        after = con.execute("SELECT title, abstract FROM papers WHERE id='2611.40001'").fetchone()
    finally:
        con.close()
    assert after["title"] == "Real Completed Title"
    assert "Full informative abstract" in after["abstract"]

    # Failed annotation hydration MUST NOT advance sync_cursor!
    mock.annotations[pid] = [
        {"id": "ann-1", "annotation_type": "AI_QUESTION", "creator_type": "USER", "body": "Initial Q", "is_highlighted": False, "revision": 1, "selector": None, "comments": []}
    ]
    bridge.sync_paper_annotations(bridge.bound_identity(), pid)
    bridge.poll_changes_once()  # drain self-emitted revision=1 update

    cursor_before = db.bridge_get("sync_cursor")
    mock.annotations[pid][0]["revision"] = 2
    mock.annotations[pid][0]["body"] = "Updated Q"
    mock.append_change("annotation", "ann-1", "update", revision=2)
    mock.fail_next_annotations_status = 503
    with pytest.raises(bridge.BridgeError):
        bridge.poll_changes_once()
    assert db.bridge_get("sync_cursor") == cursor_before  # Cursor NOT advanced on failure!

    # Next poll succeeds and advances cursor + hydrates updated annotation!
    bridge.poll_changes_once()
    assert db.bridge_get("sync_cursor") != cursor_before
    con = db.connect()
    try:
        txt = con.execute("SELECT text FROM taste_anchors WHERE id='qa:ann-1'").fetchone()[0]
    finally:
        con.close()
    assert txt == "Updated Q"


def test_annotations_normalization_excludes_ai_response_breaks_loop_and_rotates_old_papers(isolated_env):
    mock = MockAcadeMateServer()
    pid, _li = mock.add_paper("2611.20001", title="Attention Mechanisms")
    pid_old, _ = mock.add_paper("2611.20002", title="Older Paper")
    mock.annotations[pid] = [
        {
            "id": "ann-hl-1",
            "annotation_type": "ANNOTATION",
            "creator_type": "USER",
            "body": "",
            "is_highlighted": True,
            "revision": 2,
            "selector": {"exact_quote": "FlashAttention reduces HBM reads via tiling"},
            "comments": [{"id": "cmt-1", "revision": 1, "body": "Check SRAM tile size trade-off"}],
        },
        {
            "id": "ann-qa-1",
            "annotation_type": "AI_QUESTION",
            "creator_type": "USER",
            "body": "How does KV-cache eviction behave under long CoT?",
            "is_highlighted": False,
            "revision": 1,
            "selector": None,
            "comments": [],
        },
        {
            "id": "ann-ai-resp-1",
            "annotation_type": "AI_RESPONSE",
            "creator_type": "ASSISTANT",
            "body": "AI generated long explanation...",
            "is_highlighted": False,
            "revision": 1,
            "selector": None,
            "comments": [],
        },
    ]

    bridge.set_transport_override(mock.transport())
    bridge.bind(username="admin", password=mock.password, api_origin="https://am.test:9443")
    reset_res = bridge.run_reset_recovery()

    con = db.connect()
    try:
        anchors = {r["id"]: (r["kind"], r["text"]) for r in con.execute("SELECT id, kind, text FROM taste_anchors")}
        link = con.execute("SELECT user_ann_count, user_qa_count, progress, progress_observed FROM paper_links WHERE academate_paper_id=?", (pid,)).fetchone()
    finally:
        con.close()

    assert "hl:ann-hl-1" in anchors and anchors["hl:ann-hl-1"][0] == "highlight"
    assert "FlashAttention" in anchors["hl:ann-hl-1"][1]
    assert "cmt:cmt-1" in anchors and anchors["cmt:cmt-1"][0] == "comment"
    assert "qa:ann-qa-1" in anchors and anchors["qa:ann-qa-1"][0] == "ai_question"
    assert not any("ann-ai-resp-1" in k for k in anchors)
    assert link["user_ann_count"] == 2
    assert link["user_qa_count"] == 1
    assert link["progress"] is None
    assert link["progress_observed"] == 0
    assert reset_res["skipped_ann_loop"] >= 3

    ident = bridge.bound_identity()
    assert ident is not None
    bridge.sync_paper_annotations(ident, pid)
    ann_calls_before = sum(1 for _, p in mock.calls if p.endswith("/annotations"))
    poll_res = bridge.poll_changes_once()
    ann_calls_after = sum(1 for _, p in mock.calls if p.endswith("/annotations"))
    assert poll_res["skipped_ann_loop"] >= 3
    assert ann_calls_after == ann_calls_before

    # Unknown annotation on older paper discovered via rotating batch_size=1 sweep across ticks!
    mock.annotations[pid_old] = [
        {"id": "ann-old-new", "annotation_type": "AI_QUESTION", "creator_type": "USER", "body": "Deep question on older paper", "is_highlighted": False, "revision": 1, "selector": None, "comments": []}
    ]
    with db.writer() as w:
        # Ensure pid_old has an earlier last_ann_sync_at than pid
        w.execute("UPDATE paper_links SET last_ann_sync_at='2020-01-01T00:00:00+00:00' WHERE academate_paper_id=?", (pid_old,))
    bridge._unknown_ann_pending.add("ann-old-new")
    bridge.flush_debounced_annotations(force=True, batch_size=1)
    assert "ann-old-new" not in bridge._unknown_ann_pending
    con = db.connect()
    try:
        found = con.execute("SELECT text FROM taste_anchors WHERE id='qa:ann-old-new'").fetchone()
    finally:
        con.close()
    assert found and found["text"] == "Deep question on older paper"


def test_explicit_reading_state_put_sets_observed_progress(isolated_env):
    mock = MockAcadeMateServer()
    _pid, li = mock.add_paper("2611.30001", title="Progress Paper")
    bridge.set_transport_override(mock.transport())
    bridge.bind(username="admin", password=mock.password, api_origin="https://am.test:9443")
    bridge.run_reset_recovery()

    r = bridge._api_request(
        "PUT", f"/api/v2/me/library-items/{li}/reading-state", json_body={"revision": 0, "progress": 0.82}
    )
    assert r.status_code == 200
    bridge.poll_changes_once()

    con = db.connect()
    try:
        row = con.execute("SELECT progress, progress_observed, progress_revision FROM paper_links WHERE library_item_id=?", (li,)).fetchone()
    finally:
        con.close()
    assert row["progress_observed"] == 1
    assert abs(row["progress"] - 0.82) < 1e-6
    assert row["progress_revision"] == 1


def test_pruning_preserves_all_interactions_linked_digest_and_version_watcher_alerts(isolated_env):
    mock = MockAcadeMateServer()
    _pid, _li = mock.add_paper("2401.12345", version="v1", title="Old Annotated Classic", is_favorite=True)
    mock.latest_arxiv_versions["2401.12345"] = "v2"
    bridge.set_transport_override(mock.transport())
    bridge.bind(username="admin", password=mock.password, api_origin="https://am.test:9443")
    bridge.run_reset_recovery()

    old_iso = (datetime.now(UTC) - timedelta(days=200)).isoformat(timespec="seconds")
    arxiv.upsert_paper_record({"id": "2401.99999", "title": "Disposable", "abstract": "old", "published": old_iso})
    arxiv.upsert_paper_record({"id": "2401.88888", "title": "Digest Target", "abstract": "old", "published": old_iso})
    arxiv.upsert_paper_record({"id": "2401.77777", "title": "Hidden Negative Signal", "abstract": "old", "published": old_iso})
    with db.writer() as con:
        con.execute("UPDATE papers SET published=? WHERE id='2401.12345'", (old_iso,))
        con.execute("INSERT INTO interactions(id, liked, saved, hidden, updated) VALUES('2401.77777', 0, 0, 1, ?)", (db.now_iso(),))
    notify.enqueue_digest(dedup_key="keep:88888", tier="A", reason_kind="daily_top", arxiv_id="2401.88888", title="DT", public_summary="s")

    jobs.prune_old_papers(window_days=90)
    con = db.connect()
    try:
        remaining = {r["id"] for r in con.execute("SELECT id FROM papers")}
    finally:
        con.close()
    assert "2401.12345" in remaining  # Linked to AcadeMate -> preserved!
    assert "2401.88888" in remaining  # Recent digest -> preserved!
    assert "2401.77777" in remaining  # Hidden-only interaction -> preserved for negative signal!
    assert "2401.99999" not in remaining

    u1 = bridge.check_version_updates()
    assert len(u1) == 1 and u1[0]["latest_version"] == "v2"
    inbox = notify.list_inbox()
    assert any(it["dedup_key"] == "S:ver:2401.12345:v2" for it in inbox["items"])
    bridge.check_version_updates()
    assert sum(1 for it in notify.list_inbox()["items"] if it["dedup_key"] == "S:ver:2401.12345:v2") == 1
