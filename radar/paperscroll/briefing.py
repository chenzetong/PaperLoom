"""Unified briefing cards and delivery health, without exposing channel credentials."""
from __future__ import annotations

import json

from . import bridge, config, db, notify, rank


def list_briefing(
    *, tier: str | None = None, unread_only: bool = False, limit: int = 50,
    after_seq: int = 0, include_private: bool = True,
) -> dict:
    if tier is not None and tier not in {"S", "A", "SYSTEM"}:
        raise bridge.BridgeError("INVALID_TIER", "Tier must be S, A, or SYSTEM", 400)
    cfg = config.load()
    con = db.connect()
    try:
        conds, args = ["seq > ?"], [after_seq]
        if tier is not None:
            conds.append("tier=?")
            args.append(tier)
        if unread_only:
            conds.append("read_at IS NULL")
        items = [dict(r) for r in con.execute(
            f"SELECT * FROM digest_items WHERE {' AND '.join(conds)} ORDER BY seq DESC LIMIT ?",
            [*args, max(1, min(200, limit))],
        )]
        counts = {"S": 0, "A": 0, "SYSTEM": 0}
        for r in con.execute("SELECT tier, COUNT(*) n FROM digest_items GROUP BY tier"):
            counts[r["tier"]] = r["n"]
        counts["unread"] = con.execute(
            "SELECT COUNT(*) FROM digest_items WHERE read_at IS NULL"
        ).fetchone()[0]
        latest_seq = con.execute("SELECT COALESCE(MAX(seq), 0) FROM digest_items").fetchone()[0]
        aids = list({it["arxiv_id"] for it in items if it["arxiv_id"]})
        cards = {c["id"]: c for c in rank.cards_for(aids)}
        links = bridge.links_for_arxiv_ids(aids)
        for item in items:
            aid = item["arxiv_id"]
            item["paper"] = cards.get(aid)
            link = links.get(aid)
            item["reading"] = (
                {"linked": True, **link, "ready": link["processing_stage"] in bridge.READY_STAGES}
                if link else ({"linked": False, "app_reader_url": f"/read/{aid}"} if aid else None)
            )
            if include_private:
                judge = con.execute(
                    "SELECT score, reason_zh, tags_json, model, created_at FROM llm_judgments "
                    "WHERE arxiv_id=? ORDER BY created_at DESC, paper_version DESC LIMIT 1", (aid,),
                ).fetchone()
                item["judge"] = dict(judge) if judge else None
                if judge:
                    item["judge"]["tags"] = json.loads(item["judge"].pop("tags_json") or "[]")
            else:
                item.pop("private_context", None)
                if item["paper"]:
                    item["paper"].pop("note", None)
            deliveries = {"accepted": 0, "failed": 0, "pending": 0, "suppressed_dnd": 0}
            for r in con.execute(
                "SELECT status, COUNT(*) n FROM delivery_receipts WHERE digest_seq=? GROUP BY status",
                (item["seq"],),
            ):
                status = {"accepted_by_provider": "accepted", "sending": "pending"}.get(r["status"], r["status"])
                if status in deliveries:
                    deliveries[status] += r["n"]
            item["deliveries"] = deliveries
    finally:
        con.close()
    channels = notify.list_endpoints()
    return {
        "unread": counts["unread"], "latest_seq": latest_seq, "counts_by_tier": counts,
        "schedule": {
            "digest_time": cfg["digest_time"], "dnd_start": cfg["notify"]["dnd_start"],
            "dnd_end": cfg["notify"]["dnd_end"], "tz": cfg["tz"],
        },
        "channels_summary": {
            "total": len(channels), "enabled": sum(c["enabled"] for c in channels), "channels": channels,
        },
        "items": items,
    }


def recent_deliveries(limit: int = 30) -> dict:
    con = db.connect()
    try:
        rows = con.execute(
            "SELECT r.digest_seq, r.endpoint_id, r.status, r.attempts, r.next_attempt_at, r.sent_at, "
            "d.title, d.tier, d.reason_kind, d.arxiv_id, e.label, e.channel "
            "FROM delivery_receipts r JOIN digest_items d ON d.seq=r.digest_seq "
            "LEFT JOIN notification_endpoints e ON e.endpoint_id=r.endpoint_id "
            "ORDER BY COALESCE(r.sent_at, d.created_at) DESC, r.digest_seq DESC, r.endpoint_id LIMIT ?",
            (max(1, min(200, limit)),),
        ).fetchall()
        # Provider error bodies can contain request URLs, tokens and payloads. They stay server-side.
        return {"items": [dict(r) for r in rows]}
    finally:
        con.close()
