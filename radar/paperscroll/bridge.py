"""AcadeMate v2 closed-loop bridge:
- Origin-bound crash-safe native session auth & independent data_owner_identity tracking
- Atomic import intent + prewarm budget reservation + explicit prewarm_authorized gate
- Selected-library membership reconciliation, rotating annotation sync, anti-loop revision guard
- Serialized watermark-first reset recovery, SSE consumer, version watcher, annotation migrations
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import socket
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx

from . import arxiv, config, db, embed, security

log = logging.getLogger("paperscroll.bridge")

READY_STAGES = frozenset({"READING_READY", "SEMANTIC_READY", "KNOWLEDGE_READY"})
_ARXIV_VER_RE = re.compile(r"^v?(\d+)$", re.IGNORECASE)
_TERMINAL_MAP_OK = frozenset({"READY", "SUCCEEDED", "COMPLETED"})
_TERMINAL_MAP_FAIL = frozenset({"FAILED", "CANCELLED", "CANCELED", "ERROR"})
_INFLIGHT_MAP = frozenset({"QUEUED", "RUNNING", "IN_PROGRESS", "PENDING"})

_auth_lock = threading.Lock()
_sync_lock = threading.Lock()
_reconcile_lock = threading.Lock()
_transport_override: httpx.BaseTransport | None = None
_digest_callback: Callable[..., int | None] | None = None
_active_paper_hints: dict[str, float] = {}  # academate_paper_id -> unix timestamp
_unknown_ann_pending: set[str] = set()
_unknown_ann_ts: float = 0.0
_last_full_ann_sweep: float = 0.0
_identity_epoch: int = 0


class BridgeError(RuntimeError):
    def __init__(self, code: str, message: str = "", status_code: int = 502):
        super().__init__(message or code)
        self.code = code
        self.status_code = status_code


class BridgeAuthError(BridgeError):
    def __init__(self, code: str, message: str = ""):
        super().__init__(code, message, status_code=401)


class BudgetExceededError(BridgeError):
    def __init__(self, category: str, limit: int, used: int):
        super().__init__(
            "BUDGET_EXCEEDED",
            f"Daily {category} budget reached ({used}/{limit}). Pass force=true to override.",
            status_code=409,
        )
        self.category = category
        self.limit = limit
        self.used = used


def set_transport_override(transport: httpx.BaseTransport | None) -> None:
    global _transport_override
    _transport_override = transport


def set_digest_callback(fn: Callable[..., int | None] | None) -> None:
    global _digest_callback
    _digest_callback = fn


def _emit_digest(**kwargs) -> None:
    if _digest_callback is not None:
        try:
            _digest_callback(**kwargs)
        except Exception:
            log.exception("digest callback failed")


def _parse_ts(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    except Exception:
        return None


def _version_num(ver: str | None) -> int:
    m = _ARXIV_VER_RE.match((ver or "").strip())
    return int(m.group(1)) if m else 0


def _today_bucket(cfg: dict | None = None) -> str:
    return datetime.now(config.tzinfo(cfg)).strftime("%Y-%m-%d")


def _norm_origin(origin: str | None) -> str:
    return (origin or "").strip().rstrip("/")


# ------------------------------------------------------------------ daily budgets

def get_budget_status(category: str, limit: int, cfg: dict | None = None) -> dict:
    day = _today_bucket(cfg)
    con = db.connect()
    try:
        row = con.execute(
            "SELECT used FROM daily_budgets WHERE budget_date=? AND category=?", (day, category)
        ).fetchone()
        used = int(row["used"]) if row else 0
    finally:
        con.close()
    return {"date": day, "category": category, "used": used, "limit": limit}


def reserve_budget(category: str, limit: int, *, force: bool = False, cfg: dict | None = None) -> str:
    """Atomically reserve 1 unit of daily budget before issuing a paid remote call."""
    day = _today_bucket(cfg)
    with db.writer() as con:
        row = con.execute(
            "SELECT used FROM daily_budgets WHERE budget_date=? AND category=?", (day, category)
        ).fetchone()
        used = int(row["used"]) if row else 0
        if not force and limit >= 0 and used >= limit:
            raise BudgetExceededError(category, limit, used)
        con.execute(
            "INSERT INTO daily_budgets(budget_date, category, used) VALUES(?,?,1) "
            "ON CONFLICT(budget_date, category) DO UPDATE SET used = used + 1",
            (day, category),
        )
    return day


def refund_budget(category: str, day: str) -> None:
    """Refund 1 unit only when a call failed definitively before remote mutation (e.g. 400/401/422)."""
    with db.writer() as con:
        con.execute(
            "UPDATE daily_budgets SET used = MAX(0, used - 1) WHERE budget_date=? AND category=?",
            (day, category),
        )


# ------------------------------------------------------------------ HTTP client helpers

def _client_verify(ca_bundle: str | None):
    ca = (ca_bundle or "").strip()
    return ca if ca else True


def _make_client(
    origin: str,
    *,
    ca_bundle: str = "",
    access_token: str | None = None,
    timeout: float = 30.0,
) -> httpx.Client:
    """Create a native v2 client bound to an explicit origin. Auth endpoints MUST pass access_token=None."""
    base = _norm_origin(origin)
    if not base:
        raise BridgeError("ACADEMATE_NOT_CONFIGURED", "AcadeMate API origin is not configured", 400)
    headers = {"X-AcadeMate-Client-Transport": "native", "Accept": "application/json"}
    if access_token is not None:
        headers["Authorization"] = f"Bearer {access_token}"
    kwargs: dict = {
        "base_url": base,
        "headers": headers,
        "timeout": timeout,
        "follow_redirects": False,
        "verify": _client_verify(ca_bundle),
    }
    if _transport_override is not None:
        kwargs["transport"] = _transport_override
    return httpx.Client(**kwargs)


# ------------------------------------------------------------------ session persistence & crash-safe refresh

def _load_session() -> dict | None:
    raw = db.bridge_get("session_enc")
    if not raw:
        return None
    try:
        return json.loads(security.decrypt_secret(raw, aad="academate_session"))
    except Exception:
        log.warning("Failed to decrypt AcadeMate session state")
        return None


def _save_session(state: dict | None) -> None:
    if state is None:
        db.bridge_set("session_enc", None)
    else:
        enc = security.encrypt_secret(json.dumps(state, separators=(",", ":")), aad="academate_session")
        db.bridge_set("session_enc", enc)


def bound_identity(state: dict | None = None) -> str | None:
    st = state if state is not None else _load_session()
    if not st:
        return None
    sid = st.get("server_id")
    uid = st.get("user_id")
    wid = st.get("active_workspace_id")
    if sid and uid and wid:
        return f"{sid}:{uid}:{wid}"
    return None


def data_owner_identity() -> str | None:
    return db.bridge_get("data_owner_identity") or bound_identity()


def _session_origin(state: dict, cfg: dict) -> tuple[str, str]:
    """Always bind tokens to the normalized api_origin stored inside the authenticated session."""
    bcfg = cfg.get("bridge") or {}
    sess_origin = _norm_origin(state.get("api_origin"))
    cfg_origin = _norm_origin(bcfg.get("api_origin"))
    if sess_origin and cfg_origin and sess_origin != cfg_origin:
        raise BridgeAuthError(
            "ORIGIN_MISMATCH_REBIND_REQUIRED",
            f"Configured api_origin ({cfg_origin}) differs from session origin ({sess_origin}); rebind required.",
        )
    origin = sess_origin or cfg_origin
    ca = str(state.get("ca_bundle") if state.get("ca_bundle") is not None else bcfg.get("ca_bundle", ""))
    return origin, ca


def _mark_reauth_required(state: dict, reason_code: str, detail: str = "") -> None:
    """Centralized reauth transition: persist reauth_required and emit deduplicated SYSTEM alert."""
    state["reauth_required"] = True
    _save_session(state)
    _emit_digest(
        dedup_key=f"SYSTEM:reauth:{state.get('session_id') or 'unknown'}",
        tier="SYSTEM",
        reason_kind="reauth_required",
        title="AcadeMate 会话需要重新绑定",
        public_summary=(
            "AcadeMate 令牌刷新状态不确定或已失效，为防止会话族被吊销已停止自动重试，"
            "请前往 PaperLoom 设置页重新绑定 AcadeMate。"
        ),
        action_url="/settings",
    )
    raise BridgeAuthError(reason_code, detail or reason_code)


def _clear_identity_derived_data(identity: str | None) -> None:
    """Atomically purge all AcadeMate-derived data, caches, and sync cursors."""
    with db.writer() as con:
        if identity:
            con.execute("DELETE FROM paper_links WHERE bound_identity=?", (identity,))
            con.execute("DELETE FROM paper_link_libraries WHERE bound_identity=?", (identity,))
            con.execute("DELETE FROM bridge_operations WHERE bound_identity=?", (identity,))
            con.execute("DELETE FROM annotation_index WHERE bound_identity=?", (identity,))
            con.execute(
                "DELETE FROM anchor_embeddings WHERE anchor_id IN "
                "(SELECT id FROM taste_anchors WHERE bound_identity=?)",
                (identity,),
            )
            con.execute("DELETE FROM taste_anchors WHERE bound_identity=?", (identity,))
            con.execute("DELETE FROM paper_author_edges WHERE bound_identity=?", (identity,))
        else:
            con.execute("DELETE FROM paper_links")
            con.execute("DELETE FROM paper_link_libraries")
            con.execute("DELETE FROM bridge_operations")
            con.execute("DELETE FROM annotation_index")
            con.execute(
                "DELETE FROM anchor_embeddings WHERE anchor_id IN "
                "(SELECT id FROM taste_anchors WHERE bound_identity IS NOT NULL)"
            )
            con.execute("DELETE FROM taste_anchors WHERE bound_identity IS NOT NULL")
            con.execute("DELETE FROM paper_author_edges")
        con.execute("UPDATE digest_items SET private_context=NULL")
    db.bridge_set("sync_cursor", None)
    db.bridge_set("upstream_settings", None)
    _active_paper_hints.clear()
    _unknown_ann_pending.clear()


def bind(
    *,
    username: str | None,
    password: str,
    api_origin: str | None = None,
    web_origin: str | None = None,
    ca_bundle: str | None = None,
    force_rebind: bool = False,
) -> dict:
    """Bind Radar to an AcadeMate native client session.
    Stages candidate origin/settings in memory and commits ONLY after successful login & identity confirmation.
    """
    global _identity_epoch
    current_cfg = config.load()
    staged_cfg = copy.deepcopy(current_cfg)
    if api_origin is not None:
        staged_cfg["bridge"]["api_origin"] = _norm_origin(api_origin)
    if web_origin is not None:
        staged_cfg["bridge"]["web_origin"] = _norm_origin(web_origin)
    if ca_bundle is not None:
        staged_cfg["bridge"]["ca_bundle"] = ca_bundle.strip()

    cand_origin = _norm_origin(staged_cfg["bridge"].get("api_origin"))
    cand_ca = str(staged_cfg["bridge"].get("ca_bundle") or "")
    if not cand_origin:
        raise BridgeError("ACADEMATE_NOT_CONFIGURED", "AcadeMate API origin is required", 400)

    body: dict = {
        "password": password,
        "client_name": "PaperLoom Radar",
        "device_name": socket.gethostname()[:120] or "paperloom",
    }
    if username and username.strip():
        body["username"] = username.strip()

    with _auth_lock:
        # Anonymous auth route against STAGED origin: strictly NO Authorization header and NO cookies.
        with _make_client(cand_origin, ca_bundle=cand_ca, access_token=None, timeout=20.0) as cli:
            r = cli.post("/api/v2/auth/sessions", json=body)
        if r.status_code != 200:
            raise BridgeAuthError("LOGIN_FAILED", f"AcadeMate login HTTP {r.status_code}: {r.text[:160]}")
        pair = r.json()
        new_identity = f"{pair['server_id']}:{pair['user_id']}:{pair['active_workspace_id']}"

        old_state = _load_session()
        existing_owner = db.bridge_get("data_owner_identity") or bound_identity(old_state)
        identity_changed = bool(existing_owner and existing_owner != new_identity)

        if identity_changed and not force_rebind:
            # Cleanly revoke the tentative new session so we don't leak orphan sessions upstream,
            # leaving existing config & old session completely untouched!
            try:
                with _make_client(cand_origin, ca_bundle=cand_ca, access_token=pair["access_token"], timeout=10.0) as cli:
                    cli.delete("/api/v2/auth/sessions/current")
            except Exception:
                pass
            raise BridgeError(
                "REBIND_CONFIRMATION_REQUIRED",
                "Binding a different AcadeMate server/user/workspace clears previous derived data. Pass force_rebind=true.",
                status_code=409,
            )

        # Fetch family_expires_at from /api/v2/me/sessions on the staged origin.
        family_expires_at = None
        try:
            with _make_client(cand_origin, ca_bundle=cand_ca, access_token=pair["access_token"], timeout=15.0) as cli:
                sr = cli.get("/api/v2/me/sessions")
                if sr.status_code == 200:
                    for item in sr.json().get("items", []):
                        if item.get("current") or item.get("id") == pair.get("session_id"):
                            family_expires_at = item.get("expires_at")
                            break
        except Exception as ex:
            log.warning("Could not read family_expires_at from /me/sessions: %r", ex)

        # Serialize against active sync/reconcile workers before switching identity or clearing data.
        with _sync_lock, _reconcile_lock:
            if identity_changed:
                _identity_epoch += 1
                _clear_identity_derived_data(existing_owner)
                staged_cfg["bridge"]["library_id"] = ""
                staged_cfg["bridge"]["selected_library_ids"] = []

            state = {
                "api_origin": cand_origin,
                "ca_bundle": cand_ca,
                "access_token": pair["access_token"],
                "refresh_token": pair["refresh_token"],
                "expires_at": pair["expires_at"],
                "refresh_expires_at": pair["refresh_expires_at"],
                "family_expires_at": family_expires_at,
                "server_id": pair["server_id"],
                "user_id": pair["user_id"],
                "active_workspace_id": pair["active_workspace_id"],
                "session_id": pair["session_id"],
                "refresh_pending": False,
                "reauth_required": False,
            }
            _save_session(state)
            db.bridge_set("bound_identity", new_identity)
            db.bridge_set("data_owner_identity", new_identity)
            config.save(staged_cfg)

    # Discover default library if not yet selected.
    try:
        libs = list_libraries()
        if libs and not staged_cfg["bridge"].get("library_id"):
            default_lib = next((x for x in libs if x.get("is_default")), libs[0])
            staged_cfg["bridge"]["library_id"] = default_lib["id"]
            if not staged_cfg["bridge"].get("selected_library_ids"):
                staged_cfg["bridge"]["selected_library_ids"] = [default_lib["id"]]
            config.save(staged_cfg)
    except Exception as ex:
        log.warning("Post-bind library discovery warning: %r", ex)

    return status()


def unbind(*, clear_data: bool = False) -> dict:
    global _identity_epoch
    cfg = config.load()
    with _auth_lock, _sync_lock, _reconcile_lock:
        st = _load_session()
        ident = bound_identity(st) or db.bridge_get("data_owner_identity")
        if st and st.get("access_token"):
            try:
                orig, ca = _session_origin(st, cfg)
                if orig:
                    with _make_client(orig, ca_bundle=ca, access_token=st["access_token"], timeout=10.0) as cli:
                        cli.delete("/api/v2/auth/sessions/current")
            except Exception:
                pass
        _save_session(None)
        db.bridge_set("bound_identity", None)
        _identity_epoch += 1
        if clear_data:
            _clear_identity_derived_data(ident)
            db.bridge_set("data_owner_identity", None)
            cfg["bridge"]["library_id"] = ""
            cfg["bridge"]["selected_library_ids"] = []
            config.save(cfg)
        # Note: when clear_data=False, data_owner_identity is intentionally preserved so a subsequent bind
        # to a DIFFERENT identity still triggers REBIND_CONFIRMATION_REQUIRED + full purge!
    return status()


def _refresh_locked(cfg: dict, state: dict) -> dict:
    """Crash-safe single-flight refresh pinned to the session's bound api_origin."""
    if state.get("reauth_required") or state.get("refresh_pending") is not False:
        _mark_reauth_required(state, "REFRESH_OUTCOME_UNKNOWN_REAUTH_REQUIRED")

    origin, ca = _session_origin(state, cfg)
    ref_exp = _parse_ts(state.get("refresh_expires_at"))
    if ref_exp and ref_exp <= datetime.now(UTC):
        _mark_reauth_required(state, "SESSION_EXPIRED_REAUTH_REQUIRED")

    # Persist refresh_pending=True BEFORE network call so crash/timeout never replays consumed token.
    state["refresh_pending"] = True
    _save_session(state)

    try:
        with _make_client(origin, ca_bundle=ca, access_token=None, timeout=20.0) as cli:
            r = cli.post("/api/v2/auth/refresh", json={"refresh_token": state["refresh_token"]})
    except Exception as ex:
        _mark_reauth_required(state, "REFRESH_NETWORK_AMBIGUOUS", repr(ex))

    if r.status_code != 200:
        _mark_reauth_required(state, "REFRESH_REJECTED", f"HTTP {r.status_code}: {r.text[:160]}")

    pair = r.json()
    if (
        pair.get("server_id") != state.get("server_id")
        or pair.get("user_id") != state.get("user_id")
        or pair.get("session_id") != state.get("session_id")
        or pair.get("refresh_token") == state.get("refresh_token")
    ):
        _mark_reauth_required(state, "INVALID_ROTATION_RESPONSE")

    replacement = {
        **state,
        "access_token": pair["access_token"],
        "refresh_token": pair["refresh_token"],
        "expires_at": pair["expires_at"],
        "refresh_expires_at": pair["refresh_expires_at"],
        "refresh_pending": False,
        "reauth_required": False,
    }
    _save_session(replacement)
    return replacement


def _valid_access_token(cfg: dict, *, force_refresh: bool = False) -> tuple[str, dict, str, str]:
    with _auth_lock:
        state = _load_session()
        if not state:
            raise BridgeAuthError("NOT_BOUND", "AcadeMate account is not bound")
        if state.get("reauth_required") or state.get("refresh_pending") is not False:
            _mark_reauth_required(state, "REAUTH_REQUIRED", "AcadeMate session requires re-binding")
        origin, ca = _session_origin(state, cfg)
        exp = _parse_ts(state.get("expires_at"))
        need = force_refresh or exp is None or (exp.timestamp() <= time.time() + 120)
        if need:
            state = _refresh_locked(cfg, state)
        return state["access_token"], state, origin, ca


def _api_request(
    method: str,
    path: str,
    *,
    json_body: dict | None = None,
    params: dict | None = None,
    extra_headers: dict | None = None,
    timeout: float = 30.0,
) -> httpx.Response:
    cfg = config.load()
    token, _, origin, ca = _valid_access_token(cfg)
    with _make_client(origin, ca_bundle=ca, access_token=token, timeout=timeout) as cli:
        r = cli.request(method, path, json=json_body, params=params, headers=extra_headers)
    if r.status_code == 401:
        token, _, origin, ca = _valid_access_token(cfg, force_refresh=True)
        with _make_client(origin, ca_bundle=ca, access_token=token, timeout=timeout) as cli:
            r = cli.request(method, path, json=json_body, params=params, headers=extra_headers)
    return r


def check_session_expiry_alert() -> None:
    st = _load_session()
    if not st or st.get("reauth_required"):
        return
    fam = _parse_ts(st.get("family_expires_at"))
    if not fam:
        return
    rem = fam - datetime.now(UTC)
    if rem <= timedelta(days=3):
        days_left = max(0, rem.days)
        _emit_digest(
            dedup_key=f"SYSTEM:fam_exp:{st.get('session_id')}:{fam.date().isoformat()}",
            tier="SYSTEM",
            reason_kind="auth_expiring",
            title=f"AcadeMate 会话将在 {days_left} 天内到期",
            public_summary="AcadeMate 30 天设备会话即将到期，请前往 PaperLoom 设置页重新绑定以免中断同步。",
            action_url="/settings",
        )


# ------------------------------------------------------------------ status & libraries

def status() -> dict:
    cfg = config.load()
    bcfg = cfg.get("bridge") or {}
    st = _load_session()
    ident = bound_identity(st)
    budget = get_budget_status("prewarm", int(bcfg.get("max_prewarm_per_day", 5)), cfg)
    con = db.connect()
    try:
        linked = con.execute(
            "SELECT COUNT(*) c FROM paper_links WHERE bound_identity=?", (ident or "",)
        ).fetchone()["c"]
        anchors = con.execute(
            "SELECT COUNT(*) c FROM taste_anchors WHERE bound_identity=? AND active=1", (ident or "",)
        ).fetchone()["c"]
    finally:
        con.close()
    return {
        "configured": bool(bcfg.get("api_origin")),
        "bound": bool(st and not st.get("reauth_required") and st.get("refresh_pending") is False),
        "reauth_required": bool(st and (st.get("reauth_required") or st.get("refresh_pending"))),
        "bound_identity": ident,
        "data_owner_identity": data_owner_identity(),
        "api_origin": bcfg.get("api_origin", ""),
        "web_origin": bcfg.get("web_origin", ""),
        "library_id": bcfg.get("library_id", ""),
        "selected_library_ids": bcfg.get("selected_library_ids", []),
        "auto_prewarm_translation": bool(bcfg.get("auto_prewarm_translation", True)),
        "auto_prewarm_visual_map": bool(bcfg.get("auto_prewarm_visual_map", True)),
        "max_prewarm_per_day": int(bcfg.get("max_prewarm_per_day", 5)),
        "prewarm_budget": budget,
        "family_expires_at": st.get("family_expires_at") if st else None,
        "refresh_expires_at": st.get("refresh_expires_at") if st else None,
        "linked_papers": linked,
        "synced_anchors": anchors,
        "sync_cursor_present": bool(db.bridge_get("sync_cursor")),
    }


def maybe_auto_bind_from_env() -> bool:
    """One best-effort startup login. Passwords only live in the environment and request body."""
    password = os.environ.get("ACADEMATE_AUTO_PASSWORD")
    if not password:
        return False
    try:
        current = status()
        if current["bound"] or current["reauth_required"] or not current["api_origin"]:
            return False
        bind(username=os.environ.get("ACADEMATE_AUTO_USERNAME") or "admin", password=password,
             api_origin=current["api_origin"])
        return True
    except Exception as ex:
        # Exception text can contain HTTP bodies or the supplied password. Log only a safe error type.
        log.warning("Startup engine binding failed (%s); configure the engine in Settings", type(ex).__name__)
        return False


def list_libraries() -> list[dict]:
    items: list[dict] = []
    cursor = None
    while True:
        params: dict = {"limit": 100}
        if cursor:
            params["cursor"] = cursor
        r = _api_request("GET", "/api/v2/libraries", params=params)
        if r.status_code != 200:
            raise BridgeError("LIST_LIBRARIES_FAILED", f"HTTP {r.status_code}", r.status_code)
        data = r.json()
        items.extend(data.get("items", []))
        cursor = data.get("next_cursor")
        if not cursor:
            break
    return items


def _upstream_settings_status() -> dict | None:
    try:
        r = _api_request("GET", "/api/v2/settings/status")
    except Exception:
        return None
    if r.status_code != 200:
        return None
    data = r.json()
    db.bridge_set("upstream_settings", json.dumps(data, separators=(",", ":")))
    return data


def _selected_library_set(cfg: dict) -> set[str]:
    bcfg = cfg.get("bridge") or {}
    sel = [str(x).strip() for x in (bcfg.get("selected_library_ids") or []) if str(x).strip()]
    if sel:
        return set(sel)
    return set()


# ------------------------------------------------------------------ forward pre-warming state machine

def _upsert_paper_link(
    *,
    identity: str,
    item: dict,
    library_id: str | None,
    source_origin: str,
    authorize_prewarm: bool = False,
) -> None:
    now = db.now_iso()
    arxiv_id = re.sub(r"v\d+$", "", str(item["arxiv_id"]).strip())
    arxiv_ver = str(item.get("arxiv_version") or "v1")
    auth_val = 1 if authorize_prewarm else 0
    with db.writer() as con:
        con.execute(
            "INSERT INTO paper_links("
            "bound_identity, arxiv_id, arxiv_version, academate_paper_id, library_item_id, "
            "source_origin, processing_stage, reading_status, is_favorite, prewarm_authorized, created_at, updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(bound_identity, academate_paper_id) DO UPDATE SET "
            "processing_stage=excluded.processing_stage, reading_status=excluded.reading_status, "
            "is_favorite=excluded.is_favorite, "
            "prewarm_authorized=MAX(paper_links.prewarm_authorized, excluded.prewarm_authorized), "
            "updated_at=excluded.updated_at",
            (
                identity,
                arxiv_id,
                arxiv_ver,
                item["paper_id"],
                item["id"],
                source_origin,
                item.get("processing_stage") or "",
                item.get("reading_status") or "UNREAD",
                1 if item.get("is_favorite") else 0,
                auth_val,
                now,
                now,
            ),
        )
        if library_id:
            con.execute(
                "INSERT OR IGNORE INTO paper_link_libraries(bound_identity, library_item_id, library_id) "
                "VALUES(?,?,?)",
                (identity, item["id"], library_id),
            )


def _record_operation(
    *,
    identity: str,
    arxiv_id: str,
    arxiv_version: str | None,
    academate_paper_id: str | None,
    op_type: str,
    idempotency_key: str,
    status_val: str,
    library_id: str | None = None,
    source_str: str | None = None,
    remote_job_id: str | None = None,
    budget_date: str | None = None,
    budget_reserved: int | None = None,
    last_error: str | None = None,
) -> str:
    now = db.now_iso()
    op_id = uuid.uuid4().hex[:16]
    with db.writer() as con:
        existing = con.execute(
            "SELECT op_id FROM bridge_operations WHERE idempotency_key=?", (idempotency_key,)
        ).fetchone()
        if existing:
            con.execute(
                "UPDATE bridge_operations SET "
                "academate_paper_id=COALESCE(?, academate_paper_id), "
                "library_id=COALESCE(?, library_id), "
                "source_str=COALESCE(?, source_str), "
                "remote_job_id=COALESCE(?, remote_job_id), "
                "budget_date=COALESCE(?, budget_date), "
                "budget_reserved=COALESCE(?, budget_reserved), "
                "status=?, attempts=attempts+1, last_error=?, updated_at=? WHERE op_id=?",
                (
                    academate_paper_id,
                    library_id,
                    source_str,
                    remote_job_id,
                    budget_date,
                    budget_reserved,
                    status_val,
                    last_error,
                    now,
                    existing["op_id"],
                ),
            )
            return existing["op_id"]
        con.execute(
            "INSERT INTO bridge_operations("
            "op_id, bound_identity, arxiv_id, arxiv_version, academate_paper_id, library_id, source_str, "
            "op_type, idempotency_key, remote_job_id, budget_date, budget_reserved, status, attempts, "
            "last_error, created_at, updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?)",
            (
                op_id,
                identity,
                arxiv_id,
                arxiv_version,
                academate_paper_id,
                library_id,
                source_str,
                op_type,
                idempotency_key,
                remote_job_id,
                budget_date,
                int(budget_reserved or 0),
                status_val,
                last_error,
                now,
                now,
            ),
        )
        return op_id


def _atomic_reserve_import_intent(
    *,
    identity: str,
    bare_id: str,
    ver_str: str,
    target_lib: str,
    source_str: str,
    idem_key: str,
    will_spend: bool,
    limit: int,
    force: bool,
    cfg: dict,
) -> tuple[str | None, bool]:
    """Atomically reserve prewarm budget (at most once per idempotency_key) and persist durable import intent."""
    now = db.now_iso()
    day = _today_bucket(cfg)
    with db.writer() as con:
        existing = con.execute(
            "SELECT op_id, budget_date, budget_reserved FROM bridge_operations WHERE idempotency_key=?",
            (idem_key,),
        ).fetchone()
        if existing:
            if existing["budget_reserved"]:
                con.execute(
                    "UPDATE bridge_operations SET status='pending', attempts=attempts+1, updated_at=? WHERE op_id=?",
                    (now, existing["op_id"]),
                )
                return existing["budget_date"], True
            reserved = False
            bday = None
            if will_spend:
                row = con.execute(
                    "SELECT used FROM daily_budgets WHERE budget_date=? AND category='prewarm'", (day,)
                ).fetchone()
                used = int(row["used"]) if row else 0
                if not force and limit >= 0 and used >= limit:
                    raise BudgetExceededError("prewarm", limit, used)
                con.execute(
                    "INSERT INTO daily_budgets(budget_date, category, used) VALUES(?, 'prewarm', 1) "
                    "ON CONFLICT(budget_date, category) DO UPDATE SET used = used + 1",
                    (day,),
                )
                reserved = True
                bday = day
            con.execute(
                "UPDATE bridge_operations SET status='pending', budget_date=?, budget_reserved=?, "
                "attempts=attempts+1, updated_at=? WHERE op_id=?",
                (bday, 1 if reserved else 0, now, existing["op_id"]),
            )
            return bday, reserved

        reserved = False
        bday = None
        if will_spend:
            row = con.execute(
                "SELECT used FROM daily_budgets WHERE budget_date=? AND category='prewarm'", (day,)
            ).fetchone()
            used = int(row["used"]) if row else 0
            if not force and limit >= 0 and used >= limit:
                raise BudgetExceededError("prewarm", limit, used)
            con.execute(
                "INSERT INTO daily_budgets(budget_date, category, used) VALUES(?, 'prewarm', 1) "
                "ON CONFLICT(budget_date, category) DO UPDATE SET used = used + 1",
                (day,),
            )
            reserved = True
            bday = day
        con.execute(
            "INSERT INTO bridge_operations("
            "op_id, bound_identity, arxiv_id, arxiv_version, academate_paper_id, library_id, source_str, "
            "op_type, idempotency_key, remote_job_id, budget_date, budget_reserved, status, attempts, "
            "last_error, created_at, updated_at"
            ") VALUES(?,?,?,?,NULL,?,?,'import',?,NULL,?,?,'pending',1,NULL,?,?)",
            (
                uuid.uuid4().hex[:16],
                identity,
                bare_id,
                ver_str or None,
                target_lib,
                source_str,
                idem_key,
                bday,
                1 if reserved else 0,
                now,
                now,
            ),
        )
        return bday, reserved


def _will_spend_prewarm(bcfg: dict, upstream_cfg: dict | None) -> bool:
    # Conservative when upstream settings status is unknown: assume paid work may run.
    if upstream_cfg is None:
        return True
    return bool(
        upstream_cfg.get("automatic_translation_enabled")
        or bcfg.get("auto_prewarm_translation", True)
        or bcfg.get("auto_prewarm_visual_map", True)
    )


def _execute_import_operation(
    *,
    cfg: dict,
    identity: str,
    bare_id: str,
    ver_str: str,
    target_lib: str,
    source_str: str,
    idem_key: str,
    budget_day: str | None,
    budget_reserved: bool,
) -> dict:
    try:
        r = _api_request(
            "POST",
            f"/api/v2/libraries/{target_lib}/imports",
            json_body={"source": source_str},
            extra_headers={"Idempotency-Key": idem_key},
        )
    except Exception as ex:
        # Network timeout/ambiguity: keep status='pending' and preserve reservation so startup recovery resumes with SAME key!
        _record_operation(
            identity=identity,
            arxiv_id=bare_id,
            arxiv_version=ver_str or None,
            academate_paper_id=None,
            op_type="import",
            idempotency_key=idem_key,
            status_val="pending",
            library_id=target_lib,
            source_str=source_str,
            last_error=security.redact_text(repr(ex)),
        )
        raise

    if r.status_code not in (200, 201, 202):
        definitive_no_mutation = r.status_code in (400, 401, 403, 404, 422)
        if definitive_no_mutation and budget_reserved and budget_day:
            refund_budget("prewarm", budget_day)
        _record_operation(
            identity=identity,
            arxiv_id=bare_id,
            arxiv_version=ver_str or None,
            academate_paper_id=None,
            op_type="import",
            idempotency_key=idem_key,
            status_val="failed" if definitive_no_mutation else "pending",
            library_id=target_lib,
            source_str=source_str,
            budget_reserved=0 if definitive_no_mutation else None,
            last_error=f"HTTP {r.status_code}: {r.text[:200]}",
        )
        raise BridgeError("IMPORT_FAILED", f"AcadeMate import HTTP {r.status_code}: {r.text[:200]}", r.status_code)

    data = r.json()
    item = data["item"]
    job_ids = data.get("job_ids") or []
    _upsert_paper_link(
        identity=identity,
        item=item,
        library_id=target_lib,
        source_origin="radar",
        authorize_prewarm=True,
    )
    _hydrate_reverse_papers([item])
    _record_operation(
        identity=identity,
        arxiv_id=bare_id,
        arxiv_version=item.get("arxiv_version"),
        academate_paper_id=item["paper_id"],
        op_type="import",
        idempotency_key=idem_key,
        status_val="succeeded",
        library_id=target_lib,
        source_str=source_str,
        remote_job_id=job_ids[0] if job_ids else None,
    )
    reconciled = reconcile_paper_link(item["paper_id"])
    return {
        "already_linked": False,
        "created": bool(data.get("created")),
        "paper_id": item["paper_id"],
        "library_item_id": item["id"],
        "arxiv_id": bare_id,
        "arxiv_version": item.get("arxiv_version"),
        "job_ids": job_ids,
        "reader_url": reader_url(item["paper_id"], cfg),
        "app_reader_url": f"/read/{item['paper_id']}",
        "reconcile": reconciled,
    }


def send_to_academate(
    arxiv_id: str,
    *,
    version: int | str | None = None,
    force: bool = False,
    readd: bool = False,
    library_id: str | None = None,
) -> dict:
    """Explicit 'Send to Deep Read' flow: target-library membership check -> atomic budget+intent -> import -> reconcile."""
    cfg = config.load()
    bcfg = cfg.get("bridge") or {}
    _, st, _, _ = _valid_access_token(cfg)
    ident = bound_identity(st)
    assert ident is not None

    bare_id = re.sub(r"v\d+$", "", arxiv_id.strip())
    target_lib = (library_id or bcfg.get("library_id") or "").strip()
    if not target_lib:
        libs = list_libraries()
        if not libs:
            raise BridgeError("NO_LIBRARY", "No AcadeMate library available", 400)
        target_lib = next((x for x in libs if x.get("is_default")), libs[0])["id"]
        cfg["bridge"]["library_id"] = target_lib
        if not cfg["bridge"].get("selected_library_ids"):
            cfg["bridge"]["selected_library_ids"] = [target_lib]
        config.save(cfg)

    if version is None:
        con = db.connect()
        try:
            row = con.execute("SELECT version FROM papers WHERE id=?", (bare_id,)).fetchone()
            version = row["version"] if row and row["version"] else None
        finally:
            con.close()
    ver_str = f"v{int(str(version).lstrip('vV'))}" if version else ""
    source_str = f"{bare_id}{ver_str}" if ver_str else bare_id

    con = db.connect()
    try:
        existing_link = con.execute(
            "SELECT * FROM paper_links WHERE bound_identity=? AND arxiv_id=? "
            "ORDER BY updated_at DESC LIMIT 1",
            (ident, bare_id),
        ).fetchone()
        pending_import = con.execute(
            "SELECT idempotency_key, budget_date, budget_reserved FROM bridge_operations "
            "WHERE bound_identity=? AND arxiv_id=? AND library_id=? AND source_str=? "
            "AND op_type='import' AND status='pending' ORDER BY created_at DESC LIMIT 1",
            (ident, bare_id, target_lib, source_str),
        ).fetchone()
        prior_imports = con.execute(
            "SELECT COUNT(*) c FROM bridge_operations "
            "WHERE bound_identity=? AND arxiv_id=? AND library_id=? AND op_type='import' AND status='succeeded'",
            (ident, bare_id, target_lib),
        ).fetchone()["c"]
    finally:
        con.close()

    # Check if already linked AND actually present in the requested target_lib!
    if existing_link and not readd and (not ver_str or existing_link["arxiv_version"] == ver_str):
        vr = _api_request(
            "GET",
            f"/api/v2/library-items/{existing_link['library_item_id']}",
            params={"library_id": target_lib},
        )
        if vr.status_code == 200:
            # Item confirmed present in target_lib. If it was passively discovered (prewarm_authorized=0),
            # explicitly authorize prewarm under the daily budget gate now.
            if not existing_link["prewarm_authorized"]:
                upstream_cfg = _upstream_settings_status()
                if _will_spend_prewarm(bcfg, upstream_cfg):
                    reserve_budget("prewarm", int(bcfg.get("max_prewarm_per_day", 5)), force=force, cfg=cfg)
                with db.writer() as w:
                    w.execute(
                        "UPDATE paper_links SET prewarm_authorized=1, updated_at=? "
                        "WHERE bound_identity=? AND academate_paper_id=?",
                        (db.now_iso(), ident, existing_link["academate_paper_id"]),
                    )
            reconciled = reconcile_paper_link(existing_link["academate_paper_id"])
            return {
                "already_linked": True,
                "paper_id": existing_link["academate_paper_id"],
                "library_item_id": existing_link["library_item_id"],
                "arxiv_id": bare_id,
                "arxiv_version": existing_link["arxiv_version"],
                "reader_url": reader_url(existing_link["academate_paper_id"], cfg),
                "app_reader_url": f"/read/{existing_link['academate_paper_id']}",
                "reconcile": reconciled,
            }
        # Item is NOT in target_lib (deleted or user requested a different target library): fall through to import
        # with a fresh attempt key so upstream restores membership instead of replaying an old receipt!
        readd = True

    upstream_cfg = _upstream_settings_status()
    will_spend = _will_spend_prewarm(bcfg, upstream_cfg)
    limit = int(bcfg.get("max_prewarm_per_day", 5))

    if pending_import and not readd:
        idem_key = pending_import["idempotency_key"]
    else:
        attempt_suffix = f":{prior_imports + 1}" if (readd or prior_imports > 0) else ""
        idem_key = f"paperloom:import:{target_lib}:{source_str}{attempt_suffix}"

    budget_day, budget_reserved = _atomic_reserve_import_intent(
        identity=ident,
        bare_id=bare_id,
        ver_str=ver_str,
        target_lib=target_lib,
        source_str=source_str,
        idem_key=idem_key,
        will_spend=will_spend,
        limit=limit,
        force=force,
        cfg=cfg,
    )
    return _execute_import_operation(
        cfg=cfg,
        identity=ident,
        bare_id=bare_id,
        ver_str=ver_str,
        target_lib=target_lib,
        source_str=source_str,
        idem_key=idem_key,
        budget_day=budget_day,
        budget_reserved=budget_reserved,
    )


def reader_url(academate_paper_id: str, cfg: dict | None = None) -> str:
    c = cfg or config.load()
    base = _norm_origin((c.get("bridge") or {}).get("web_origin"))
    return f"{base}/papers/{academate_paper_id}" if base else ""


def _latest_op(identity: str, academate_paper_id: str, op_type: str) -> dict | None:
    con = db.connect()
    try:
        row = con.execute(
            "SELECT * FROM bridge_operations WHERE bound_identity=? AND academate_paper_id=? AND op_type=? "
            "ORDER BY updated_at DESC LIMIT 1",
            (identity, academate_paper_id, op_type),
        ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def _resolve_selected_item(item_id: str, selected_libs: set[str]) -> tuple[dict | None, list[str]]:
    """Verify library_item membership against selected_libs explicitly via ?library_id=."""
    if not selected_libs:
        r = _api_request("GET", f"/api/v2/library-items/{item_id}")
        if r.status_code in (403, 404):
            return None, []
        if r.status_code != 200:
            raise BridgeError("ITEM_FETCH_FAILED", f"HTTP {r.status_code}", r.status_code)
        item = r.json()
        libs = [item["library_id"]] if item.get("library_id") else []
        return item, libs

    found_item: dict | None = None
    matched_libs: list[str] = []
    for lid in sorted(selected_libs):
        r = _api_request("GET", f"/api/v2/library-items/{item_id}", params={"library_id": lid})
        if r.status_code == 200:
            found_item = found_item or r.json()
            matched_libs.append(lid)
        elif r.status_code in (403, 404):
            continue
        else:
            raise BridgeError("ITEM_FETCH_FAILED", f"HTTP {r.status_code}", r.status_code)
    return found_item, matched_libs


def reconcile_paper_link(academate_paper_id: str) -> dict:
    """Idempotent state reconciler:
    - Refreshes stage, metadata hydration, bibliography, and visual-map readiness for all linked papers.
    - Launches PAID pre-warming (translations/remaining, visual-map POST) ONLY when prewarm_authorized == 1!
    - Reconciles terminal states & bounded retries (max 2 attempts) independently of 'submitted' suppression.
    """
    with _reconcile_lock:
        cfg = config.load()
        bcfg = cfg.get("bridge") or {}
        st = _load_session()
        ident = bound_identity(st)
        if not ident:
            return {"skipped": "not_bound"}

        con = db.connect()
        try:
            link = con.execute(
                "SELECT * FROM paper_links WHERE bound_identity=? AND academate_paper_id=?",
                (ident, academate_paper_id),
            ).fetchone()
        finally:
            con.close()
        if not link:
            return {"skipped": "not_linked"}

        selected = _selected_library_set(cfg)
        item, matched_libs = _resolve_selected_item(link["library_item_id"], selected)
        if item is None:
            _purge_removed_item(ident, link["library_item_id"], academate_paper_id, link["arxiv_id"])
            return {"removed": True}

        stage = item.get("processing_stage") or ""
        _upsert_paper_link(
            identity=ident,
            item=item,
            library_id=matched_libs[0] if matched_libs else item.get("library_id"),
            source_origin=link["source_origin"],
            authorize_prewarm=bool(link["prewarm_authorized"]),
        )
        if selected:
            with db.writer() as w:
                w.execute(
                    "DELETE FROM paper_link_libraries WHERE bound_identity=? AND library_item_id=?",
                    (ident, link["library_item_id"]),
                )
                w.executemany(
                    "INSERT OR IGNORE INTO paper_link_libraries(bound_identity, library_item_id, library_id) VALUES(?,?,?)",
                    [(ident, link["library_item_id"], lid) for lid in matched_libs],
                )

        # Refresh local paper metadata if placeholder/incomplete/older edition.
        _hydrate_reverse_papers([item])

        actions: list[str] = []
        prewarm_ok = bool(link["prewarm_authorized"])

        if stage in READY_STAGES:
            # 1. Read-only bibliography cache (zero LLM cost).
            if not link["bib_synced"]:
                if _sync_bibliography(ident, academate_paper_id, link["arxiv_id"]):
                    actions.append("bibliography_synced")

            # 2. Pre-warm full translation ONLY if explicitly authorized via send_to_academate.
            if prewarm_ok and bcfg.get("auto_prewarm_translation", True):
                trans_op = _latest_op(ident, academate_paper_id, "translate_remaining")
                can_trigger_trans = trans_op is None or (
                    trans_op["status"] == "failed" and int(trans_op["attempts"] or 0) < 2
                )
                if can_trigger_trans:
                    upstream_cfg = _upstream_settings_status()
                    # Conservative: trigger ONLY when upstream settings are confirmed reachable,
                    # automatic_translation_enabled is explicitly False, and translation is configured!
                    if (
                        upstream_cfg is not None
                        and upstream_cfg.get("automatic_translation_enabled") is False
                        and bool(upstream_cfg.get("translation_configured", True))
                    ):
                        idem = f"paperloom:trans:{academate_paper_id}"
                        _record_operation(
                            identity=ident,
                            arxiv_id=link["arxiv_id"],
                            arxiv_version=link["arxiv_version"],
                            academate_paper_id=academate_paper_id,
                            op_type="translate_remaining",
                            idempotency_key=idem,
                            status_val="pending",
                        )
                        tr = _api_request("POST", f"/api/v2/papers/{academate_paper_id}/translations/remaining")
                        if tr.status_code in (200, 202):
                            tdata = tr.json() if tr.content else {}
                            done_now = int(tdata.get("queued", 0)) == 0 and int(tdata.get("in_flight", 0)) == 0
                            _record_operation(
                                identity=ident,
                                arxiv_id=link["arxiv_id"],
                                arxiv_version=link["arxiv_version"],
                                academate_paper_id=academate_paper_id,
                                op_type="translate_remaining",
                                idempotency_key=idem,
                                status_val="succeeded" if done_now else "submitted",
                            )
                            actions.append("translation_queued")
                        else:
                            _record_operation(
                                identity=ident,
                                arxiv_id=link["arxiv_id"],
                                arxiv_version=link["arxiv_version"],
                                academate_paper_id=academate_paper_id,
                                op_type="translate_remaining",
                                idempotency_key=idem,
                                status_val="failed",
                                last_error=f"HTTP {tr.status_code}",
                            )

            # 3. Reconcile visual-map readiness (read-only GET for all links; POST ONLY when prewarm_authorized==1).
            if not link["map_ready"]:
                mr = _api_request("GET", f"/api/v2/papers/{academate_paper_id}/visual-map")
                if mr.status_code == 200:
                    mdata = mr.json()
                    pmap = mdata.get("paper_map")
                    mstatus = str((pmap or {}).get("status") or "").upper()
                    map_op = _latest_op(ident, academate_paper_id, "visual_map")
                    idem = f"paperloom:map:{academate_paper_id}"
                    if pmap and mstatus in _TERMINAL_MAP_OK:
                        with db.writer() as w:
                            w.execute(
                                "UPDATE paper_links SET map_ready=1, updated_at=? "
                                "WHERE bound_identity=? AND academate_paper_id=?",
                                (db.now_iso(), ident, academate_paper_id),
                            )
                            if map_op:
                                w.execute(
                                    "UPDATE bridge_operations SET status='succeeded', updated_at=? WHERE op_id=?",
                                    (db.now_iso(), map_op["op_id"]),
                                )
                        actions.append("map_ready")
                    elif pmap and mstatus in _TERMINAL_MAP_FAIL:
                        if map_op and map_op["status"] != "failed":
                            _record_operation(
                                identity=ident,
                                arxiv_id=link["arxiv_id"],
                                arxiv_version=link["arxiv_version"],
                                academate_paper_id=academate_paper_id,
                                op_type="visual_map",
                                idempotency_key=idem,
                                status_val="failed",
                                last_error=f"upstream map {mstatus}",
                            )
                            map_op = _latest_op(ident, academate_paper_id, "visual_map")
                        # Bounded retry (at most 1 retry -> attempts < 2) if explicitly authorized.
                        if (
                            prewarm_ok
                            and bcfg.get("auto_prewarm_visual_map", True)
                            and mdata.get("configured")
                            and (map_op is None or int(map_op["attempts"] or 0) < 2)
                        ):
                            pr = _api_request("POST", f"/api/v2/papers/{academate_paper_id}/visual-map")
                            if pr.status_code in (200, 202):
                                _record_operation(
                                    identity=ident,
                                    arxiv_id=link["arxiv_id"],
                                    arxiv_version=link["arxiv_version"],
                                    academate_paper_id=academate_paper_id,
                                    op_type="visual_map",
                                    idempotency_key=idem,
                                    status_val="submitted",
                                    remote_job_id=pr.json().get("task_id"),
                                )
                                actions.append("visual_map_retried")
                    elif (
                        prewarm_ok
                        and bcfg.get("auto_prewarm_visual_map", True)
                        and mdata.get("configured")
                        and mstatus not in _INFLIGHT_MAP
                        and (map_op is None or (map_op["status"] == "failed" and int(map_op["attempts"] or 0) < 2))
                    ):
                        _record_operation(
                            identity=ident,
                            arxiv_id=link["arxiv_id"],
                            arxiv_version=link["arxiv_version"],
                            academate_paper_id=academate_paper_id,
                            op_type="visual_map",
                            idempotency_key=idem,
                            status_val="pending",
                        )
                        pr = _api_request("POST", f"/api/v2/papers/{academate_paper_id}/visual-map")
                        if pr.status_code in (200, 202):
                            task_id = pr.json().get("task_id")
                            _record_operation(
                                identity=ident,
                                arxiv_id=link["arxiv_id"],
                                arxiv_version=link["arxiv_version"],
                                academate_paper_id=academate_paper_id,
                                op_type="visual_map",
                                idempotency_key=idem,
                                status_val="submitted",
                                remote_job_id=task_id,
                            )
                            actions.append("visual_map_queued")
                        else:
                            _record_operation(
                                identity=ident,
                                arxiv_id=link["arxiv_id"],
                                arxiv_version=link["arxiv_version"],
                                academate_paper_id=academate_paper_id,
                                op_type="visual_map",
                                idempotency_key=idem,
                                status_val="failed",
                                last_error=f"HTTP {pr.status_code}",
                            )
        return {"stage": stage, "actions": actions}


# ------------------------------------------------------------------ reverse hydration: annotations, reading state, bibliography

def _purge_removed_item(identity: str, library_item_id: str, academate_paper_id: str, arxiv_id: str) -> None:
    with db.writer() as con:
        con.execute(
            "DELETE FROM paper_link_libraries WHERE bound_identity=? AND library_item_id=?",
            (identity, library_item_id),
        )
        con.execute(
            "DELETE FROM paper_links WHERE bound_identity=? AND library_item_id=?",
            (identity, library_item_id),
        )
        con.execute(
            "DELETE FROM annotation_index WHERE bound_identity=? AND academate_paper_id=?",
            (identity, academate_paper_id),
        )
        con.execute(
            "DELETE FROM anchor_embeddings WHERE anchor_id IN "
            "(SELECT id FROM taste_anchors WHERE bound_identity=? AND academate_paper_id=?)",
            (identity, academate_paper_id),
        )
        con.execute(
            "DELETE FROM taste_anchors WHERE bound_identity=? AND academate_paper_id=?",
            (identity, academate_paper_id),
        )
        con.execute(
            "DELETE FROM paper_author_edges WHERE bound_identity=? AND academate_paper_id=?",
            (identity, academate_paper_id),
        )
        con.execute("UPDATE digest_items SET private_context=NULL WHERE arxiv_id=?", (arxiv_id,))


def _sync_reading_state(identity: str, library_item_id: str) -> dict | None:
    r = _api_request("GET", f"/api/v2/me/library-items/{library_item_id}/reading-state")
    if r.status_code in (403, 404):
        return None
    if r.status_code != 200:
        raise BridgeError("READING_STATE_SYNC_FAILED", f"HTTP {r.status_code}", r.status_code)
    data = r.json()
    rev = int(data.get("revision") or 0)
    upd = data.get("updated_at")
    observed = 1 if (rev > 0 and upd is not None) else 0
    progress = float(data["progress"]) if observed else None
    with db.writer() as con:
        con.execute(
            "UPDATE paper_links SET progress=?, progress_revision=?, progress_observed=?, "
            "progress_updated_at=?, updated_at=? WHERE bound_identity=? AND library_item_id=?",
            (progress, rev, observed, upd, db.now_iso(), identity, library_item_id),
        )
        row = con.execute(
            "SELECT academate_paper_id FROM paper_links WHERE bound_identity=? AND library_item_id=?",
            (identity, library_item_id),
        ).fetchone()
    if row:
        _active_paper_hints[row["academate_paper_id"]] = time.time()
    return data


def _extract_person_name(person: dict) -> str:
    dn = (person.get("display_name") or person.get("name") or "").strip()
    if dn:
        return dn
    parts = [*(person.get("given_names") or []), *(person.get("family_names") or [])]
    return " ".join(str(x).strip() for x in parts if str(x).strip())


def _sync_bibliography(identity: str, academate_paper_id: str, arxiv_id: str) -> bool:
    r = _api_request("GET", f"/api/v2/papers/{academate_paper_id}/bibliography")
    if r.status_code != 200:
        return False
    data = r.json()
    edges: set[tuple[str, str, str]] = set()
    # Upstream BibliographyEntryResponse exposes `persons` with `role` and `display_name` (papers.py:1369).
    for entry in data.get("entries", []):
        persons = entry.get("persons")
        if persons is None:
            persons = entry.get("people") or entry.get("authors") or []
        for person in persons:
            if isinstance(person, dict):
                role = (person.get("role") or "author").strip().lower()
                if role != "author":
                    continue
                name = _extract_person_name(person)
            else:
                name = str(person).strip()
            if len(name) >= 3:
                edges.add((name.lower(), name, "cited_author"))

    con = db.connect()
    try:
        prow = con.execute("SELECT authors FROM papers WHERE id=?", (arxiv_id,)).fetchone()
    finally:
        con.close()
    if prow:
        try:
            for a in json.loads(prow["authors"] or "[]"):
                name = (a.get("name") or "").strip()
                if len(name) >= 3:
                    edges.add((name.lower(), name, "paper_author"))
        except Exception:
            pass

    with db.writer() as con:
        con.execute(
            "DELETE FROM paper_author_edges WHERE bound_identity=? AND academate_paper_id=?",
            (identity, academate_paper_id),
        )
        con.executemany(
            "INSERT OR IGNORE INTO paper_author_edges(bound_identity, academate_paper_id, author_norm, display_name, edge_kind) "
            "VALUES(?,?,?,?,?)",
            [(identity, academate_paper_id, norm, disp, kind) for norm, disp, kind in edges],
        )
        con.execute(
            "UPDATE paper_links SET bib_synced=1, updated_at=? WHERE bound_identity=? AND academate_paper_id=?",
            (db.now_iso(), identity, academate_paper_id),
        )
    return True


def _annotation_content_hash(ann: dict) -> str:
    sel = ann.get("selector") or {}
    cmts = [(c.get("id"), c.get("revision"), c.get("body")) for c in (ann.get("comments") or [])]
    payload = {
        "type": ann.get("annotation_type"),
        "creator": ann.get("creator_type"),
        "body": ann.get("body") or "",
        "hi": bool(ann.get("is_highlighted")),
        "quote": sel.get("exact_quote") or "",
        "comments": cmts,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def sync_paper_annotations(identity: str, academate_paper_id: str) -> dict:
    """Fetch annotations for one paper, normalize highlights/comments/user-questions, exclude AI_RESPONSE.
    Propagates transient errors so callers never acknowledge a cursor across failed hydration.
    """
    con = db.connect()
    try:
        link = con.execute(
            "SELECT arxiv_id FROM paper_links WHERE bound_identity=? AND academate_paper_id=?",
            (identity, academate_paper_id),
        ).fetchone()
        ptitle = None
        if link:
            pr = con.execute("SELECT title FROM papers WHERE id=?", (link["arxiv_id"],)).fetchone()
            ptitle = pr["title"] if pr else link["arxiv_id"]
    finally:
        con.close()
    if not link:
        return {"skipped": True}
    arxiv_id = link["arxiv_id"]

    r = _api_request("GET", f"/api/v2/papers/{academate_paper_id}/annotations")
    if r.status_code in (403, 404):
        return {"skipped": True, "status": r.status_code}
    if r.status_code != 200:
        raise BridgeError("ANNOTATION_SYNC_FAILED", f"HTTP {r.status_code}", r.status_code)
    anns = r.json()
    if not isinstance(anns, list):
        raise BridgeError("ANNOTATION_PAYLOAD_INVALID", "Expected list payload", 502)

    now = db.now_iso()
    seen_ann_ids: set[str] = set()
    active_anchors: dict[str, tuple[str, str, float, str]] = {}
    user_ann_count = 0
    user_qa_count = 0

    idx_rows = []
    for ann in anns:
        aid = str(ann.get("id") or "")
        if not aid:
            continue
        seen_ann_ids.add(aid)
        rev = int(ann.get("revision") or 1)
        chash = _annotation_content_hash(ann)
        idx_rows.append((identity, aid, academate_paper_id, rev, chash, now))

        atype = str(ann.get("annotation_type") or "").upper()
        creator = str(ann.get("creator_type") or "USER").upper()
        if atype == "AI_RESPONSE" or creator != "USER":
            continue

        upd = ann.get("updated_at") or ann.get("created_at") or now
        sel = ann.get("selector") or {}
        quote = (sel.get("exact_quote") or "").strip()
        body = (ann.get("body") or "").strip()
        comments = ann.get("comments") or []

        counted_this = False
        if atype == "AI_QUESTION" and body:
            active_anchors[f"qa:{aid}"] = ("ai_question", body[:1000], 1.5, upd)
            user_qa_count += 1
            user_ann_count += 1
            counted_this = True
        else:
            if ann.get("is_highlighted") and quote:
                active_anchors[f"hl:{aid}"] = ("highlight", quote[:1000], 1.0, upd)
                user_ann_count += 1
                counted_this = True
            if body and atype in ("USER_NOTE", "ANNOTATION", "HIGHLIGHT"):
                active_anchors[f"cmt:body:{aid}"] = ("comment", body[:1000], 1.25, upd)
                if not counted_this:
                    user_ann_count += 1
                    counted_this = True
            for cmt in comments:
                cid = str(cmt.get("id") or "")
                cbody = (cmt.get("body") or "").strip()
                if cid and cbody:
                    active_anchors[f"cmt:{cid}"] = ("comment", cbody[:1000], 1.25, cmt.get("updated_at") or upd)
                    if not counted_this:
                        user_ann_count += 1
                        counted_this = True

    with db.writer() as con:
        existing_idx = {
            row["annotation_id"]
            for row in con.execute(
                "SELECT annotation_id FROM annotation_index WHERE bound_identity=? AND academate_paper_id=?",
                (identity, academate_paper_id),
            )
        }
        removed_anns = existing_idx - seen_ann_ids
        if removed_anns:
            q = ",".join("?" * len(removed_anns))
            con.execute(
                f"DELETE FROM annotation_index WHERE bound_identity=? AND annotation_id IN ({q})",
                [identity, *removed_anns],
            )
        con.executemany(
            "INSERT INTO annotation_index(bound_identity, annotation_id, academate_paper_id, last_revision, content_hash, updated_at) "
            "VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(bound_identity, annotation_id) DO UPDATE SET "
            "last_revision=MAX(annotation_index.last_revision, excluded.last_revision), "
            "content_hash=excluded.content_hash, updated_at=excluded.updated_at",
            idx_rows,
        )

        old_anchors = {
            row["id"]: row["text"]
            for row in con.execute(
                "SELECT id, text FROM taste_anchors WHERE bound_identity=? AND academate_paper_id=?",
                (identity, academate_paper_id),
            )
        }
        stale_ids = set(old_anchors) - set(active_anchors)
        if stale_ids:
            q = ",".join("?" * len(stale_ids))
            con.execute(f"DELETE FROM anchor_embeddings WHERE anchor_id IN ({q})", list(stale_ids))
            con.execute(f"DELETE FROM taste_anchors WHERE id IN ({q})", list(stale_ids))

        for anchor_id, (kind, text, weight, upd) in active_anchors.items():
            if anchor_id in old_anchors and old_anchors[anchor_id] != text:
                con.execute("DELETE FROM anchor_embeddings WHERE anchor_id=?", (anchor_id,))
            con.execute(
                "INSERT INTO taste_anchors(id, bound_identity, kind, arxiv_id, academate_paper_id, paper_title, text, weight, active, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,1,?) "
                "ON CONFLICT(id) DO UPDATE SET text=excluded.text, weight=excluded.weight, "
                "paper_title=excluded.paper_title, active=1, updated_at=excluded.updated_at",
                (anchor_id, identity, kind, arxiv_id, academate_paper_id, ptitle, text, weight, upd),
            )

        # Update last_ann_sync_at (NOT updated_at alone) so rotating sweep never starves older papers.
        con.execute(
            "UPDATE paper_links SET user_ann_count=?, user_qa_count=?, last_ann_sync_at=? "
            "WHERE bound_identity=? AND academate_paper_id=?",
            (user_ann_count, user_qa_count, now, identity, academate_paper_id),
        )

    # Remove any discovered unknown annotation IDs from pending set.
    _unknown_ann_pending.difference_update(seen_ann_ids)

    if active_anchors:
        try:
            embed.embed_anchors_pending()
            embed.refresh_anchor_ref_stats()
        except Exception as ex:
            log.warning("Anchor embedding update deferred: %r", ex)

    return {
        "anchors": len(active_anchors),
        "user_ann_count": user_ann_count,
        "user_qa_count": user_qa_count,
        "seen_ids": seen_ann_ids,
    }


def _needs_metadata_refresh(existing_row, item_version: int) -> bool:
    if existing_row is None:
        return True
    if int(existing_row["version"] or 0) < item_version:
        return True
    title = str(existing_row["title"] or "")
    abstract = str(existing_row["abstract"] or "")
    authors = str(existing_row["authors"] or "[]")
    if not title or title.startswith("arXiv:") or not abstract or authors in ("", "[]"):
        return True
    return False


def _hydrate_reverse_papers(arxiv_items: list[dict]) -> int:
    """Ensure reverse-discovered AcadeMate papers exist and refresh placeholder/incomplete/newer-edition metadata."""
    if not arxiv_items:
        return 0
    bare_ids = list(
        dict.fromkeys(re.sub(r"v\d+$", "", str(x["arxiv_id"]).strip()) for x in arxiv_items if x.get("arxiv_id"))
    )
    if not bare_ids:
        return 0
    con = db.connect()
    try:
        q = ",".join("?" * len(bare_ids))
        existing = {
            r["id"]: r
            for r in con.execute(f"SELECT id, version, title, abstract, authors, categories FROM papers WHERE id IN ({q})", bare_ids)
        }
    finally:
        con.close()

    to_refresh = []
    for x in arxiv_items:
        if not x.get("arxiv_id"):
            continue
        bare = re.sub(r"v\d+$", "", str(x["arxiv_id"]).strip())
        ver = _version_num(x.get("arxiv_version")) or 1
        if _needs_metadata_refresh(existing.get(bare), ver):
            to_refresh.append(x)
    if not to_refresh:
        return 0

    updated = 0
    for item in to_refresh:
        bare = re.sub(r"v\d+$", "", str(item["arxiv_id"]).strip())
        ver = _version_num(item.get("arxiv_version")) or 1
        rec: dict = {
            "id": bare,
            "version": ver,
            "title": item.get("title") or f"arXiv:{bare}",
            "abstract": item.get("abstract") or "",
            "authors": item.get("authors") or [],
            "categories": item.get("categories") or [],
            "primary_cat": item.get("primary_category") or item.get("primary_cat") or "",
            "published": item.get("submitted_at") or item.get("published_at") or item.get("published") or "",
        }
        try:
            pr = _api_request("GET", f"/api/v2/papers/{item['paper_id']}")
            if pr.status_code == 200:
                pd = pr.json()
                rec["title"] = pd.get("title") or rec["title"]
                rec["abstract"] = pd.get("abstract") or rec["abstract"]
                if pd.get("authors"):
                    rec["authors"] = [a.get("name") if isinstance(a, dict) else str(a) for a in pd["authors"]]
                cats = pd.get("categories") or []
                if pd.get("primary_category"):
                    rec["primary_cat"] = pd["primary_category"]
                    if pd["primary_category"] not in cats:
                        cats = [pd["primary_category"], *cats]
                if cats:
                    rec["categories"] = cats
                pub_ts = pd.get("submitted_at") or pd.get("published_at") or pd.get("published")
                if pub_ts:
                    rec["published"] = pub_ts
        except Exception as ex:
            log.debug("Paper detail fetch skipped for %s: %r", item.get("paper_id"), ex)

        if not rec["published"]:
            prev = existing.get(bare)
            rec["published"] = (prev["published"] if (prev and "published" in prev.keys() and prev["published"]) else db.now_iso())
        arxiv.upsert_paper_record(rec, source="academate_sync")
        updated += 1

    if updated:
        try:
            embed.embed_pending(None, None)
            embed.INDEX.reload()
            embed.refresh_anchor_ref_stats()
        except Exception as ex:
            log.warning("Reverse paper embedding deferred: %r", ex)
    return updated


# ------------------------------------------------------------------ SSE & change event processing + serialized reset recovery

def _process_change_events_unlocked(items: list[dict], *, next_cursor: str | None = None) -> dict:
    """Dispatch AcadeMate change feed items under _sync_lock.
    Cursor advances ONLY after every event's hydration succeeds without transient failure.
    """
    global _unknown_ann_ts
    cfg = config.load()
    selected = _selected_library_set(cfg)
    st = _load_session()
    ident = bound_identity(st)
    if not ident:
        return {"processed": 0}
    start_epoch = _identity_epoch

    stats = {"processed": 0, "skipped_ann_loop": 0, "reconciled": 0, "refreshed_anns": 0, "removed": 0}
    papers_to_refresh_anns: set[str] = set()

    for ev in items:
        if _identity_epoch != start_epoch:
            return stats
        rtype = ev.get("resource_type")
        rid = str(ev.get("resource_id") or "")
        ctype = ev.get("change_type")
        rev = ev.get("revision")
        if not rid:
            continue
        stats["processed"] += 1

        if rtype == "job":
            jr = _api_request("GET", f"/api/v2/jobs/{rid}")
            if jr.status_code == 404:
                continue
            if jr.status_code != 200:
                raise BridgeError("JOB_FETCH_FAILED", f"HTTP {jr.status_code}", jr.status_code)
            jdata = jr.json()
            pid = jdata.get("paper_id")
            jtype = str(jdata.get("type") or "").upper()
            jstat = str(jdata.get("status") or "").upper()
            if pid:
                if jtype == "PLAN_PAPER_MAP":
                    if jstat in _TERMINAL_MAP_OK:
                        with db.writer() as w:
                            w.execute(
                                "UPDATE paper_links SET map_ready=1, updated_at=? "
                                "WHERE bound_identity=? AND academate_paper_id=?",
                                (db.now_iso(), ident, pid),
                            )
                            w.execute(
                                "UPDATE bridge_operations SET status='succeeded', updated_at=? "
                                "WHERE bound_identity=? AND academate_paper_id=? AND op_type='visual_map'",
                                (db.now_iso(), ident, pid),
                            )
                    elif jstat in _TERMINAL_MAP_FAIL:
                        with db.writer() as w:
                            w.execute(
                                "UPDATE bridge_operations SET status='failed', last_error=?, updated_at=? "
                                "WHERE bound_identity=? AND academate_paper_id=? AND op_type='visual_map'",
                                (f"job {jstat}", db.now_iso(), ident, pid),
                            )
                elif "TRANSLAT" in jtype:
                    if jstat in _TERMINAL_MAP_OK:
                        with db.writer() as w:
                            w.execute(
                                "UPDATE bridge_operations SET status='succeeded', updated_at=? "
                                "WHERE bound_identity=? AND academate_paper_id=? AND op_type='translate_remaining'",
                                (db.now_iso(), ident, pid),
                            )
                    elif jstat in _TERMINAL_MAP_FAIL:
                        with db.writer() as w:
                            w.execute(
                                "UPDATE bridge_operations SET status='failed', last_error=?, updated_at=? "
                                "WHERE bound_identity=? AND academate_paper_id=? AND op_type='translate_remaining'",
                                (f"job {jstat}", db.now_iso(), ident, pid),
                            )
                reconcile_paper_link(pid)
                stats["reconciled"] += 1

        elif rtype == "paper":
            con = db.connect()
            try:
                has = con.execute(
                    "SELECT arxiv_id, arxiv_version FROM paper_links WHERE bound_identity=? AND academate_paper_id=?",
                    (ident, rid),
                ).fetchone()
            finally:
                con.close()
            if has:
                _hydrate_reverse_papers([{"paper_id": rid, "arxiv_id": has["arxiv_id"], "arxiv_version": has["arxiv_version"]}])
                reconcile_paper_link(rid)
                stats["reconciled"] += 1

        elif rtype == "library_item":
            item, matched_libs = _resolve_selected_item(rid, selected)
            if item is None:
                con = db.connect()
                try:
                    row = con.execute(
                        "SELECT academate_paper_id, arxiv_id FROM paper_links WHERE bound_identity=? AND library_item_id=?",
                        (ident, rid),
                    ).fetchone()
                finally:
                    con.close()
                if row:
                    _purge_removed_item(ident, rid, row["academate_paper_id"], row["arxiv_id"])
                    stats["removed"] += 1
                continue

            _upsert_paper_link(
                identity=ident,
                item=item,
                library_id=matched_libs[0] if matched_libs else item.get("library_id"),
                source_origin="academate_manual",
                authorize_prewarm=False,
            )
            if selected:
                with db.writer() as w:
                    w.execute(
                        "DELETE FROM paper_link_libraries WHERE bound_identity=? AND library_item_id=?",
                        (ident, rid),
                    )
                    w.executemany(
                        "INSERT OR IGNORE INTO paper_link_libraries(bound_identity, library_item_id, library_id) VALUES(?,?,?)",
                        [(ident, rid, lid) for lid in matched_libs],
                    )
            _hydrate_reverse_papers([item])
            _active_paper_hints[item["paper_id"]] = time.time()
            reconcile_paper_link(item["paper_id"])
            stats["reconciled"] += 1

        elif rtype == "reading_state":
            _sync_reading_state(ident, rid)

        elif rtype == "annotation":
            con = db.connect()
            try:
                idx = con.execute(
                    "SELECT academate_paper_id, last_revision FROM annotation_index "
                    "WHERE bound_identity=? AND annotation_id=?",
                    (ident, rid),
                ).fetchone()
            finally:
                con.close()
            if idx is not None:
                if ctype != "delete" and rev is not None and int(rev) <= int(idx["last_revision"]):
                    stats["skipped_ann_loop"] += 1
                    continue
                papers_to_refresh_anns.add(idx["academate_paper_id"])
            else:
                _unknown_ann_pending.add(rid)
                _unknown_ann_ts = time.time()

    for pid in papers_to_refresh_anns:
        sync_paper_annotations(ident, pid)
        stats["refreshed_anns"] += 1

    # Advance cursor ONLY after all events hydrated cleanly without raising!
    if next_cursor and _identity_epoch == start_epoch:
        db.bridge_set("sync_cursor", next_cursor)
    return stats


def process_change_events(items: list[dict], *, next_cursor: str | None = None) -> dict:
    with _sync_lock:
        return _process_change_events_unlocked(items, next_cursor=next_cursor)


def _flush_debounced_annotations_unlocked(*, force: bool = False, batch_size: int = 50) -> int:
    """Resolve unknown annotation IDs via active hints + rotating round-robin cursor across ALL linked papers."""
    global _last_full_ann_sweep
    st = _load_session()
    ident = bound_identity(st)
    if not ident:
        return 0
    now = time.time()
    refreshed = 0

    if _unknown_ann_pending and (force or now - _unknown_ann_ts >= 5.0):
        # 1. Check recently active papers first.
        active = [pid for pid, ts in _active_paper_hints.items() if now - ts <= 900]
        checked: set[str] = set()
        for pid in dict.fromkeys(active):
            sync_paper_annotations(ident, pid)
            checked.add(pid)
            refreshed += 1
            if not _unknown_ann_pending:
                return refreshed

        # 2. If unknown IDs STILL remain unresolved, sweep the next rotating batch ordered by oldest last_ann_sync_at
        # (never dropping _unknown_ann_pending until either discovered or all papers are swept!).
        if _unknown_ann_pending:
            con = db.connect()
            try:
                rows = con.execute(
                    "SELECT academate_paper_id FROM paper_links WHERE bound_identity=? "
                    "ORDER BY COALESCE(last_ann_sync_at, '') ASC, academate_paper_id ASC LIMIT ?",
                    (ident, batch_size),
                ).fetchall()
                total_links = con.execute(
                    "SELECT COUNT(*) c FROM paper_links WHERE bound_identity=?", (ident,)
                ).fetchone()["c"]
            finally:
                con.close()
            for r in rows:
                pid = r["academate_paper_id"]
                if pid in checked:
                    continue
                sync_paper_annotations(ident, pid)
                checked.add(pid)
                refreshed += 1
                if not _unknown_ann_pending:
                    break
            # Clear pending only if we have now covered every single linked paper in this pass.
            if _unknown_ann_pending and len(checked) >= total_links:
                _unknown_ann_pending.clear()
        return refreshed

    if force or (now - _last_full_ann_sweep >= 1800):
        con = db.connect()
        try:
            targets = [
                r["academate_paper_id"]
                for r in con.execute(
                    "SELECT academate_paper_id FROM paper_links WHERE bound_identity=? "
                    "ORDER BY COALESCE(last_ann_sync_at, '') ASC, academate_paper_id ASC LIMIT ?",
                    (ident, batch_size),
                )
            ]
        finally:
            con.close()
        for pid in targets:
            sync_paper_annotations(ident, pid)
            refreshed += 1
        _last_full_ann_sweep = now
    return refreshed


def flush_debounced_annotations(*, force: bool = False, batch_size: int = 50) -> int:
    with _sync_lock:
        return _flush_debounced_annotations_unlocked(force=force, batch_size=batch_size)


def run_reset_recovery(*, max_attempts: int = 3) -> dict:
    """Serialized watermark-first reset recovery:
    1. Fetch reset=true watermark W0 BEFORE snapshot (never miss concurrent writes!)
    2. Paginate ALL selected libraries & items
    3. Reconcile links/removals/memberships, hydrate reading states, annotations, bibliography, reverse papers
    4. Replay concurrent changes from W0 until caught up (restart if W0 expires with HTTP 410)
    5. Persist final cursor atomically only after full completion.
    """
    global _last_full_ann_sweep
    with _sync_lock:
        cfg = config.load()
        bcfg = cfg.get("bridge") or {}
        _, st, _, _ = _valid_access_token(cfg)
        ident = bound_identity(st)
        assert ident is not None

        for attempt in range(1, max_attempts + 1):
            wr = _api_request("GET", "/api/v2/changes", params={"reset": "true"})
            if wr.status_code != 200:
                raise BridgeError("RESET_WATERMARK_FAILED", f"HTTP {wr.status_code}", wr.status_code)
            watermark = wr.json()["next_cursor"]

            selected_libs = list(bcfg.get("selected_library_ids") or [])
            if not selected_libs:
                libs = list_libraries()
                selected_libs = [x["id"] for x in libs]
                if bcfg.get("library_id") and bcfg["library_id"] not in selected_libs:
                    selected_libs.append(bcfg["library_id"])

            seen_items: dict[str, dict] = {}
            seen_memberships: set[tuple[str, str]] = set()
            for lib_id in selected_libs:
                page_cursor = None
                while True:
                    params: dict = {"limit": 100}
                    if page_cursor:
                        params["cursor"] = page_cursor
                    lr = _api_request("GET", f"/api/v2/libraries/{lib_id}/items", params=params)
                    if lr.status_code in (403, 404):
                        break
                    if lr.status_code != 200:
                        raise BridgeError("LIBRARY_SCAN_FAILED", f"HTTP {lr.status_code}", lr.status_code)
                    pdata = lr.json()
                    for item in pdata.get("items", []):
                        seen_items[item["id"]] = item
                        seen_memberships.add((item["id"], lib_id))
                    page_cursor = pdata.get("next_cursor")
                    if not page_cursor:
                        break

            con = db.connect()
            try:
                old_links = {
                    r["library_item_id"]: (r["academate_paper_id"], r["arxiv_id"])
                    for r in con.execute(
                        "SELECT library_item_id, academate_paper_id, arxiv_id FROM paper_links WHERE bound_identity=?",
                        (ident,),
                    )
                }
            finally:
                con.close()

            removed_item_ids = set(old_links) - set(seen_items)
            for rem_id in removed_item_ids:
                pid, aid = old_links[rem_id]
                _purge_removed_item(ident, rem_id, pid, aid)

            with db.writer() as con:
                con.execute("DELETE FROM paper_link_libraries WHERE bound_identity=?", (ident,))
                con.executemany(
                    "INSERT OR IGNORE INTO paper_link_libraries(bound_identity, library_item_id, library_id) VALUES(?,?,?)",
                    [(ident, iid, lid) for iid, lid in seen_memberships],
                )

            for item in seen_items.values():
                _upsert_paper_link(
                    identity=ident,
                    item=item,
                    library_id=item.get("library_id"),
                    source_origin="academate_manual",
                    authorize_prewarm=False,
                )
            _hydrate_reverse_papers(list(seen_items.values()))

            for item in seen_items.values():
                _sync_reading_state(ident, item["id"])
                sync_paper_annotations(ident, item["paper_id"])
                if item.get("processing_stage") in READY_STAGES:
                    _sync_bibliography(ident, item["paper_id"], re.sub(r"v\d+$", "", str(item["arxiv_id"])))

            replay_cursor = watermark
            replayed = 0
            skipped_ann_loop = 0
            expired_mid_scan = False
            while True:
                cr = _api_request("GET", "/api/v2/changes", params={"cursor": replay_cursor, "limit": 200})
                if cr.status_code == 410:
                    expired_mid_scan = True
                    log.warning("Reset watermark expired during snapshot scan (attempt %d/%d); restarting", attempt, max_attempts)
                    break
                if cr.status_code != 200:
                    raise BridgeError("REPLAY_FAILED", f"HTTP {cr.status_code}", cr.status_code)
                cdata = cr.json()
                citems = cdata.get("items", [])
                replay_cursor = cdata["next_cursor"]
                if citems:
                    pstat = _process_change_events_unlocked(citems)
                    replayed += len(citems)
                    skipped_ann_loop += int(pstat.get("skipped_ann_loop", 0))
                if not cdata.get("has_more"):
                    break

            if not expired_mid_scan:
                db.bridge_set("sync_cursor", replay_cursor)
                _last_full_ann_sweep = time.time()
                return {
                    "recovered": True,
                    "items": len(seen_items),
                    "removed": len(removed_item_ids),
                    "replayed": replayed,
                    "skipped_ann_loop": skipped_ann_loop,
                    "cursor": replay_cursor,
                }

        raise BridgeError("RESET_RECOVERY_EXHAUSTED", "Watermark expired repeatedly during recovery", 503)


def poll_changes_once() -> dict:
    """Single non-streaming catch-up poll using GET /api/v2/changes (serialized with reset/SSE)."""
    cursor = db.bridge_get("sync_cursor")
    if not cursor:
        return run_reset_recovery()
    with _sync_lock:
        cursor = db.bridge_get("sync_cursor")
        if not cursor:
            pass
        else:
            r = _api_request("GET", "/api/v2/changes", params={"cursor": cursor, "limit": 200})
            if r.status_code == 410:
                pass
            elif r.status_code != 200:
                raise BridgeError("CHANGES_POLL_FAILED", f"HTTP {r.status_code}", r.status_code)
            else:
                data = r.json()
                res = _process_change_events_unlocked(data.get("items", []), next_cursor=data.get("next_cursor"))
                _flush_debounced_annotations_unlocked()
                return res
    return run_reset_recovery()


def consume_sse_once(stop_event: threading.Event, *, timeout: float = 70.0) -> str:
    """Consume one ~60s SSE window from GET /api/v2/events; handles initial 410, in-stream reset, and auth-required."""
    cfg = config.load()
    cursor = db.bridge_get("sync_cursor")
    if not cursor:
        run_reset_recovery()
        cursor = db.bridge_get("sync_cursor")

    token, _, origin, ca = _valid_access_token(cfg)
    params = {"cursor": cursor} if cursor else {}
    with _make_client(origin, ca_bundle=ca, access_token=token, timeout=timeout) as cli:
        with cli.stream("GET", "/api/v2/events", params=params) as resp:
            if resp.status_code == 410:
                run_reset_recovery()
                return "reset_410"
            if resp.status_code == 401:
                _valid_access_token(cfg, force_refresh=True)
                return "reauth_401"
            if resp.status_code != 200:
                raise BridgeError("SSE_HTTP_ERROR", f"HTTP {resp.status_code}", resp.status_code)

            ev_name = "message"
            ev_id = None
            data_lines: list[str] = []
            for raw_line in resp.iter_lines():
                if stop_event.is_set():
                    return "stopped"
                line = raw_line.strip()
                if not line:
                    if data_lines:
                        raw_data = "\n".join(data_lines)
                        if ev_name == "reset":
                            run_reset_recovery()
                            return "reset_event"
                        if ev_name == "auth-required":
                            _valid_access_token(cfg, force_refresh=True)
                            return "auth_required_event"
                        if ev_name == "changes":
                            payload = json.loads(raw_data)
                            process_change_events(
                                payload.get("items", []),
                                next_cursor=payload.get("next_cursor") or ev_id,
                            )
                            flush_debounced_annotations()
                    ev_name = "message"
                    ev_id = None
                    data_lines = []
                    continue
                if line.startswith("event:"):
                    ev_name = line[6:].strip()
                elif line.startswith("id:"):
                    ev_id = line[3:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
    flush_debounced_annotations()
    return "completed"


# ------------------------------------------------------------------ independent arXiv version watcher

def check_version_updates() -> list[dict]:
    """Poll AcadeMate arxiv-versions?check=true with bounded concurrency for annotated/favorited linked works."""
    cfg = config.load()
    bcfg = cfg.get("bridge") or {}
    if not bcfg.get("version_watch_enabled", True):
        return []
    st = _load_session()
    ident = bound_identity(st)
    if not ident:
        return []

    con = db.connect()
    try:
        rows = con.execute(
            "SELECT pl.arxiv_id, pl.arxiv_version, pl.academate_paper_id, pl.library_item_id, "
            "  (SELECT pll.library_id FROM paper_link_libraries pll "
            "   WHERE pll.bound_identity=pl.bound_identity AND pll.library_item_id=pl.library_item_id LIMIT 1) AS lib_id, "
            "  p.title "
            "FROM paper_links pl LEFT JOIN papers p ON p.id = pl.arxiv_id "
            "WHERE pl.bound_identity=? AND (pl.user_ann_count > 0 OR pl.is_favorite = 1) "
            "GROUP BY pl.arxiv_id "
            "HAVING MAX(CAST(REPLACE(LOWER(pl.arxiv_version), 'v', '') AS INTEGER)) >= 1",
            (ident,),
        ).fetchall()
    finally:
        con.close()
    if not rows:
        return []

    default_lib = bcfg.get("library_id") or ""
    concurrency = max(1, min(4, int(bcfg.get("version_watch_concurrency", 2))))
    updates: list[dict] = []

    def _check_one(r):
        lib_id = r["lib_id"] or default_lib
        if not lib_id:
            return None
        resp = _api_request(
            "GET",
            f"/api/v2/libraries/{lib_id}/items/{r['library_item_id']}/arxiv-versions",
            params={"check": "true"},
        )
        with db.writer() as w:
            w.execute(
                "UPDATE paper_links SET last_version_checked_at=? WHERE bound_identity=? AND library_item_id=?",
                (db.now_iso(), ident, r["library_item_id"]),
            )
        if resp.status_code != 200:
            return None
        data = resp.json()
        latest = data.get("latest_version")
        editions = data.get("versions") or []
        local_max = max([_version_num(r["arxiv_version"]), *(_version_num(v.get("arxiv_version")) for v in editions)])
        if latest and _version_num(latest) > local_max:
            return {
                "arxiv_id": r["arxiv_id"],
                "current_version": f"v{local_max}",
                "latest_version": latest,
                "title": r["title"] or r["arxiv_id"],
                "academate_paper_id": r["academate_paper_id"],
            }
        return None

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for res in pool.map(_check_one, rows):
            if res:
                updates.append(res)
                _emit_digest(
                    dedup_key=f"S:ver:{res['arxiv_id']}:{res['latest_version']}",
                    tier="S",
                    reason_kind="version_update",
                    arxiv_id=res["arxiv_id"],
                    title=f"精读论文发布新版 {res['latest_version']}：{res['title']}",
                    public_summary=(
                        f"arXiv:{res['arxiv_id']} 已从 {res['current_version']} 更新至 {res['latest_version']}。"
                        "可在 AcadeMate 导入新版，并在新版就绪后通过批注迁移接口复制 SOURCE 标注。"
                    ),
                    action_url=f"/read/{res['academate_paper_id']}",
                )
    return updates


# ------------------------------------------------------------------ background SSE worker & startup recovery

def recover_pending_operations() -> int:
    """On startup:
    1) Resume any ambiguous pending import intents (without academate_paper_id) using their saved idempotency key & budget.
    2) Reconcile linked papers not yet in terminal state (respecting prewarm_authorized!).
    """
    cfg = config.load()
    st = _load_session()
    ident = bound_identity(st)
    if not ident or st.get("reauth_required") or st.get("refresh_pending"):
        return 0

    done = 0
    con = db.connect()
    try:
        pending_imports = con.execute(
            "SELECT arxiv_id, arxiv_version, library_id, source_str, idempotency_key, budget_date, budget_reserved "
            "FROM bridge_operations WHERE bound_identity=? AND op_type='import' AND status='pending' "
            "AND library_id IS NOT NULL AND source_str IS NOT NULL",
            (ident,),
        ).fetchall()
        pids = [
            r["academate_paper_id"]
            for r in con.execute(
                "SELECT academate_paper_id FROM paper_links WHERE bound_identity=? "
                "AND (processing_stage NOT IN ('KNOWLEDGE_READY') OR bib_synced=0 OR map_ready=0)",
                (ident,),
            )
        ]
    finally:
        con.close()

    for op in pending_imports:
        try:
            _execute_import_operation(
                cfg=cfg,
                identity=ident,
                bare_id=op["arxiv_id"],
                ver_str=op["arxiv_version"] or "",
                target_lib=op["library_id"],
                source_str=op["source_str"],
                idem_key=op["idempotency_key"],
                budget_day=op["budget_date"],
                budget_reserved=bool(op["budget_reserved"]),
            )
            done += 1
        except Exception as ex:
            log.warning("Startup pending import resume failed for %s: %r", op["idempotency_key"], ex)

    for pid in pids:
        try:
            reconcile_paper_link(pid)
            done += 1
        except Exception as ex:
            log.warning("Startup reconcile failed for %s: %r", pid, ex)
    return done


def sse_loop(stop_event: threading.Event) -> None:
    """Background daemon consuming AcadeMate SSE events with exponential backoff."""
    backoff = 2.0
    while not stop_event.is_set():
        cfg = config.load()
        bcfg = cfg.get("bridge") or {}
        st = _load_session()
        if not bcfg.get("sse_enabled", True) or not bcfg.get("api_origin") or not st or st.get("reauth_required"):
            stop_event.wait(10.0)
            continue
        try:
            check_session_expiry_alert()
            outcome = consume_sse_once(stop_event)
            backoff = 2.0 if outcome in ("completed", "reset_410", "reset_event") else min(60.0, backoff * 2)
        except BridgeAuthError as ex:
            log.warning("Bridge auth paused SSE consumer: %s", ex.code)
            stop_event.wait(60.0)
        except Exception as ex:
            log.warning("Bridge SSE error (retry in %.0fs): %r", backoff, ex)
            stop_event.wait(backoff)
            backoff = min(60.0, backoff * 2)


def links_for_arxiv_ids(arxiv_ids: list[str]) -> dict[str, dict]:
    """Return latest linked AcadeMate version status per bare arxiv_id for card badges."""
    if not arxiv_ids:
        return {}
    st = _load_session()
    ident = bound_identity(st)
    if not ident:
        return {}
    cfg = config.load()
    con = db.connect()
    try:
        q = ",".join("?" * len(arxiv_ids))
        rows = con.execute(
            f"SELECT * FROM paper_links WHERE bound_identity=? AND arxiv_id IN ({q}) "
            "ORDER BY updated_at DESC",
            [ident, *arxiv_ids],
        ).fetchall()
    finally:
        con.close()
    out: dict[str, dict] = {}
    for r in rows:
        aid = r["arxiv_id"]
        if aid in out and _version_num(out[aid]["arxiv_version"]) >= _version_num(r["arxiv_version"]):
            continue
        out[aid] = {
            "academate_paper_id": r["academate_paper_id"],
            "library_item_id": r["library_item_id"],
            "arxiv_version": r["arxiv_version"],
            "processing_stage": r["processing_stage"],
            "is_favorite": bool(r["is_favorite"]),
            "progress": r["progress"],
            "progress_observed": bool(r["progress_observed"]),
            "user_ann_count": r["user_ann_count"],
            "user_qa_count": r["user_qa_count"],
            "map_ready": bool(r["map_ready"]),
            "prewarm_authorized": bool(r["prewarm_authorized"]),
            "reader_url": reader_url(r["academate_paper_id"], cfg),
            "app_reader_url": f"/read/{r['academate_paper_id']}",
        }
    return out


def annotation_migration_preview(source_paper_id: str, target_paper_id: str) -> dict:
    r = _api_request(
        "GET",
        f"/api/v2/papers/{source_paper_id}/annotation-migrations",
        params={"target_paper_id": target_paper_id},
    )
    if r.status_code != 200:
        raise BridgeError("MIGRATION_PREVIEW_FAILED", f"HTTP {r.status_code}: {r.text[:160]}", r.status_code)
    return r.json()


def annotation_migration_copy(source_paper_id: str, target_paper_id: str, source_annotation_ids: list[str]) -> dict:
    """POST /api/v2/papers/{source_paper_id}/annotation-migrations with Idempotency-Key (v2_annotation_migrations.py:389)."""
    idem = "paperloom:mig:" + hashlib.sha256(
        f"{source_paper_id}:{target_paper_id}:{','.join(sorted(source_annotation_ids))}".encode()
    ).hexdigest()[:24]
    r = _api_request(
        "POST",
        f"/api/v2/papers/{source_paper_id}/annotation-migrations",
        json_body={"target_paper_id": target_paper_id, "source_annotation_ids": source_annotation_ids},
        extra_headers={"Idempotency-Key": idem},
    )
    if r.status_code not in (200, 201):
        raise BridgeError("MIGRATION_COPY_FAILED", f"HTTP {r.status_code}: {r.text[:160]}", r.status_code)
    return r.json()
