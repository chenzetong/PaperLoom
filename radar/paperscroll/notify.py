"""Three-tier iOS/macOS-first notification & digest engine:
- Transactional digest_items + per-endpoint delivery_receipts with atomic lease claiming (no concurrent double-send)
- Strict privacy boundary: outbound push payloads & Atom RSS use public_summary ONLY (never private_context or Judge notes)
- L1: Digest SSE + Inbox + Authenticated Atom RSS (NetNewsWire/Reeder)
- L2: iOS/macOS Safari PWA Web Push (Vapid.from_pem), Bark (APNs + timeSensitive), self-hosted ntfy (JSON API + signed POST action)
- L3 (optional, off by default): Telegram Long Polling (getUpdates), SMTP Digest, Feishu Webhook URL card
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import logging
import smtplib
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import httpx
import numpy as np

from . import bridge, config, db, glance, rank, security, taste

log = logging.getLogger("paperscroll.notify")

VALID_CHANNELS = frozenset({"webpush", "bark", "ntfy", "telegram", "feishu", "smtp"})
_vapid_lock = threading.Lock()
_delivery_lock = threading.Lock()
_http_transport_override: httpx.BaseTransport | None = None
_webpush_sender_override: Callable[[dict, str, object, dict], None] | None = None
_smtp_sender_override: Callable[[dict, str, str], None] | None = None


def set_test_overrides(
    *,
    http_transport: httpx.BaseTransport | None = None,
    webpush_sender: Callable[[dict, str, object, dict], None] | None = None,
    smtp_sender: Callable[[dict, str, str], None] | None = None,
) -> None:
    global _http_transport_override, _webpush_sender_override, _smtp_sender_override
    _http_transport_override = http_transport
    _webpush_sender_override = webpush_sender
    _smtp_sender_override = smtp_sender


# ------------------------------------------------------------------ VAPID key management (Safari PWA Web Push)

def ensure_vapid_keys() -> dict:
    """Return (or atomically initialize and encrypt) P-256 VAPID keys. Fails explicitly on corruption."""
    with _vapid_lock:
        raw = db.bridge_get("vapid_keys_enc")
        if raw:
            try:
                keys = json.loads(security.decrypt_secret(raw, aad="vapid_keys"))
                if not keys.get("public_key") or not keys.get("private_pem"):
                    raise ValueError("missing key fields")
                return keys
            except Exception as ex:
                raise security.SecurityConfigError(
                    f"Stored VAPID keys could not be decrypted/parsed: {ex}. "
                    "Refusing to silently regenerate and break active browser subscriptions."
                ) from ex

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        priv = ec.generate_private_key(ec.SECP256R1())
        priv_pem = priv.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")
        pub_raw = priv.public_key().public_bytes(
            serialization.Encoding.X962,
            serialization.PublicFormat.UncompressedPoint,
        )
        pub_b64 = base64.urlsafe_b64encode(pub_raw).decode("ascii").rstrip("=")
        keys = {"public_key": pub_b64, "private_pem": priv_pem}
        db.bridge_set("vapid_keys_enc", security.encrypt_secret(json.dumps(keys), aad="vapid_keys"))
        return keys


def vapid_public_key() -> str:
    return ensure_vapid_keys()["public_key"]


def build_vapid_signer(keys: dict | None = None):
    """Build a real py_vapid.Vapid object from stored PEM (compatible with pywebpush >=2.0)."""
    from py_vapid import Vapid

    k = keys or ensure_vapid_keys()
    return Vapid.from_pem(k["private_pem"].encode("ascii"))


# ------------------------------------------------------------------ DND window helpers

def _hhmm_to_min(s: str, default: int) -> int:
    try:
        valid = config.validate_hhmm(s)
        h, m = valid.split(":", 1)
        return int(h) * 60 + int(m)
    except Exception:
        return default


def next_dnd_end_utc(cfg: dict | None = None, now_dt: datetime | None = None) -> datetime | None:
    """Return UTC datetime when DND ends if `now_dt` is currently inside DND, else None."""
    c = cfg or config.load()
    ncfg = c.get("notify") or {}
    start_m = _hhmm_to_min(str(ncfg.get("dnd_start") or "23:00"), 23 * 60)
    end_m = _hhmm_to_min(str(ncfg.get("dnd_end") or "08:00"), 8 * 60)
    if start_m == end_m:
        return None
    tz = config.tzinfo(c)
    local = (now_dt or datetime.now(UTC)).astimezone(tz)
    cur_m = local.hour * 60 + local.minute
    in_dnd = (cur_m >= start_m or cur_m < end_m) if start_m > end_m else (start_m <= cur_m < end_m)
    if not in_dnd:
        return None
    end_local = local.replace(hour=end_m // 60, minute=end_m % 60, second=0, microsecond=0)
    if end_local <= local:
        end_local += timedelta(days=1)
    return end_local.astimezone(UTC)


# ------------------------------------------------------------------ endpoint CRUD

def _extract_webpush_endpoint_url(endpoint_config: dict) -> str:
    if not isinstance(endpoint_config, dict):
        return ""
    if endpoint_config.get("endpoint"):
        return str(endpoint_config["endpoint"]).strip()
    sub = endpoint_config.get("subscription")
    if isinstance(sub, dict) and sub.get("endpoint"):
        return str(sub["endpoint"]).strip()
    return ""


def upsert_endpoint(
    *,
    channel: str,
    label: str,
    endpoint_config: dict,
    tiers: list[str] | None = None,
    endpoint_id: str | None = None,
    enabled: bool = True,
) -> dict:
    ch = channel.strip().lower()
    if ch not in VALID_CHANNELS:
        raise ValueError(f"Unsupported channel: {channel}")
    tiers_clean = [t for t in (tiers or ["S", "A", "SYSTEM"]) if t in {"S", "A", "SYSTEM"}] or ["S", "A"]
    if not endpoint_id:
        if ch == "webpush":
            wp_url = _extract_webpush_endpoint_url(endpoint_config)
            if wp_url:
                h = hashlib.sha256(wp_url.encode("utf-8")).hexdigest()[:14]
                endpoint_id = f"webpush:{h}"
            else:
                endpoint_id = f"webpush:{uuid.uuid4().hex[:10]}"
        else:
            endpoint_id = f"{ch}:{uuid.uuid4().hex[:10]}"
    enc = security.encrypt_secret(json.dumps(endpoint_config, ensure_ascii=False), aad=f"ep:{endpoint_id}")
    now = db.now_iso()
    with db.writer() as con:
        con.execute(
            "INSERT INTO notification_endpoints(endpoint_id, channel, label, config_enc, tiers_json, enabled, created_at) "
            "VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(endpoint_id) DO UPDATE SET label=excluded.label, config_enc=excluded.config_enc, "
            "tiers_json=excluded.tiers_json, enabled=excluded.enabled",
            (endpoint_id, ch, label.strip()[:80] or ch, enc, json.dumps(tiers_clean), 1 if enabled else 0, now),
        )
    return {"endpoint_id": endpoint_id, "channel": ch, "label": label.strip() or ch, "tiers": tiers_clean, "enabled": enabled}


def list_endpoints() -> list[dict]:
    con = db.connect()
    try:
        rows = con.execute(
            "SELECT endpoint_id, channel, label, tiers_json, enabled, created_at "
            "FROM notification_endpoints ORDER BY created_at DESC"
        ).fetchall()
        return [
            {
                "endpoint_id": r["endpoint_id"],
                "channel": r["channel"],
                "label": r["label"],
                "tiers": json.loads(r["tiers_json"] or "[]"),
                "enabled": bool(r["enabled"]),
                "created_at": r["created_at"],
            }
            for r in rows
        ]
    finally:
        con.close()


def delete_endpoint(endpoint_id: str) -> bool:
    with db.writer() as con:
        con.execute("DELETE FROM delivery_receipts WHERE endpoint_id=?", (endpoint_id,))
        cur = con.execute("DELETE FROM notification_endpoints WHERE endpoint_id=?", (endpoint_id,))
        return cur.rowcount > 0


# ------------------------------------------------------------------ transactional enqueue & inbox

def enqueue_digest(
    *,
    dedup_key: str,
    tier: str,
    reason_kind: str,
    title: str,
    public_summary: str,
    arxiv_id: str | None = None,
    private_context: str | None = None,
    action_url: str | None = None,
    now_dt: datetime | None = None,
) -> int | None:
    """Atomically insert digest_items + pending/suppressed_dnd delivery_receipts per enabled endpoint."""
    cfg = config.load()
    now_iso = (now_dt or datetime.now(UTC)).isoformat(timespec="seconds")
    dnd_end = next_dnd_end_utc(cfg, now_dt=now_dt) if tier == "S" else None
    init_status = "suppressed_dnd" if dnd_end else "pending"
    next_at = dnd_end.isoformat(timespec="seconds") if dnd_end else now_iso

    with db.writer() as con:
        cur = con.execute(
            "INSERT OR IGNORE INTO digest_items("
            "dedup_key, tier, reason_kind, arxiv_id, title, public_summary, private_context, action_url, read_at, created_at"
            ") VALUES(?,?,?,?,?,?,?,?,NULL,?)",
            (dedup_key, tier, reason_kind, arxiv_id, title, public_summary, private_context, action_url, now_iso),
        )
        if cur.rowcount != 1:
            return None
        seq = int(cur.lastrowid)
        eps = con.execute(
            "SELECT endpoint_id, tiers_json FROM notification_endpoints WHERE enabled=1"
        ).fetchall()
        receipts = []
        for ep in eps:
            if tier in json.loads(ep["tiers_json"] or "[]"):
                receipts.append((seq, ep["endpoint_id"], init_status, next_at))
        if receipts:
            con.executemany(
                "INSERT OR IGNORE INTO delivery_receipts(digest_seq, endpoint_id, status, attempts, next_attempt_at) "
                "VALUES(?,?,?,0,?)",
                receipts,
            )
        return seq


def list_inbox(*, after_seq: int = 0, unread_only: bool = False, limit: int = 50, include_private: bool = True) -> dict:
    con = db.connect()
    try:
        conds = ["seq > ?"]
        args: list = [after_seq]
        if unread_only:
            conds.append("read_at IS NULL")
        rows = con.execute(
            f"SELECT * FROM digest_items WHERE {' AND '.join(conds)} ORDER BY seq DESC LIMIT ?",
            [*args, max(1, min(200, limit))],
        ).fetchall()
        unread = con.execute("SELECT COUNT(*) c FROM digest_items WHERE read_at IS NULL").fetchone()["c"]
        max_seq = con.execute("SELECT COALESCE(MAX(seq), 0) m FROM digest_items").fetchone()["m"]
    finally:
        con.close()
    items = []
    for r in rows:
        d = dict(r)
        if not include_private:
            d["private_context"] = None
        items.append(d)
    return {"items": items, "unread": int(unread), "latest_seq": int(max_seq)}


def mark_read(seq: int | None = None) -> int:
    now = db.now_iso()
    with db.writer() as con:
        if seq is None:
            cur = con.execute("UPDATE digest_items SET read_at=? WHERE read_at IS NULL", (now,))
        else:
            cur = con.execute("UPDATE digest_items SET read_at=? WHERE seq=? AND read_at IS NULL", (now, seq))
        return cur.rowcount


# ------------------------------------------------------------------ L1: Atom RSS & SSE stream

def build_atom_feed(base_url: str, *, tiers: set[str] | None = None, limit: int = 30) -> str:
    """Standard Atom 1.0 feed using public_summary ONLY (omits private_context and auth-gated private images)."""
    base = base_url.rstrip("/")
    con = db.connect()
    try:
        rows = con.execute("SELECT * FROM digest_items ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
    finally:
        con.close()
    filtered = [r for r in rows if not tiers or r["tier"] in tiers]
    updated = filtered[0]["created_at"] if filtered else db.now_iso()
    entries = []
    for r in filtered:
        href = r["action_url"] or (f"/p/{r['arxiv_id']}" if r["arxiv_id"] else "/")
        if href.startswith("/"):
            href = base + href
        entries.append(
            "  <entry>\n"
            f"    <id>urn:paperloom:digest:{r['seq']}</id>\n"
            f"    <title>[{html.escape(r['tier'])}] {html.escape(r['title'])}</title>\n"
            f"    <link href=\"{html.escape(href)}\"/>\n"
            f"    <updated>{html.escape(r['created_at'])}</updated>\n"
            f"    <summary type=\"text\">{html.escape(r['public_summary'])}</summary>\n"
            "  </entry>"
        )
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<feed xmlns="http://www.w3.org/2005/Atom">\n'
        f"  <id>{html.escape(base)}/api/digest/feed.atom</id>\n"
        "  <title>PaperLoom Digest</title>\n"
        f"  <updated>{html.escape(updated)}</updated>\n"
        + "\n".join(entries)
        + "\n</feed>\n"
    )


async def sse_digest_stream(
    request,
    stop_event: threading.Event,
    *,
    after_seq: int = 0,
    include_private: bool = True,
    max_seconds: float = 25.0,
):
    """Yield SSE events cleanly; responds within ~100ms to stop_event or client disconnect."""
    cursor = after_seq
    deadline = asyncio.get_running_loop().time() + max_seconds
    while not stop_event.is_set():
        con = db.connect()
        try:
            rows = con.execute(
                "SELECT * FROM digest_items WHERE seq > ? ORDER BY seq ASC LIMIT 50", (cursor,)
            ).fetchall()
            unread = con.execute("SELECT COUNT(*) c FROM digest_items WHERE read_at IS NULL").fetchone()["c"]
        finally:
            con.close()
        if rows:
            payload_items = []
            for r in rows:
                d = dict(r)
                if not include_private:
                    d["private_context"] = None
                payload_items.append(d)
                cursor = int(r["seq"])
            yield (
                f"id: {cursor}\nevent: digest\ndata: "
                + json.dumps({"items": payload_items, "unread": int(unread)}, ensure_ascii=False, separators=(",", ":"))
                + "\n\n"
            )
        else:
            yield f": heartbeat {cursor}\n\n"

        if asyncio.get_running_loop().time() >= deadline or await request.is_disconnected():
            return
        for _ in range(10):
            if stop_event.is_set() or await request.is_disconnected():
                return
            await asyncio.sleep(0.1)


# ------------------------------------------------------------------ L2 & L3 outbound delivery (strictly public_summary)

def _abs_action_url(action_url: str | None, cfg: dict) -> str:
    if not action_url:
        return cfg.get("public_origin") or f"http://{cfg.get('host', '127.0.0.1')}:{cfg.get('port', 8765)}/"
    if action_url.startswith(("http://", "https://")):
        return action_url
    base = (cfg.get("public_origin") or f"http://{cfg.get('host', '127.0.0.1')}:{cfg.get('port', 8765)}").rstrip("/")
    return base + action_url


def _http_client(timeout: float = 15.0) -> httpx.Client:
    kwargs: dict = {"timeout": timeout, "follow_redirects": True}
    if _http_transport_override is not None:
        kwargs["transport"] = _http_transport_override
    return httpx.Client(**kwargs)


def _deliver_one(item: dict, ep_row: dict, ep_cfg: dict, cfg: dict) -> tuple[bool, str, bool]:
    """Send ONE notification to ONE endpoint using public_summary ONLY.
    Returns (accepted_by_provider, sanitized_error_msg, disable_endpoint).
    """
    channel = ep_row["channel"]
    title = f"[{item['tier']}] {item['title']}"
    # HARD PRIVACY INVARIANT: outbound push payloads NEVER read item['private_context'].
    body = item["public_summary"]
    url = _abs_action_url(item.get("action_url"), cfg)

    try:
        if channel == "webpush":
            keys = ensure_vapid_keys()
            vapid_signer = build_vapid_signer(keys)
            sub = ep_cfg.get("subscription") or ep_cfg
            payload = json.dumps(
                {"title": title, "body": body, "url": url, "seq": item["seq"], "tier": item["tier"]},
                ensure_ascii=False,
            )
            claims = {"sub": (cfg.get("notify") or {}).get("vapid_subject", "mailto:paperloom@localhost")}
            from pywebpush import WebPushException, webpush

            try:
                if _webpush_sender_override is not None:
                    _webpush_sender_override(sub, payload, vapid_signer, claims)
                else:
                    webpush(
                        subscription_info=sub,
                        data=payload,
                        vapid_private_key=vapid_signer,
                        vapid_claims=claims,
                    )
                return True, "", False
            except WebPushException as ex:
                code = getattr(getattr(ex, "response", None), "status_code", None)
                return False, security.redact_text(f"WebPush {code or repr(ex)}"), code in (404, 410)

        elif channel == "bark":
            server_url = str(ep_cfg["server_url"]).rstrip("/")
            device_key = str(ep_cfg["device_key"]).strip()
            payload = {
                "title": title,
                "body": body,
                "group": "PaperLoom",
                "url": url,
                "level": "timeSensitive" if item["tier"] == "S" else "active",
            }
            with _http_client() as cli:
                r = cli.post(f"{server_url}/{device_key}", json=payload)
            return (r.status_code == 200), ("" if r.status_code == 200 else f"Bark HTTP {r.status_code}"), False

        elif channel == "ntfy":
            # Use ntfy's JSON publish endpoint so UTF-8 titles/Chinese labels NEVER hit ASCII HTTP header encoding limits.
            server_url = str(ep_cfg["server_url"]).rstrip("/")
            topic = str(ep_cfg["topic"]).strip()
            headers = {"Content-Type": "application/json"}
            if ep_cfg.get("token"):
                headers["Authorization"] = f"Bearer {ep_cfg['token']}"
            actions: list[dict] = [{"action": "view", "label": "打开卡片", "url": url}]
            ident = bridge.bound_identity()
            if item.get("arxiv_id") and ident and cfg.get("public_origin"):
                cap = security.sign_action_capability(
                    bound_identity=ident, op="import", arxiv_id=item["arxiv_id"]
                )
                cb_url = cfg["public_origin"].rstrip("/") + "/api/actions/import"
                actions.append(
                    {
                        "action": "http",
                        "label": "送去精读",
                        "url": cb_url,
                        "method": "POST",
                        "headers": {"Content-Type": "application/json"},
                        "body": json.dumps(cap, separators=(",", ":")),
                    }
                )
            payload = {
                "topic": topic,
                "title": title[:180],
                "message": body,
                "priority": 4 if item["tier"] == "S" else 3,
                "click": url,
                "tags": ["books" if item["tier"] == "A" else "bell"],
                "actions": actions,
            }
            with _http_client() as cli:
                r = cli.post(server_url, json=payload, headers=headers)
            return (200 <= r.status_code < 300), ("" if 200 <= r.status_code < 300 else f"ntfy HTTP {r.status_code}"), False

        elif channel == "telegram":
            bot_token = str(ep_cfg["bot_token"]).strip()
            chat_id = str(ep_cfg["chat_id"]).strip()
            buttons = [[{"text": "打开卡片", "url": url}]]
            if item.get("arxiv_id"):
                buttons[0].append({"text": "送去精读", "callback_data": f"import:{item['arxiv_id']}"})
            payload = {
                "chat_id": chat_id,
                "text": f"{title}\n\n{body}",
                "disable_web_page_preview": True,
                "reply_markup": {"inline_keyboard": buttons},
            }
            with _http_client() as cli:
                r = cli.post(f"https://api.telegram.org/bot{bot_token}/sendMessage", json=payload)
            return (r.status_code == 200), ("" if r.status_code == 200 else f"TG HTTP {r.status_code}"), False

        elif channel == "feishu":
            webhook = str(ep_cfg["webhook_url"]).strip()
            payload = {
                "msg_type": "interactive",
                "card": {
                    "header": {"title": {"tag": "plain_text", "content": title[:120]}},
                    "elements": [
                        {"tag": "markdown", "content": body},
                        {
                            "tag": "action",
                            "actions": [
                                {"tag": "button", "text": {"tag": "plain_text", "content": "打开 PaperLoom"}, "type": "primary", "url": url}
                            ],
                        },
                    ],
                },
            }
            with _http_client() as cli:
                r = cli.post(webhook, json=payload)
            return (r.status_code == 200), ("" if r.status_code == 200 else f"Feishu HTTP {r.status_code}"), False

        elif channel == "smtp":
            html_body = (
                f"<h3>{html.escape(title)}</h3>"
                f"<p>{html.escape(body)}</p>"
                f"<p><a href=\"{html.escape(url)}\">打开 PaperLoom</a></p>"
            )
            if _smtp_sender_override is not None:
                _smtp_sender_override(ep_cfg, title, html_body)
                return True, "", False
            msg = MIMEMultipart("alternative")
            msg["Subject"] = title
            msg["From"] = ep_cfg["from_addr"]
            msg["To"] = ep_cfg["to_addr"]
            msg.attach(MIMEText(f"{title}\n\n{body}\n{url}", "plain", "utf-8"))
            msg.attach(MIMEText(html_body, "html", "utf-8"))
            host = ep_cfg["host"]
            port = int(ep_cfg.get("port", 465))
            if ep_cfg.get("use_ssl", True):
                with smtplib.SMTP_SSL(host, port, timeout=15) as s:
                    if ep_cfg.get("username"):
                        s.login(ep_cfg["username"], ep_cfg["password"])
                    s.send_message(msg)
            else:
                with smtplib.SMTP(host, port, timeout=15) as s:
                    s.starttls()
                    if ep_cfg.get("username"):
                        s.login(ep_cfg["username"], ep_cfg["password"])
                    s.send_message(msg)
            return True, "", False

    except Exception as ex:
        return False, security.redact_text(repr(ex)), False
    return False, f"Unknown channel {channel}", False


def _claim_due_receipts(now: datetime, limit: int) -> list[dict]:
    """Atomically claim due receipts with a recoverable lease so concurrent callers NEVER double-send."""
    now_iso = now.isoformat(timespec="seconds")
    lease_iso = (now + timedelta(seconds=120)).isoformat(timespec="seconds")
    with db.writer() as con:
        rows = con.execute(
            "SELECT dr.digest_seq, dr.endpoint_id, dr.status, dr.attempts, "
            "       di.tier, di.reason_kind, di.arxiv_id, di.title, di.public_summary, di.action_url, "
            "       ne.channel, ne.config_enc, ne.enabled "
            "FROM delivery_receipts dr "
            "JOIN digest_items di ON di.seq = dr.digest_seq "
            "JOIN notification_endpoints ne ON ne.endpoint_id = dr.endpoint_id "
            "WHERE ("
            "  (dr.status IN ('pending', 'suppressed_dnd', 'failed') "
            "   AND (dr.next_attempt_at IS NULL OR dr.next_attempt_at <= ?)) "
            "  OR (dr.status = 'sending' AND (dr.lease_until IS NULL OR dr.lease_until <= ?))"
            ") "
            "  AND dr.attempts < 5 "
            "  AND ne.enabled = 1 "
            "ORDER BY dr.digest_seq ASC LIMIT ?",
            (now_iso, now_iso, limit),
        ).fetchall()
        claimed = [dict(r) for r in rows]
        if claimed:
            con.executemany(
                "UPDATE delivery_receipts SET status='sending', lease_until=? "
                "WHERE digest_seq=? AND endpoint_id=?",
                [(lease_iso, r["digest_seq"], r["endpoint_id"]) for r in claimed],
            )
        return claimed


def process_pending_deliveries(*, now_dt: datetime | None = None, limit: int = 50) -> dict:
    """Deliver due pending / DND-released receipts safely under atomic claiming & serialization."""
    cfg = config.load()
    now = now_dt or datetime.now(UTC)
    now_iso = now.isoformat(timespec="seconds")

    # Claim atomically under SQLite writer lock (concurrent callers get disjoint sets / empty list).
    claimed = _claim_due_receipts(now, limit)
    stats = {"sent": 0, "failed": 0, "deferred_dnd": 0}
    for r in claimed:
        if r["tier"] == "S":
            dnd_end = next_dnd_end_utc(cfg, now_dt=now)
            if dnd_end is not None:
                with db.writer() as con:
                    con.execute(
                        "UPDATE delivery_receipts SET status='suppressed_dnd', next_attempt_at=?, lease_until=NULL "
                        "WHERE digest_seq=? AND endpoint_id=?",
                        (dnd_end.isoformat(timespec="seconds"), r["digest_seq"], r["endpoint_id"]),
                    )
                stats["deferred_dnd"] += 1
                continue

        try:
            ep_cfg = json.loads(security.decrypt_secret(r["config_enc"], aad=f"ep:{r['endpoint_id']}"))
        except Exception as ex:
            with db.writer() as con:
                con.execute(
                    "UPDATE delivery_receipts SET status='failed', attempts=5, lease_until=NULL, last_error=? "
                    "WHERE digest_seq=? AND endpoint_id=?",
                    (security.redact_text(repr(ex))[:300], r["digest_seq"], r["endpoint_id"]),
                )
            stats["failed"] += 1
            continue

        ok, err, disable_ep = _deliver_one(
            {
                "seq": r["digest_seq"],
                "tier": r["tier"],
                "arxiv_id": r["arxiv_id"],
                "title": r["title"],
                "public_summary": r["public_summary"],
                "action_url": r["action_url"],
            },
            {"channel": r["channel"], "endpoint_id": r["endpoint_id"]},
            ep_cfg,
            cfg,
        )
        attempts = int(r["attempts"]) + 1
        with db.writer() as con:
            if ok:
                con.execute(
                    "UPDATE delivery_receipts SET status='accepted_by_provider', attempts=?, "
                    "lease_until=NULL, last_error=NULL, sent_at=? WHERE digest_seq=? AND endpoint_id=?",
                    (attempts, now_iso, r["digest_seq"], r["endpoint_id"]),
                )
                stats["sent"] += 1
            else:
                backoff_sec = min(3600, 60 * (2 ** (attempts - 1)))
                next_try = (now + timedelta(seconds=backoff_sec)).isoformat(timespec="seconds")
                con.execute(
                    "UPDATE delivery_receipts SET status='failed', attempts=?, next_attempt_at=?, "
                    "lease_until=NULL, last_error=? WHERE digest_seq=? AND endpoint_id=?",
                    (attempts, next_try, security.redact_text(err)[:300], r["digest_seq"], r["endpoint_id"]),
                )
                if disable_ep:
                    con.execute("UPDATE notification_endpoints SET enabled=0 WHERE endpoint_id=?", (r["endpoint_id"],))
                stats["failed"] += 1
    return stats


def delivery_loop(stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            with _delivery_lock:
                process_pending_deliveries()
        except Exception as ex:
            log.warning("Delivery loop error: %r", ex)
        stop_event.wait(15.0)


# ------------------------------------------------------------------ S-tier & A-tier digest generation (ZERO seen writes)

def _public_paper_summary(row) -> str:
    g = glance.analyze(row["title"], row["abstract"], row["comment"])
    bits = [x for x in (g.get("method"), g.get("result")) if x]
    return " ".join(bits)[:340] if bits else glance.clean(row["abstract"] or "")[:300]


def evaluate_s_tier_matches(*, since_hours: float = 24.0, now_dt: datetime | None = None) -> list[int]:
    """Identify high-confidence AI_QUESTION matches & engaged-author new papers without mutating `seen`."""
    cfg = config.load()
    p = rank.get_profile()
    snapshot = taste.build_snapshot(p, cfg=cfg)
    scored = rank.score_candidates(
        snapshot,
        window_days=int(cfg.get("window_days", 90)),
        exclude_seen=False,
        since_hours=since_hours,
        cfg=cfg,
    )
    ids = scored["ids"]
    if not ids:
        return []
    mask = scored["mask"]
    sem = scored["sem"]
    author_bonus = scored["author_bonus"]

    con = db.connect()
    try:
        seq_list: list[int] = []
        for idx in np.where(mask)[0]:
            ii = int(idx)
            pid = ids[ii]
            is_qa = bool(sem["qa_urgent"][ii])
            is_author = float(author_bonus[ii]) >= 0.45 and float(scored["score"][ii]) >= 1.5
            if not (is_qa or is_author):
                continue
            prow = con.execute("SELECT * FROM papers WHERE id=?", (pid,)).fetchone()
            if not prow:
                continue
            pub_sum = _public_paper_summary(prow)
            if is_qa:
                qi = int(sem["best_qa_idx"][ii])
                qa_anc = snapshot.qa_anchors[qi]
                priv = f"呼应你在《{qa_anc.paper_title}》的提问：{qa_anc.text[:160]} (z={sem['qa_z'][ii]:.2f}, cos={sem['raw_qa_cos'][ii]:.2f})"
                seq = enqueue_digest(
                    dedup_key=f"S:qa:{pid}",
                    tier="S",
                    reason_kind="question_match",
                    arxiv_id=pid,
                    title=prow["title"],
                    public_summary=f"高置信命中你的近期研究提问 · {pub_sum}",
                    private_context=priv,
                    action_url=f"/p/{pid}",
                    now_dt=now_dt,
                )
            else:
                seq = enqueue_digest(
                    dedup_key=f"S:author:{pid}",
                    tier="S",
                    reason_kind="author_new",
                    arxiv_id=pid,
                    title=prow["title"],
                    public_summary=f"关注作者新作 · {pub_sum}",
                    action_url=f"/p/{pid}",
                    now_dt=now_dt,
                )
            if seq is not None:
                seq_list.append(seq)
        return seq_list
    finally:
        con.close()


def generate_daily_digest(*, since_hours: float = 28.0, now_dt: datetime | None = None) -> list[int]:
    """Deterministic daily A-tier top-K selection (optional Stage-2 LLM Judge); never writes `seen`.
    HARD PRIVACY INVARIANT: Judge explanations (which may reflect private annotations) stay strictly in
    `private_context`, while `public_summary` is derived exclusively from public arXiv metadata.
    """
    cfg = config.load()
    ncfg = cfg.get("notify") or {}
    top_k = max(1, min(10, int(ncfg.get("daily_top_k", 5))))
    day_bucket = (now_dt or datetime.now(UTC)).astimezone(config.tzinfo(cfg)).strftime("%Y-%m-%d")

    p = rank.get_profile()
    snapshot = taste.build_snapshot(p, cfg=cfg)
    scored = rank.score_candidates(
        snapshot,
        window_days=int(cfg.get("window_days", 90)),
        exclude_seen=False,
        since_hours=since_hours,
        cfg=cfg,
    )
    ids = scored["ids"]
    if not ids:
        return []

    order = [int(i) for i in np.argsort(-scored["score"]) if np.isfinite(scored["score"][i])]
    if not order:
        return []

    con = db.connect()
    try:
        already_pushed = {
            r["arxiv_id"]
            for r in con.execute("SELECT arxiv_id FROM digest_items WHERE arxiv_id IS NOT NULL")
        }
        cand_indices = [i for i in order if ids[i] not in already_pushed][:25]
        cand_rows = {}
        if cand_indices:
            pids = [ids[i] for i in cand_indices]
            q = ",".join("?" * len(pids))
            cand_rows = {r["id"]: dict(r) for r in con.execute(f"SELECT * FROM papers WHERE id IN ({q})", pids)}
    finally:
        con.close()

    if not cand_indices:
        return []

    judgments = taste.judge_candidates([cand_rows[ids[i]] for i in cand_indices if ids[i] in cand_rows], snapshot)
    if judgments:
        cand_indices.sort(
            key=lambda i: (judgments.get(ids[i], {}).get("score", 0.0), float(scored["score"][i])),
            reverse=True,
        )

    enqueued: list[int] = []
    for i in cand_indices[:top_k]:
        pid = ids[i]
        prow = cand_rows.get(pid)
        if not prow:
            continue
        # Public summary strictly from public metadata — NEVER from personalized LLM Judge output!
        pub_sum = _public_paper_summary(prow)
        priv_parts: list[str] = []
        j = judgments.get(pid)
        if j and j.get("reason_zh"):
            priv_parts.append(f"Taste Judge ({j['score']:.1f}/10)：{j['reason_zh']}")
        mi = int(scored["sem"]["best_micro_idx"][i]) if len(scored["sem"]["best_micro_idx"]) else -1
        if mi >= 0 and float(scored["sem"]["micro_boost"][i]) > 0.25:
            anc = snapshot.micro_anchors[mi]
            priv_parts.append(f"与你在《{anc.paper_title}》的{anc.kind}相关：{anc.text[:140]}")
        priv = " ｜ ".join(priv_parts) if priv_parts else None
        seq = enqueue_digest(
            dedup_key=f"A:daily:{day_bucket}:{pid}",
            tier="A",
            reason_kind="daily_top",
            arxiv_id=pid,
            title=prow["title"],
            public_summary=pub_sum,
            private_context=priv,
            action_url=f"/p/{pid}",
            now_dt=now_dt,
        )
        if seq is not None:
            enqueued.append(seq)
    return enqueued


# ------------------------------------------------------------------ optional Telegram outbound Long Polling

def poll_telegram_once() -> int:
    """Outbound getUpdates polling (no inbound public webhook required); enforces allowed_chat_ids."""
    con = db.connect()
    try:
        rows = con.execute(
            "SELECT endpoint_id, config_enc FROM notification_endpoints WHERE channel='telegram' AND enabled=1"
        ).fetchall()
    finally:
        con.close()
    handled = 0
    for r in rows:
        try:
            ec = json.loads(security.decrypt_secret(r["config_enc"], aad=f"ep:{r['endpoint_id']}"))
            if not ec.get("enable_long_polling"):
                continue
            bot_token = str(ec["bot_token"]).strip()
            allowed_chats = {str(x).strip() for x in (ec.get("allowed_chat_ids") or [ec.get("chat_id")]) if x}
            offset_key = f"tg_offset:{r['endpoint_id']}"
            offset = int(db.bridge_get(offset_key) or "0")
            with _http_client(timeout=25.0) as cli:
                resp = cli.get(
                    f"https://api.telegram.org/bot{bot_token}/getUpdates",
                    params={"offset": offset, "timeout": 10, "allowed_updates": '["callback_query"]'},
                )
            if resp.status_code != 200:
                continue
            for upd in resp.json().get("result", []):
                offset = max(offset, int(upd["update_id"]) + 1)
                cq = upd.get("callback_query") or {}
                chat_id = str(((cq.get("message") or {}).get("chat") or {}).get("id") or "")
                from_id = str((cq.get("from") or {}).get("id") or "")
                data = str(cq.get("data") or "")
                if chat_id not in allowed_chats and from_id not in allowed_chats:
                    continue
                if data.startswith("import:"):
                    aid = data.split(":", 1)[1].strip()
                    try:
                        bridge.send_to_academate(aid)
                        msg = f"已送去 AcadeMate 精读：{aid}"
                    except Exception as ex:
                        msg = f"导入失败：{ex}"
                    handled += 1
                    with _http_client(timeout=10.0) as cli:
                        cli.post(
                            f"https://api.telegram.org/bot{bot_token}/answerCallbackQuery",
                            json={"callback_query_id": cq.get("id"), "text": msg[:180]},
                        )
            db.bridge_set(offset_key, str(offset))
        except Exception as ex:
            log.warning("Telegram poll error for %s: %r", r["endpoint_id"], ex)
    return handled


def telegram_poll_loop(stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        poll_telegram_once()
        stop_event.wait(5.0)
