"""Tests for Phase 2/4 taste & ranking:
- Per-Anchor Z-score dual-channel fusion, multi-line topics, strict display diversity quotas
- Pure read-only deterministic scorer (zero seen writes)
- Immutable generation-consistent IndexSnapshot across atomic rebuilds
- Strict local LLM URL guard, per-attempt Judge daily budget cap, feedback-aware taste_gen_hash
"""
from __future__ import annotations

import json
import threading

import httpx
import numpy as np
from fastapi.testclient import TestClient

from paperscroll import arxiv, config, db, embed, main, rank, taste


def _seed_corpus():
    now = db.now_iso()
    papers = [
        ("2611.00001", "Bimanual Diffusion Policy for Dexterous Manipulation", "We train a bimanual robot manipulation diffusion policy with tactile feedback."),
        ("2611.00002", "VLA Vision Language Action Policy for Robotics", "A vision language action foundation model for robotic arm control."),
        ("2611.00003", "Sparse KV-Cache Eviction for Long Chain-of-Thought Reasoning", "Sparse KV cache eviction for long chain of thought reasoning attention sink."),
        ("2611.00004", "Speculative Decoding for Faster LLM Serving", "Parallel draft verification accelerates autoregressive transformer decoding latency."),
        ("2611.00005", "General Survey of Large Language Models and Inference Latency", "A broad overview of large language models, transformer inference latency, and scaling."),
        ("2611.00006", "Medical Image Segmentation with UNet", "Standard clinical MRI segmentation benchmark."),
        ("2611.00007", "Graph Neural Networks for Molecular Docking", "Equivariant message passing for protein ligand binding affinity."),
        ("2611.00008", "Tactile Bimanual Manipulation via Diffusion Policy", "Bimanual dexterous robot manipulation using diffusion policy and force sensors."),
        ("2611.00009", "Force-Aware Bimanual Diffusion Policy Control", "Bimanual robot manipulation diffusion policy achieving 92% success."),
        ("2611.00010", "Bimanual Manipulation Diffusion Policy Benchmark", "Evaluating bimanual robot diffusion policy on tabletop tasks."),
    ]
    for pid, title, abstract in papers:
        arxiv.upsert_paper_record(
            {"id": pid, "version": 1, "title": title, "abstract": abstract, "authors": ["Author A"], "categories": ["cs.AI"], "published": now},
            source="arxiv",
        )
    embed.embed_pending(None, None)
    embed.INDEX.reload()


def test_per_anchor_zscore_multi_topic_strict_diversity_quotas_and_readonly_scorer(isolated_env):
    _seed_corpus()

    rank.set_profile(
        "bimanual diffusion policy manipulation\nlong chain of thought reasoning kv cache",
        "diffusion policy, kv cache",
        {"novelty": "stable", "fit": "balanced", "recency": "any", "quality": "all"},
    )

    now = db.now_iso()
    with db.writer() as con:
        con.execute(
            "INSERT INTO taste_anchors(id, bound_identity, kind, arxiv_id, academate_paper_id, paper_title, text, weight, active, updated_at) "
            "VALUES('hl:generic', NULL, 'highlight', '2611.00005', 'p5', 'Generic Paper', "
            "'large language models transformer inference latency', 1.0, 1, ?)",
            (now,),
        )
        con.execute(
            "INSERT INTO taste_anchors(id, bound_identity, kind, arxiv_id, academate_paper_id, paper_title, text, weight, active, updated_at) "
            "VALUES('qa:specific', NULL, 'ai_question', '2611.00003', 'p3', 'CoT Paper', "
            "'sparse kv cache eviction long chain of thought reasoning attention sink', 1.5, 1, ?)",
            (now,),
        )
    embed.embed_anchors_pending()
    embed.refresh_anchor_ref_stats()

    snap = taste.build_snapshot(rank.get_profile())
    s1 = rank.score_candidates(snap, exclude_seen=True)
    s2 = rank.score_candidates(snap, exclude_seen=True)
    assert np.allclose(s1["score"], s2["score"])
    con = db.connect()
    try:
        seen_count = con.execute("SELECT COUNT(*) c FROM seen").fetchone()["c"]
    finally:
        con.close()
    assert seen_count == 0

    pos = {pid: i for i, pid in enumerate(s1["ids"])}
    assert s1["score"][pos["2611.00003"]] > s1["score"][pos["2611.00005"]]
    assert s1["sem"]["raw_qa_cos"][pos["2611.00003"]] > 0.80
    assert s1["sem"]["raw_qa_cos"][pos["2611.00003"]] > s1["sem"]["raw_qa_cos"][pos["2611.00005"]] + 0.50

    # Strict diversity quota check: count EVERY slot against max_per_anchor_cluster=2!
    cfg = config.load()
    cfg["taste"]["max_per_anchor_cluster"] = 2
    cfg["taste"]["max_micro_only_per_batch"] = 2
    config.save(cfg)

    picked, _, why = rank.feed(n=6)
    assert "2611.00003" in picked
    assert why["2611.00003"].get("anchor_kind") == "ai_question"

    # Verify strict cluster quota NEVER exceeded across the entire returned batch!
    cluster_counts: dict[str, int] = {}
    micro_only_cnt = 0
    for pid in picked:
        ii = pos[pid]
        is_u = bool(s1["sem"]["micro_driven"][ii])
        mi = int(s1["sem"]["best_micro_idx"][ii])
        ma = int(s1["sem"]["best_macro_idx"][ii])
        ckey = f"u:{mi}" if (is_u and mi >= 0) else (f"m:{ma}" if ma >= 0 else "none")
        if is_u:
            micro_only_cnt += 1
        if ckey != "none":
            cluster_counts[ckey] = cluster_counts.get(ckey, 0) + 1
    assert micro_only_cnt <= 2
    assert all(cnt <= 2 for cnt in cluster_counts.values())

    # Taste gen hash MUST change when new like feedback shifts cluster vectors!
    h_before = snap.taste_gen_hash
    with db.writer() as con:
        con.execute("INSERT INTO interactions(id, liked, updated) VALUES('2611.00007', 1, ?)", (db.now_iso(),))
    snap_after = taste.build_snapshot(rank.get_profile())
    assert snap_after.taste_gen_hash != h_before


def test_atomic_embedding_generation_switch_and_inflight_reader_consistency(isolated_env):
    _seed_corpus()
    rank.set_profile("bimanual diffusion policy", "", {})
    old_gen = embed.active_generation()
    assert old_gen["dim"] == 32

    # Capture an immutable TasteSnapshot BEFORE rebuild!
    inflight_snap = taste.build_snapshot(rank.get_profile())

    # Interrupted rebuild MUST keep old generation active without corrupting INDEX.
    stop_now = threading.Event()
    stop_now.set()
    res_abort = embed.rebuild_generation("test-model-48d", stop_event=stop_now)
    assert res_abort["published"] is False
    assert embed.active_generation()["gen_id"] == old_gen["gen_id"]
    assert embed.INDEX.dim == 32

    # Full rebuild publishes atomically to 48-d!
    res_ok = embed.rebuild_generation("test-model-48d")
    assert res_ok["published"] is True
    assert res_ok["dim"] == 48
    assert embed.active_generation()["dim"] == 48
    assert embed.INDEX.dim == 48

    # In-flight reader using OLD 32-d TasteSnapshot MUST still score cleanly WITHOUT ValueError!
    s_old = rank.score_candidates(inflight_snap)
    assert len(s_old["ids"]) == 10

    # New reader uses new 48-d snapshot cleanly!
    s_new = rank.score_candidates(taste.build_snapshot(rank.get_profile()))
    assert len(s_new["ids"]) == 10


def test_llm_judge_strict_local_url_guard_and_retry_budget_cap(isolated_env):
    _seed_corpus()
    rank.set_profile("bimanual diffusion policy", "", {})

    # C3: Substring spoofing URLs MUST NOT qualify as local!
    assert taste._is_local_url("https://ollama.example.com/v1") is False
    assert taste._is_local_url("https://example.com/localhost") is False
    assert taste._is_local_url("https://127.0.0.1.attacker.example/v1") is False
    assert taste._is_local_url("http://127.0.0.1:11434/v1") is True
    assert taste._is_local_url("http://localhost:11434/v1") is True
    assert taste._is_local_url("http://my-ollama-lan:11434/v1", ["my-ollama-lan"]) is True

    now = db.now_iso()
    with db.writer() as con:
        con.execute(
            "INSERT INTO taste_anchors(id, bound_identity, kind, arxiv_id, academate_paper_id, paper_title, text, weight, active, updated_at) "
            "VALUES('qa:secret', NULL, 'ai_question', '2611.00001', 'p1', 'Secret', 'PRIVATE_LAB_IDEA_XYZ', 1.5, 1, ?)",
            (now,),
        )
    embed.embed_anchors_pending()
    embed.refresh_anchor_ref_stats()

    cfg = config.load()
    cfg["llm_judge"]["enabled"] = True
    # Spoofed remote URL containing "ollama" -> MUST NOT receive PRIVATE_LAB_IDEA_XYZ!
    cfg["llm_judge"]["api_base"] = "https://ollama.example.com/v1"
    cfg["llm_judge"]["model"] = "gpt-4o-mini"
    cfg["llm_judge"]["allow_private_notes_to_remote_llm"] = False
    cfg["llm_judge"]["max_daily_calls"] = 1
    cfg["llm_judge"]["max_retries"] = 2
    config.save(cfg)

    seen_prompts: list[str] = []
    calls = {"n": 0}

    def _malformed_llm(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        body = json.loads(req.content)
        seen_prompts.append(body["messages"][1]["content"])
        # Return malformed JSON content to trigger retry attempt!
        return httpx.Response(200, json={"choices": [{"message": {"content": "NOT_JSON"}}]})

    snap = taste.build_snapshot(rank.get_profile())
    cands = [
        {"id": "2611.00001", "version": 1, "title": "Bimanual Diffusion", "abstract": "Robotic manipulation."},
    ]
    taste.judge_candidates(cands, snap, transport=httpx.MockTransport(_malformed_llm))
    # M23: max_daily_calls=1 MUST cap total HTTP requests at 1 even with max_retries=2!
    assert calls["n"] == 1
    # C3: Private note MUST NOT have been sent to https://ollama.example.com/v1!
    assert "PRIVATE_LAB_IDEA_XYZ" not in seen_prompts[0]


def test_seed_papers_extraction_api_and_judge_config_endpoints(isolated_env, monkeypatch):
    # 1) extract_arxiv_ids handles bare IDs, versions, abs/pdf/html URLs, DOIs, BibTeX, legacy IDs, and rejects bogus numbers.
    raw = """
    2303.04137v2
    https://arxiv.org/abs/2402.03300
    https://arxiv.org/pdf/2405.12345.pdf
    @misc{foo, eprint = {2402.03300}, doi = {10.48550/arXiv.2501.00001}}
    cs/0601001v1
    not-an-id: 1234.56789 2024.99999 0501.12345 2401.123456
    """
    extracted = arxiv.extract_arxiv_ids(raw)
    assert extracted == ["2303.04137", "2402.03300", "2405.12345", "2501.00001", "cs/0601001"]

    # 2) POST /api/taste/seed-papers fetches, embeds, marks interactions (skipping unfound IDs), and updates Taste!
    now = db.now_iso()
    fake_catalog = {
        "2303.04137": {
            "id": "2303.04137",
            "version": 1,
            "title": "Diffusion Policy: Visuomotor Policy Learning via Action Diffusion",
            "abstract": "We introduce Diffusion Policy for bimanual robotic manipulation.",
            "authors": [{"name": "Cheng Chi", "aff": []}],
            "categories": ["cs.RO"],
            "primary_cat": "cs.RO",
            "published": now,
            "updated": now,
            "comment": None,
            "journal_ref": None,
            "doi": None,
        },
        "2402.03300": {
            "id": "2402.03300",
            "version": 1,
            "title": "DeepSeekMath: Pushing the Limits of Mathematical Reasoning",
            "abstract": "Group Relative Policy Optimization improves LLM mathematical reasoning.",
            "authors": [{"name": "Zhihong Shao", "aff": []}],
            "categories": ["cs.CL"],
            "primary_cat": "cs.CL",
            "published": now,
            "updated": now,
            "comment": None,
            "journal_ref": None,
            "doi": None,
        },
    }
    monkeypatch.setattr(
        "paperscroll.arxiv.fetch_by_ids",
        lambda ids, client=None: [dict(fake_catalog[i]) for i in ids if i in fake_catalog],
    )

    app = main.create_app(enable_background=False)
    with TestClient(app) as client:
        assert client.post("/api/taste/seed-papers", json={"text": "no valid ids here"}).status_code == 400
        assert client.post("/api/taste/seed-papers", json={"text": "2303.04137", "mark": "bad"}).status_code == 400

        res = client.post(
            "/api/taste/seed-papers",
            json={
                "text": "https://arxiv.org/abs/2303.04137\n@misc{a, eprint={2402.03300}}\n2509.99999",
                "mark": "both",
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["requested"] == 3
        assert body["found_ids"] == ["2303.04137", "2402.03300"]
        assert body["missing_ids"] == ["2509.99999"]
        assert body["newly_fetched"] == 2
        assert body["embedded"] == 2

        # Found seeds are indexed + marked liked & saved; unfound ID has no dangling interaction!
        assert "2303.04137" in embed.INDEX.pos
        assert "2402.03300" in embed.INDEX.pos
        con = db.connect()
        try:
            inters = {r["id"]: (r["liked"], r["saved"]) for r in con.execute("SELECT id, liked, saved FROM interactions")}
        finally:
            con.close()
        assert inters == {"2303.04137": (1, 1), "2402.03300": (1, 1)}

        # 3) PUT / GET /api/taste/judge persists manifesto, trusted_local_hosts, and encrypted api_key without leaking plaintext.
        jput = client.put(
            "/api/taste/judge",
            json={
                "enabled": True,
                "api_base": "http://127.0.0.1:11434/v1",
                "model": "qwen2.5:14b",
                "api_key": "sk-secret-judge-key-123456",
                "manifesto": "Prefer reproducible algorithms with code.",
                "trusted_local_hosts": ["mac-studio.local"],
                "max_daily_calls": 20,
            },
        )
        assert jput.status_code == 200
        jd = jput.json()
        assert jd["enabled"] is True
        assert jd["has_api_key"] is True
        assert "sk-secret-judge-key-123456" not in json.dumps(jd)
        assert jd["trusted_local_hosts"] == ["mac-studio.local"]
        assert jd["manifesto"] == "Prefer reproducible algorithms with code."

