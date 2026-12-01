"""Closed-loop multi-interest Taste engine:
- Immutable TasteSnapshot built outside scoring (keeps scorer strictly read-only)
- Per-Anchor Z-score calibration over stable full-window reference pool
- Dual-channel Macro (topic + paper clusters) + Micro (soft-saturated highlights/comments/questions)
- Engagement-gated author affinity & optional budget-capped LLM Taste Judge
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import math
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx
import numpy as np

from . import bridge, config, db, embed, security

log = logging.getLogger("paperscroll.taste")

_JUDGE_RUBRIC_VERSION = "judge-v1"


@dataclass(frozen=True)
class AnchorItem:
    anchor_id: str
    kind: str  # 'topic' | 'paper_cluster' | 'highlight' | 'comment' | 'ai_question'
    vec: np.ndarray
    weight: float
    ref_mean: float
    ref_std: float
    paper_title: str = ""
    text: str = ""
    arxiv_id: str = ""


@dataclass(frozen=True)
class TasteSnapshot:
    gen_id: str
    dim: int
    index_snapshot: embed.IndexSnapshot
    profile: dict
    macro_anchors: tuple[AnchorItem, ...] = ()
    micro_anchors: tuple[AnchorItem, ...] = ()
    qa_anchors: tuple[AnchorItem, ...] = ()
    neg_vec: np.ndarray | None = None
    neg_ref_mean: float = 0.0
    neg_ref_std: float = 1.0
    author_weights: dict[str, float] = field(default_factory=dict)
    negative_keywords: tuple[str, ...] = ()
    taste_gen_hash: str = ""


def _days_ago(ts_str: str | None, now_ts: float) -> float:
    if not ts_str:
        return 0.0
    try:
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return max(0.0, (now_ts - dt.timestamp()) / 86400.0)
    except Exception:
        return 0.0


def _decay(ts_str: str | None, now_ts: float, half_scale_days: float = 30.0) -> float:
    return math.exp(-_days_ago(ts_str, now_ts) / half_scale_days)


def _norm_vec(v: np.ndarray) -> np.ndarray:
    n = float(np.linalg.norm(v))
    return (v / max(n, 1e-9)).astype(np.float32)


def _ref_stats_for_vec(vec: np.ndarray, M: np.ndarray) -> tuple[float, float]:
    if M.shape[0] == 0:
        return 0.0, 1.0
    sims = M @ vec
    std = float(sims.std())
    return float(sims.mean()), (std if std > 1e-5 else 1.0)


def sync_topic_anchors(topic_text: str, keywords_text: str = "") -> list[str]:
    """Split multi-line topics into explicit macro anchors in taste_anchors and embed them outside scoring."""
    lines = [ln.strip() for ln in re.split(r"[\r\n]+", topic_text or "") if ln.strip()]
    if not lines and (keywords_text or "").strip():
        lines = [(keywords_text or "").strip()]

    now = db.now_iso()
    active_ids: list[str] = []
    desired: dict[str, str] = {}
    for line in lines[:12]:
        slug = hashlib.sha1(line.lower().encode("utf-8")).hexdigest()[:12]
        aid = f"topic:{slug}"
        desired[aid] = line
        active_ids.append(aid)

    with db.writer() as con:
        existing = {
            r["id"]: r["text"]
            for r in con.execute("SELECT id, text FROM taste_anchors WHERE kind='topic'")
        }
        stale = set(existing) - set(desired)
        if stale:
            q = ",".join("?" * len(stale))
            con.execute(f"DELETE FROM anchor_embeddings WHERE anchor_id IN ({q})", list(stale))
            con.execute(f"DELETE FROM taste_anchors WHERE id IN ({q})", list(stale))
        for aid, txt in desired.items():
            if aid in existing and existing[aid] != txt:
                con.execute("DELETE FROM anchor_embeddings WHERE anchor_id=?", (aid,))
            con.execute(
                "INSERT INTO taste_anchors(id, bound_identity, kind, arxiv_id, academate_paper_id, "
                "paper_title, text, weight, active, updated_at) VALUES(?,NULL,'topic',NULL,NULL,'',?,1.0,1,?) "
                "ON CONFLICT(id) DO UPDATE SET text=excluded.text, active=1, updated_at=excluded.updated_at",
                (aid, txt, now),
            )

    if desired:
        embed.embed_anchors_pending()
        embed.refresh_anchor_ref_stats()
    return active_ids


def _greedy_cluster(
    vecs: list[np.ndarray],
    weights: list[float],
    *,
    max_clusters: int = 6,
    merge_cos: float = 0.78,
) -> list[tuple[np.ndarray, float]]:
    """Weighted greedy cosine clustering so multi-topic feedback forms distinct centroids without collapsing."""
    if not vecs:
        return []
    order = sorted(range(len(vecs)), key=lambda i: weights[i], reverse=True)
    clusters: list[tuple[np.ndarray, float]] = []
    for i in order:
        v, w = vecs[i], weights[i]
        placed = False
        best_c, best_sim = -1, -1.0
        for ci, (cv, _cw) in enumerate(clusters):
            sim = float(np.dot(cv, v))
            if sim > best_sim:
                best_sim, best_c = sim, ci
        if best_c >= 0 and best_sim >= merge_cos:
            cv, cw = clusters[best_c]
            clusters[best_c] = (_norm_vec(cv * cw + v * w), cw + w)
            placed = True
        if not placed:
            if len(clusters) < max_clusters:
                clusters.append((v, w))
            elif best_c >= 0:
                cv, cw = clusters[best_c]
                clusters[best_c] = (_norm_vec(cv * cw + v * w), cw + w)
    return clusters


def _dedupe_micro_anchors(items: list[AnchorItem], *, merge_cos: float = 0.92, limit: int = 40) -> list[AnchorItem]:
    """Deduplicate near-identical micro anchors (cos > 0.92), keeping highest-weight representative."""
    ranked = sorted(items, key=lambda a: a.weight, reverse=True)
    kept: list[AnchorItem] = []
    for item in ranked:
        if any(float(np.dot(item.vec, k.vec)) > merge_cos for k in kept):
            continue
        kept.append(item)
        if len(kept) >= limit:
            break
    return kept


def _compute_author_weights(con, identity: str | None) -> dict[str, float]:
    """Activate paper_author_edges ONLY for papers with positive engagement (favorite, annotations, or like/save)."""
    if not identity:
        return {}
    rows = con.execute(
        "SELECT e.author_norm, e.edge_kind, COUNT(DISTINCT e.academate_paper_id) AS cnt "
        "FROM paper_author_edges e "
        "JOIN paper_links pl ON pl.bound_identity=e.bound_identity AND pl.academate_paper_id=e.academate_paper_id "
        "LEFT JOIN interactions i ON i.id = pl.arxiv_id "
        "WHERE e.bound_identity=? "
        "  AND (pl.user_ann_count > 0 OR pl.is_favorite = 1 "
        "       OR (pl.progress_observed = 1 AND pl.progress >= 0.5) "
        "       OR COALESCE(i.liked, 0) = 1 OR COALESCE(i.saved, 0) = 1) "
        "GROUP BY e.author_norm, e.edge_kind",
        (identity,),
    ).fetchall()
    scores: dict[str, float] = {}
    for r in rows:
        base = 0.35 if r["edge_kind"] == "paper_author" else 0.12
        scores[r["author_norm"]] = min(0.8, scores.get(r["author_norm"], 0.0) + base * math.log1p(r["cnt"]))
    return scores


def build_snapshot(profile: dict, *, cfg: dict | None = None) -> TasteSnapshot:
    """Prepare all vectors, reference stats, clusters, and author weights outside the read-only scorer."""
    c = cfg or config.load()
    tcfg = c.get("taste") or {}
    now_ts = datetime.now(UTC).timestamp()

    idx_snap = embed.INDEX.snapshot()
    gen_id = idx_snap.gen_id
    dim = idx_snap.dim
    M = idx_snap.M
    M_cal = idx_snap.window_matrix(int(c.get("window_days", 90)))
    pos = idx_snap.pos

    ident = bridge.bound_identity()
    con = db.connect()
    try:
        # 1. Load active anchors with embeddings for active gen_id.
        arows = con.execute(
            "SELECT a.id, a.kind, a.arxiv_id, a.paper_title, a.text, a.weight, a.updated_at, "
            "       ae.emb, ae.ref_mean, ae.ref_std "
            "FROM taste_anchors a "
            "JOIN anchor_embeddings ae ON ae.anchor_id = a.id AND ae.gen_id = ? "
            "WHERE a.active = 1 AND (a.bound_identity IS NULL OR a.bound_identity = ?)",
            (gen_id, ident or ""),
        ).fetchall()

        # 2. Load paper-level positive & negative interactions + AcadeMate deep signals.
        inter_rows = con.execute("SELECT * FROM interactions").fetchall()
        link_rows = (
            con.execute("SELECT * FROM paper_links WHERE bound_identity=?", (ident,)).fetchall()
            if ident
            else []
        )
        # Implicit dwell signals from events table (view >= 15s, skip < 1.5s).
        view_rows = con.execute(
            "SELECT id, MAX(dwell) AS max_dwell, MAX(ts) AS last_ts FROM events "
            "WHERE kind='view' AND dwell >= 15.0 GROUP BY id"
        ).fetchall()
        skip_rows = con.execute(
            "SELECT id, COUNT(*) AS cnt, MAX(ts) AS last_ts FROM events "
            "WHERE kind='skip' GROUP BY id HAVING cnt >= 2"
        ).fetchall()

        author_weights = _compute_author_weights(con, ident)
    finally:
        con.close()

    macro: list[AnchorItem] = []
    micro_raw: list[AnchorItem] = []

    for r in arows:
        arr = np.frombuffer(r["emb"], dtype=np.float32)
        if arr.shape[0] != dim:
            continue
        rmean = r["ref_mean"]
        rstd = r["ref_std"]
        if rmean is None or rstd is None or rstd <= 1e-5:
            rmean, rstd = _ref_stats_for_vec(arr, M_cal)
        kind = r["kind"]
        if kind == "topic":
            macro.append(
                AnchorItem(
                    anchor_id=r["id"],
                    kind="topic",
                    vec=arr,
                    weight=float(r["weight"]),
                    ref_mean=float(rmean),
                    ref_std=float(rstd),
                    text=r["text"],
                )
            )
        else:
            kind_mult = {"ai_question": 1.35, "comment": 1.05, "highlight": 0.85}.get(kind, 0.85)
            eff_w = float(r["weight"]) * kind_mult * _decay(r["updated_at"], now_ts, 45.0)
            micro_raw.append(
                AnchorItem(
                    anchor_id=r["id"],
                    kind=kind,
                    vec=arr,
                    weight=eff_w,
                    ref_mean=float(rmean),
                    ref_std=float(rstd),
                    paper_title=r["paper_title"] or "",
                    text=r["text"],
                    arxiv_id=r["arxiv_id"] or "",
                )
            )

    # 3. Aggregate paper-level positive & negative feedback weights.
    pos_weights: dict[str, float] = {}
    neg_weights: dict[str, float] = {}
    hidden_ids: set[str] = set()

    for r in inter_rows:
        pid = r["id"]
        d = _decay(r["updated"], now_ts, 30.0)
        if r["hidden"]:
            hidden_ids.add(pid)
            neg_weights[pid] = neg_weights.get(pid, 0.0) + 0.5 * d
            continue
        w = 0.0
        if r["comment"] and str(r["comment"]).strip():
            w += 1.3
        if r["saved"]:
            w += 1.0
        if r["liked"]:
            w += 0.7
        if w > 0:
            pos_weights[pid] = pos_weights.get(pid, 0.0) + w * d

    for r in view_rows:
        pid = r["id"]
        if pid not in hidden_ids and pid not in pos_weights:
            pos_weights[pid] = 0.2 * _decay(r["last_ts"], now_ts, 21.0)

    for r in skip_rows:
        pid = r["id"]
        if pid not in pos_weights:
            neg_weights[pid] = neg_weights.get(pid, 0.0) + 0.08 * _decay(r["last_ts"], now_ts, 14.0)

    abandoned_penalty_on = bool(tcfg.get("enable_abandoned_import_penalty", False))
    for r in link_rows:
        pid = r["arxiv_id"]
        if pid in hidden_ids:
            continue
        d = _decay(r["updated_at"], now_ts, 45.0)
        ann_c = int(r["user_ann_count"] or 0)
        qa_c = int(r["user_qa_count"] or 0)
        fav = bool(r["is_favorite"])
        obs = bool(r["progress_observed"])
        prog = r["progress"]

        w = 0.0
        if ann_c >= 3 or qa_c >= 2:
            w = max(w, 2.5)
        elif ann_c >= 1 or fav:
            w = max(w, 1.3)
        if obs and prog is not None and prog >= 0.7:
            w = max(w, 2.0)

        if w > 0:
            pos_weights[pid] = max(pos_weights.get(pid, 0.0), w * d)
        elif (
            abandoned_penalty_on
            and r["source_origin"] == "radar"
            and obs
            and prog is not None
            and prog < 0.1
            and ann_c == 0
            and not fav
            and _days_ago(r["created_at"], now_ts) >= 7.0
        ):
            neg_weights[pid] = neg_weights.get(pid, 0.0) + 0.25

    pos_vecs, pos_ws = [], []
    for pid, w in pos_weights.items():
        idx = pos.get(pid)
        if idx is not None and w > 0:
            pos_vecs.append(M[idx])
            pos_ws.append(w)

    for ci, (cvec, cw) in enumerate(_greedy_cluster(pos_vecs, pos_ws, max_clusters=6)):
        rmean, rstd = _ref_stats_for_vec(cvec, M_cal)
        macro.append(
            AnchorItem(
                anchor_id=f"cluster:{ci}",
                kind="paper_cluster",
                vec=cvec,
                weight=min(1.3, 0.85 + 0.15 * math.log1p(cw)),
                ref_mean=rmean,
                ref_std=rstd,
            )
        )

    neg_vec = None
    neg_mean, neg_std = 0.0, 1.0
    nvecs, nws = [], []
    for pid, w in neg_weights.items():
        idx = pos.get(pid)
        if idx is not None and w > 0:
            nvecs.append(M[idx])
            nws.append(w)
    if nvecs:
        warr = np.array(nws, dtype=np.float32)[:, None]
        neg_vec = _norm_vec((np.vstack(nvecs) * warr).sum(axis=0))
        neg_mean, neg_std = _ref_stats_for_vec(neg_vec, M_cal)

    micro = _dedupe_micro_anchors(micro_raw, merge_cos=0.92, limit=40)
    qa_only = tuple(a for a in micro if a.kind == "ai_question")

    raw_neg_kw = (tcfg.get("negative_keywords") or "") + "," + (profile.get("negative_keywords") or "")
    neg_kws = tuple(dict.fromkeys(k.strip().lower() for k in re.split(r"[,，;；\n]", raw_neg_kw) if k.strip()))

    # Include quantized preference vectors & author weights so feedback changes invalidate Judge cache.
    def _vhash(v: np.ndarray | None) -> str:
        if v is None:
            return ""
        return hashlib.sha1(np.round(v, 4).astype(np.float32).tobytes()).hexdigest()[:10]

    sig_payload = json.dumps(
        {
            "gen_id": gen_id,
            "topic": profile.get("topic", ""),
            "keywords": profile.get("keywords", ""),
            "macro": [(a.anchor_id, round(a.weight, 2), _vhash(a.vec)) for a in macro],
            "micro": [(a.anchor_id, round(a.weight, 2), _vhash(a.vec)) for a in micro],
            "neg_vec": _vhash(neg_vec),
            "authors": sorted((k, round(v, 2)) for k, v in author_weights.items()),
            "neg": sorted(neg_kws),
        },
        sort_keys=True,
    )
    taste_hash = hashlib.sha256(sig_payload.encode()).hexdigest()[:16]

    return TasteSnapshot(
        gen_id=gen_id,
        dim=dim,
        index_snapshot=idx_snap,
        profile=profile,
        macro_anchors=tuple(macro),
        micro_anchors=tuple(micro),
        qa_anchors=qa_only,
        neg_vec=neg_vec,
        neg_ref_mean=neg_mean,
        neg_ref_std=neg_std,
        author_weights=author_weights,
        negative_keywords=neg_kws,
        taste_gen_hash=taste_hash,
    )


def score_semantic(
    M: np.ndarray,
    snapshot: TasteSnapshot,
    *,
    micro_z_threshold: float = 2.0,
    qa_urgent_z: float = 3.5,
    qa_urgent_cos: float = 0.72,
) -> dict:
    """Compute Per-Anchor Z-score calibrated Macro + soft-saturated Micro scores and separate raw QA similarity."""
    n = M.shape[0]
    if n == 0:
        empty_f = np.zeros(0, dtype=np.float64)
        return {
            "sem_total": empty_f,
            "macro_z": empty_f,
            "micro_boost": empty_f,
            "micro_z": empty_f,
            "raw_qa_cos": empty_f,
            "qa_z": empty_f,
            "qa_urgent": np.zeros(0, dtype=bool),
            "best_macro_idx": np.full(0, -1, dtype=np.int32),
            "best_micro_idx": np.full(0, -1, dtype=np.int32),
            "best_qa_idx": np.full(0, -1, dtype=np.int32),
            "micro_driven": np.zeros(0, dtype=bool),
        }

    macro_z = np.zeros(n, dtype=np.float64)
    best_macro_idx = np.full(n, -1, dtype=np.int32)
    if snapshot.macro_anchors:
        Qm = np.vstack([a.vec for a in snapshot.macro_anchors])
        means = np.array([a.ref_mean for a in snapshot.macro_anchors], dtype=np.float64)
        stds = np.array([max(a.ref_std, 1e-5) for a in snapshot.macro_anchors], dtype=np.float64)
        ws = np.array([a.weight for a in snapshot.macro_anchors], dtype=np.float64)
        raw_m = M @ Qm.T  # (N, Km)
        z_m = (raw_m - means) / stds
        weighted_m = z_m * np.minimum(ws, 1.25)
        best_macro_idx = np.argmax(weighted_m, axis=1).astype(np.int32)
        macro_z = weighted_m[np.arange(n), best_macro_idx]

    micro_z = np.zeros(n, dtype=np.float64)
    micro_boost = np.zeros(n, dtype=np.float64)
    best_micro_idx = np.full(n, -1, dtype=np.int32)
    if snapshot.micro_anchors:
        Qu = np.vstack([a.vec for a in snapshot.micro_anchors])
        means = np.array([a.ref_mean for a in snapshot.micro_anchors], dtype=np.float64)
        stds = np.array([max(a.ref_std, 1e-5) for a in snapshot.micro_anchors], dtype=np.float64)
        gammas = np.array(
            [min(1.4, 0.45 + 0.45 * a.weight) for a in snapshot.micro_anchors], dtype=np.float64
        )
        raw_u = M @ Qu.T
        z_u = (raw_u - means) / stds
        # Soft-saturated logarithmic boost strictly above threshold tau; prevents linear runaway and K inflation.
        excess = np.maximum(0.0, z_u - micro_z_threshold)
        boosts = gammas * np.log1p(excess)
        best_micro_idx = np.argmax(boosts, axis=1).astype(np.int32)
        micro_boost = boosts[np.arange(n), best_micro_idx]
        micro_z = z_u[np.arange(n), best_micro_idx]

    # Dedicated raw QA cosine + QA z-score channel (never conflated with general topics).
    raw_qa_cos = np.zeros(n, dtype=np.float64)
    qa_z = np.zeros(n, dtype=np.float64)
    best_qa_idx = np.full(n, -1, dtype=np.int32)
    qa_urgent = np.zeros(n, dtype=bool)
    if snapshot.qa_anchors:
        Qq = np.vstack([a.vec for a in snapshot.qa_anchors])
        means = np.array([a.ref_mean for a in snapshot.qa_anchors], dtype=np.float64)
        stds = np.array([max(a.ref_std, 1e-5) for a in snapshot.qa_anchors], dtype=np.float64)
        raw_q = M @ Qq.T
        z_q = (raw_q - means) / stds
        best_qa_idx = np.argmax(z_q, axis=1).astype(np.int32)
        rows_ar = np.arange(n)
        raw_qa_cos = raw_q[rows_ar, best_qa_idx]
        qa_z = z_q[rows_ar, best_qa_idx]
        qa_urgent = (qa_z >= qa_urgent_z) & (raw_qa_cos >= qa_urgent_cos)

    neg_pen = np.zeros(n, dtype=np.float64)
    if snapshot.neg_vec is not None:
        z_neg = ((M @ snapshot.neg_vec) - snapshot.neg_ref_mean) / max(snapshot.neg_ref_std, 1e-5)
        neg_pen = 0.45 * np.maximum(0.0, z_neg)

    # Strong QA hits receive a single-channel lift so rare exact matches are never suppressed by mediocre macro scores.
    qa_lift = np.where(qa_urgent, 1.0, 0.0)
    sem_total = macro_z + micro_boost + qa_lift - neg_pen
    micro_driven = (micro_boost > 0.35) & (macro_z < 1.2)

    return {
        "sem_total": sem_total,
        "macro_z": macro_z,
        "micro_boost": micro_boost,
        "micro_z": micro_z,
        "raw_qa_cos": raw_qa_cos,
        "qa_z": qa_z,
        "qa_urgent": qa_urgent,
        "best_macro_idx": best_macro_idx,
        "best_micro_idx": best_micro_idx,
        "best_qa_idx": best_qa_idx,
        "micro_driven": micro_driven,
    }


# ------------------------------------------------------------------ optional bounded LLM Taste Judge

def _is_local_url(url: str, trusted_local_hosts: list[str] | tuple[str, ...] = ()) -> bool:
    """Strictly parse URL hostname; only exact loopback or explicitly trusted local hosts qualify."""
    try:
        p = urlsplit((url or "").strip())
    except Exception:
        return False
    if p.scheme not in {"http", "https"} or not p.hostname:
        return False
    host = p.hostname.lower().rstrip(".")
    if host == "localhost":
        return True
    try:
        if ipaddress.ip_address(host).is_loopback:
            return True
    except ValueError:
        pass
    trusted = {str(h).strip().lower().rstrip(".") for h in (trusted_local_hosts or ()) if str(h).strip()}
    return host in trusted


def judge_candidates(
    papers: list[dict],
    snapshot: TasteSnapshot,
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, dict]:
    """Optional Stage-2 LLM Taste Judge with full cache key, per-attempt budget caps, and CPU fallback."""
    cfg = config.load()
    jcfg = cfg.get("llm_judge") or {}
    if not jcfg.get("enabled") or not jcfg.get("api_base") or not jcfg.get("model"):
        return {}

    provider = str(jcfg.get("provider") or "openai_compatible")
    model_name = str(jcfg["model"])
    api_base = str(jcfg["api_base"]).rstrip("/")
    manifesto = (jcfg.get("manifesto") or "").strip()
    trusted_local = jcfg.get("trusted_local_hosts") or []
    allow_priv = bool(jcfg.get("allow_private_notes_to_remote_llm", False)) or _is_local_url(api_base, trusted_local)

    api_key = ""
    if jcfg.get("api_key_enc"):
        try:
            api_key = security.decrypt_secret(jcfg["api_key_enc"], aad="llm_judge_key")
        except Exception:
            log.warning("Failed to decrypt llm_judge api key")

    rubric = (
        f"v={_JUDGE_RUBRIC_VERSION}\n"
        f"topic={snapshot.profile.get('topic', '')}\n"
        f"keywords={snapshot.profile.get('keywords', '')}\n"
        f"manifesto={manifesto}"
    )
    if allow_priv and snapshot.micro_anchors:
        notes = "\n".join(f"- [{a.kind}] {a.text[:160]}" for a in snapshot.micro_anchors[:8])
        rubric += f"\nprivate_notes:\n{notes}"
    rubric_hash = hashlib.sha256(rubric.encode("utf-8")).hexdigest()[:16]

    max_cands = max(1, min(50, int(jcfg.get("max_candidates", 25))))
    max_daily = max(0, int(jcfg.get("max_daily_calls", 30)))
    max_in_chars = max(400, int(jcfg.get("max_input_tokens", 1200)) * 4)
    max_out_tokens = max(80, min(1000, int(jcfg.get("max_output_tokens", 300))))
    timeout_s = max(5, min(60, int(jcfg.get("timeout_seconds", 20))))
    max_retries = max(0, min(2, int(jcfg.get("max_retries", 1))))
    max_conc = max(1, min(4, int(jcfg.get("max_concurrency", 2))))

    target = papers[:max_cands]
    results: dict[str, dict] = {}
    todo: list[dict] = []

    con = db.connect()
    try:
        for p in target:
            ver = int(p.get("version") or 1)
            row = con.execute(
                "SELECT score, reason_zh, tags_json FROM llm_judgments "
                "WHERE arxiv_id=? AND paper_version=? AND provider=? AND model=? "
                "AND rubric_hash=? AND taste_gen_hash=?",
                (p["id"], ver, provider, model_name, rubric_hash, snapshot.taste_gen_hash),
            ).fetchone()
            if row:
                results[p["id"]] = {
                    "score": float(row["score"]),
                    "reason_zh": row["reason_zh"],
                    "tags": json.loads(row["tags_json"] or "[]"),
                    "cached": True,
                }
            else:
                todo.append(p)
    finally:
        con.close()

    if not todo:
        return results

    system_prompt = (
        "You are a strict research taste evaluator. Score the candidate arXiv paper from 1.0 to 10.0 "
        "against the researcher's topic and manifesto. Return ONLY JSON: "
        '{"score": number, "reason_zh": "一句简明中文推荐或过滤理由", "tags": ["tag1"]}.'
    )

    def _eval_one(p: dict) -> tuple[str, dict | None]:
        user_prompt = (
            f"Researcher profile:\n{rubric[:max_in_chars // 2]}\n\n"
            f"Candidate paper ({p['id']}):\n"
            f"Title: {p.get('title', '')}\n"
            f"Abstract: {(p.get('abstract') or '')[:max_in_chars // 2]}"
        )
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {
            "model": model_name,
            "temperature": 0.1,
            "max_tokens": max_out_tokens,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        kwargs: dict = {"timeout": timeout_s, "headers": headers}
        if transport is not None:
            kwargs["transport"] = transport

        for attempt in range(max_retries + 1):
            # Reserve budget for EVERY network attempt so retries cannot exceed max_daily_calls.
            try:
                bridge.reserve_budget("llm_judge", max_daily, cfg=cfg)
            except bridge.BudgetExceededError:
                return p["id"], None
            try:
                with httpx.Client(**kwargs) as cli:
                    r = cli.post(f"{api_base}/chat/completions", json=payload)
                if r.status_code in (400, 401, 403):
                    return p["id"], None
                if r.status_code != 200:
                    continue
                content = r.json()["choices"][0]["message"]["content"]
                parsed = json.loads(content)
                score = max(1.0, min(10.0, float(parsed["score"])))
                reason = str(parsed.get("reason_zh") or "").strip()[:240]
                tags = [str(t)[:32] for t in (parsed.get("tags") or [])[:5]]
                ver = int(p.get("version") or 1)
                with db.writer() as w:
                    w.execute(
                        "INSERT OR REPLACE INTO llm_judgments("
                        "arxiv_id, paper_version, provider, model, rubric_hash, taste_gen_hash, "
                        "score, reason_zh, tags_json, created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (
                            p["id"],
                            ver,
                            provider,
                            model_name,
                            rubric_hash,
                            snapshot.taste_gen_hash,
                            score,
                            reason,
                            json.dumps(tags, ensure_ascii=False),
                            db.now_iso(),
                        ),
                    )
                return p["id"], {"score": score, "reason_zh": reason, "tags": tags, "cached": False, "used_private": allow_priv}
            except Exception as ex:
                log.warning("LLM judge error for %s (attempt %d): %r", p["id"], attempt + 1, ex)
        return p["id"], None

    with ThreadPoolExecutor(max_workers=max_conc) as pool:
        for pid, res in pool.map(_eval_one, todo):
            if res is not None:
                results[pid] = res
    return results
