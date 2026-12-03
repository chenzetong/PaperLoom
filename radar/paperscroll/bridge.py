"""Native PaperLoom reading-state & budget coordination layer.

Replaces the legacy external AcadeMate HTTP/OAuth/SSE bridge with an in-process native
engine facade so Taste, Rank, Briefing, Notify, and Jobs operate seamlessly on one SQLite DB.
"""
from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from . import arxiv, config, db

log = logging.getLogger("paperscroll.bridge")

NATIVE_IDENTITY = "native"
READY_STAGES = frozenset({"READING_READY", "SEMANTIC_READY", "KNOWLEDGE_READY"})
_VER_RE = re.compile(r"v(\d+)$", re.IGNORECASE)

_digest_callback: Callable[..., Any] | None = None


class BridgeError(RuntimeError):
    def __init__(self, code: str, message: str, status_code: int = 502):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class BridgeAuthError(BridgeError):
    def __init__(self, code: str = "AUTH_ERROR", message: str = "Authentication required"):
        super().__init__(code, message, status_code=401)


class BudgetExceededError(BridgeError):
    def __init__(self, category: str, used: int, limit: int):
        super().__init__(
            "BUDGET_EXCEEDED",
            f"Daily {category} budget exhausted ({used}/{limit})",
            status_code=409,
        )
        self.category = category
        self.used = used
        self.limit = limit


def set_digest_callback(cb: Callable[..., Any] | None) -> None:
    global _digest_callback
    _digest_callback = cb


def bound_identity(_state: Any = None) -> str:
    """Native unified PaperLoom is always active under the local native identity."""
    return NATIVE_IDENTITY


def _version_num(ver: str | int | None) -> int:
    if ver is None:
        return 0
    if isinstance(ver, int):
        return max(0, ver)
    m = _VER_RE.search(str(ver).strip())
    if m:
        return int(m.group(1))
    s = str(ver).strip()
    return int(s) if s.isdigit() else 0


def _today_str(cfg: dict | None = None) -> str:
    return datetime.now(config.tzinfo(cfg)).strftime("%Y-%m-%d")


def budget_status(category: str, limit: int, *, cfg: dict | None = None) -> dict[str, Any]:
    day = _today_str(cfg)
    con = db.connect()
    try:
        row = con.execute(
            "SELECT used FROM daily_budgets WHERE budget_date=? AND category=?",
            (day, category),
        ).fetchone()
        used = int(row["used"]) if row else 0
    finally:
        con.close()
    return {"date": day, "category": category, "used": used, "limit": int(limit)}


def reserve_budget(category: str, limit: int, *, cfg: dict | None = None) -> str:
    """Atomically reserve one daily budget slot; raises BudgetExceededError if exhausted."""
    day = _today_str(cfg)
    lim = max(0, int(limit))
    with db.writer() as con:
        row = con.execute(
            "SELECT used FROM daily_budgets WHERE budget_date=? AND category=?",
            (day, category),
        ).fetchone()
        used = int(row["used"]) if row else 0
        if lim <= 0 or used >= lim:
            raise BudgetExceededError(category, used, lim)
        con.execute(
            "INSERT INTO daily_budgets(budget_date, category, used) VALUES(?, ?, 1) "
            "ON CONFLICT(budget_date, category) DO UPDATE SET used = used + 1",
            (day, category),
        )
    return day


def release_budget(category: str, budget_date: str | None) -> None:
    if not budget_date:
        return
    with db.writer() as con:
        con.execute(
            "UPDATE daily_budgets SET used = MAX(0, used - 1) WHERE budget_date=? AND category=?",
            (budget_date, category),
        )


def reader_url(paper_id: str, _cfg: dict | None = None) -> str:
    return f"/read/{paper_id}"


def status() -> dict[str, Any]:
    """Return unified native engine health & counters (compatible with existing frontend & API callers)."""
    cfg = config.load()
    rcfg = cfg.get("reader") or {}
    bcfg = cfg.get("bridge") or {}
    max_pre = int(rcfg.get("max_prewarm_per_day", bcfg.get("max_prewarm_per_day", 10)))
    default_lib = str(rcfg.get("default_library_id") or bcfg.get("library_id") or "lib_default")
    con = db.connect()
    try:
        linked = con.execute("SELECT COUNT(*) c FROM reader_papers").fetchone()["c"]
        ready = con.execute(
            "SELECT COUNT(*) c FROM reader_papers WHERE processing_stage='READING_READY'"
        ).fetchone()["c"]
        figs = con.execute(
            "SELECT COALESCE(SUM(figure_count), 0) c FROM reader_papers"
        ).fetchone()["c"]
        anchors = con.execute(
            "SELECT COUNT(*) c FROM taste_anchors WHERE active=1 AND (bound_identity IS NULL OR bound_identity='native')"
        ).fetchone()["c"]
        libs = [r["library_id"] for r in con.execute("SELECT library_id FROM reader_libraries ORDER BY is_default DESC, created_at ASC")]
    finally:
        con.close()
    return {
        "mode": "native",
        "bound": True,
        "reachable": True,
        "reauth_required": False,
        "bound_identity": NATIVE_IDENTITY,
        "linked_papers": int(linked),
        "ready_papers": int(ready),
        "cached_figures": int(figs),
        "synced_anchors": int(anchors),
        "library_id": default_lib,
        "selected_library_ids": libs or [default_lib],
        "auto_prewarm_translation": bool(rcfg.get("auto_prewarm_translation", True)),
        "auto_prewarm_visual_map": bool(rcfg.get("auto_prewarm_visual_map", True)),
        "max_prewarm_per_day": max_pre,
        "version_watch_enabled": bool(rcfg.get("version_watch_enabled", True)),
        "prewarm_budget": budget_status("prewarm", max_pre, cfg=cfg),
    }


def list_libraries() -> list[dict[str, Any]]:
    con = db.connect()
    try:
        rows = con.execute(
            "SELECT l.library_id, l.name, l.is_default, l.revision, l.created_at, l.updated_at, "
            "       COUNT(i.paper_id) AS item_count "
            "FROM reader_libraries l "
            "LEFT JOIN reader_library_items i ON i.library_id = l.library_id "
            "GROUP BY l.library_id "
            "ORDER BY l.is_default DESC, l.created_at ASC"
        ).fetchall()
    finally:
        con.close()
    return [
        {
            "id": r["library_id"],
            "name": r["name"],
            "is_default": bool(r["is_default"]),
            "revision": int(r["revision"]),
            "item_count": int(r["item_count"]),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]


def links_for_arxiv_ids(arxiv_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Map arxiv_id -> latest native deep-read status for Discover cards & Daily Briefing."""
    if not arxiv_ids:
        return {}
    con = db.connect()
    try:
        q = ",".join("?" * len(arxiv_ids))
        rows = con.execute(
            f"SELECT * FROM reader_papers WHERE arxiv_id IN ({q}) ORDER BY updated_at DESC",
            arxiv_ids,
        ).fetchall()
    finally:
        con.close()
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        aid = r["arxiv_id"]
        if aid in out and _version_num(out[aid]["arxiv_version"]) >= _version_num(r["arxiv_version"]):
            continue
        pid = r["paper_id"]
        out[aid] = {
            "academate_paper_id": pid,
            "paper_id": pid,
            "library_item_id": pid,
            "arxiv_id": aid,
            "arxiv_version": r["arxiv_version"],
            "source_kind": r["source_kind"],
            "processing_stage": r["processing_stage"],
            "ready": r["processing_stage"] in READY_STAGES,
            "reading_status": r["reading_status"],
            "is_favorite": bool(r["is_favorite"]),
            "progress": r["progress"],
            "progress_observed": bool(r["progress_observed"]),
            "map_ready": bool(r["map_ready"]),
            "figure_count": int(r["figure_count"] or 0),
            "app_reader_url": f"/read/{pid}",
            "reader_url": f"/read/{pid}",
        }
    return out


def send_to_academate(
    arxiv_id: str,
    *,
    version: str | int | None = None,
    force: bool = False,
    readd: bool = False,
    library_id: str | None = None,
) -> dict[str, Any]:
    """Compatibility entry point used by Discover/Briefing/Telegram/ntfy: imports directly into native PaperLoom Reader."""
    from . import reader
    return reader.import_paper(arxiv_id, version=version, force=force, library_id=library_id)


def check_version_updates() -> list[dict[str, Any]]:
    """Check all native reader papers against arXiv OAI-PMH 2.0 for newer versions and enqueue SYSTEM alerts."""
    cfg = config.load()
    if not (cfg.get("reader") or {}).get("version_watch_enabled", True):
        return []
    con = db.connect()
    try:
        rows = con.execute(
            "SELECT arxiv_id, title, MAX(arxiv_version) AS max_ver FROM reader_papers GROUP BY arxiv_id"
        ).fetchall()
    finally:
        con.close()
    if not rows:
        return []

    aids = [r["arxiv_id"] for r in rows]
    try:
        fresh = arxiv.fetch_by_ids(aids)
    except Exception as ex:
        log.warning("Version watch OAI-PMH check failed: %r", ex)
        return []
    fresh_by_id = {p["id"]: p for p in fresh}
    updates: list[dict[str, Any]] = []
    for r in rows:
        aid = r["arxiv_id"]
        cur_num = _version_num(r["max_ver"])
        fp = fresh_by_id.get(aid)
        if not fp:
            continue
        latest_num = _version_num(fp.get("version"))
        if latest_num > cur_num:
            latest_v = f"v{latest_num}"
            updates.append({
                "arxiv_id": aid,
                "current_version": f"v{cur_num}",
                "latest_version": latest_v,
                "title": r["title"] or fp.get("title") or aid,
            })
            if _digest_callback:
                try:
                    _digest_callback(
                        dedup_key=f"SYSTEM:ver:{aid}:{latest_v}",
                        tier="SYSTEM",
                        reason_kind="version_update",
                        arxiv_id=aid,
                        title=f"精读论文发布新版 {latest_v}：{r['title'] or aid}",
                        public_summary=f"你正在精读的论文 arXiv:{aid} 已更新至 {latest_v}，可一键导入新版并迁移已有划线批注。",
                        action_url=f"/read/{aid}",
                    )
                except Exception as ex:
                    log.debug("Version update digest enqueue failed: %r", ex)
    return updates
