"""End-to-end tests for PaperLoom's unified Deep Read BFF, SPA routes, asset sandbox, and real-time Taste sync."""
from __future__ import annotations

from fastapi.testclient import TestClient

from paperscroll import arxiv, bridge, db, main, security
from tests.mock_academate import MockAcadeMateServer


def _seed_local_paper(arxiv_id: str = "2611.42424", title: str = "Unified Editorial Paper") -> None:
    arxiv.upsert_paper_record(
        {
            "id": arxiv_id,
            "version": 1,
            "title": title,
            "abstract": "We propose a unified discovery and deep reading workbench for arXiv research.",
            "authors": ["Alice Chen", "Bob Lin"],
            "categories": ["cs.AI", "cs.CL"],
            "primary_cat": "cs.AI",
            "published": "2026-11-28T00:00:00Z",
        },
        source="test",
    )


def _bind_mock(mock: MockAcadeMateServer) -> None:
    bridge.set_transport_override(mock.transport())
    bridge.bind(
        username="admin",
        password=mock.password,
        api_origin="https://am.test:9443",
        web_origin="https://am.test:8443",
    )


def test_spa_routes_serve_unified_shell(isolated_env):
    app = main.create_app(enable_background=False)
    with TestClient(app) as cli:
        for path in ("/", "/briefing", "/read", "/read/p-2611.42424-v1", "/read/2611.42424", "/library", "/settings"):
            r = cli.get(path)
            assert r.status_code == 200, path
            assert "text/html" in r.headers["content-type"]
            assert r.headers.get("cache-control") == "no-cache"
            assert "/style.css" in r.text
            assert "/briefing.js" in r.text
            assert "/reader.js" in r.text
            assert "/settings.js" in r.text
            assert "/app.js" in r.text
            assert 'id="view-feed"' in r.text
            assert 'id="view-briefing"' in r.text
            assert 'id="view-reader"' in r.text
            assert 'id="view-settings"' in r.text


def test_unbound_reading_desk_and_local_preview_fallback(isolated_env):
    _seed_local_paper("2611.42424", "Local Preview Paper")
    app = main.create_app(enable_background=False)
    with TestClient(app) as cli:
        # Mark saved locally so it appears in Reading Desk fallback queue
        ev = cli.post("/api/event", json={"id": "2611.42424", "kind": "save"})
        assert ev.status_code == 200

        desk = cli.get("/api/reader/desk")
        assert desk.status_code == 200
        d = desk.json()
        assert d["bridge"]["bound"] is False
        assert d["items"] == []
        assert len(d["saved_fallback"]) == 1
        assert d["saved_fallback"][0]["arxiv_id"] == "2611.42424"
        assert d["saved_fallback"][0]["app_reader_url"] == "/read/2611.42424"

        doc = cli.get("/api/reader/doc/2611.42424")
        assert doc.status_code == 200
        j = doc.json()
        assert j["mode"] == "local_preview"
        assert j["bridge_bound"] is False
        assert j["local_card"]["id"] == "2611.42424"


def test_bound_reader_studio_blocks_annotations_map_and_reading_state(isolated_env):
    _seed_local_paper("2611.55555", "Sparse Attention Circuits")
    mock = MockAcadeMateServer()
    pid, iid = mock.add_paper(
        "2611.55555",
        version="v1",
        title="Sparse Attention Circuits",
        abstract="Detailed analysis of sparse attention heads.",
        stage="READING_READY",
    )
    mock.outlines[pid] = [
        {"id": "b-sec-1", "parent_id": None, "ordinal_path": "001", "heading_level": 1, "display_number": "1", "title": "Introduction"},
    ]
    mock.blocks[pid] = [
        {
            "id": "b-sec-1",
            "ordinal_path": "001",
            "block_type": "SECTION",
            "heading_level": 1,
            "display_number": "1",
            "source_text": "Introduction",
            "render_payload": {"title": "Introduction"},
            "translation": {"id": "tr-1", "translated_text": "引言"},
        },
        {
            "id": "b-p-1",
            "ordinal_path": "002",
            "block_type": "PARAGRAPH",
            "source_text": "Sparse attention reduces memory complexity dramatically.",
            "render_payload": {},
            "translation": {"id": "tr-2", "translated_text": "稀疏注意力显著降低了显存复杂度。"},
        },
        {
            "id": "b-eq-1",
            "ordinal_path": "003",
            "block_type": "EQUATION",
            "source_text": r"\alpha = \frac{1}{\sqrt{d}}",
            "render_payload": {"latex": r"\alpha = \frac{1}{\sqrt{d}}", "latex_render": {"asset": {"path": "eq1.svg"}}},
            "translation": None,
        },
    ]
    mock.maps[pid] = {
        "id": f"map-{pid}",
        "status": "READY",
        "primary_type": "METHOD",
        "questions": [
            {
                "id": "mq-1",
                "question_text": "What bottleneck does sparse attention solve?",
                "rationale": "Core motivation",
                "evidence_block_ids": ["b-p-1"],
                "status": "READY",
                "answer_status": None,
                "answer_text": None,
            }
        ],
        "nodes": [
            {"id": "mn-1", "concept_type": "METHOD", "label": "Sparse Head", "body": "Top-k routing"}
        ],
        "edges": [],
    }
    mock.bibliographies[pid] = [
        {"title": "Attention Is All You Need", "publication_year": 2017, "persons": [{"role": "author", "display_name": "Ashish Vaswani"}]}
    ]
    _bind_mock(mock)
    bridge.run_reset_recovery()

    app = main.create_app(enable_background=False)
    with TestClient(app) as cli:
        # 1. Unified document lookup works with BOTH bare arxiv_id and academate paper_id!
        doc_by_arxiv = cli.get("/api/reader/doc/2611.55555")
        assert doc_by_arxiv.status_code == 200
        d = doc_by_arxiv.json()
        assert d["mode"] == "academate"
        assert d["target_id"] == pid
        assert len(d["outline"]) == 1
        assert d["translation_progress"]["succeeded"] == 2

        # 2. Block pagination
        p1 = cli.get(f"/api/reader/papers/{pid}/blocks?limit=2").json()
        assert len(p1["items"]) == 2
        assert p1["next_cursor"] == "002"
        p2 = cli.get(f"/api/reader/papers/{pid}/blocks?after=002&limit=2").json()
        assert len(p2["items"]) == 1
        assert p2["items"][0]["id"] == "b-eq-1"
        assert p2["next_cursor"] is None

        # 3. Create Highlight + AI Question -> immediately updates local taste_anchors & counts!
        hl_resp = cli.post(
            f"/api/reader/papers/{pid}/annotations",
            json={
                "block_id": "b-p-1",
                "annotation_type": "HIGHLIGHT",
                "target": "SOURCE",
                "is_highlighted": True,
                "selector": {
                    "version": 1,
                    "block_id": "b-p-1",
                    "start_offset": 0,
                    "end_offset": 16,
                    "exact_quote": "Sparse attention",
                    "prefix": "",
                    "suffix": " reduces memory",
                },
            },
        )
        assert hl_resp.status_code == 201
        hl_id = hl_resp.json()["annotation"]["id"]

        qa_resp = cli.post(
            f"/api/reader/papers/{pid}/annotations",
            json={
                "block_id": "b-p-1",
                "annotation_type": "AI_QUESTION",
                "target": "BLOCK",
                "body": "How does top-k routing scale with 128k context?",
                "is_highlighted": False,
            },
        )
        assert qa_resp.status_code == 201

        cmt_resp = cli.post(
            f"/api/reader/annotations/{hl_id}/comments",
            json={"body": "Key insight for long-context KV cache", "paper_id": pid},
        )
        assert cmt_resp.status_code == 201

        con = db.connect()
        try:
            anchors = [dict(r) for r in con.execute("SELECT kind, text FROM taste_anchors WHERE academate_paper_id=?", (pid,))]
            link = con.execute("SELECT user_ann_count, user_qa_count FROM paper_links WHERE academate_paper_id=?", (pid,)).fetchone()
        finally:
            con.close()
        kinds = {a["kind"] for a in anchors}
        assert {"highlight", "comment", "ai_question"}.issubset(kinds)
        assert link["user_ann_count"] == 2
        assert link["user_qa_count"] == 1

        # 4. Delete highlight -> immediately purges its taste anchors!
        del_resp = cli.delete(f"/api/reader/annotations/{hl_id}?paper_id={pid}")
        assert del_resp.status_code == 204
        con = db.connect()
        try:
            remaining_kinds = {r["kind"] for r in con.execute("SELECT kind FROM taste_anchors WHERE academate_paper_id=?", (pid,))}
        finally:
            con.close()
        assert "highlight" not in remaining_kinds
        assert "ai_question" in remaining_kinds

        # 5. Visual map fetch, answer question, node follow-up & map_ready sync
        vm = cli.get(f"/api/reader/papers/{pid}/visual-map")
        assert vm.status_code == 200 and vm.json()["paper_map"]["status"] == "READY"
        assert cli.post("/api/reader/paper-map-questions/mq-1/answer").status_code == 202
        assert cli.post("/api/reader/paper-map-nodes/mn-1/follow-ups", json={"question": "Compare with FlashAttention"}).status_code == 202

        # 6. Bibliography + Preferences mirroring
        bib = cli.get(f"/api/reader/papers/{pid}/bibliography")
        assert bib.status_code == 200 and len(bib.json()["entries"]) == 1

        pref = cli.patch(f"/api/reader/papers/{pid}/preferences", json={"is_favorite": True})
        assert pref.status_code == 200 and pref.json()["is_favorite"] is True

        # 7. Reading state update sets progress_observed=1 AND handles 409 revision conflict automatically!
        mock.reading_states[iid] = {"library_item_id": iid, "block_id": "b-sec-1", "progress": 0.1, "revision": 3, "updated_at": mock._iso()}
        rs = cli.put(
            f"/api/reader/papers/{pid}/reading-state",
            json={"block_id": "b-p-1", "progress": 0.65, "revision": 0},  # stale revision 0 -> auto retry on 409!
        )
        assert rs.status_code == 200
        assert rs.json()["revision"] == 4
        assert abs(rs.json()["progress"] - 0.65) < 1e-6

        con = db.connect()
        try:
            pl = con.execute("SELECT is_favorite, map_ready, progress, progress_observed, progress_revision FROM paper_links WHERE academate_paper_id=?", (pid,)).fetchone()
        finally:
            con.close()
        assert pl["is_favorite"] == 1
        assert pl["map_ready"] == 1
        assert pl["progress_observed"] == 1
        assert pl["progress_revision"] == 4
        assert abs(pl["progress"] - 0.65) < 1e-6

        # 8. Desk reflects live progress, favorite, and recent marginalia
        desk = cli.get("/api/reader/desk").json()
        assert len(desk["items"]) == 1
        assert desk["items"][0]["is_favorite"] is True
        assert desk["items"][0]["progress_observed"] is True
        assert len(desk["recent_anchors"]) >= 1


def test_compiling_mode_and_quick_import(isolated_env):
    mock = MockAcadeMateServer()
    _bind_mock(mock)
    app = main.create_app(enable_background=False)
    with TestClient(app) as cli:
        imp = cli.post("/api/reader/import", json={"source": "https://arxiv.org/abs/2611.77777v2"})
        assert imp.status_code == 200
        data = imp.json()
        assert data["mode"] == "academate"
        assert data["app_reader_url"] == "/read/p-2611.77777-v2"

        # Immediately opening the newly imported paper shows 'compiling' mode until READY
        doc = cli.get("/api/reader/doc/p-2611.77777-v2")
        assert doc.status_code == 200
        assert doc.json()["mode"] == "compiling"


def test_asset_proxy_sandbox_and_traversal_defense(isolated_env):
    mock = MockAcadeMateServer()
    pid, _ = mock.add_paper("2611.88888", stage="READING_READY")
    mock.assets[(pid, "figs/arch.png")] = (b"\x89PNG\r\n\x1a\nfake", "image/png")
    mock.assets[(pid, "evil.html")] = (b"<script>alert(1)</script>", "text/html")
    mock.render_assets[(pid, "b-eq-1", "eq1.svg")] = (b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", "image/svg+xml")
    _bind_mock(mock)

    app = main.create_app(enable_background=False)
    with TestClient(app) as cli:
        ok_png = cli.get(f"/api/reader/papers/{pid}/assets/figs/arch.png")
        assert ok_png.status_code == 200
        assert ok_png.headers["content-type"].startswith("image/png")
        assert ok_png.headers.get("x-content-type-options") == "nosniff"
        assert "content-security-policy" not in ok_png.headers

        ok_svg = cli.get(f"/api/reader/papers/{pid}/blocks/b-eq-1/render-assets/eq1.svg")
        assert ok_svg.status_code == 200
        assert ok_svg.headers["content-type"].startswith("image/svg+xml")
        assert ok_svg.headers.get("x-content-type-options") == "nosniff"
        csp = ok_svg.headers.get("content-security-policy", "")
        assert "default-src 'none'" in csp and "sandbox" in csp

        bad_html = cli.get(f"/api/reader/papers/{pid}/assets/evil.html")
        assert bad_html.status_code == 415

        trav = cli.get(f"/api/reader/papers/{pid}/assets/figs/%2e%2e/secret.png")
        assert trav.status_code == 400


def test_reader_bff_enforces_authenticated_mode(isolated_env, monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "authenticated")
    monkeypatch.setenv("RADAR_PASSWORD_HASH", security.hash_password("strong-pass-123"))
    app = main.create_app(enable_background=False)
    with TestClient(app) as cli:
        assert cli.get("/api/reader/desk").status_code == 401
        assert cli.get("/api/reader/doc/2611.12345").status_code == 401
        assert cli.post("/api/reader/import", json={"source": "2611.12345"}).status_code == 401
        # SPA HTML still loads so login overlay can authenticate
        assert cli.get("/read").status_code == 200
