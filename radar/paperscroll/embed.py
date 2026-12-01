"""Local sentence embeddings (fastembed / ONNX, CPU), multi-generation storage, and immutable in-memory index snapshots."""
from __future__ import annotations

import logging
import os
import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import numpy as np

from . import config, db

log = logging.getLogger("paperscroll.embed")

_model = None
_model_id: str | None = None
_model_lock = threading.Lock()
_rebuild_lock = threading.Lock()
_encoder_override: Callable[[list[str], str], np.ndarray] | None = None


@dataclass(frozen=True)
class IndexSnapshot:
    """Immutable, generation-consistent paper vector bundle for atomic scoring."""

    gen_id: str
    dim: int
    ids: tuple[str, ...]
    pos: dict[str, int]
    M: np.ndarray
    pub: np.ndarray
    cites: np.ndarray
    accepted: np.ndarray
    has_code: np.ndarray
    authors_norm: tuple[frozenset[str], ...]

    def window_matrix(self, window_days: int) -> np.ndarray:
        """Return rows within active window_days for Z-score calibration (falls back to full M if tiny)."""
        if self.M.shape[0] == 0:
            return self.M
        now = time.time()
        age_days = np.maximum(0.0, (now - self.pub) / 86400.0)
        wmask = age_days <= float(window_days)
        if int(wmask.sum()) >= 5:
            return self.M[wmask]
        return self.M


def _empty_snapshot(gen_id: str = config.DEFAULT_GEN_ID, dim: int = config.DEFAULT_EMBED_DIM) -> IndexSnapshot:
    return IndexSnapshot(
        gen_id=gen_id,
        dim=dim,
        ids=(),
        pos={},
        M=np.zeros((0, dim), dtype=np.float32),
        pub=np.zeros(0, dtype=np.float64),
        cites=np.zeros(0, dtype=np.float64),
        accepted=np.zeros(0, dtype=np.float64),
        has_code=np.zeros(0, dtype=np.float64),
        authors_norm=(),
    )


def set_encoder_override(fn: Callable[[list[str], str], np.ndarray] | None) -> None:
    """Test hook: inject a deterministic lightweight encoder without downloading ONNX weights."""
    global _encoder_override
    _encoder_override = fn


def reset_model_cache() -> None:
    global _model, _model_id
    with _model_lock:
        _model = None
        _model_id = None


def active_generation() -> dict:
    con = db.connect()
    try:
        row = con.execute(
            "SELECT gen_id, model_id, dim, text_schema, status FROM embedding_generations "
            "WHERE status='active' LIMIT 1"
        ).fetchone()
        if row:
            return dict(row)
        return {
            "gen_id": config.DEFAULT_GEN_ID,
            "model_id": config.EMBED_MODEL,
            "dim": config.DEFAULT_EMBED_DIM,
            "text_schema": "title+abs1200",
            "status": "active",
        }
    finally:
        con.close()


def model(model_id: str | None = None):
    global _model, _model_id
    target = model_id or active_generation()["model_id"]
    with _model_lock:
        if _model is None or _model_id != target:
            from fastembed import TextEmbedding

            threads = max(1, (os.cpu_count() or 4) // 2)
            _model = TextEmbedding(target, cache_dir=str(config.model_dir()), threads=threads)
            _model_id = target
        return _model


def _norm(v: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(v, axis=-1, keepdims=True)
    return (v / np.maximum(n, 1e-9)).astype(np.float32)


def encode(texts: list[str], model_id: str | None = None) -> np.ndarray:
    if not texts:
        dim = active_generation()["dim"]
        return np.zeros((0, dim), dtype=np.float32)
    target = model_id or active_generation()["model_id"]
    if _encoder_override is not None:
        return _norm(np.asarray(_encoder_override(texts, target), dtype=np.float32))
    return _norm(np.array(list(model(target).embed(texts, batch_size=64)), dtype=np.float32))


def doc_text(title: str, abstract: str) -> str:
    return f"{title}. {(abstract or '')[:1200]}"


def embed_pending(stop_event, status, *, gen_id: str | None = None, model_id: str | None = None) -> int:
    gen = active_generation()
    gid = gen_id or gen["gen_id"]
    mid = model_id or gen["model_id"]
    con = db.connect()
    try:
        rows = con.execute(
            "SELECT p.id, p.title, p.abstract FROM papers p "
            "LEFT JOIN paper_embeddings pe ON pe.arxiv_id = p.id AND pe.gen_id = ? "
            "WHERE pe.arxiv_id IS NULL",
            (gid,),
        ).fetchall()
    finally:
        con.close()
    total, done = len(rows), 0
    for i in range(0, total, 256):
        if stop_event is not None and stop_event.is_set():
            break
        chunk = rows[i : i + 256]
        vecs = encode([doc_text(r["title"], r["abstract"]) for r in chunk], model_id=mid)
        with db.writer() as w:
            w.executemany(
                "INSERT OR REPLACE INTO paper_embeddings(gen_id, arxiv_id, emb) VALUES(?,?,?)",
                [(gid, r["id"], v.tobytes()) for v, r in zip(vecs, chunk, strict=True)],
            )
            if gid == config.DEFAULT_GEN_ID and mid == config.EMBED_MODEL:
                w.executemany(
                    "UPDATE papers SET emb=? WHERE id=?",
                    [(v.tobytes(), r["id"]) for v, r in zip(vecs, chunk, strict=True)],
                )
        done += len(chunk)
        if status is not None:
            status["embed"] = f"{done}/{total}"
    return done


def embed_anchors_pending(*, gen_id: str | None = None, model_id: str | None = None) -> int:
    """Embed any active taste_anchors missing vectors for the given generation."""
    gen = active_generation()
    gid = gen_id or gen["gen_id"]
    mid = model_id or gen["model_id"]
    con = db.connect()
    try:
        rows = con.execute(
            "SELECT a.id, a.text FROM taste_anchors a "
            "LEFT JOIN anchor_embeddings ae ON ae.anchor_id = a.id AND ae.gen_id = ? "
            "WHERE a.active = 1 AND ae.anchor_id IS NULL",
            (gid,),
        ).fetchall()
    finally:
        con.close()
    if not rows:
        return 0
    vecs = encode([r["text"] for r in rows], model_id=mid)
    with db.writer() as w:
        w.executemany(
            "INSERT OR REPLACE INTO anchor_embeddings(gen_id, anchor_id, emb, ref_mean, ref_std, ref_count, stats_updated_at) "
            "VALUES(?, ?, ?, NULL, NULL, 0, NULL)",
            [(gid, r["id"], v.tobytes()) for v, r in zip(vecs, rows, strict=True)],
        )
    return len(rows)


def _refresh_anchor_ref_stats_with_snapshot(snap: IndexSnapshot, window_days: int) -> int:
    M = snap.window_matrix(window_days)
    if M.shape[0] == 0:
        return 0
    gid = snap.gen_id
    dim = snap.dim
    con = db.connect()
    try:
        rows = con.execute(
            "SELECT ae.anchor_id, ae.emb FROM anchor_embeddings ae "
            "JOIN taste_anchors a ON a.id = ae.anchor_id "
            "WHERE ae.gen_id = ? AND a.active = 1",
            (gid,),
        ).fetchall()
    finally:
        con.close()
    if not rows:
        return 0
    aids, vecs = [], []
    for r in rows:
        arr = np.frombuffer(r["emb"], dtype=np.float32)
        if arr.shape[0] == dim:
            aids.append(r["anchor_id"])
            vecs.append(arr)
    if not vecs:
        return 0
    Q = np.vstack(vecs)
    sims = M @ Q.T
    means = sims.mean(axis=0)
    stds = sims.std(axis=0)
    n_ref = int(M.shape[0])
    stamp = db.now_iso()
    with db.writer() as w:
        w.executemany(
            "UPDATE anchor_embeddings SET ref_mean=?, ref_std=?, ref_count=?, stats_updated_at=? "
            "WHERE gen_id=? AND anchor_id=?",
            [(float(m), float(s), n_ref, stamp, gid, aid) for aid, m, s in zip(aids, means, stds, strict=True)],
        )
    return len(aids)


def refresh_anchor_ref_stats(gen_id: str | None = None, *, window_days: int | None = None) -> int:
    """Compute per-anchor reference mean and std over the active window subset (not all retained history)."""
    snap = INDEX.snapshot()
    if gen_id and snap.gen_id != gen_id:
        return 0
    wd = int(window_days if window_days is not None else config.load().get("window_days", 90))
    return _refresh_anchor_ref_stats_with_snapshot(snap, wd)


def _build_snapshot_for_generation(gid: str, dim: int) -> IndexSnapshot:
    import json

    from .enrich import comment_venue
    from .glance import _CODE_HOSTS, _URL
    from .tiers import lookup

    expected_bytes = dim * 4
    con = db.connect()
    try:
        rows = con.execute(
            "SELECT p.id, pe.emb, p.published, p.citations, p.comment, p.journal_ref, "
            "p.venue, p.oa_venue, p.abstract, p.authors "
            "FROM papers p JOIN paper_embeddings pe ON pe.arxiv_id = p.id "
            "WHERE pe.gen_id = ? AND length(pe.emb) = ?",
            (gid, expected_bytes),
        ).fetchall()
    finally:
        con.close()

    ids, vecs, pub, cites, acc, has_code, auth_sets = [], [], [], [], [], [], []
    for r in rows:
        arr = np.frombuffer(r["emb"], dtype=np.float32)
        if arr.shape[0] != dim:
            continue
        ids.append(r["id"])
        vecs.append(arr)
        try:
            pub.append(datetime.fromisoformat(r["published"].replace("Z", "+00:00")).timestamp())
        except Exception:
            pub.append(0.0)
        cites.append(r["citations"] or 0)
        cv, a = comment_venue(r["comment"], r["journal_ref"])
        src = cv or r["venue"] or r["oa_venue"] or ""
        t = lookup(src) if src else {}
        top = t.get("ccf") == "A" or t.get("core") == "A*"
        acc.append((1.5 if top else 1.0) if (a or r["venue"] or r["oa_venue"]) else 0.0)
        blob = f"{r['abstract'] or ''} {r['comment'] or ''}"
        urls = _URL.findall(blob)
        has_code.append(1.0 if any(any(h in u for h in _CODE_HOSTS) for u in urls) else 0.0)
        try:
            al = json.loads(r["authors"] or "[]")
        except Exception:
            al = []
        auth_sets.append(frozenset((x.get("name") or "").strip().lower() for x in al if x.get("name")))

    M = np.vstack(vecs) if vecs else np.zeros((0, dim), dtype=np.float32)
    M.setflags(write=False)
    pub_arr = np.array(pub, dtype=np.float64)
    pub_arr.setflags(write=False)
    cites_arr = np.array(cites, dtype=np.float64)
    cites_arr.setflags(write=False)
    acc_arr = np.array(acc, dtype=np.float64)
    acc_arr.setflags(write=False)
    hc_arr = np.array(has_code, dtype=np.float64)
    hc_arr.setflags(write=False)

    return IndexSnapshot(
        gen_id=gid,
        dim=dim,
        ids=tuple(ids),
        pos={k: i for i, k in enumerate(ids)},
        M=M,
        pub=pub_arr,
        cites=cites_arr,
        accepted=acc_arr,
        has_code=hc_arr,
        authors_norm=tuple(auth_sets),
    )


def rebuild_generation(new_model_id: str, stop_event=None, status: dict | None = None) -> dict:
    """Serialized background embedding rebuild with locked completeness check and atomic snapshot publication."""
    if not _rebuild_lock.acquire(blocking=False):
        return {"published": False, "gen_id": "", "reason": "rebuild_in_progress"}
    try:
        probe = encode(["dimension probe"], model_id=new_model_id)
        dim = int(probe.shape[1])
        slug = re.sub(r"[^a-z0-9]+", "-", new_model_id.lower()).strip("-")[:28]
        tag = secrets.token_hex(4)
        gen_id = f"{slug}:{dim}:{tag}"
        with db.writer() as w:
            w.execute(
                "INSERT INTO embedding_generations(gen_id, model_id, dim, text_schema, status, created_at) "
                "VALUES(?, ?, ?, ?, 'building', ?)",
                (gen_id, new_model_id, dim, "title+abs1200", db.now_iso()),
            )

        # Up to 2 catch-up passes in case ingestion added rows during embedding.
        for _ in range(2):
            embed_pending(stop_event, status, gen_id=gen_id, model_id=new_model_id)
            if stop_event is not None and stop_event.is_set():
                with db.writer() as w:
                    w.execute("UPDATE embedding_generations SET status='aborted' WHERE gen_id=?", (gen_id,))
                return {"published": False, "gen_id": gen_id, "reason": "interrupted"}
            embed_anchors_pending(gen_id=gen_id, model_id=new_model_id)

        # Build the candidate immutable snapshot and compute its window ref stats BEFORE publishing.
        wd = int(config.load().get("window_days", 90))
        candidate_snap = _build_snapshot_for_generation(gen_id, dim)
        _refresh_anchor_ref_stats_with_snapshot(candidate_snap, wd)

        # Validate completeness and switch active generation atomically under db.writer() lock
        # so no concurrent ingestion can slip an unembedded paper in between check and publish.
        with db.writer() as w:
            total_papers = w.execute("SELECT COUNT(*) c FROM papers").fetchone()["c"]
            built_papers = w.execute(
                "SELECT COUNT(*) c FROM paper_embeddings WHERE gen_id=? AND length(emb)=?",
                (gen_id, dim * 4),
            ).fetchone()["c"]
            active_anchors = w.execute("SELECT COUNT(*) c FROM taste_anchors WHERE active=1").fetchone()["c"]
            built_anchors = w.execute(
                "SELECT COUNT(*) c FROM anchor_embeddings WHERE gen_id=? AND length(emb)=?",
                (gen_id, dim * 4),
            ).fetchone()["c"]
            if built_papers < total_papers or built_anchors < active_anchors:
                w.execute("UPDATE embedding_generations SET status='incomplete' WHERE gen_id=?", (gen_id,))
                return {
                    "published": False,
                    "gen_id": gen_id,
                    "reason": f"incomplete ({built_papers}/{total_papers} papers, {built_anchors}/{active_anchors} anchors)",
                }
            w.execute("UPDATE embedding_generations SET status='retired' WHERE status='active'")
            w.execute("UPDATE embedding_generations SET status='active' WHERE gen_id=?", (gen_id,))
            w.execute(
                "INSERT INTO kv(k,v) VALUES('active_gen_id', ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (gen_id,),
            )
            w.execute("DELETE FROM kv WHERE k='topic_vec'")

        cfg = config.load()
        cfg["embed_model"] = new_model_id
        config.save(cfg)
        reset_model_cache()
        INDEX.publish_snapshot(candidate_snap)
        return {"published": True, "gen_id": gen_id, "model_id": new_model_id, "dim": dim}
    finally:
        _rebuild_lock.release()


class Index:
    """Thread-safe container publishing immutable IndexSnapshot bundles atomically."""

    def __init__(self):
        self.lock = threading.Lock()
        self._snap: IndexSnapshot = _empty_snapshot()

    def snapshot(self) -> IndexSnapshot:
        with self.lock:
            return self._snap

    def publish_snapshot(self, snap: IndexSnapshot) -> None:
        with self.lock:
            self._snap = snap
        log.info("index published: %d papers (gen=%s, dim=%d)", len(snap.ids), snap.gen_id, snap.dim)

    def reload(self) -> None:
        gen = active_generation()
        snap = _build_snapshot_for_generation(gen["gen_id"], int(gen["dim"]))
        self.publish_snapshot(snap)

    # Backwards-compatible read-only accessors delegating to current atomic snapshot.
    @property
    def gen_id(self) -> str:
        return self.snapshot().gen_id

    @property
    def dim(self) -> int:
        return self.snapshot().dim

    @property
    def ids(self) -> tuple[str, ...]:
        return self.snapshot().ids

    @property
    def pos(self) -> dict[str, int]:
        return self.snapshot().pos

    @property
    def M(self) -> np.ndarray:
        return self.snapshot().M

    @property
    def pub(self) -> np.ndarray:
        return self.snapshot().pub

    @property
    def cites(self) -> np.ndarray:
        return self.snapshot().cites

    @property
    def accepted(self) -> np.ndarray:
        return self.snapshot().accepted

    @property
    def has_code(self) -> np.ndarray:
        return self.snapshot().has_code

    @property
    def authors_norm(self) -> tuple[frozenset[str], ...]:
        return self.snapshot().authors_norm


INDEX = Index()
