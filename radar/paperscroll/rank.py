"""Profile management, pure read-only deterministic scoring, diversified feed selection, and card hydration."""
from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime

import numpy as np

from . import bridge, config, db, glance, taste, tiers
from .enrich import comment_venue

DEFAULT_PREFS = {"recency": "fresh", "fit": "balanced", "quality": "all", "novelty": "balanced"}

STOP = set("""a an the and or of for in on to with without by from via using use based towards toward into
over under than this that these those is are be we our their its as at it new novel approach method methods
model models paper study learning especially particularly about more less faster better efficient""".split())

CAT_NAMES = {
    "cs.AI": "AI", "cs.LG": "机器学习", "cs.CV": "视觉", "cs.CL": "NLP", "cs.RO": "机器人", "cs.IR": "检索",
    "cs.SD": "声音", "eess.AS": "语音", "eess.IV": "图像视频", "cs.HC": "人机交互", "cs.MA": "多智能体",
    "cs.NE": "神经进化", "cs.GR": "图形学", "eess.SY": "控制", "cs.SY": "控制", "stat.ML": "统计学习",
}


# ---------------------------------------------------------------- profile

def get_profile() -> dict:
    raw = db.kv_get("profile")
    p = (
        json.loads(raw)
        if raw
        else {"topic": "", "keywords": "", "negative_keywords": "", "prefs": dict(DEFAULT_PREFS)}
    )
    p.setdefault("negative_keywords", "")
    p["prefs"] = {**DEFAULT_PREFS, **(p.get("prefs") or {})}
    return p


def set_profile(topic: str, keywords: str, prefs: dict, negative_keywords: str = "") -> dict:
    p = {
        "topic": (topic or "").strip(),
        "keywords": (keywords or "").strip(),
        "negative_keywords": (negative_keywords or "").strip(),
        "prefs": {**DEFAULT_PREFS, **(prefs or {})},
    }
    db.kv_set("profile", json.dumps(p, ensure_ascii=False))
    taste.sync_topic_anchors(p["topic"], p["keywords"])
    return p


def fts_query(p: dict) -> str:
    terms = []
    for kw in re.split(r"[,，;；\n]", p.get("keywords") or ""):
        kw = kw.strip()
        if kw and re.search(r"[A-Za-z]", kw):
            terms.append('"' + kw.replace('"', "") + '"')
    for w in re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}", p.get("topic") or ""):
        if w.lower() not in STOP:
            terms.append('"' + w + '"')
    return " OR ".join(dict.fromkeys(terms))


def bm25_scores(p: dict, limit: int = 1500) -> dict[str, float]:
    q = fts_query(p)
    if not q:
        return {}
    con = db.connect()
    try:
        rows = con.execute(
            "SELECT papers.id AS id, bm25(fts, 3.0, 1.0) AS s FROM fts JOIN papers ON papers.rid = fts.rowid "
            "WHERE fts MATCH ? ORDER BY s LIMIT ?",
            (q, limit),
        ).fetchall()
    except Exception:
        rows = []
    finally:
        con.close()
    if not rows:
        return {}
    best = -rows[0]["s"] or 1.0
    return {r["id"]: max(0.0, -r["s"] / best) for r in rows}


def _negative_keyword_hits(neg_kws: tuple[str, ...]) -> set[str]:
    if not neg_kws:
        return set()
    terms = ['"' + kw.replace('"', "") + '"' for kw in neg_kws if re.search(r"[A-Za-z0-9]", kw)]
    if not terms:
        return set()
    con = db.connect()
    try:
        rows = con.execute(
            "SELECT papers.id AS id FROM fts JOIN papers ON papers.rid = fts.rowid WHERE fts MATCH ? LIMIT 5000",
            (" OR ".join(terms),),
        ).fetchall()
        return {r["id"] for r in rows}
    except Exception:
        return set()
    finally:
        con.close()


# ---------------------------------------------------------------- pure read-only deterministic scorer

def score_candidates(
    snapshot: taste.TasteSnapshot,
    *,
    window_days: int = 90,
    exclude_seen: bool = True,
    since_hours: float | None = None,
    prefs_override: dict | None = None,
    cfg: dict | None = None,
) -> dict:
    """Strictly read-only, deterministic candidate scoring (zero DB writes, zero randomness)."""
    c = cfg or config.load()
    tcfg = c.get("taste") or {}
    p = snapshot.profile
    prefs = {**DEFAULT_PREFS, **(p.get("prefs") or {}), **(prefs_override or {})}
    bm = bm25_scores(p)
    neg_hit_ids = _negative_keyword_hits(snapshot.negative_keywords)

    con = db.connect()
    try:
        hidden = {r["id"] for r in con.execute("SELECT id FROM interactions WHERE hidden=1")}
        seen = {r["id"] for r in con.execute("SELECT id FROM seen")} if exclude_seen else set()
    finally:
        con.close()
    excluded = hidden | seen

    idx_snap = snapshot.index_snapshot
    ids = list(idx_snap.ids)
    M = idx_snap.M
    pub = idx_snap.pub
    cites = idx_snap.cites
    acc = idx_snap.accepted
    has_code = idx_snap.has_code
    authors_norm = idx_snap.authors_norm

    n_total = len(ids)
    if n_total == 0:
        return {"ids": [], "mask": np.zeros(0, dtype=bool), "score": np.zeros(0), "sem": {}, "bmv": np.zeros(0)}

    now = time.time()
    age_days = np.maximum(0.0, (now - pub) / 86400.0)
    window_mask = age_days <= float(window_days)
    mask = window_mask.copy()
    if since_hours is not None:
        mask &= age_days <= (float(since_hours) / 24.0)
    mask &= np.array([i not in excluded for i in ids], dtype=bool)

    sem = taste.score_semantic(
        M,
        snapshot,
        micro_z_threshold=float(tcfg.get("micro_z_threshold", 2.0)),
        qa_urgent_z=float(tcfg.get("qa_urgent_z", 3.5)),
        qa_urgent_cos=float(tcfg.get("qa_urgent_cos", 0.72)),
    )
    bmv = np.array([bm.get(i, 0.0) for i in ids], dtype=np.float64)

    fit = prefs["fit"]
    w_bm = {"strict": 1.6, "balanced": 1.0, "broad": 0.5}.get(fit, 1.0)
    score = sem["sem_total"] + w_bm * bmv

    # Recency
    rec = prefs["recency"]
    if rec == "newest":
        score = score + 1.5 * np.exp(-age_days / 4.0)
        newest_mask = mask & (age_days <= 10.0)
        if since_hours is None and newest_mask.sum() >= 18:
            mask = newest_mask
    elif rec == "fresh":
        score = score + 0.7 * np.exp(-age_days / 21.0)

    # Quality
    qual = prefs["quality"]
    if qual == "accepted":
        score = score + 0.9 * acc
    elif qual == "cited":
        score = score + 0.45 * np.log1p(cites)
    elif qual == "classic":
        score = score + 0.8 * np.log1p(cites)

    # Hard academic taste adjustments: open-source code bonus, engaged author affinity, negative keyword penalty.
    score = score + 0.25 * has_code
    if snapshot.author_weights:
        aw = snapshot.author_weights
        author_bonus = np.array(
            [min(0.8, max((aw.get(a, 0.0) for a in aset), default=0.0)) for aset in authors_norm],
            dtype=np.float64,
        )
        score = score + author_bonus
    else:
        author_bonus = np.zeros(n_total, dtype=np.float64)

    if neg_hit_ids:
        neg_pen = np.array([1.5 if i in neg_hit_ids else 0.0 for i in ids], dtype=np.float64)
        score = score - neg_pen

    has_anchors = bool(snapshot.macro_anchors or snapshot.micro_anchors)
    if fit == "strict" and has_anchors and since_hours is None:
        strict_mask = mask & ((sem["sem_total"] > 1.0) | (bmv > 0.2))
        if strict_mask.sum() >= 6:
            mask = strict_mask

    # Reference pool for stable percentile reporting: all papers in active window (not shrinking unseen pool).
    ref_sem = sem["sem_total"][window_mask] if window_mask.any() else sem["sem_total"]

    return {
        "ids": ids,
        "mask": mask,
        "window_mask": window_mask,
        "score": np.where(mask, score, -np.inf),
        "sem": sem,
        "ref_sem": ref_sem,
        "bmv": bmv,
        "author_bonus": author_bonus,
        "prefs": prefs,
    }


def build_why_entry(
    idx: int,
    pid: str,
    scored: dict,
    snapshot: taste.TasteSnapshot,
    kws: list[str],
    con,
) -> dict:
    w: dict = {}
    sem = scored["sem"]
    ref_sem = scored["ref_sem"]
    has_anchors = bool(snapshot.macro_anchors or snapshot.micro_anchors)
    if has_anchors and len(ref_sem):
        val = float(sem["sem_total"][idx])
        w["top"] = round(max(0.1, float((ref_sem > val).mean() * 100.0)), 1)
    if kws:
        r = con.execute("SELECT title, abstract FROM papers WHERE id=?", (pid,)).fetchone()
        if r:
            text = f"{r['title']} {r['abstract']}".lower()
            w["hits"] = [k for k in kws if k.lower() in text][:3]

    # Provenance from winning micro anchor (private context kept only for authenticated Radar UI).
    mi = int(sem["best_micro_idx"][idx]) if len(sem["best_micro_idx"]) else -1
    if mi >= 0 and float(sem["micro_boost"][idx]) > 0.25:
        anc = snapshot.micro_anchors[mi]
        w["anchor_kind"] = anc.kind
        w["anchor_paper"] = anc.paper_title
        w["anchor_quote"] = anc.text[:140]
    if float(scored["author_bonus"][idx]) > 0.15:
        w["author_match"] = True
    return w


# ---------------------------------------------------------------- interactive feed

def feed(n: int = 6, window_days: int = 90, pin: str | None = None) -> tuple[list[str], set[str], dict]:
    """Pick the next interactive batch with display-layer diversity slot quotas, exploration, and seen persistence."""
    cfg = config.load()
    tcfg = cfg.get("taste") or {}
    p = get_profile()
    # Ensure topic anchors exist if profile has topic text.
    if p.get("topic") or p.get("keywords"):
        con = db.connect()
        try:
            has_t = con.execute("SELECT 1 FROM taste_anchors WHERE kind='topic' AND active=1 LIMIT 1").fetchone()
        finally:
            con.close()
        if not has_t:
            taste.sync_topic_anchors(p.get("topic", ""), p.get("keywords", ""))

    snapshot = taste.build_snapshot(p, cfg=cfg)
    scored = score_candidates(snapshot, window_days=window_days, exclude_seen=True, cfg=cfg)
    ids = scored["ids"]
    if not ids:
        return ([pin] if pin else []), set(), {}

    mask = scored["mask"]
    prefs = scored["prefs"]
    sem = scored["sem"]
    base_score = scored["score"].copy()

    # Exploration Gumbel noise applied ONLY in interactive feed (never in deterministic scorer).
    nov = prefs["novelty"]
    noise = {"stable": 0.0, "balanced": 0.2, "surprise": 0.55}.get(nov, 0.2)
    rng = np.random.default_rng()
    if noise:
        finite = np.isfinite(base_score)
        base_score = np.where(finite, base_score + noise * rng.gumbel(size=len(base_score)), -np.inf)

    fit = prefs["fit"]
    n_explore = {"strict": 0, "balanced": 1, "broad": 2}.get(fit, 1) + (1 if nov == "surprise" else 0)
    n_explore = min(n_explore, max(0, n - 2))
    target_main = max(1, n - n_explore)

    # Strict display-layer diversity quotas enforced across ALL final slots (including exploration).
    max_per_cluster = max(1, int(tcfg.get("max_per_anchor_cluster", 2)))
    max_micro_only = max(1, int(tcfg.get("max_micro_only_per_batch", 2)))
    order = np.argsort(-base_score)

    def _slot_key(ii: int) -> tuple[bool, str]:
        is_micro_only = bool(sem["micro_driven"][ii])
        mi = int(sem["best_micro_idx"][ii]) if len(sem["best_micro_idx"]) else -1
        ma = int(sem["best_macro_idx"][ii]) if len(sem["best_macro_idx"]) else -1
        ckey = f"u:{mi}" if (is_micro_only and mi >= 0) else (f"m:{ma}" if ma >= 0 else "none")
        return is_micro_only, ckey

    main: list[int] = []
    cluster_counts: dict[str, int] = {}
    micro_only_count = 0

    def _try_admit(ii: int) -> bool:
        nonlocal micro_only_count
        is_micro_only, ckey = _slot_key(ii)
        if is_micro_only and micro_only_count >= max_micro_only:
            return False
        if ckey != "none" and cluster_counts.get(ckey, 0) >= max_per_cluster:
            return False
        if ckey != "none":
            cluster_counts[ckey] = cluster_counts.get(ckey, 0) + 1
        if is_micro_only:
            micro_only_count += 1
        return True

    for i in order:
        if not np.isfinite(base_score[i]):
            break
        ii = int(i)
        if _try_admit(ii):
            main.append(ii)
            if len(main) >= target_main:
                break

    explore: list[int] = []
    has_anchors = bool(snapshot.macro_anchors or snapshot.micro_anchors)
    if n_explore and has_anchors:
        sem_tot = sem["sem_total"]
        cand = np.where(mask & (sem_tot > 0.8) & (sem_tot < 1.8))[0]
        cand = np.setdiff1d(cand, main)
        if len(cand):
            perm = rng.permutation(cand)
            for x in perm:
                ii = int(x)
                if _try_admit(ii):
                    explore.append(ii)
                    if len(explore) >= n_explore:
                        break

    picked = [ids[i] for i in main]
    exp_ids = {ids[i] for i in explore}
    for k, e in enumerate(explore):
        picked.insert(min(len(picked), 2 + k * 3), ids[e])
    if pin and pin not in picked:
        picked.insert(0, pin)

    why: dict[str, dict] = {}
    kws = [k.strip() for k in re.split(r"[,，;；]", p.get("keywords") or "") if k.strip()]
    pos_map = {pid: i for i, pid in enumerate(ids)}
    con = db.connect()
    try:
        for pid in picked:
            idx = pos_map.get(pid)
            why[pid] = build_why_entry(idx, pid, scored, snapshot, kws, con) if idx is not None else {}
    finally:
        con.close()

    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    with db.writer() as w:
        w.executemany("INSERT OR IGNORE INTO seen(id, ts) VALUES(?,?)", [(i, stamp) for i in picked])
    return picked, exp_ids, why


# ---------------------------------------------------------------- cards

def _tldr_fallback(abstract: str) -> str:
    sents = re.split(r"(?<=[.!?])\s+(?=[A-Z])", abstract or "")
    out = ""
    for s in sents:
        if len(out) + len(s) > 330 and out:
            break
        out = (out + " " + s).strip()
    return out


def card(row, inter=None, academate_link=None) -> dict:
    authors = json.loads(row["authors"] or "[]")
    names = [a["name"] for a in authors]
    affs = json.loads(row["affiliations"]) if row["affiliations"] else []
    if not affs:
        for a in authors:
            for x in a.get("aff") or []:
                if x not in affs:
                    affs.append(x)
    cv, accepted = comment_venue(row["comment"], row["journal_ref"])
    oa_venue = row["oa_venue"] if "oa_venue" in row.keys() else None
    if cv and re.search(r"\bfindings\b", row["comment"] or "", re.I):
        cv = "Findings of " + cv
    if oa_venue and "findings" in oa_venue.lower():
        cv = cv if cv.startswith("Findings") else ""
    src = cv or row["venue"] or oa_venue or ""
    t = tiers.lookup(src)
    year = re.search(r"\b20\d\d\b", src or "")
    if src and len(src) > 30 and not t["short"]:
        src = src[:28].rsplit(" ", 1)[0] + "…"
    venue = cv or ((t["short"] + (" " + year.group(0) if year else "")) if t["short"] else "") or src
    cats = (row["categories"] or "").split()
    pid = row["id"]
    g = glance.analyze(row["title"], row["abstract"], row["comment"])
    return {
        "id": pid,
        "version": row["version"] or 1,
        "title": g["title"],
        "glance": {k: g[k] for k in ("problem", "method", "result", "name", "kinds", "code", "project", "code_soon", "pages", "figures")},
        "sents": g["sents"], "roles": g["roles"],
        "tldr": glance.clean(row["tldr"] or _tldr_fallback(row["abstract"])),
        "tldr_src": "s2" if row["tldr"] else "abstract",
        "abstract": glance.clean(row["abstract"]),
        "authors": names,
        "n_authors": len(names),
        "first_author": names[0] if names else "",
        "last_author": names[-1] if len(names) > 1 else "",
        "affiliations": affs[:4],
        "venue": venue,
        "accepted": bool(accepted or row["venue"] or oa_venue),
        "tier": {"ccf": t["ccf"], "core": t["core"]},
        "citations": row["citations"],
        "primary": row["primary_cat"],
        "tags": [CAT_NAMES.get(c, c) for c in cats[:4]],
        "categories": cats,
        "published": (row["published"] or "")[:10],
        "comment": row["comment"],
        "has_fig": row["fig_state"] == 1,
        "fig_state": row["fig_state"],
        "fig": f"/api/img/{pid}" if row["fig_state"] in (0, 1, 3) else None,
        "arxiv_url": f"https://arxiv.org/abs/{pid}",
        "pdf_url": f"https://arxiv.org/pdf/{pid}",
        "html_url": f"https://arxiv.org/html/{pid}",
        "doi": row["doi"],
        "liked": bool(inter and inter["liked"]),
        "saved": bool(inter and inter["saved"]),
        "hidden": bool(inter and inter["hidden"]),
        "note": (inter["comment"] if inter else None) or "",
        "academate": academate_link,
    }


def cards_for(pids: list[str]) -> list[dict]:
    if not pids:
        return []
    con = db.connect()
    try:
        q = ",".join("?" * len(pids))
        rows = {r["id"]: r for r in con.execute(f"SELECT * FROM papers WHERE id IN ({q})", pids)}
        inters = {r["id"]: r for r in con.execute(f"SELECT * FROM interactions WHERE id IN ({q})", pids)}
    finally:
        con.close()
    links = bridge.links_for_arxiv_ids(pids)
    return [card(rows[i], inters.get(i), links.get(i)) for i in pids if i in rows]
