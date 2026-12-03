"""Native PaperLoom Unified Deep Read Service.

Self-contained SQLite + local asset store powering:
- Reading Desk & Libraries (folders)
- Native arXiv HTML / ar5iv / PyMuPDF compilation & bulletproof figure serving
- Live bilingual translation & structured Paper Map
- Highlights, comments, contextual AI Q&A with instant transactional Taste Loop sync
- Native OAI-PMH version watch & cross-version annotation migration
"""
from __future__ import annotations

import json
import logging
import mimetypes
import re
import shutil
import uuid
from pathlib import PurePosixPath
from typing import Any

from . import arxiv, bridge, config, db, embed, ingest, rank, reader_ai

log = logging.getLogger("paperscroll.reader")

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,160}$")
_VER_SUFFIX_RE = re.compile(r"v(\d+)$", re.IGNORECASE)
_SAFE_MEDIA_TYPES = frozenset({
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/webp",
    "image/gif",
    "image/svg+xml",
    "application/pdf",
})


def _validate_id(val: str, field: str = "id") -> str:
    s = (val or "").strip()
    if not s or s in {".", ".."} or ".." in s or not _SAFE_ID_RE.match(s):
        raise bridge.BridgeError("INVALID_IDENTIFIER", f"Invalid {field}", 400)
    return s


def _validate_rel_asset_path(asset_path: str) -> str:
    raw = (asset_path or "").strip()
    if not raw or "\x00" in raw or "\\" in raw or raw.startswith("/"):
        raise bridge.BridgeError("INVALID_ASSET_PATH", "Invalid asset path", 400)
    pure = PurePosixPath(raw)
    if pure.is_absolute() or not pure.parts:
        raise bridge.BridgeError("INVALID_ASSET_PATH", "Invalid asset path", 400)
    for part in pure.parts:
        if part in {"", ".", ".."} or "\x00" in part or "?" in part or "#" in part:
            raise bridge.BridgeError("INVALID_ASSET_PATH", "Path traversal rejected", 400)
    return "/".join(pure.parts)


def _lookup_paper(paper_or_arxiv_id: str) -> dict[str, Any] | None:
    raw = (paper_or_arxiv_id or "").strip()
    if not raw:
        return None
    bare = _VER_SUFFIX_RE.sub("", raw)
    con = db.connect()
    try:
        row = con.execute("SELECT * FROM reader_papers WHERE paper_id=? LIMIT 1", (raw,)).fetchone()
        if not row:
            rows = con.execute(
                "SELECT * FROM reader_papers WHERE arxiv_id=? ORDER BY updated_at DESC",
                (bare,),
            ).fetchall()
            if rows:
                row = sorted(rows, key=lambda r: bridge._version_num(r["arxiv_version"]), reverse=True)[0]
        return dict(row) if row else None
    finally:
        con.close()


def _library_ids_for(con, paper_id: str) -> list[str]:
    return [
        r["library_id"]
        for r in con.execute(
            "SELECT library_id FROM reader_library_items WHERE paper_id=? ORDER BY library_id",
            (paper_id,),
        )
    ]


def _format_paper_link(row: dict[str, Any]) -> dict[str, Any]:
    pid = row["paper_id"]
    stage = row.get("processing_stage") or "QUEUED"
    return {
        "academate_paper_id": pid,
        "paper_id": pid,
        "library_item_id": pid,
        "arxiv_id": row["arxiv_id"],
        "arxiv_version": row["arxiv_version"],
        "source_kind": row.get("source_kind") or "html",
        "processing_stage": stage,
        "ready": stage in bridge.READY_STAGES,
        "reading_status": row.get("reading_status") or "UNREAD",
        "is_favorite": bool(row.get("is_favorite")),
        "progress": row.get("progress"),
        "progress_revision": int(row.get("progress_revision") or 0),
        "progress_observed": bool(row.get("progress_observed")),
        "progress_updated_at": row.get("progress_updated_at"),
        "map_ready": bool(row.get("map_ready")),
        "figure_count": int(row.get("figure_count") or 0),
        "app_reader_url": f"/read/{pid}",
        "updated_at": row.get("updated_at"),
    }


def _sync_paper_taste_anchors(paper_id: str) -> None:
    """Transactionally mirror native annotations/comments/Q&A into taste_anchors & paper_links counters."""
    now = db.now_iso()
    with db.writer() as con:
        prow = con.execute("SELECT arxiv_id, title FROM reader_papers WHERE paper_id=?", (paper_id,)).fetchone()
        if not prow:
            return
        aid = prow["arxiv_id"]
        ptitle = prow["title"] or aid
        anns = con.execute(
            "SELECT * FROM reader_annotations WHERE paper_id=? ORDER BY created_at ASC",
            (paper_id,),
        ).fetchall()
        cmts = con.execute(
            "SELECT * FROM reader_annotation_comments WHERE paper_id=? ORDER BY created_at ASC",
            (paper_id,),
        ).fetchall()

        con.execute(
            "DELETE FROM taste_anchors WHERE bound_identity='native' AND academate_paper_id=?",
            (paper_id,),
        )
        ann_count = 0
        qa_count = 0
        for a in anns:
            atype = str(a["annotation_type"] or "HIGHLIGHT").upper()
            ann_count += 1
            if atype == "QUESTION":
                qa_count += 1
                qtext = (a["body"] or "").strip()
                quote = (a["exact_quote"] or "").strip()
                anchor_txt = f"{qtext}\n{quote}".strip() if quote else qtext
                if anchor_txt:
                    con.execute(
                        "INSERT OR REPLACE INTO taste_anchors("
                        "id, bound_identity, kind, arxiv_id, academate_paper_id, paper_title, text, weight, active, updated_at) "
                        "VALUES(?, 'native', 'ai_question', ?, ?, ?, ?, 1.5, 1, ?)",
                        (f"qa:{a['annotation_id']}", aid, paper_id, ptitle, anchor_txt[:1500], now),
                    )
            else:
                if a["is_highlighted"] and (a["exact_quote"] or "").strip():
                    con.execute(
                        "INSERT OR REPLACE INTO taste_anchors("
                        "id, bound_identity, kind, arxiv_id, academate_paper_id, paper_title, text, weight, active, updated_at) "
                        "VALUES(?, 'native', 'highlight', ?, ?, ?, ?, 1.0, 1, ?)",
                        (f"hl:{a['annotation_id']}", aid, paper_id, ptitle, a["exact_quote"].strip()[:1500], now),
                    )
                if (a["body"] or "").strip():
                    con.execute(
                        "INSERT OR REPLACE INTO taste_anchors("
                        "id, bound_identity, kind, arxiv_id, academate_paper_id, paper_title, text, weight, active, updated_at) "
                        "VALUES(?, 'native', 'comment', ?, ?, ?, ?, 1.25, 1, ?)",
                        (f"cmt:{a['annotation_id']}", aid, paper_id, ptitle, a["body"].strip()[:1500], now),
                    )
        for c in cmts:
            if (c["body"] or "").strip():
                con.execute(
                    "INSERT OR REPLACE INTO taste_anchors("
                    "id, bound_identity, kind, arxiv_id, academate_paper_id, paper_title, text, weight, active, updated_at) "
                    "VALUES(?, 'native', 'comment', ?, ?, ?, ?, 1.2, 1, ?)",
                    (f"cmt:{c['comment_id']}", aid, paper_id, ptitle, c["body"].strip()[:1500], now),
                )
        con.execute(
            "UPDATE paper_links SET user_ann_count=?, user_qa_count=?, updated_at=? "
            "WHERE bound_identity='native' AND academate_paper_id=?",
            (ann_count, qa_count, now, paper_id),
        )
    try:
        from . import jobs
        jobs.spawn_tracked(embed.embed_anchors_pending, "paperloom-embed-anchors")
    except Exception:
        pass


# ------------------------------------------------------------------ Import & Compilation

def _compile_and_prewarm(paper_id: str, arxiv_id: str, arxiv_version: str, *, force: bool = False, preferred_source: str = "auto") -> None:
    try:
        ingest.compile_paper(paper_id, arxiv_id, arxiv_version, preferred_source=preferred_source)
    except Exception:
        return

    cfg = config.load()
    rcfg = cfg.get("reader") or {}
    rt = reader_ai.resolve_ai_runtime()
    if not rt["configured"]:
        return

    want_trans = bool(rcfg.get("auto_prewarm_translation", True))
    want_map = bool(rcfg.get("auto_prewarm_visual_map", True))
    if not (want_trans or want_map):
        return

    # Reserve prewarm budget unless forced
    max_daily = int(rcfg.get("max_prewarm_per_day", 10))
    can_prewarm = force
    if not can_prewarm:
        try:
            bridge.reserve_budget("prewarm", max_daily, cfg=cfg)
            can_prewarm = True
        except bridge.BudgetExceededError:
            can_prewarm = False
    if not can_prewarm:
        return

    if want_map:
        try:
            reader_ai.run_paper_map_sync(paper_id)
        except Exception as ex:
            log.warning("Auto paper map prewarm failed for %s: %r", paper_id, ex)
    if want_trans:
        try:
            reader_ai.run_translation_sync(paper_id, only_missing=True)
        except Exception as ex:
            log.warning("Auto translation prewarm failed for %s: %r", paper_id, ex)


def import_paper(
    arxiv_id: str,
    *,
    version: str | int | None = None,
    force: bool = False,
    library_id: str | None = None,
    sync_compile: bool = False,
) -> dict[str, Any]:
    """Import an arXiv paper into native PaperLoom Deep Read and trigger fast HTML/PDF compilation."""
    bare = _VER_SUFFIX_RE.sub("", (arxiv_id or "").strip())
    if not bare:
        raise bridge.BridgeError("EMPTY_SOURCE", "Invalid arXiv ID", 400)

    con = db.connect()
    try:
        prow = con.execute("SELECT title, abstract, authors, version FROM papers WHERE id=?", (bare,)).fetchone()
    finally:
        con.close()

    if prow is None and version is None:
        try:
            arxiv.hydrate_ids([bare], source="reader")
            con = db.connect()
            try:
                prow = con.execute("SELECT title, abstract, authors, version FROM papers WHERE id=?", (bare,)).fetchone()
            finally:
                con.close()
        except Exception as ex:
            log.info("arXiv metadata prefetch skipped for %s: %r", bare, ex)

    ver = ingest.normalize_version(version if version is not None else (prow["version"] if prow else 1))
    pid = ingest.paper_id_for(bare, ver)

    cfg = config.load()
    default_lib = str((cfg.get("reader") or {}).get("default_library_id") or "lib_default")
    lib_id = _validate_id(library_id, "library_id") if library_id else default_lib

    title = (prow["title"] if prow else None) or f"arXiv:{bare}"
    abstract = (prow["abstract"] if prow else None) or ""
    authors_json = (prow["authors"] if prow else None) or "[]"
    now = db.now_iso()

    already_ready = False
    with db.writer() as con:
        # Ensure target library exists
        if not con.execute("SELECT 1 FROM reader_libraries WHERE library_id=?", (lib_id,)).fetchone():
            lib_id = "lib_default"
            con.execute(
                "INSERT OR IGNORE INTO reader_libraries(library_id, name, is_default, revision, created_at, updated_at) "
                "VALUES('lib_default', '默认精读文集', 1, 1, ?, ?)",
                (now, now),
            )
        existing = con.execute("SELECT processing_stage FROM reader_papers WHERE paper_id=?", (pid,)).fetchone()
        if existing:
            already_ready = existing["processing_stage"] in bridge.READY_STAGES and not force
            if not already_ready:
                con.execute(
                    "UPDATE reader_papers SET processing_stage='QUEUED', error_message=NULL, updated_at=? WHERE paper_id=?",
                    (now, pid),
                )
        else:
            con.execute(
                "INSERT INTO reader_papers("
                "paper_id, arxiv_id, arxiv_version, source_kind, title, abstract, authors_json, "
                "processing_stage, created_at, updated_at) "
                "VALUES(?, ?, ?, 'pending', ?, ?, ?, 'QUEUED', ?, ?)",
                (pid, bare, ver, title, abstract, authors_json, now, now),
            )
        con.execute(
            "INSERT OR IGNORE INTO reader_library_items(library_id, paper_id, added_at) VALUES(?, ?, ?)",
            (lib_id, pid, now),
        )
        con.execute(
            "INSERT INTO paper_links("
            "bound_identity, arxiv_id, arxiv_version, academate_paper_id, library_item_id, "
            "source_origin, processing_stage, prewarm_authorized, created_at, updated_at) "
            "VALUES('native', ?, ?, ?, ?, 'native', ?, 1, ?, ?) "
            "ON CONFLICT(bound_identity, academate_paper_id) DO UPDATE SET updated_at=excluded.updated_at",
            (bare, ver, pid, pid, "READING_READY" if already_ready else "QUEUED", now, now),
        )
        con.execute(
            "INSERT OR IGNORE INTO paper_link_libraries(bound_identity, library_item_id, library_id) "
            "VALUES('native', ?, ?)",
            (pid, lib_id),
        )

    if not already_ready:
        if sync_compile:
            _compile_and_prewarm(pid, bare, ver, force=force)
        else:
            from . import jobs
            jobs.spawn_tracked(
                lambda: _compile_and_prewarm(pid, bare, ver, force=force),
                f"paperloom-compile-{pid[:18]}",
            )

    return {
        "mode": "native",
        "paper_id": pid,
        "target_id": pid,
        "arxiv_id": bare,
        "arxiv_version": ver,
        "library_id": lib_id,
        "processing_stage": "READING_READY" if already_ready else "QUEUED",
        "app_reader_url": f"/read/{pid}",
    }


def import_and_open(source_text: str, *, force: bool = False) -> dict[str, Any]:
    raw = (source_text or "").strip()
    if not raw:
        raise bridge.BridgeError("EMPTY_SOURCE", "请输入 arXiv ID 或链接", 400)
    ids = arxiv.extract_arxiv_ids(raw, max_ids=1)
    if not ids:
        raise bridge.BridgeError("NO_ARXIV_ID", "未能识别有效的 arXiv ID，请粘贴如 2402.03300 或 arXiv 链接", 400)
    bare_id = ids[0]
    m_ver = re.search(rf"{re.escape(bare_id)}v(\d+)", raw, re.IGNORECASE)
    version = int(m_ver.group(1)) if m_ver else None
    return import_paper(bare_id, version=version, force=force)


def recompile_paper(paper_id: str, *, preferred_source: str = "auto") -> dict[str, Any]:
    pid = _validate_id(paper_id, "paper_id")
    row = _lookup_paper(pid)
    if not row:
        raise bridge.BridgeError("PAPER_NOT_FOUND", "论文不存在", 404)
    src = preferred_source if preferred_source in {"auto", "html", "pdf"} else "auto"
    with db.writer() as con:
        con.execute(
            "UPDATE reader_papers SET processing_stage='QUEUED', error_message=NULL, updated_at=? WHERE paper_id=?",
            (db.now_iso(), row["paper_id"]),
        )
    from . import jobs
    jobs.spawn_tracked(
        lambda: _compile_and_prewarm(row["paper_id"], row["arxiv_id"], row["arxiv_version"], force=False, preferred_source=src),
        f"paperloom-recompile-{row['paper_id'][:16]}",
    )
    return {"paper_id": row["paper_id"], "status": "QUEUED", "preferred_source": src}


def recover_figure(paper_id: str, block_id: str) -> dict[str, Any]:
    pid = _validate_id(paper_id, "paper_id")
    bid = _validate_id(block_id, "block_id")
    asset = ingest.recover_figure_from_pdf(pid, bid)
    if not asset:
        raise bridge.BridgeError("FIGURE_RECOVERY_FAILED", "未能从原 PDF 中定位该插图区域，可直接点顶部「打开 PDF」查阅", 404)
    return {"block_id": bid, "asset": asset}


# ------------------------------------------------------------------ Reading Desk

def reading_desk(limit: int = 80, *, q: str | None = None, library_id: str | None = None) -> dict[str, Any]:
    bstat = bridge.status()
    if library_id is not None and library_id != "":
        library_id = _validate_id(library_id, "library_id")
    search = (q or "").strip().lower()
    items: list[dict[str, Any]] = []
    recent_anchors: list[dict[str, Any]] = []
    saved_fallback: list[dict[str, Any]] = []

    con = db.connect()
    try:
        taste_summary = {
            "linked_papers": bstat["linked_papers"],
            "synced_anchors": bstat["synced_anchors"],
            "ready_papers": bstat["ready_papers"],
            "cached_figures": bstat["cached_figures"],
            "unread_briefings": con.execute("SELECT COUNT(*) FROM digest_items WHERE read_at IS NULL").fetchone()[0],
        }
        filters = ["1=1"]
        args: list[Any] = []
        if search:
            filters.append(
                "(instr(lower(COALESCE(rp.title, '')), ?) > 0 "
                "OR instr(lower(COALESCE(rp.authors_json, '')), ?) > 0 "
                "OR instr(lower(rp.arxiv_id), ?) > 0)"
            )
            args.extend([search] * 3)
        if library_id:
            filters.append(
                "EXISTS (SELECT 1 FROM reader_library_items rli WHERE rli.paper_id=rp.paper_id AND rli.library_id=?)"
            )
            args.append(library_id)

        rows = con.execute(
            "SELECT rp.*, p.published, p.venue, p.oa_venue, p.primary_cat, p.fig_state, p.tldr, p.citations, "
            "       i.liked, i.saved, i.comment, "
            "       (SELECT COUNT(*) FROM reader_annotations ra WHERE ra.paper_id=rp.paper_id) AS user_ann_count, "
            "       (SELECT COUNT(*) FROM reader_annotations ra WHERE ra.paper_id=rp.paper_id AND ra.annotation_type='QUESTION') AS user_qa_count, "
            "       (SELECT COUNT(*) FROM reader_blocks rb WHERE rb.paper_id=rp.paper_id AND rb.translation_status='succeeded') AS trans_done, "
            "       (SELECT COUNT(*) FROM reader_blocks rb WHERE rb.paper_id=rp.paper_id AND rb.translation_status!='skipped') AS trans_total "
            "FROM reader_papers rp "
            "LEFT JOIN papers p ON p.id = rp.arxiv_id "
            "LEFT JOIN interactions i ON i.id = rp.arxiv_id "
            f"WHERE {' AND '.join(filters)} "
            "ORDER BY rp.is_favorite DESC, COALESCE(rp.progress_updated_at, rp.updated_at) DESC "
            "LIMIT ?",
            [*args, max(1, min(200, limit))],
        ).fetchall()

        for r in rows:
            rd = dict(r)
            authors = []
            try:
                raw_a = json.loads(rd.get("authors_json") or "[]")
                authors = [a.get("name") if isinstance(a, dict) else str(a) for a in raw_a if a]
            except Exception:
                authors = []
            info = _format_paper_link(rd)
            # Pick first local reader figure as thumbnail fallback when Discover fig_state != 1
            fig_thumb = f"/api/img/{rd['arxiv_id']}" if rd.get("fig_state") == 1 else None
            if not fig_thumb and int(rd.get("figure_count") or 0) > 0:
                frow = con.execute(
                    "SELECT render_payload_json FROM reader_blocks WHERE paper_id=? AND block_type='FIGURE' ORDER BY seq ASC LIMIT 1",
                    (rd["paper_id"],),
                ).fetchone()
                if frow:
                    assets = json.loads(frow["render_payload_json"] or "{}").get("assets") or []
                    if assets and assets[0].get("path"):
                        fig_thumb = f"/api/reader/papers/{rd['paper_id']}/assets/{assets[0]['path']}"
            trans_total = int(rd.get("trans_total") or 0)
            trans_done = int(rd.get("trans_done") or 0)
            info.update({
                "library_ids": _library_ids_for(con, rd["paper_id"]),
                "title": rd.get("title") or f"arXiv:{rd['arxiv_id']}",
                "authors": authors,
                "first_author": authors[0] if authors else "",
                "n_authors": len(authors),
                "published": (rd.get("published") or "")[:10],
                "venue": rd.get("venue") or rd.get("oa_venue") or "",
                "primary": rd.get("primary_cat") or "",
                "fig": fig_thumb,
                "tldr": rd.get("tldr") or "",
                "citations": rd.get("citations"),
                "liked": bool(rd.get("liked")),
                "saved": bool(rd.get("saved")),
                "note": rd.get("comment") or "",
                "user_ann_count": int(rd.get("user_ann_count") or 0),
                "user_qa_count": int(rd.get("user_qa_count") or 0),
                "translation_pct": round((trans_done / trans_total) * 100) if trans_total > 0 else 0,
            })
            items.append(info)

        arows = con.execute(
            "SELECT id, kind, arxiv_id, academate_paper_id, paper_title, text, weight, updated_at "
            "FROM taste_anchors "
            "WHERE active=1 AND (bound_identity IS NULL OR bound_identity='native') "
            "AND kind IN ('highlight', 'comment', 'ai_question') "
            "ORDER BY updated_at DESC LIMIT 20"
        ).fetchall()
        for ar in arows:
            recent_anchors.append({
                "id": ar["id"],
                "kind": ar["kind"],
                "arxiv_id": ar["arxiv_id"],
                "academate_paper_id": ar["academate_paper_id"],
                "paper_title": ar["paper_title"] or ar["arxiv_id"] or "",
                "text": ar["text"],
                "updated_at": ar["updated_at"],
                "app_reader_url": f"/read/{ar['academate_paper_id']}" if ar["academate_paper_id"] else f"/read/{ar['arxiv_id']}",
            })

        linked_arxiv = {r["arxiv_id"] for r in con.execute("SELECT DISTINCT arxiv_id FROM reader_papers")}
        srows = con.execute(
            "SELECT i.id FROM interactions i JOIN papers p ON p.id = i.id "
            "WHERE (i.saved=1 OR i.liked=1) AND i.hidden=0 "
            "AND (?='' OR instr(lower(p.title), ?) > 0 OR instr(lower(p.authors), ?) > 0 OR instr(lower(p.id), ?) > 0) "
            "ORDER BY i.updated DESC LIMIT 24",
            [search] * 4,
        ).fetchall()
        cand_ids = [] if library_id else [r["id"] for r in srows if r["id"] not in linked_arxiv][:16]
    finally:
        con.close()

    if cand_ids:
        for c in rank.cards_for(cand_ids):
            saved_fallback.append({
                "library_ids": [],
                "arxiv_id": c["id"],
                "version": c["version"],
                "title": c["title"],
                "first_author": c["first_author"],
                "n_authors": c["n_authors"],
                "published": c["published"],
                "venue": c["venue"],
                "primary": c["primary"],
                "fig": c["fig"],
                "liked": c["liked"],
                "saved": c["saved"],
                "note": c["note"],
                "app_reader_url": f"/read/{c['id']}",
            })

    return {
        "bridge": bstat,
        "libraries": bridge.list_libraries(),
        "taste_summary": taste_summary,
        "items": items,
        "recent_anchors": recent_anchors,
        "saved_fallback": saved_fallback,
    }


# ------------------------------------------------------------------ Document & Blocks

def get_document(paper_or_arxiv_id: str) -> dict[str, Any]:
    raw = (paper_or_arxiv_id or "").strip()
    if not raw or "\x00" in raw or ".." in raw:
        raise bridge.BridgeError("INVALID_IDENTIFIER", "Invalid paper identifier", 400)

    row = _lookup_paper(raw)
    bare_arxiv = row["arxiv_id"] if row else _VER_SUFFIX_RE.sub("", raw)
    local_cards = rank.cards_for([bare_arxiv]) if bare_arxiv else []
    local_card = local_cards[0] if local_cards else None

    if row:
        pid = row["paper_id"]
        stage = row["processing_stage"] or "QUEUED"
        if stage == "QUEUED":
            from . import jobs
            jobs.spawn_tracked(
                lambda: _compile_and_prewarm(pid, row["arxiv_id"], row["arxiv_version"]),
                f"paperloom-compile-{pid[:18]}",
            )

        authors = []
        try:
            raw_a = json.loads(row.get("authors_json") or "[]")
            authors = [a.get("name") if isinstance(a, dict) else str(a) for a in raw_a if a]
        except Exception:
            authors = []
        outline = json.loads(row.get("outline_json") or "[]")
        ready = stage in bridge.READY_STAGES
        trans_prog = reader_ai.translation_progress(pid) if ready else None

        impact = {
            "anchor_count": 0, "highlight_count": 0, "comment_count": 0, "qa_count": 0,
            "progress_observed": bool(row.get("progress_observed")), "progress": row.get("progress"),
        }
        editions = []
        con = db.connect()
        try:
            for r in con.execute(
                "SELECT kind, COUNT(*) n FROM taste_anchors "
                "WHERE active=1 AND (bound_identity IS NULL OR bound_identity='native') "
                "AND (arxiv_id=? OR academate_paper_id=?) GROUP BY kind",
                (row["arxiv_id"], pid),
            ):
                impact["anchor_count"] += int(r["n"])
                k = {"highlight": "highlight_count", "comment": "comment_count", "ai_question": "qa_count"}.get(r["kind"])
                if k:
                    impact[k] += int(r["n"])
            erows = con.execute("SELECT * FROM reader_papers WHERE arxiv_id=?", (row["arxiv_id"],)).fetchall()
            for er in sorted(erows, key=lambda x: bridge._version_num(x["arxiv_version"]), reverse=True):
                ep = er["paper_id"]
                editions.append({
                    "academate_paper_id": ep,
                    "paper_id": ep,
                    "arxiv_version": er["arxiv_version"],
                    "processing_stage": er["processing_stage"],
                    "app_reader_url": f"/read/{ep}",
                    "is_current": ep == pid,
                })
            lib_ids = _library_ids_for(con, pid)
        finally:
            con.close()

        paper_obj = {
            "id": pid,
            "arxiv_id": row["arxiv_id"],
            "arxiv_version": row["arxiv_version"],
            "source_kind": row["source_kind"],
            "title": row["title"] or (local_card["title"] if local_card else f"arXiv:{row['arxiv_id']}"),
            "abstract": row["abstract"] or (local_card["abstract"] if local_card else ""),
            "authors": authors,
            "processing_stage": stage,
            "error_message": row.get("error_message"),
            "is_favorite": bool(row.get("is_favorite")),
            "is_pinned": bool(row.get("is_pinned")),
            "figure_count": int(row.get("figure_count") or 0),
            "pdf_url": f"https://arxiv.org/pdf/{row['arxiv_id']}{row['arxiv_version']}.pdf",
            "html_url": f"https://arxiv.org/html/{row['arxiv_id']}{row['arxiv_version']}",
        }
        reading_state = {
            "block_id": row.get("last_block_id"),
            "progress": row.get("progress") or 0.0,
            "revision": int(row.get("progress_revision") or 0),
            "updated_at": row.get("progress_updated_at"),
        }
        mode = "native" if ready else ("failed" if stage == "FAILED" else "compiling")
        return {
            "mode": mode,
            "bridge_bound": True,
            "target_id": pid,
            "paper": paper_obj,
            "local_card": local_card,
            "link": _format_paper_link(row),
            "outline": outline,
            "translation_progress": trans_prog,
            "reading_state": reading_state,
            "taste_impact": impact,
            "editions": editions,
            "library_ids": lib_ids,
            "ai_configured": reader_ai.resolve_ai_runtime()["configured"],
        }

    if local_card:
        return {
            "mode": "local_preview",
            "bridge_bound": True,
            "target_id": local_card["id"],
            "paper": None,
            "local_card": local_card,
            "link": None,
            "outline": [],
            "translation_progress": None,
            "reading_state": None,
            "taste_impact": {"anchor_count": 0, "highlight_count": 0, "comment_count": 0, "qa_count": 0, "progress_observed": False, "progress": None},
            "editions": [],
            "library_ids": [],
            "ai_configured": reader_ai.resolve_ai_runtime()["configured"],
        }

    raise bridge.BridgeError("PAPER_NOT_FOUND", "未找到该论文，可在精读首页粘贴 arXiv ID 直接导入", 404)


def get_blocks(paper_id: str, *, after: str | None = None, limit: int = 120) -> dict[str, Any]:
    pid = _validate_id(paper_id, "paper_id")
    lim = max(1, min(300, int(limit)))
    after_seq = 0
    if after and str(after).isdigit():
        after_seq = int(after)
    elif after:
        con = db.connect()
        try:
            r = con.execute("SELECT seq FROM reader_blocks WHERE paper_id=? AND block_id=?", (pid, after)).fetchone()
            after_seq = int(r["seq"]) if r else 0
        finally:
            con.close()

    con = db.connect()
    try:
        rows = con.execute(
            "SELECT * FROM reader_blocks WHERE paper_id=? AND seq > ? ORDER BY seq ASC LIMIT ?",
            (pid, after_seq, lim + 1),
        ).fetchall()
    finally:
        con.close()

    has_more = len(rows) > lim
    page = rows[:lim]
    items = []
    for r in page:
        rp = json.loads(r["render_payload_json"] or "{}")
        tr = None
        if r["translated_text"] or r["translation_status"] in {"running", "failed"}:
            tr = {
                "translated_text": r["translated_text"] or "",
                "status": r["translation_status"],
                "error": r["translation_error"],
            }
        items.append({
            "id": r["block_id"],
            "seq": int(r["seq"]),
            "block_type": r["block_type"],
            "heading_level": r["heading_level"],
            "display_number": r["display_number"] or "",
            "source_text": r["source_text"],
            "render_payload": rp,
            "translation": tr,
            "translation_status": r["translation_status"],
        })
    next_cursor = str(page[-1]["seq"]) if (has_more and page) else None
    return {"items": items, "next_cursor": next_cursor}


def get_translation_progress(paper_id: str) -> dict[str, int]:
    return reader_ai.translation_progress(_validate_id(paper_id, "paper_id"))


def translate_remaining(paper_id: str) -> dict[str, int]:
    pid = _validate_id(paper_id, "paper_id")
    try:
        return reader_ai.enqueue_translation(pid, only_missing=True)
    except RuntimeError as ex:
        raise bridge.BridgeError("AI_NOT_CONFIGURED", str(ex), 422) from ex


# ------------------------------------------------------------------ Annotations, Comments & AI Q&A

def _format_annotation(row: dict[str, Any], comments: list[dict[str, Any]]) -> dict[str, Any]:
    out = {
        "id": row["annotation_id"],
        "paper_id": row["paper_id"],
        "block_id": row["block_id"],
        "target": row["target"],
        "annotation_type": row["annotation_type"],
        "is_highlighted": bool(row["is_highlighted"]),
        "selector": {
            "exact_quote": row["exact_quote"],
            "start_offset": row["start_offset"],
            "end_offset": row["end_offset"],
        },
        "resolved_start_offset": row["start_offset"],
        "resolved_end_offset": row["end_offset"],
        "body": row["body"],
        "comments": [
            {"id": c["comment_id"], "body": c["body"], "created_at": c["created_at"]}
            for c in comments
        ],
        "ai_answer": row["ai_answer"],
        "ai_status": row["ai_status"],
        "revision": int(row["revision"] or 1),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if row["ai_answer"] or row["ai_status"]:
        out["ai_response"] = {
            "body": row["ai_answer"] or "",
            "status": row["ai_status"] or "succeeded",
        }
    return out


def get_annotations(paper_id: str) -> list[dict[str, Any]]:
    pid = _validate_id(paper_id, "paper_id")
    con = db.connect()
    try:
        anns = [dict(r) for r in con.execute(
            "SELECT * FROM reader_annotations WHERE paper_id=? ORDER BY created_at DESC", (pid,)
        )]
        cmts = [dict(r) for r in con.execute(
            "SELECT * FROM reader_annotation_comments WHERE paper_id=? ORDER BY created_at ASC", (pid,)
        )]
    finally:
        con.close()
    by_ann: dict[str, list[dict[str, Any]]] = {}
    for c in cmts:
        by_ann.setdefault(c["annotation_id"], []).append(c)
    return [_format_annotation(a, by_ann.get(a["annotation_id"], [])) for a in anns]


def create_annotation(paper_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    pid = _validate_id(paper_id, "paper_id")
    raw_bid = str(payload.get("block_id") or "").strip()
    bid = _validate_id(raw_bid, "block_id") if raw_bid else ""
    raw_atype = str(payload.get("annotation_type") or "HIGHLIGHT").upper()
    init_q = str(payload.get("initial_question") or "").strip()
    init_c = str(payload.get("initial_comment") or "").strip()
    if raw_atype in {"QUESTION", "AI_QUESTION"} or init_q:
        atype = "QUESTION"
    elif raw_atype in {"COMMENT", "USER_NOTE", "ANNOTATION"} or init_c:
        atype = "COMMENT"
    else:
        atype = "HIGHLIGHT"
    target = str(payload.get("target") or ("PAPER" if not bid else "SOURCE")).upper()
    if target not in {"SOURCE", "TRANSLATION", "BLOCK", "PAPER"}:
        target = "SOURCE"
    sel = payload.get("selector") or {}
    quote = str(sel.get("exact_quote") or "").strip()[:1200]
    st_off = sel.get("start_offset")
    en_off = sel.get("end_offset")
    body = (init_q or init_c or str(payload.get("body") or "")).strip()[:4000]
    is_hl = 1 if payload.get("is_highlighted", bool(quote)) else 0

    aid = f"ann_{uuid.uuid4().hex[:14]}"
    now = db.now_iso()
    ai_status = "pending" if (atype == "QUESTION" and body) else None

    with db.writer() as con:
        con.execute(
            "INSERT INTO reader_annotations("
            "annotation_id, paper_id, block_id, target, annotation_type, is_highlighted, "
            "exact_quote, start_offset, end_offset, body, ai_answer, ai_status, revision, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, 1, ?, ?)",
            (aid, pid, bid, target, atype, is_hl, quote, st_off, en_off, body, ai_status, now, now),
        )
    _sync_paper_taste_anchors(pid)

    if atype == "QUESTION" and body:
        if not reader_ai.resolve_ai_runtime()["configured"]:
            with db.writer() as con:
                con.execute(
                    "UPDATE reader_annotations SET ai_answer=?, ai_status='failed', updated_at=? WHERE annotation_id=?",
                    ("请先在「设置 → AI 与精读引擎」中配置 AI 模型与 API Key。", db.now_iso(), aid),
                )
        else:
            from . import jobs
            jobs.spawn_tracked(lambda: reader_ai.run_annotation_qa(aid, body), f"paperloom-qa-{aid[:12]}")

    con = db.connect()
    try:
        row = dict(con.execute("SELECT * FROM reader_annotations WHERE annotation_id=?", (aid,)).fetchone())
    finally:
        con.close()
    return _format_annotation(row, [])


def add_comment(annotation_id: str, body: str, *, paper_id: str | None = None) -> dict[str, Any]:
    aid = _validate_id(annotation_id, "annotation_id")
    text = (body or "").strip()
    if not text:
        raise bridge.BridgeError("EMPTY_COMMENT", "评论内容不能为空", 400)
    con = db.connect()
    try:
        arow = con.execute("SELECT paper_id FROM reader_annotations WHERE annotation_id=?", (aid,)).fetchone()
    finally:
        con.close()
    if not arow:
        raise bridge.BridgeError("ANNOTATION_NOT_FOUND", "批注不存在", 404)
    pid = arow["paper_id"]
    cid = f"cmt_{uuid.uuid4().hex[:12]}"
    now = db.now_iso()
    with db.writer() as con:
        con.execute(
            "INSERT INTO reader_annotation_comments(comment_id, annotation_id, paper_id, body, created_at) "
            "VALUES(?, ?, ?, ?, ?)",
            (cid, aid, pid, text[:4000], now),
        )
        con.execute(
            "UPDATE reader_annotations SET revision=revision+1, updated_at=? WHERE annotation_id=?",
            (now, aid),
        )
    _sync_paper_taste_anchors(pid)
    return {"id": cid, "annotation_id": aid, "body": text, "created_at": now}


def add_question(annotation_id: str, body: str, *, paper_id: str | None = None) -> dict[str, Any]:
    aid = _validate_id(annotation_id, "annotation_id")
    text = (body or "").strip()
    if not text:
        raise bridge.BridgeError("EMPTY_QUESTION", "提问内容不能为空", 400)
    con = db.connect()
    try:
        arow = con.execute("SELECT * FROM reader_annotations WHERE annotation_id=?", (aid,)).fetchone()
    finally:
        con.close()
    if not arow:
        raise bridge.BridgeError("ANNOTATION_NOT_FOUND", "批注不存在", 404)
    pid = arow["paper_id"]
    now = db.now_iso()
    with db.writer() as con:
        con.execute(
            "UPDATE reader_annotations SET annotation_type='QUESTION', body=?, ai_status='pending', "
            "revision=revision+1, updated_at=? WHERE annotation_id=?",
            (text[:4000], now, aid),
        )
    _sync_paper_taste_anchors(pid)
    if reader_ai.resolve_ai_runtime()["configured"]:
        from . import jobs
        jobs.spawn_tracked(lambda: reader_ai.run_annotation_qa(aid, text), f"paperloom-qa-{aid[:12]}")
    else:
        with db.writer() as con:
            con.execute(
                "UPDATE reader_annotations SET ai_answer=?, ai_status='failed', updated_at=? WHERE annotation_id=?",
                ("请先在「设置 → AI 与精读引擎」中配置 AI 模型与 API Key。", db.now_iso(), aid),
            )
    return {"id": aid, "status": "pending"}


def delete_annotation(annotation_id: str, *, paper_id: str | None = None) -> None:
    aid = _validate_id(annotation_id, "annotation_id")
    con = db.connect()
    try:
        arow = con.execute("SELECT paper_id FROM reader_annotations WHERE annotation_id=?", (aid,)).fetchone()
    finally:
        con.close()
    if not arow:
        return
    pid = arow["paper_id"]
    with db.writer() as con:
        con.execute("DELETE FROM reader_annotation_comments WHERE annotation_id=?", (aid,))
        con.execute("DELETE FROM reader_annotations WHERE annotation_id=?", (aid,))
    _sync_paper_taste_anchors(pid)


# ------------------------------------------------------------------ Paper Map & Bibliography

def get_visual_map(paper_id: str) -> dict[str, Any]:
    pid = _validate_id(paper_id, "paper_id")
    con = db.connect()
    try:
        mrow = con.execute("SELECT * FROM reader_paper_maps WHERE paper_id=?", (pid,)).fetchone()
        qrows = [dict(r) for r in con.execute(
            "SELECT * FROM reader_map_questions WHERE paper_id=? ORDER BY rowid ASC", (pid,)
        )]
        frows = [dict(r) for r in con.execute(
            "SELECT * FROM reader_map_followups WHERE paper_id=? ORDER BY created_at ASC", (pid,)
        )]
    finally:
        con.close()

    configured = reader_ai.resolve_ai_runtime()["configured"]
    if not mrow:
        return {
            "configured": configured,
            "paper_map": {
                "paper_id": pid,
                "status": "NOT_STARTED",
                "summary_zh": "",
                "nodes": [],
                "edges": [],
                "questions": [],
            },
        }

    fu_by_node: dict[str, list[dict[str, Any]]] = {}
    for f in frows:
        fu_by_node.setdefault(f["node_id"], []).append({
            "id": f["followup_id"],
            "question": f["question"],
            "answer": f["answer"],
            "status": f["status"],
            "created_at": f["created_at"],
        })

    nodes = json.loads(mrow["nodes_json"] or "[]")
    for n in nodes:
        n["follow_ups"] = fu_by_node.get(n.get("id"), [])
    edges = json.loads(mrow["edges_json"] or "[]")
    questions = [
        {
            "id": q["question_id"],
            "key": q["question_key"],
            "dimension": q["dimension"],
            "text": q["text"],
            "rationale": q["rationale"],
            "answer": q["answer"],
            "evidence_block_ids": json.loads(q["evidence_block_ids_json"] or "[]"),
            "status": q["status"],
        }
        for q in qrows
    ]
    return {
        "configured": configured,
        "paper_map": {
            "paper_id": pid,
            "status": mrow["status"],
            "summary_zh": mrow["summary_zh"] or "",
            "error_message": mrow["error_message"],
            "nodes": nodes,
            "edges": edges,
            "questions": questions,
            "updated_at": mrow["updated_at"],
        },
    }


def generate_visual_map(paper_id: str) -> dict[str, Any]:
    pid = _validate_id(paper_id, "paper_id")
    try:
        return reader_ai.enqueue_paper_map(pid)
    except RuntimeError as ex:
        raise bridge.BridgeError("AI_NOT_CONFIGURED", str(ex), 422) from ex


def answer_map_question(question_id: str) -> dict[str, Any]:
    qid = _validate_id(question_id, "question_id")
    if not reader_ai.resolve_ai_runtime()["configured"]:
        raise bridge.BridgeError("AI_NOT_CONFIGURED", "请先在「设置 → AI 与精读引擎」中配置统一 AI 模型与 API Key。", 422)
    with db.writer() as con:
        cur = con.execute(
            "UPDATE reader_map_questions SET status='RUNNING', updated_at=? WHERE question_id=?",
            (db.now_iso(), qid),
        )
        if cur.rowcount == 0:
            raise bridge.BridgeError("QUESTION_NOT_FOUND", "问题不存在", 404)
    from . import jobs
    jobs.spawn_tracked(lambda: reader_ai.run_answer_map_question(qid), f"paperloom-mq-{qid[:12]}")
    return {"id": qid, "status": "RUNNING"}


def followup_map_node(node_id: str, question: str, *, paper_id: str | None = None) -> dict[str, Any]:
    nid = _validate_id(node_id, "node_id")
    q = (question or "").strip()
    if not q:
        raise bridge.BridgeError("EMPTY_QUESTION", "追问内容不能为空", 400)
    if not reader_ai.resolve_ai_runtime()["configured"]:
        raise bridge.BridgeError("AI_NOT_CONFIGURED", "请先在「设置 → AI 与精读引擎」中配置统一 AI 模型与 API Key。", 422)

    pid = paper_id
    if not pid:
        con = db.connect()
        try:
            for r in con.execute("SELECT paper_id, nodes_json FROM reader_paper_maps ORDER BY updated_at DESC"):
                nodes = json.loads(r["nodes_json"] or "[]")
                if any(n.get("id") == nid for n in nodes):
                    pid = r["paper_id"]
                    break
        finally:
            con.close()
    if not pid:
        raise bridge.BridgeError("NODE_NOT_FOUND", "未找到对应的理解图节点", 404)

    fid = f"fu_{uuid.uuid4().hex[:12]}"
    now = db.now_iso()
    with db.writer() as con:
        con.execute(
            "INSERT INTO reader_map_followups(followup_id, paper_id, node_id, question, answer, status, created_at) "
            "VALUES(?, ?, ?, ?, '', 'RUNNING', ?)",
            (fid, pid, nid, q[:1500], now),
        )
    from . import jobs
    jobs.spawn_tracked(lambda: reader_ai.run_map_followup(fid), f"paperloom-fu-{fid[:12]}")
    return {"id": fid, "node_id": nid, "question": q, "status": "RUNNING"}


def get_bibliography(paper_id: str) -> dict[str, Any]:
    pid = _validate_id(paper_id, "paper_id")
    row = _lookup_paper(pid)
    if not row:
        raise bridge.BridgeError("PAPER_NOT_FOUND", "论文不存在", 404)
    entries = json.loads(row.get("bib_json") or "[]")
    return {"items": entries, "entries": entries, "count": len(entries)}


# ------------------------------------------------------------------ Preferences, Reading State, Versions & Migration

def update_preferences(paper_id: str, *, is_favorite: bool | None = None, is_pinned: bool | None = None) -> dict[str, Any]:
    pid = _validate_id(paper_id, "paper_id")
    row = _lookup_paper(pid)
    if not row:
        raise bridge.BridgeError("PAPER_NOT_FOUND", "论文不存在", 404)
    now = db.now_iso()
    fav = int(bool(is_favorite)) if is_favorite is not None else int(row["is_favorite"])
    pin = int(bool(is_pinned)) if is_pinned is not None else int(row["is_pinned"])
    with db.writer() as con:
        con.execute(
            "UPDATE reader_papers SET is_favorite=?, is_pinned=?, updated_at=? WHERE paper_id=?",
            (fav, pin, now, row["paper_id"]),
        )
        con.execute(
            "UPDATE paper_links SET is_favorite=?, updated_at=? WHERE bound_identity='native' AND academate_paper_id=?",
            (fav, now, row["paper_id"]),
        )
    return {"paper_id": row["paper_id"], "is_favorite": bool(fav), "is_pinned": bool(pin)}


def update_reading_state(
    paper_id: str,
    *,
    block_id: str | None,
    progress: float,
    revision: int | None = None,
) -> dict[str, Any]:
    pid = _validate_id(paper_id, "paper_id")
    row = _lookup_paper(pid)
    if not row:
        raise bridge.BridgeError("PAPER_NOT_FOUND", "论文不存在", 404)
    clamped = max(0.0, min(1.0, float(progress)))
    new_rev = int(row["progress_revision"] or 0) + 1
    status = "COMPLETED" if clamped >= 0.92 else ("IN_PROGRESS" if clamped >= 0.05 else "UNREAD")
    now = db.now_iso()
    with db.writer() as con:
        con.execute(
            "UPDATE reader_papers SET progress=?, last_block_id=?, progress_revision=?, progress_observed=1, "
            "reading_status=?, progress_updated_at=?, updated_at=? WHERE paper_id=?",
            (clamped, block_id, new_rev, status, now, now, row["paper_id"]),
        )
        con.execute(
            "UPDATE paper_links SET progress=?, progress_revision=?, progress_observed=1, "
            "reading_status=?, progress_updated_at=?, updated_at=? "
            "WHERE bound_identity='native' AND academate_paper_id=?",
            (clamped, new_rev, status, now, now, row["paper_id"]),
        )
    return {
        "paper_id": row["paper_id"],
        "block_id": block_id,
        "progress": clamped,
        "revision": new_rev,
        "reading_status": status,
        "updated_at": now,
    }


def get_versions(paper_id: str, *, check: bool = False) -> dict[str, Any]:
    pid = _validate_id(paper_id, "paper_id")
    row = _lookup_paper(pid)
    if not row:
        raise bridge.BridgeError("PAPER_NOT_FOUND", "论文不存在", 404)
    aid = row["arxiv_id"]
    cur_v = row["arxiv_version"]
    latest_v = cur_v
    if check:
        try:
            res = arxiv.fetch_by_ids([aid])
            if res and res[0].get("version"):
                latest_v = ingest.normalize_version(res[0]["version"])
        except Exception as ex:
            log.info("OAI version check failed for %s: %r", aid, ex)
    return {
        "arxiv_id": aid,
        "current_version": cur_v,
        "latest_version": latest_v,
        "has_update": bridge._version_num(latest_v) > bridge._version_num(cur_v),
    }


def upgrade(paper_id: str, *, version: str, force: bool = False) -> dict[str, Any]:
    pid = _validate_id(paper_id, "paper_id")
    row = _lookup_paper(pid)
    if not row:
        raise bridge.BridgeError("PAPER_NOT_FOUND", "论文不存在", 404)
    if not re.fullmatch(r"v[1-9][0-9]*", version):
        raise bridge.BridgeError("INVALID_VERSION", "版本号格式须为 v1/v2...", 400)
    res = import_paper(row["arxiv_id"], version=version, force=force)
    return {
        **res,
        "source_paper_id": row["paper_id"],
        "target_paper_id": res["paper_id"],
        "app_reader_url": f"/read/{res['paper_id']}",
    }


def _match_block_for_quote(target_blocks: list[dict[str, Any]], quote: str, fallback_block_id: str) -> tuple[str, int | None, int | None]:
    q = (quote or "").strip()
    if q:
        for b in target_blocks:
            src = b["source_text"] or ""
            idx = src.find(q)
            if idx >= 0:
                return b["block_id"], idx, idx + len(q)
        # Relaxed whitespace-normalized substring match
        q_low = re.sub(r"\s+", " ", q.lower())
        q_words = set(re.findall(r"[a-z0-9]{4,}", q_low))
        if q_words:
            best_bid, best_score = fallback_block_id, 0.0
            for b in target_blocks:
                bw = set(re.findall(r"[a-z0-9]{4,}", (b["source_text"] or "").lower()))
                if not bw:
                    continue
                overlap = len(q_words & bw) / len(q_words)
                if overlap > best_score:
                    best_score = overlap
                    best_bid = b["block_id"]
            if best_score >= 0.45:
                return best_bid, None, None
    return fallback_block_id, None, None


def migration_preview(source_paper_id: str, target_paper_id: str) -> dict[str, Any]:
    spid = _validate_id(source_paper_id, "source_paper_id")
    tpid = _validate_id(target_paper_id, "target_paper_id")
    con = db.connect()
    try:
        src_anns = [dict(r) for r in con.execute(
            "SELECT * FROM reader_annotations WHERE paper_id=? ORDER BY created_at ASC", (spid,)
        )]
        existing_quotes = {
            (r["exact_quote"], r["body"])
            for r in con.execute("SELECT exact_quote, body FROM reader_annotations WHERE paper_id=?", (tpid,))
        }
    finally:
        con.close()
    candidates = [
        {
            "source_annotation_id": a["annotation_id"],
            "id": a["annotation_id"],
            "exact_quote": a["exact_quote"],
            "body": a["body"],
            "annotation_type": a["annotation_type"],
        }
        for a in src_anns
        if (a["exact_quote"], a["body"]) not in existing_quotes
    ]
    return {"source_paper_id": spid, "target_paper_id": tpid, "candidates": candidates}


def migration_copy(source_paper_id: str, target_paper_id: str, source_annotation_ids: list[str]) -> dict[str, Any]:
    spid = _validate_id(source_paper_id, "source_paper_id")
    tpid = _validate_id(target_paper_id, "target_paper_id")
    if not source_annotation_ids:
        return {"copied": 0}
    con = db.connect()
    try:
        target_blocks = [dict(r) for r in con.execute(
            "SELECT block_id, source_text FROM reader_blocks WHERE paper_id=? ORDER BY seq ASC", (tpid,)
        )]
        q = ",".join("?" * len(source_annotation_ids))
        src_anns = [dict(r) for r in con.execute(
            f"SELECT * FROM reader_annotations WHERE paper_id=? AND annotation_id IN ({q})",
            [spid, *source_annotation_ids],
        )]
    finally:
        con.close()
    if not target_blocks:
        raise bridge.BridgeError("TARGET_NOT_READY", "目标版本尚未解析完成，请稍后再迁移批注", 409)

    fallback_bid = target_blocks[0]["block_id"]
    now = db.now_iso()
    copied = 0
    with db.writer() as con:
        for a in src_anns:
            tbid, st_off, en_off = _match_block_for_quote(target_blocks, a["exact_quote"], fallback_bid)
            new_aid = f"ann_{uuid.uuid4().hex[:14]}"
            con.execute(
                "INSERT INTO reader_annotations("
                "annotation_id, paper_id, block_id, target, annotation_type, is_highlighted, "
                "exact_quote, start_offset, end_offset, body, ai_answer, ai_status, revision, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (
                    new_aid, tpid, tbid, a["target"], a["annotation_type"], a["is_highlighted"],
                    a["exact_quote"], st_off, en_off, a["body"], a["ai_answer"], a["ai_status"], now, now,
                ),
            )
            copied += 1
    _sync_paper_taste_anchors(tpid)
    return {"copied": copied}


def delete_paper(paper_id: str) -> None:
    """Completely purge a native reader paper, its blocks/maps/annotations, links, and cached figures."""
    pid = _validate_id(paper_id, "paper_id")
    with db.writer() as con:
        con.execute("DELETE FROM reader_library_items WHERE paper_id=?", (pid,))
        con.execute("DELETE FROM reader_blocks WHERE paper_id=?", (pid,))
        con.execute("DELETE FROM reader_annotation_comments WHERE paper_id=?", (pid,))
        con.execute("DELETE FROM reader_annotations WHERE paper_id=?", (pid,))
        con.execute("DELETE FROM reader_paper_maps WHERE paper_id=?", (pid,))
        con.execute("DELETE FROM reader_map_questions WHERE paper_id=?", (pid,))
        con.execute("DELETE FROM reader_map_followups WHERE paper_id=?", (pid,))
        con.execute("DELETE FROM reader_papers WHERE paper_id=?", (pid,))
        con.execute("DELETE FROM paper_link_libraries WHERE bound_identity='native' AND library_item_id=?", (pid,))
        con.execute("DELETE FROM paper_links WHERE bound_identity='native' AND academate_paper_id=?", (pid,))
        con.execute("DELETE FROM taste_anchors WHERE bound_identity='native' AND academate_paper_id=?", (pid,))
        con.execute("DELETE FROM paper_author_edges WHERE bound_identity='native' AND academate_paper_id=?", (pid,))
    adir = config.reader_assets_dir() / pid
    if adir.exists():
        shutil.rmtree(adir, ignore_errors=True)


# ------------------------------------------------------------------ Safe Local Asset Serving

def serve_asset(paper_id: str, asset_path: str) -> tuple[bytes, str, dict[str, str]]:
    """Serve a locally cached figure/asset with strict traversal protection and browser-friendly SVG headers."""
    pid = _validate_id(paper_id, "paper_id")
    rel = _validate_rel_asset_path(asset_path)
    base = (config.reader_assets_dir() / pid).resolve()
    target = (base / rel).resolve()
    try:
        target.relative_to(base)
    except ValueError:
        raise bridge.BridgeError("INVALID_ASSET_PATH", "Path traversal rejected", 400) from None
    if not target.is_file():
        raise bridge.BridgeError("ASSET_NOT_FOUND", "Asset not found", 404)

    mime, _ = mimetypes.guess_type(target.name)
    raw_ct = (mime or "application/octet-stream").lower()
    if raw_ct not in _SAFE_MEDIA_TYPES:
        raise bridge.BridgeError("UNSAFE_ASSET_TYPE", f"Disallowed asset media type: {raw_ct}", 415)

    headers = {
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=604800",
    }
    if raw_ct == "image/svg+xml":
        # Safe CSP without 'sandbox' so Safari/Chrome render SVGs reliably inside <img> AND direct zoom tabs.
        headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; img-src data:"
    elif raw_ct == "application/pdf":
        headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return target.read_bytes(), raw_ct, headers


# Aliases kept for main.py route compatibility
proxy_asset = serve_asset


def proxy_render_asset(paper_id: str, _block_id: str, asset_name: str) -> tuple[bytes, str, dict[str, str]]:
    return serve_asset(paper_id, asset_name)
