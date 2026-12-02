"""Unified Deep Read BFF: proxies AcadeMate v2 Reader APIs onto PaperLoom's single origin.

Design invariants:
- Reuses bridge._api_request (native transport, origin pinning, crash-safe refresh, CA bundle).
- Zero upstream AcadeMate modifications; strictly consumes public /api/v2/* endpoints.
- Immediate local Taste synchronization on annotation/highlight/AI-question mutations and
  reading-state writes (progress_observed=1 feeds PaperLoom's Taste engine in real time).
- Safe media asset proxying: strict path validation, media allowlist, X-Content-Type-Options: nosniff,
  and sandbox CSP on SVG/PDF so untrusted arXiv assets can never run script on PaperLoom's origin.
- Graceful local preview fallback when AcadeMate is not bound or a paper is not yet imported.
"""
from __future__ import annotations

import json
import logging
import re
import time
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx

from . import arxiv, bridge, config, db, rank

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
_SANDBOXED_MEDIA_TYPES = frozenset({"image/svg+xml", "application/pdf"})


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


def _validate_asset_name(name: str) -> str:
    s = (name or "").strip()
    if not s or "/" in s or "\\" in s or "\x00" in s or s in {".", ".."} or ".." in s:
        raise bridge.BridgeError("INVALID_ASSET_NAME", "Invalid render asset name", 400)
    return s


def _quote_rel_path(rel_path: str) -> str:
    return "/".join(quote(seg, safe="") for seg in rel_path.split("/"))


def _raise_upstream(r, code: str) -> None:
    detail = ""
    try:
        j = r.json()
        detail = j.get("detail") or j.get("message") or j.get("code") or ""
    except Exception:
        detail = r.text[:180]
    status = r.status_code if 400 <= r.status_code < 600 else 502
    raise bridge.BridgeError(code, f"HTTP {r.status_code}: {detail}" if detail else f"HTTP {r.status_code}", status)


def _sync_annotations_best_effort(paper_id: str) -> None:
    ident = bridge.bound_identity()
    if not ident:
        return
    try:
        bridge.sync_paper_annotations(ident, paper_id)
    except Exception as ex:
        log.warning("Real-time annotation taste sync deferred for %s: %r", paper_id, ex)


def _lookup_link(paper_or_arxiv_id: str) -> dict | None:
    ident = bridge.bound_identity()
    if not ident:
        return None
    raw = (paper_or_arxiv_id or "").strip()
    bare = _VER_SUFFIX_RE.sub("", raw)
    con = db.connect()
    try:
        row = con.execute(
            "SELECT * FROM paper_links WHERE bound_identity=? AND academate_paper_id=? LIMIT 1",
            (ident, raw),
        ).fetchone()
        if not row:
            row = con.execute(
                "SELECT * FROM paper_links WHERE bound_identity=? AND arxiv_id=? "
                "ORDER BY updated_at DESC LIMIT 1",
                (ident, bare),
            ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def _format_link_row(row: dict, cfg: dict | None = None) -> dict:
    stage = row.get("processing_stage") or ""
    pid = row["academate_paper_id"]
    return {
        "academate_paper_id": pid,
        "library_item_id": row["library_item_id"],
        "arxiv_id": row["arxiv_id"],
        "arxiv_version": row["arxiv_version"],
        "processing_stage": stage,
        "ready": stage in bridge.READY_STAGES,
        "reading_status": row.get("reading_status") or "UNREAD",
        "is_favorite": bool(row.get("is_favorite")),
        "progress": row.get("progress"),
        "progress_revision": int(row.get("progress_revision") or 0),
        "progress_observed": bool(row.get("progress_observed")),
        "progress_updated_at": row.get("progress_updated_at"),
        "user_ann_count": int(row.get("user_ann_count") or 0),
        "user_qa_count": int(row.get("user_qa_count") or 0),
        "map_ready": bool(row.get("map_ready")),
        "prewarm_authorized": bool(row.get("prewarm_authorized")),
        "app_reader_url": f"/read/{pid}",
        "external_reader_url": bridge.reader_url(pid, cfg),
        "updated_at": row.get("updated_at"),
    }


# ------------------------------------------------------------------ Reading Desk

def _library_ids(con, identity: str | None, item_id: str | None) -> list[str]:
    return [r["library_id"] for r in con.execute(
        "SELECT library_id FROM paper_link_libraries WHERE bound_identity=? AND library_item_id=? ORDER BY library_id",
        (identity, item_id),
    )]


def reading_desk(limit: int = 80, *, q: str | None = None, library_id: str | None = None) -> dict:
    """Return the unified Deep Read desk: active AcadeMate papers, recent marginalia, and local saved fallback."""
    cfg = config.load()
    bstat = bridge.status()
    ident = bridge.bound_identity()
    items: list[dict] = []
    recent_anchors: list[dict] = []
    saved_fallback: list[dict] = []
    if library_id is not None:
        library_id = _validate_id(library_id, "library_id")
    search = (q or "").strip().lower()

    con = db.connect()
    try:
        taste_summary = {
            "linked_papers": bstat["linked_papers"], "synced_anchors": bstat["synced_anchors"],
            "ready_papers": con.execute(
                "SELECT COUNT(*) FROM paper_links WHERE bound_identity=? "
                "AND processing_stage IN ('READING_READY', 'SEMANTIC_READY', 'KNOWLEDGE_READY')", (ident,),
            ).fetchone()[0],
            "unread_briefings": con.execute("SELECT COUNT(*) FROM digest_items WHERE read_at IS NULL").fetchone()[0],
        }
        if ident:
            filters = ["pl.bound_identity=?"]
            args: list = [ident]
            if search:
                filters.append("(instr(lower(COALESCE(p.title, '')), ?) > 0 "
                               "OR instr(lower(COALESCE(p.authors, '')), ?) > 0 OR instr(lower(pl.arxiv_id), ?) > 0)")
                args.extend([search] * 3)
            if library_id:
                filters.append("EXISTS (SELECT 1 FROM paper_link_libraries pll WHERE pll.bound_identity=pl.bound_identity "
                               "AND pll.library_item_id=pl.library_item_id AND pll.library_id=?)")
                args.append(library_id)
            rows = con.execute(
                "SELECT pl.*, p.title, p.authors, p.published, p.venue, p.oa_venue, p.primary_cat, "
                "       p.fig_state, p.tldr, p.citations, i.liked, i.saved, i.comment "
                "FROM paper_links pl "
                "LEFT JOIN papers p ON p.id = pl.arxiv_id "
                "LEFT JOIN interactions i ON i.id = pl.arxiv_id "
                f"WHERE {' AND '.join(filters)} "
                "ORDER BY pl.is_favorite DESC, COALESCE(pl.progress_updated_at, pl.updated_at) DESC "
                "LIMIT ?",
                [*args, max(1, min(200, limit))],
            ).fetchall()
            for r in rows:
                rd = dict(r)
                authors = []
                try:
                    raw_a = json.loads(rd.get("authors") or "[]")
                    authors = [a.get("name") if isinstance(a, dict) else str(a) for a in raw_a if a]
                except Exception:
                    authors = []
                info = _format_link_row(rd, cfg)
                info.update({
                    "library_ids": _library_ids(con, ident, rd["library_item_id"]),
                    "title": rd.get("title") or f"arXiv:{rd['arxiv_id']}",
                    "authors": authors,
                    "first_author": authors[0] if authors else "",
                    "n_authors": len(authors),
                    "published": (rd.get("published") or "")[:10],
                    "venue": rd.get("venue") or rd.get("oa_venue") or "",
                    "primary": rd.get("primary_cat") or "",
                    "fig": f"/api/img/{rd['arxiv_id']}" if rd.get("fig_state") == 1 else None,
                    "tldr": rd.get("tldr") or "",
                    "citations": rd.get("citations"),
                    "liked": bool(rd.get("liked")),
                    "saved": bool(rd.get("saved")),
                    "note": rd.get("comment") or "",
                })
                items.append(info)

            arows = con.execute(
                "SELECT id, kind, arxiv_id, academate_paper_id, paper_title, text, weight, updated_at "
                "FROM taste_anchors "
                "WHERE bound_identity=? AND active=1 AND kind IN ('highlight', 'comment', 'ai_question') "
                "ORDER BY updated_at DESC LIMIT 18",
                (ident,),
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

        # Always provide up to 16 local saved/liked papers not yet in AcadeMate so users can open/send from Desk.
        linked_arxiv = {r["arxiv_id"] for r in con.execute(
            "SELECT arxiv_id FROM paper_links WHERE bound_identity=?", (ident,),
        )}
        srows = con.execute(
            "SELECT i.id FROM interactions i JOIN papers p ON p.id = i.id "
            "WHERE (i.saved=1 OR i.liked=1) AND i.hidden=0 "
            "AND (?='' OR instr(lower(p.title), ?) > 0 OR instr(lower(p.authors), ?) > 0 OR instr(lower(p.id), ?) > 0) "
            "ORDER BY i.updated DESC LIMIT 24", [search] * 4,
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

    libraries = []
    if bstat["bound"]:
        try:
            libraries = bridge.list_libraries()
        except (bridge.BridgeError, httpx.HTTPError):
            pass
    return {
        "bridge": bstat,
        "libraries": libraries,
        "taste_summary": taste_summary,
        "items": items,
        "recent_anchors": recent_anchors,
        "saved_fallback": saved_fallback,
    }


def import_and_open(source_text: str, *, force: bool = False) -> dict:
    """Parse an arXiv ID/URL from the Reading Desk input bar and open it in PaperLoom Reader."""
    raw = (source_text or "").strip()
    if not raw:
        raise bridge.BridgeError("EMPTY_SOURCE", "Please enter an arXiv ID or URL", 400)
    ids = arxiv.extract_arxiv_ids(raw, max_ids=1)
    if not ids:
        raise bridge.BridgeError("NO_ARXIV_ID", "Could not recognize an arXiv ID in input", 400)
    bare_id = ids[0]
    m_ver = re.search(rf"{re.escape(bare_id)}v(\d+)", raw, re.IGNORECASE)
    version = int(m_ver.group(1)) if m_ver else None

    if bridge.bound_identity():
        res = bridge.send_to_academate(bare_id, version=version, force=force)
        return {
            "mode": "academate",
            "target_id": res["paper_id"],
            "app_reader_url": f"/read/{res['paper_id']}",
            **res,
        }

    # Unbound fallback: hydrate metadata locally so local preview still works immediately.
    try:
        arxiv.hydrate_ids([bare_id], source="reader")
    except Exception as ex:
        raise bridge.BridgeError("ARXIV_FETCH_FAILED", str(ex), 502) from ex
    cards = rank.cards_for([bare_id])
    if not cards:
        raise bridge.BridgeError("PAPER_NOT_FOUND", f"arXiv:{bare_id} not found", 404)
    return {
        "mode": "local_preview",
        "target_id": bare_id,
        "arxiv_id": bare_id,
        "app_reader_url": f"/read/{bare_id}",
    }


# ------------------------------------------------------------------ Unified Document & Content

def _get_document(paper_or_arxiv_id: str) -> dict:
    """Resolve an AcadeMate paper_id OR arXiv ID into a unified editorial reader document envelope."""
    raw = (paper_or_arxiv_id or "").strip()
    if not raw or "\x00" in raw or ".." in raw:
        raise bridge.BridgeError("INVALID_IDENTIFIER", "Invalid paper identifier", 400)

    cfg = config.load()
    ident = bridge.bound_identity()
    link = _lookup_link(raw)
    bare_arxiv = link["arxiv_id"] if link else _VER_SUFFIX_RE.sub("", raw)
    local_cards = rank.cards_for([bare_arxiv]) if bare_arxiv else []
    local_card = local_cards[0] if local_cards else None

    target_pid: str | None = None
    if ident:
        if link:
            target_pid = link["academate_paper_id"]
        elif _SAFE_ID_RE.match(raw) and not local_card:
            # Allow opening an AcadeMate paper_id directly even before local link table syncs it.
            target_pid = raw

    if ident and target_pid:
        pr = bridge._api_request("GET", f"/api/v2/papers/{_validate_id(target_pid, 'paper_id')}")
        if pr.status_code == 404:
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
                    "external_reader_url": "",
                }
            raise bridge.BridgeError("PAPER_NOT_FOUND", "Paper not found in AcadeMate", 404)
        if pr.status_code != 200:
            _raise_upstream(pr, "PAPER_FETCH_FAILED")

        paper = pr.json()
        stage = str(paper.get("processing_stage") or "")
        p_arxiv = _VER_SUFFIX_RE.sub("", str(paper.get("arxiv_id") or bare_arxiv))
        if not local_card and p_arxiv:
            lc = rank.cards_for([p_arxiv])
            local_card = lc[0] if lc else None

        # Keep local paper_links stage & favorite fresh when viewed inside PaperLoom.
        if link and stage and stage != link.get("processing_stage"):
            with db.writer() as con:
                con.execute(
                    "UPDATE paper_links SET processing_stage=?, updated_at=? "
                    "WHERE bound_identity=? AND academate_paper_id=?",
                    (stage, db.now_iso(), ident, target_pid),
                )
            link["processing_stage"] = stage

        ready = stage in bridge.READY_STAGES
        outline: list[dict] = []
        trans_prog: dict | None = None
        reading_state: dict | None = None

        if ready:
            outr = bridge._api_request("GET", f"/api/v2/papers/{target_pid}/outline")
            if outr.status_code == 200:
                outline = outr.json()
            progr = bridge._api_request("GET", f"/api/v2/papers/{target_pid}/progress")
            if progr.status_code == 200:
                trans_prog = progr.json()
            if link and link.get("library_item_id"):
                rsr = bridge._api_request("GET", f"/api/v2/me/library-items/{link['library_item_id']}/reading-state")
                if rsr.status_code == 200:
                    reading_state = rsr.json()
            bridge._active_paper_hints[target_pid] = time.time()

        return {
            "mode": "academate" if ready else "compiling",
            "bridge_bound": True,
            "target_id": target_pid,
            "paper": paper,
            "local_card": local_card,
            "link": _format_link_row(link, cfg) if link else None,
            "outline": outline,
            "translation_progress": trans_prog,
            "reading_state": reading_state,
            "external_reader_url": bridge.reader_url(target_pid, cfg),
        }

    if local_card:
        return {
            "mode": "local_preview",
            "bridge_bound": bool(ident),
            "target_id": local_card["id"],
            "paper": None,
            "local_card": local_card,
            "link": None,
            "outline": [],
            "translation_progress": None,
            "reading_state": None,
            "external_reader_url": "",
        }

    raise bridge.BridgeError("PAPER_NOT_FOUND", "Paper not found locally or in AcadeMate", 404)


def get_document(paper_or_arxiv_id: str) -> dict:
    doc = _get_document(paper_or_arxiv_id)
    identity = bridge.bound_identity()
    link = _lookup_link(paper_or_arxiv_id)
    aid = (link or {}).get("arxiv_id") or (doc.get("local_card") or {}).get("id")
    if not aid:
        aid = _VER_SUFFIX_RE.sub("", str((doc.get("paper") or {}).get("arxiv_id") or ""))
    impact = {"anchor_count": 0, "highlight_count": 0, "comment_count": 0, "qa_count": 0,
              "progress_observed": bool(link and link["progress_observed"]), "progress": link["progress"] if link else None}
    editions = []
    con = db.connect()
    try:
        for r in con.execute(
            "SELECT kind, COUNT(*) n FROM taste_anchors WHERE bound_identity=? AND active=1 "
            "AND (arxiv_id=? OR academate_paper_id=?) GROUP BY kind", (identity, aid, doc["target_id"]),
        ):
            impact["anchor_count"] += r["n"]
            key = {"highlight": "highlight_count", "comment": "comment_count", "ai_question": "qa_count"}.get(r["kind"])
            if key:
                impact[key] += r["n"]
        rows = con.execute("SELECT * FROM paper_links WHERE bound_identity=? AND arxiv_id=?", (identity, aid)).fetchall()
        for row in sorted(rows, key=lambda r: bridge._version_num(r["arxiv_version"]), reverse=True):
            pid = row["academate_paper_id"]
            editions.append({"academate_paper_id": pid, "arxiv_version": row["arxiv_version"],
                             "processing_stage": row["processing_stage"], "app_reader_url": f"/read/{pid}",
                             "is_current": pid == doc["target_id"]})
        doc["library_ids"] = _library_ids(con, identity, link["library_item_id"] if link else None)
    finally:
        con.close()
    return {**doc, "taste_impact": impact, "editions": editions}


def _require_paper_link(paper_id: str) -> dict:
    pid = _validate_id(paper_id, "paper_id")
    link = _lookup_link(pid)
    if not link or link["academate_paper_id"] != pid:
        raise bridge.BridgeError("PAPER_NOT_LINKED", "Paper is not linked to the current engine identity", 404)
    return link


def get_versions(paper_id: str, *, check: bool = False) -> dict:
    link = _require_paper_link(paper_id)
    con = db.connect()
    try:
        libs = _library_ids(con, bridge.bound_identity(), link["library_item_id"])
    finally:
        con.close()
    lib = _validate_id(libs[0] if libs else config.load()["bridge"]["library_id"], "library_id")
    iid = _validate_id(link["library_item_id"], "library_item_id")
    r = bridge._api_request("GET", f"/api/v2/libraries/{lib}/items/{iid}/arxiv-versions",
                            params={"check": str(check).lower()})
    if r.status_code != 200:
        _raise_upstream(r, "VERSIONS_FETCH_FAILED")
    result = r.json()
    return {**result, "current_version": link["arxiv_version"],
            "has_update": bridge._version_num(result.get("latest_version")) > bridge._version_num(link["arxiv_version"])}


def upgrade(paper_id: str, *, version: str, force: bool = False) -> dict:
    link = _require_paper_link(paper_id)
    if not re.fullmatch(r"v[1-9][0-9]*", version):
        raise bridge.BridgeError("INVALID_VERSION", "Version must be v followed by a positive integer", 400)
    result = bridge.send_to_academate(link["arxiv_id"], version=version, force=force)
    return {**result, "source_paper_id": paper_id, "target_paper_id": result["paper_id"],
            "app_reader_url": f"/read/{result['paper_id']}"}


def get_blocks(paper_id: str, *, after: str | None = None, limit: int = 100) -> dict:
    pid = _validate_id(paper_id, "paper_id")
    params: dict = {"limit": max(1, min(200, int(limit)))}
    if after:
        params["after"] = after
    r = bridge._api_request("GET", f"/api/v2/papers/{pid}/blocks", params=params)
    if r.status_code != 200:
        _raise_upstream(r, "BLOCKS_FETCH_FAILED")
    return r.json()


def get_translation_progress(paper_id: str) -> dict:
    pid = _validate_id(paper_id, "paper_id")
    r = bridge._api_request("GET", f"/api/v2/papers/{pid}/progress")
    if r.status_code != 200:
        _raise_upstream(r, "PROGRESS_FETCH_FAILED")
    return r.json()


def translate_remaining(paper_id: str) -> dict:
    pid = _validate_id(paper_id, "paper_id")
    r = bridge._api_request("POST", f"/api/v2/papers/{pid}/translations/remaining")
    if r.status_code not in (200, 202):
        _raise_upstream(r, "TRANSLATE_REMAINING_FAILED")
    return r.json() if r.content else {"queued": 0}


# ------------------------------------------------------------------ Annotations & AI Q&A

def get_annotations(paper_id: str) -> list[dict]:
    pid = _validate_id(paper_id, "paper_id")
    r = bridge._api_request("GET", f"/api/v2/papers/{pid}/annotations")
    if r.status_code != 200:
        _raise_upstream(r, "ANNOTATIONS_FETCH_FAILED")
    data = r.json()
    return data if isinstance(data, list) else []


def create_annotation(paper_id: str, payload: dict) -> dict:
    pid = _validate_id(paper_id, "paper_id")
    req_body = {k: v for k, v in payload.items() if v is not None}
    req_body["paper_id"] = pid
    r = bridge._api_request("POST", "/api/v2/annotations", json_body=req_body)
    if r.status_code not in (200, 201, 202):
        _raise_upstream(r, "ANNOTATION_CREATE_FAILED")
    data = r.json()
    _sync_annotations_best_effort(pid)
    return data


def _paper_id_for_annotation(annotation_id: str) -> str | None:
    ident = bridge.bound_identity()
    if not ident:
        return None
    con = db.connect()
    try:
        row = con.execute(
            "SELECT academate_paper_id FROM annotation_index WHERE bound_identity=? AND annotation_id=?",
            (ident, annotation_id),
        ).fetchone()
        return row["academate_paper_id"] if row else None
    finally:
        con.close()


def add_comment(annotation_id: str, body: str, *, paper_id: str | None = None) -> dict:
    aid = _validate_id(annotation_id, "annotation_id")
    text = (body or "").strip()
    if not text:
        raise bridge.BridgeError("EMPTY_COMMENT", "Comment body cannot be empty", 400)
    r = bridge._api_request("POST", f"/api/v2/annotations/{aid}/comments", json_body={"body": text})
    if r.status_code not in (200, 201):
        _raise_upstream(r, "COMMENT_CREATE_FAILED")
    data = r.json()
    pid = paper_id or _paper_id_for_annotation(aid)
    if pid:
        _sync_annotations_best_effort(pid)
    return data


def add_question(annotation_id: str, body: str, *, paper_id: str | None = None) -> dict:
    aid = _validate_id(annotation_id, "annotation_id")
    text = (body or "").strip()
    if not text:
        raise bridge.BridgeError("EMPTY_QUESTION", "Question body cannot be empty", 400)
    r = bridge._api_request("POST", f"/api/v2/annotations/{aid}/questions", json_body={"body": text})
    if r.status_code not in (200, 201, 202):
        _raise_upstream(r, "QUESTION_CREATE_FAILED")
    data = r.json()
    pid = paper_id or _paper_id_for_annotation(aid)
    if pid:
        _sync_annotations_best_effort(pid)
    return data


def delete_annotation(annotation_id: str, *, paper_id: str | None = None) -> None:
    aid = _validate_id(annotation_id, "annotation_id")
    pid = paper_id or _paper_id_for_annotation(aid)
    r = bridge._api_request("DELETE", f"/api/v2/annotations/{aid}")
    if r.status_code not in (200, 204):
        _raise_upstream(r, "ANNOTATION_DELETE_FAILED")
    if pid:
        _sync_annotations_best_effort(pid)


# ------------------------------------------------------------------ Paper Map & Bibliography

def get_visual_map(paper_id: str) -> dict:
    pid = _validate_id(paper_id, "paper_id")
    r = bridge._api_request("GET", f"/api/v2/papers/{pid}/visual-map")
    if r.status_code != 200:
        _raise_upstream(r, "VISUAL_MAP_FETCH_FAILED")
    data = r.json()
    pmap = data.get("paper_map")
    ident = bridge.bound_identity()
    if ident and pmap and str(pmap.get("status") or "").upper() in bridge._TERMINAL_MAP_OK:
        with db.writer() as con:
            con.execute(
                "UPDATE paper_links SET map_ready=1, updated_at=? WHERE bound_identity=? AND academate_paper_id=?",
                (db.now_iso(), ident, pid),
            )
    return data


def generate_visual_map(paper_id: str) -> dict:
    pid = _validate_id(paper_id, "paper_id")
    r = bridge._api_request("POST", f"/api/v2/papers/{pid}/visual-map")
    if r.status_code not in (200, 202):
        _raise_upstream(r, "VISUAL_MAP_GENERATE_FAILED")
    return r.json()


def answer_map_question(question_id: str) -> dict:
    qid = _validate_id(question_id, "question_id")
    r = bridge._api_request("POST", f"/api/v2/paper-map-questions/{qid}/answer")
    if r.status_code not in (200, 202):
        _raise_upstream(r, "MAP_ANSWER_FAILED")
    return r.json()


def followup_map_node(node_id: str, question: str) -> dict:
    nid = _validate_id(node_id, "node_id")
    q = (question or "").strip()
    if not q:
        raise bridge.BridgeError("EMPTY_QUESTION", "Follow-up question cannot be empty", 400)
    r = bridge._api_request("POST", f"/api/v2/paper-map-nodes/{nid}/follow-ups", json_body={"question": q})
    if r.status_code not in (200, 202):
        _raise_upstream(r, "MAP_FOLLOWUP_FAILED")
    return r.json()


def get_bibliography(paper_id: str) -> dict:
    pid = _validate_id(paper_id, "paper_id")
    r = bridge._api_request("GET", f"/api/v2/papers/{pid}/bibliography")
    if r.status_code != 200:
        _raise_upstream(r, "BIBLIOGRAPHY_FETCH_FAILED")
    return r.json()


# ------------------------------------------------------------------ Preferences & Reading State

def update_preferences(paper_id: str, *, is_favorite: bool | None = None, is_pinned: bool | None = None) -> dict:
    pid = _validate_id(paper_id, "paper_id")
    body: dict = {}
    if is_favorite is not None:
        body["is_favorite"] = bool(is_favorite)
    if is_pinned is not None:
        body["is_pinned"] = bool(is_pinned)
    if not body:
        raise bridge.BridgeError("INVALID_PREFERENCES", "At least one preference field is required", 400)
    r = bridge._api_request("PATCH", f"/api/v2/papers/{pid}/preferences", json_body=body)
    if r.status_code != 200:
        _raise_upstream(r, "PREFERENCES_UPDATE_FAILED")
    data = r.json()
    ident = bridge.bound_identity()
    if ident and is_favorite is not None:
        with db.writer() as con:
            con.execute(
                "UPDATE paper_links SET is_favorite=?, updated_at=? WHERE bound_identity=? AND academate_paper_id=?",
                (1 if is_favorite else 0, db.now_iso(), ident, pid),
            )
    return data


def update_reading_state(
    paper_id: str,
    *,
    block_id: str | None,
    progress: float,
    revision: int | None = None,
) -> dict:
    """Persist reading progress to AcadeMate (with single 409 conflict retry) and update local Taste state."""
    pid = _validate_id(paper_id, "paper_id")
    ident = bridge.bound_identity()
    if not ident:
        raise bridge.BridgeAuthError("NOT_BOUND", "AcadeMate account is not bound")
    link = _lookup_link(pid)
    if not link:
        raise bridge.BridgeError("PAPER_NOT_LINKED", "Paper is not linked to a library item", 404)
    item_id = link["library_item_id"]
    clamped = max(0.0, min(1.0, float(progress)))

    rev = int(revision) if revision is not None else int(link.get("progress_revision") or 0)
    req_body = {"block_id": block_id, "progress": clamped, "revision": rev}
    r = bridge._api_request("PUT", f"/api/v2/me/library-items/{item_id}/reading-state", json_body=req_body)
    if r.status_code == 409:
        cur = bridge._api_request("GET", f"/api/v2/me/library-items/{item_id}/reading-state")
        if cur.status_code == 200:
            latest_rev = int(cur.json().get("revision") or 0)
            req_body["revision"] = latest_rev
            r = bridge._api_request("PUT", f"/api/v2/me/library-items/{item_id}/reading-state", json_body=req_body)
    if r.status_code != 200:
        _raise_upstream(r, "READING_STATE_UPDATE_FAILED")

    data = r.json()
    new_rev = int(data.get("revision") or (rev + 1))
    upd = data.get("updated_at") or db.now_iso()
    new_prog = float(data.get("progress", clamped))
    with db.writer() as con:
        con.execute(
            "UPDATE paper_links SET progress=?, progress_revision=?, progress_observed=1, "
            "progress_updated_at=?, updated_at=? WHERE bound_identity=? AND library_item_id=?",
            (new_prog, new_rev, upd, db.now_iso(), ident, item_id),
        )
    bridge._active_paper_hints[pid] = time.time()
    return data


# ------------------------------------------------------------------ Safe Binary Asset Proxy

def _sanitize_asset_response(r) -> tuple[bytes, str, dict[str, str]]:
    if r.status_code != 200:
        _raise_upstream(r, "ASSET_FETCH_FAILED")
    raw_ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
    if raw_ct not in _SAFE_MEDIA_TYPES:
        raise bridge.BridgeError("UNSAFE_ASSET_TYPE", f"Disallowed asset media type: {raw_ct or 'unknown'}", 415)
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=86400",
    }
    if raw_ct in _SANDBOXED_MEDIA_TYPES:
        headers["Content-Security-Policy"] = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox"
    return r.content, raw_ct, headers


def proxy_asset(paper_id: str, asset_path: str) -> tuple[bytes, str, dict[str, str]]:
    pid = _validate_id(paper_id, "paper_id")
    rel = _validate_rel_asset_path(asset_path)
    r = bridge._api_request("GET", f"/api/v2/papers/{pid}/assets/{_quote_rel_path(rel)}", timeout=45.0)
    return _sanitize_asset_response(r)


def proxy_render_asset(paper_id: str, block_id: str, asset_name: str) -> tuple[bytes, str, dict[str, str]]:
    pid = _validate_id(paper_id, "paper_id")
    bid = _validate_id(block_id, "block_id")
    name = _validate_asset_name(asset_name)
    r = bridge._api_request(
        "GET",
        f"/api/v2/papers/{pid}/blocks/{bid}/render-assets/{quote(name, safe='')}",
        timeout=45.0,
    )
    return _sanitize_asset_response(r)
