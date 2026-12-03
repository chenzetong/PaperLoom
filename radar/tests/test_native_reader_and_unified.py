"""End-to-end tests for PaperLoom 2.0 unified native Deep Read, AI control plane,
real-time Taste Loop sync, version migration, legacy DB migration, Briefing, and SPA/KaTeX serving.
"""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

from paperscroll import arxiv, config, db, engine, ingest, main, notify, reader, reader_ai


def _seed_native_paper(pid: str = "2602.01001v1", aid: str = "2602.01001", ver: str = "v1") -> None:
    now = db.now_iso()
    arxiv.upsert_paper_record({
        "id": aid,
        "version": int(ver[1:]),
        "title": "Native Bilingual PaperLoom Architecture",
        "abstract": "We present a unified research reader with zero external sidecar dependencies.",
        "authors": [{"name": "Alice Chen"}, {"name": "Bob Li"}],
        "categories": ["cs.AI", "cs.CL"],
        "primary_cat": "cs.AI",
        "published": now,
        "updated": now,
    })
    with db.writer() as con:
        con.execute(
            "INSERT OR REPLACE INTO reader_papers("
            "paper_id, arxiv_id, arxiv_version, source_kind, title, abstract, authors_json, "
            "processing_stage, figure_count, outline_json, bib_json, created_at, updated_at) "
            "VALUES(?, ?, ?, 'html', ?, ?, ?, 'READING_READY', 1, ?, ?, ?, ?)",
            (
                pid, aid, ver,
                "Native Bilingual PaperLoom Architecture",
                "We present a unified research reader.",
                json.dumps(["Alice Chen", "Bob Li"]),
                json.dumps([{"id": "b0001", "title": "Introduction", "heading_level": 1, "display_number": "1"}]),
                json.dumps([{"key": "b1", "marker": "[1]", "raw_text": "Ref 1 arXiv:2402.03300", "arxiv_id": "2402.03300", "year": "2024"}]),
                now, now,
            ),
        )
        con.execute("INSERT OR IGNORE INTO reader_library_items(library_id, paper_id, added_at) VALUES('lib_default', ?, ?)", (pid, now))
        con.execute(
            "INSERT OR REPLACE INTO paper_links("
            "bound_identity, arxiv_id, arxiv_version, academate_paper_id, library_item_id, "
            "source_origin, processing_stage, created_at, updated_at) "
            "VALUES('native', ?, ?, ?, ?, 'native', 'READING_READY', ?, ?)",
            (aid, ver, pid, pid, now, now),
        )
        con.execute(
            "INSERT OR REPLACE INTO reader_blocks("
            "paper_id, seq, block_id, block_type, heading_level, display_number, source_text, render_payload_json, translation_status) "
            "VALUES(?, 1, 'b0001', 'SECTION', 1, '1', 'Introduction', '{\"title\":\"Introduction\"}', 'pending')",
            (pid,),
        )
        con.execute(
            "INSERT OR REPLACE INTO reader_blocks("
            "paper_id, seq, block_id, block_type, display_number, source_text, render_payload_json, translation_status) "
            "VALUES(?, 2, 'b0002', 'PARAGRAPH', '', 'We optimize $\\\\mathcal{L}(\\\\theta)$ with zero sidecars.', "
            "'{\"text\":\"We optimize $\\\\mathcal{L}(\\\\theta)$ with zero sidecars.\"}', 'pending')",
            (pid,),
        )
        con.execute(
            "INSERT OR REPLACE INTO reader_blocks("
            "paper_id, seq, block_id, block_type, display_number, source_text, render_payload_json, translation_status) "
            "VALUES(?, 3, 'b0003', 'FIGURE', '1', 'Figure 1: System overview.', "
            "'{\"caption\":\"Figure 1: System overview.\",\"assets\":[{\"path\":\"fig1.svg\",\"mime_type\":\"image/svg+xml\"}]}', 'pending')",
            (pid,),
        )
    adir = ingest.asset_dir_for(pid)
    (adir / "fig1.svg").write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 60"><rect width="100" height="60"/></svg>')


def test_unified_engine_ai_config_probe_and_validation(isolated_env, monkeypatch):
    app = main.create_app(enable_background=False)
    with TestClient(app) as client:
        ov = client.get("/api/engine/overview")
        assert ov.status_code == 200
        body = ov.json()
        assert body["mode"] == "native"
        assert body["connection"]["bound"] is True
        assert body["ai"]["supported_providers"] == ["openai_compatible", "openai", "deepseek", "glm"]
        assert body["ai"]["configured"] is False

        # Reject unsupported provider cleanly
        bad = client.put("/api/engine/ai", json={"provider": "anthropic", "api_base": "https://api.anthropic.com", "model": "claude"})
        assert bad.status_code == 422
        assert bad.json()["detail"]["code"] == "UNSUPPORTED_ENGINE_PROVIDER"

        # Normalize legacy custom -> openai_compatible and save encrypted key
        ok = client.put("/api/engine/ai", json={
            "provider": "custom",
            "api_base": "https://gateway.example.com/v1/",
            "model": "gpt-6-luna",
            "api_key": "sk-test-secret-9999",
            "judge_enabled": True,
            "judge_manifesto": "Prefer open-source solid ablations.",
        })
        assert ok.status_code == 200
        saved = ok.json()
        assert saved["ai"]["configured"] is True
        assert saved["ai"]["engine_credential"]["credential"]["provider"] == "openai_compatible"
        assert saved["ai"]["engine_credential"]["credential"]["masked_suffix"] == "9999"
        assert "sk-test-secret" not in ok.text

        # Live AI connectivity test probe
        monkeypatch.setattr(reader_ai, "chat_completion", lambda msgs, **kw: "OK")
        monkeypatch.setattr(reader_ai, "_check_dns_safety", lambda *a: None)
        probe = client.post("/api/engine/ai/test", json={})
        assert probe.status_code == 200
        pj = probe.json()
        assert pj["ok"] is True
        assert pj["model"] == "gpt-6-luna"
        assert pj["engine_llm_configured"] is True

        # Reject untrusted internal IP in probe (SSRF protection)
        ssrf = client.post("/api/engine/ai/test", json={"api_base": "http://169.254.169.254/v1", "model": "x"})
        assert ssrf.status_code == 422
        assert ssrf.json()["detail"]["code"] == "INVALID_AI_API_BASE"

        # Translation prompt customization & reset
        upd_p = client.put("/api/engine/ai", json={"translation_system_prompt": "请采用极简精准学术风格翻译全部英文段落并保留数学公式。"})
        assert upd_p.status_code == 200
        assert "极简精准" in upd_p.json()["ai"]["engine_settings"]["translation_system_prompt"]
        rst = client.post("/api/engine/translation-prompt/reset")
        assert rst.status_code == 200
        assert "LaTeX" in rst.json()["system_prompt"]


def test_native_reader_annotations_taste_sync_translation_map_and_assets(isolated_env, monkeypatch):
    _seed_native_paper()
    # Configure AI runtime for mocked LLM calls
    engine.update_ai(engine.AiIn(
        provider="openai_compatible",
        api_base="https://llm.example.com/v1",
        model="gpt-6-luna",
        api_key="sk-live-1234",
    ))

    def _fake_chat(messages, **kwargs):
        user = messages[-1]["content"]
        if "translations" in user:
            return json.dumps({
                "translations": {
                    "b0001": "引言",
                    "b0002": "我们在零外部边车的前提下优化 $\\mathcal{L}(\\theta)$。",
                    "b0003": "图 1：系统架构总览。",
                }
            })
        if "PAPER MAP" in user.upper() or "论文理解图" in user:
            return json.dumps({
                "summary_zh": "本文提出了统一无外部依赖的精读架构。",
                "nodes": [
                    {"id": "n1", "node_type": "problem", "label": "外部边车依赖过重", "summary": "多容器耦合导致配置割裂与图片丢失。", "evidence_block_ids": ["b0002"]},
                    {"id": "n2", "node_type": "method", "label": "原生 HTML+PDF 双轨引擎", "summary": "直接本地缓存 SVG/PNG 并自动 PDF 补图。", "evidence_block_ids": ["b0003"]},
                ],
                "edges": [{"source": "n1", "target": "n2", "relation": "针对解决"}],
                "answers": [
                    {"key": "core_problem", "answer": "消除了外部引擎依赖并彻底解决插图丢失。", "evidence_block_ids": ["b0002"]},
                ],
            })
        return "这是结合 $\\mathcal{L}(\\theta)$ 上下文的深入中文回答。"

    monkeypatch.setattr(reader_ai, "chat_completion", _fake_chat)

    app = main.create_app(enable_background=False)
    with TestClient(app) as client:
        # Desk & Document & Blocks
        desk = client.get("/api/reader/desk")
        assert desk.status_code == 200
        assert len(desk.json()["items"]) == 1
        assert desk.json()["taste_summary"]["cached_figures"] == 1

        doc = client.get("/api/reader/doc/2602.01001v1")
        assert doc.status_code == 200
        assert doc.json()["mode"] == "native"
        assert doc.json()["paper"]["figure_count"] == 1

        # Safe SVG serving WITHOUT sandbox CSP + traversal block
        svg_resp = client.get("/api/reader/papers/2602.01001v1/assets/fig1.svg")
        assert svg_resp.status_code == 200
        assert svg_resp.headers["content-type"].startswith("image/svg+xml")
        assert "sandbox" not in svg_resp.headers.get("content-security-policy", "")
        assert client.get("/api/reader/papers/2602.01001v1/assets/..%2Fsecret.txt").status_code == 400

        # Batched bilingual translation preserves $...$ math!
        tr_res = reader_ai.run_translation_sync("2602.01001v1")
        assert tr_res["translated"] == 3
        blks = client.get("/api/reader/papers/2602.01001v1/blocks").json()["items"]
        assert "$\\mathcal{L}(\\theta)$" in blks[1]["translation"]["translated_text"]

        # Structured Paper Map + follow-up
        pm_res = reader_ai.run_paper_map_sync("2602.01001v1")
        assert pm_res["status"] == "COMPLETED"
        vmap = client.get("/api/reader/papers/2602.01001v1/visual-map").json()
        assert vmap["paper_map"]["status"] == "COMPLETED"
        assert len(vmap["paper_map"]["nodes"]) == 2
        assert len(vmap["paper_map"]["edges"]) == 1
        assert vmap["paper_map"]["questions"][0]["evidence_block_ids"] == ["b0002"]

        # Annotations + immediate transactional Taste Loop sync
        ann = client.post("/api/reader/papers/2602.01001v1/annotations", json={
            "block_id": "b0002",
            "annotation_type": "QUESTION",
            "target": "SOURCE",
            "is_highlighted": True,
            "selector": {"exact_quote": "zero sidecars", "start_offset": 35, "end_offset": 48},
            "body": "如何保证图不丢失？",
        })
        assert ann.status_code == 201
        aid = ann.json()["id"]
        reader_ai.run_annotation_qa(aid, "如何保证图不丢失？")

        anns = client.get("/api/reader/papers/2602.01001v1/annotations").json()["items"]
        assert len(anns) == 1
        assert "深入中文回答" in anns[0]["ai_answer"]

        # Taste impact & reading state updated immediately in SQLite
        st_r = client.put("/api/reader/papers/2602.01001v1/reading-state", json={"block_id": "b0002", "progress": 0.65})
        assert st_r.status_code == 200
        doc2 = client.get("/api/reader/doc/2602.01001v1").json()
        assert doc2["taste_impact"]["qa_count"] == 1
        assert doc2["taste_impact"]["progress_observed"] is True
        assert abs(doc2["taste_impact"]["progress"] - 0.65) < 1e-4

        # Libraries & Custom Questions CRUD
        lib = client.post("/api/engine/libraries", json={"name": "RL & Reasoning"})
        assert lib.status_code == 201
        lid = lib.json()["id"]
        ren = client.patch(f"/api/engine/libraries/{lid}", json={"name": "Reasoning Core", "revision": 1})
        assert ren.status_code == 200 and ren.json()["name"] == "Reasoning Core"

        q_add = client.post("/api/engine/paper-map-questions", json={"text": "该方法在边缘设备部署的显存占用如何？"})
        assert q_add.status_code == 201
        user_qs = [q for q in q_add.json()["questions"] if q["user_defined"]]
        assert len(user_qs) == 1
        assert client.delete(f"/api/engine/paper-map-questions/{user_qs[0]['key']}").status_code == 200


def test_version_upgrade_annotation_migration_and_legacy_db_migration(isolated_env, monkeypatch):
    _seed_native_paper("2602.01001v1", "2602.01001", "v1")
    _seed_native_paper("2602.01001v2", "2602.01001", "v2")

    reader.create_annotation("2602.01001v1", {
        "block_id": "b0002",
        "annotation_type": "COMMENT",
        "target": "SOURCE",
        "is_highlighted": True,
        "selector": {"exact_quote": "zero sidecars"},
        "body": "Great architecture simplification",
    })
    monkeypatch.setattr(arxiv, "fetch_by_ids", lambda ids: [{"id": "2602.01001", "version": 2}])

    app = main.create_app(enable_background=False)
    with TestClient(app) as client:
        vinfo = client.get("/api/reader/papers/2602.01001v1/versions?check=true").json()
        assert vinfo["has_update"] is True
        assert vinfo["latest_version"] == "v2"

        prev = client.get("/api/bridge/migrations/2602.01001v1?target_paper_id=2602.01001v2").json()
        assert len(prev["candidates"]) == 1
        cid = prev["candidates"][0]["source_annotation_id"]

        copied = client.post("/api/bridge/migrations/2602.01001v1/copy", json={
            "target_paper_id": "2602.01001v2",
            "source_annotation_ids": [cid],
        }).json()
        assert copied["copied"] == 1
        v2_anns = client.get("/api/reader/papers/2602.01001v2/annotations").json()["items"]
        assert len(v2_anns) == 1
        assert v2_anns[0]["block_id"] == "b0002"

    # Simulate legacy AcadeMate DB rows and verify db.init() migrates them non-destructively!
    now = db.now_iso()
    with db.writer() as con:
        con.execute(
            "INSERT INTO paper_links("
            "bound_identity, arxiv_id, arxiv_version, academate_paper_id, library_item_id, "
            "source_origin, processing_stage, is_favorite, progress, progress_observed, created_at, updated_at) "
            "VALUES('legacy_am_id', '2402.03300', 'v3', 'am_old_99', 'li_old_99', 'radar', 'READING_READY', 1, 0.42, 1, ?, ?)",
            (now, now),
        )
        con.execute(
            "INSERT INTO taste_anchors(id, bound_identity, kind, arxiv_id, academate_paper_id, paper_title, text, weight, active, updated_at) "
            "VALUES('hl:legacy1', 'legacy_am_id', 'highlight', '2402.03300', 'am_old_99', 'DeepSeekMath', 'GRPO objective', 1.0, 1, ?)",
            (now,),
        )
    db.init()
    con = db.connect()
    try:
        migrated = con.execute("SELECT * FROM reader_papers WHERE arxiv_id='2402.03300'").fetchone()
        assert migrated is not None
        assert migrated["is_favorite"] == 1
        assert abs(migrated["progress"] - 0.42) < 1e-4
        anchor = con.execute("SELECT bound_identity FROM taste_anchors WHERE id='hl:legacy1'").fetchone()
        assert anchor["bound_identity"] == "native"
    finally:
        con.close()


def test_briefing_spa_routes_and_vendored_katex_assets(isolated_env):
    _seed_native_paper()
    notify.enqueue_digest(
        dedup_key="A:2602.01001:test",
        tier="A",
        reason_kind="daily_digest",
        arxiv_id="2602.01001",
        title="Native Bilingual PaperLoom Architecture",
        public_summary="Unified paper reader without sidecar.",
        private_context="Matched user note: secret reasoning clue",
        action_url="/read/2602.01001v1",
    )

    app = main.create_app(enable_background=False)
    with TestClient(app) as client:
        br = client.get("/api/briefing").json()
        assert br["unread"] >= 1
        assert br["items"][0]["reading"]["linked"] is True
        assert br["items"][0]["reading"]["ready"] is True

        # SPA routes & self-hosted KaTeX assets
        for path in ("/", "/briefing", "/read", "/read/2602.01001v1", "/settings"):
            r = client.get(path)
            assert r.status_code == 200
            assert "katex.min.js" in r.text
        assert client.get("/vendor/katex/katex.min.js").status_code == 200
        assert client.get("/vendor/katex/katex.min.css").status_code == 200
        assert (config.WEB / "vendor" / "katex" / "katex.min.js").exists()
