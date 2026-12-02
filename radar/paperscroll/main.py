"""HTTP API, SSE streams, static iOS/macOS PWA UI, and unified FastAPI lifespan."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import (
    arxiv,
    bridge,
    briefing,
    config,
    db,
    embed,
    engine,
    figures,
    jobs,
    notify,
    rank,
    reader,
    security,
)
from .embed import INDEX

log = logging.getLogger("paperscroll")
CAT_RE = re.compile(r"^[a-z\-]+(\.[A-Za-z\-]+)?$")


class LoginIn(BaseModel):
    password: str


class TokenCreateIn(BaseModel):
    label: str = Field(default="reader", max_length=80)
    scope: str = Field(default="feed:read")


class ConfigIn(BaseModel):
    categories: list[str] | None = None
    window_days: int | None = None
    s2_api_key: str | None = None
    openalex_api_key: str | None = None
    digest_time: str | None = None
    dnd_start: str | None = None
    dnd_end: str | None = None


class ProfileIn(BaseModel):
    topic: str = ""
    keywords: str = ""
    negative_keywords: str = ""
    prefs: dict = {}


class RebuildEmbedIn(BaseModel):
    model_id: str = Field(min_length=3, max_length=200)


class JudgeConfigIn(BaseModel):
    enabled: bool | None = None
    api_base: str | None = None
    model: str | None = None
    api_key: str | None = None
    manifesto: str | None = None
    max_candidates: int | None = None
    max_daily_calls: int | None = None
    allow_private_notes_to_remote_llm: bool | None = None
    trusted_local_hosts: list[str] | None = None


class SeedPapersIn(BaseModel):
    text: str = Field(min_length=1, max_length=200_000)
    mark: str = Field(default="both")  # both | like | save | none
    note: str = Field(default="", max_length=1000)


class FeedIn(BaseModel):
    n: int = 6
    pin: str | None = None


class BridgeBindIn(BaseModel):
    username: str | None = None
    password: str = Field(min_length=1)
    api_origin: str | None = None
    web_origin: str | None = None
    ca_bundle: str | None = None
    force_rebind: bool = False


class BridgeConfigIn(BaseModel):
    api_origin: str | None = None
    web_origin: str | None = None
    ca_bundle: str | None = None
    library_id: str | None = None
    selected_library_ids: list[str] | None = None
    auto_prewarm_translation: bool | None = None
    auto_prewarm_visual_map: bool | None = None
    max_prewarm_per_day: int | None = None
    version_watch_enabled: bool | None = None


class SendIn(BaseModel):
    version: int | str | None = None
    force: bool = False
    readd: bool = False
    library_id: str | None = None


class MigrationCopyIn(BaseModel):
    target_paper_id: str
    source_annotation_ids: list[str] = Field(min_length=1, max_length=200)


class EndpointIn(BaseModel):
    endpoint_id: str | None = None
    channel: str
    label: str = ""
    config: dict
    tiers: list[str] = ["S", "A", "SYSTEM"]
    enabled: bool = True


class EventIn(BaseModel):
    id: str
    kind: str
    dwell: float | None = None
    text: str | None = None


class ReaderImportIn(BaseModel):
    source: str = Field(min_length=1, max_length=500)
    force: bool = False


class ReaderUpgradeIn(BaseModel):
    version: str = Field(pattern=r"^v[1-9][0-9]*$")
    force: bool = False


class ReaderAnnotationCreateIn(BaseModel):
    block_id: str | None = None
    annotation_type: str = Field(default="ANNOTATION")
    target: str = Field(default="BLOCK")
    body: str = Field(default="", max_length=4000)
    is_highlighted: bool | None = None
    selector: dict | None = None
    target_translation_id: str | None = None
    initial_comment: str | None = Field(default=None, max_length=4000)
    initial_question: str | None = Field(default=None, max_length=4000)


class ReaderCommentIn(BaseModel):
    body: str = Field(min_length=1, max_length=4000)
    paper_id: str | None = None


class ReaderQuestionIn(BaseModel):
    body: str = Field(min_length=1, max_length=4000)
    paper_id: str | None = None


class ReaderFollowupIn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)


class ReaderPreferencesIn(BaseModel):
    is_favorite: bool | None = None
    is_pinned: bool | None = None


class ReaderStateIn(BaseModel):
    block_id: str | None = None
    progress: float = Field(ge=0.0, le=1.0)
    revision: int | None = None


def create_app(*, enable_background: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app_inst: FastAPI):
        cfg = config.load()
        policy = security.validate_startup_security(cfg)
        app_inst.state.security_policy = policy
        acquired_lock = False
        if enable_background:
            acquired_lock = security.acquire_process_lock()
        try:
            security.ensure_master_key()
            db.init()
            if enable_background:
                await asyncio.to_thread(bridge.maybe_auto_bind_from_env)
            jobs.start(enable_background=enable_background)
            yield
        finally:
            jobs.stop()
            if acquired_lock:
                security.release_process_lock()

    application = FastAPI(title="PaperLoom Radar", version="0.2.0", lifespan=lifespan)
    application.add_middleware(security.SecurityMiddleware)

    @application.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.startswith("/api/engine/"):
            # Missing/ill-typed fields can make Pydantic echo the whole body, including setup passwords and keys.
            return JSONResponse({"detail": [
                {k: e[k] for k in ("loc", "msg", "type")} for e in exc.errors()
            ]}, status_code=422)
        return await request_validation_exception_handler(request, exc)

    def web_version() -> str:
        m = max(
            (p.stat().st_mtime for p in config.WEB.rglob("*") if p.is_file() and "download" not in p.parts),
            default=0,
        )
        return str(int(m))

    @application.middleware("http")
    async def no_stale_ui(request: Request, call_next):
        resp = await call_next(request)
        path = request.url.path
        if (
            not path.startswith("/api/")
            and not path.startswith("/fonts/")
            and not path.startswith("/vendor/")
        ):
            resp.headers["Cache-Control"] = "no-cache"
        return resp

    # ------------------------------------------------------------------ auth & tokens

    @application.get("/api/auth/status")
    def auth_status(request: Request):
        policy = security.get_app_security_policy(request.app)
        authed = True if policy.mode == "trusted_loopback" else security.verify_session_token(
            request.cookies.get(security.SESSION_COOKIE)
        )
        return {"mode": policy.mode, "authenticated": authed}

    @application.post("/api/auth/login")
    def auth_login(payload: LoginIn, request: Request):
        policy = security.get_app_security_policy(request.app)
        if policy.mode != "authenticated":
            return {"authenticated": True, "mode": policy.mode}
        if not security.verify_password(payload.password, policy.password_hash):
            raise HTTPException(401, "INVALID_CREDENTIALS")
        ttl = policy.session_ttl_seconds
        tok = security.issue_session_token(ttl)
        cs = policy.cookie_secure
        is_https = (
            request.url.scheme == "https"
            or (policy.trust_proxy and (request.headers.get("x-forwarded-proto") or "").startswith("https"))
        )
        secure_flag = True if cs == "true" else (False if cs == "false" else is_https)
        resp = JSONResponse({"authenticated": True})
        resp.set_cookie(
            security.SESSION_COOKIE,
            tok,
            max_age=ttl,
            httponly=True,
            samesite="lax",
            secure=secure_flag,
            path="/",
        )
        return resp

    @application.post("/api/auth/logout")
    def auth_logout():
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(security.SESSION_COOKIE, path="/")
        return resp

    @application.get("/api/auth/tokens")
    def auth_list_tokens():
        return {"items": security.list_api_tokens()}

    @application.post("/api/auth/tokens", status_code=201)
    def auth_create_token(payload: TokenCreateIn):
        try:
            return security.create_api_token(payload.label, payload.scope)
        except ValueError as ex:
            raise HTTPException(400, str(ex)) from ex

    @application.delete("/api/auth/tokens/{token_id}", status_code=204)
    def auth_revoke_token(token_id: str):
        if not security.revoke_api_token(token_id):
            raise HTTPException(404, "TOKEN_NOT_FOUND")
        return Response(status_code=204)

    # ------------------------------------------------------------------ status / config

    @application.get("/api/status")
    def status():
        con = db.connect()
        try:
            total = con.execute("SELECT COUNT(*) c FROM papers").fetchone()["c"]
            newest = con.execute("SELECT MAX(published) m FROM papers").fetchone()["m"]
            enriched = con.execute("SELECT COUNT(*) c FROM papers WHERE s2_at IS NOT NULL").fetchone()["c"]
            oa = con.execute("SELECT COUNT(*) c FROM papers WHERE oa_at IS NOT NULL").fetchone()["c"]
        finally:
            con.close()
        cfg = config.load()
        gen = embed.active_generation()
        return {
            "papers": total,
            "indexed": len(INDEX.ids),
            "s2_enriched": enriched,
            "newest": newest,
            "arxiv_backend": "oai-pmh",
            "oai_watermarks": arxiv.oai_watermarks(),
            "job": jobs.STATUS,
            "categories": cfg["categories"],
            "window_days": cfg["window_days"],
            "sync_times": cfg["sync_times"],
            "digest_time": cfg.get("digest_time", "12:45"),
            "tz": cfg.get("tz", "Asia/Shanghai"),
            "has_s2_key": bool(cfg.get("s2_api_key")),
            "has_openalex_key": bool(cfg.get("openalex_api_key")),
            "oa_enriched": oa,
            "embed_generation": gen,
            "bridge": bridge.status(),
            "web_version": web_version(),
        }

    @application.put("/api/config")
    def put_config(c: ConfigIn):
        cfg = config.load()
        if c.categories is not None:
            cats = [x.strip() for x in c.categories if x.strip()]
            bad = [x for x in cats if not CAT_RE.match(x)]
            if bad or not cats:
                raise HTTPException(400, f"invalid categories: {bad}")
            cfg["categories"] = list(dict.fromkeys(cats))
        if c.window_days is not None:
            cfg["window_days"] = max(7, min(730, c.window_days))
        if c.s2_api_key is not None:
            cfg["s2_api_key"] = c.s2_api_key.strip()
        if c.openalex_api_key is not None:
            cfg["openalex_api_key"] = c.openalex_api_key.strip()
        try:
            if c.digest_time is not None:
                cfg["digest_time"] = config.validate_hhmm(c.digest_time)
            if c.dnd_start is not None:
                cfg["notify"]["dnd_start"] = config.validate_hhmm(c.dnd_start)
            if c.dnd_end is not None:
                cfg["notify"]["dnd_end"] = config.validate_hhmm(c.dnd_end)
        except ValueError as ex:
            raise HTTPException(400, str(ex)) from ex
        config.save(cfg)
        sync_fields_changed = any(
            x is not None for x in (c.categories, c.window_days, c.s2_api_key, c.openalex_api_key)
        )
        if enable_background and sync_fields_changed:
            jobs.trigger()
        return status()

    @application.post("/api/sync")
    def sync():
        return {"started": jobs.trigger()}

    # ------------------------------------------------------------------ profile + feed + taste

    @application.get("/api/profile")
    def get_profile():
        return rank.get_profile()

    @application.put("/api/profile")
    def put_profile(p: ProfileIn):
        return rank.set_profile(p.topic, p.keywords, p.prefs, p.negative_keywords)

    @application.post("/api/taste/rebuild-embeddings", status_code=202)
    def rebuild_embeddings(payload: RebuildEmbedIn):
        jobs.spawn_tracked(
            lambda: embed.rebuild_generation(payload.model_id.strip(), jobs.stop_event(), jobs.STATUS),
            "paperloom-embed-rebuild",
        )
        return {"started": True, "model_id": payload.model_id.strip()}

    @application.get("/api/taste/judge")
    def get_judge_config():
        j = dict(config.load().get("llm_judge") or {})
        j["has_api_key"] = bool(j.pop("api_key_enc", ""))
        return j

    @application.put("/api/taste/judge")
    def put_judge_config(payload: JudgeConfigIn):
        cfg = config.load()
        j = cfg["llm_judge"]
        if payload.enabled is not None:
            j["enabled"] = payload.enabled
        if payload.api_base is not None:
            j["api_base"] = payload.api_base.strip().rstrip("/")
        if payload.model is not None:
            j["model"] = payload.model.strip()
        if payload.api_key is not None and payload.api_key.strip():
            j["api_key_enc"] = security.encrypt_secret(payload.api_key.strip(), aad="llm_judge_key")
        if payload.manifesto is not None:
            j["manifesto"] = payload.manifesto.strip()[:4000]
        if payload.max_candidates is not None:
            j["max_candidates"] = max(1, min(50, payload.max_candidates))
        if payload.max_daily_calls is not None:
            j["max_daily_calls"] = max(0, min(200, payload.max_daily_calls))
        if payload.allow_private_notes_to_remote_llm is not None:
            j["allow_private_notes_to_remote_llm"] = payload.allow_private_notes_to_remote_llm
        if payload.trusted_local_hosts is not None:
            j["trusted_local_hosts"] = [h.strip().lower() for h in payload.trusted_local_hosts if h.strip()]
        config.save(cfg)
        return get_judge_config()

    @application.post("/api/taste/seed-papers")
    def seed_papers(payload: SeedPapersIn):
        mark = (payload.mark or "both").strip().lower()
        if mark not in {"both", "like", "save", "none"}:
            raise HTTPException(400, "INVALID_MARK_MODE")
        ids = arxiv.extract_arxiv_ids(payload.text, max_ids=100)
        if not ids:
            raise HTTPException(400, "NO_ARXIV_IDS_FOUND")
        try:
            newly_fetched = arxiv.hydrate_ids(ids, source="seed")
        except Exception as ex:
            raise HTTPException(502, f"ARXIV_FETCH_FAILED: {ex}") from ex

        con = db.connect()
        try:
            q = ",".join("?" * len(ids))
            present = {r["id"] for r in con.execute(f"SELECT id FROM papers WHERE id IN ({q})", ids)}
        finally:
            con.close()

        found_ids = [i for i in ids if i in present]
        missing_ids = [i for i in ids if i not in present]
        embedded = 0
        if found_ids:
            embedded = embed.embed_pending(None, None)
            if mark != "none":
                now = db.now_iso()
                like_v = 1 if mark in {"like", "both"} else 0
                save_v = 1 if mark in {"save", "both"} else 0
                note_v = payload.note.strip() or None
                with db.writer() as w:
                    for pid in found_ids:
                        w.execute(
                            "INSERT INTO interactions(id, liked, saved, hidden, comment, updated, liked_at, saved_at) "
                            "VALUES(?, ?, ?, 0, ?, ?, ?, ?) "
                            "ON CONFLICT(id) DO UPDATE SET "
                            "liked=MAX(interactions.liked, excluded.liked), "
                            "saved=MAX(interactions.saved, excluded.saved), "
                            "hidden=0, "
                            "comment=COALESCE(excluded.comment, interactions.comment), "
                            "updated=excluded.updated, "
                            "liked_at=CASE WHEN excluded.liked=1 THEN COALESCE(interactions.liked_at, excluded.liked_at) ELSE interactions.liked_at END, "
                            "saved_at=CASE WHEN excluded.saved=1 THEN COALESCE(interactions.saved_at, excluded.saved_at) ELSE interactions.saved_at END",
                            (pid, like_v, save_v, note_v, now, now if like_v else None, now if save_v else None),
                        )
            embed.INDEX.reload()
            embed.refresh_anchor_ref_stats()
        return {
            "requested": len(ids),
            "found_ids": found_ids,
            "missing_ids": missing_ids,
            "newly_fetched": newly_fetched,
            "embedded": embedded,
            "marked": mark,
        }

    @application.post("/api/feed")
    async def feed(f: FeedIn):
        cfg = config.load()
        ids, exp, why = rank.feed(max(1, min(20, f.n)), int(cfg["window_days"]), f.pin)
        task = asyncio.ensure_future(figures.ensure(ids))
        try:
            await asyncio.wait_for(asyncio.shield(task), 5)
        except TimeoutError:
            pass
        cards = rank.cards_for(ids)
        for c in cards:
            c["explore"] = c["id"] in exp
            c["why"] = why.get(c["id"], {})
        return {"cards": cards, "indexed": len(INDEX.ids), "job": jobs.STATUS}

    @application.post("/api/reset_seen")
    def reset_seen():
        with db.writer() as w:
            w.execute("DELETE FROM seen")
        return {"ok": True}

    @application.get("/api/paper/{pid:path}")
    async def paper(pid: str):
        await figures.ensure([pid])
        cards = rank.cards_for([pid])
        if not cards:
            raise HTTPException(404, "paper not in local database")
        return cards[0]

    @application.get("/api/img/{pid:path}")
    async def img(pid: str):
        await figures.ensure([pid])
        data = await figures.image_bytes(pid)
        if not data:
            raise HTTPException(404)
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=604800"})

    # ------------------------------------------------------------------ AcadeMate bridge

    @application.get("/api/bridge/status")
    def bridge_status():
        return bridge.status()

    @application.post("/api/bridge/bind")
    def bridge_bind(payload: BridgeBindIn):
        try:
            return bridge.bind(
                username=payload.username,
                password=payload.password,
                api_origin=payload.api_origin,
                web_origin=payload.web_origin,
                ca_bundle=payload.ca_bundle,
                force_rebind=payload.force_rebind,
            )
        except bridge.BridgeError as ex:
            raise HTTPException(ex.status_code, {"code": ex.code, "message": str(ex)}) from ex

    @application.post("/api/bridge/unbind")
    def bridge_unbind(clear_data: bool = False):
        return bridge.unbind(clear_data=clear_data)

    @application.get("/api/bridge/libraries")
    def bridge_libraries():
        try:
            return {"items": bridge.list_libraries()}
        except bridge.BridgeError as ex:
            raise HTTPException(ex.status_code, {"code": ex.code, "message": str(ex)}) from ex

    @application.put("/api/bridge/config")
    def bridge_put_config(payload: BridgeConfigIn):
        cfg = config.load()
        b = cfg["bridge"]
        if payload.api_origin is not None:
            new_orig = payload.api_origin.strip().rstrip("/")
            cur_orig = str(b.get("api_origin") or "").strip().rstrip("/")
            if bridge.bound_identity() and new_orig != cur_orig:
                raise HTTPException(
                    409,
                    {
                        "code": "REBIND_REQUIRED_FOR_ORIGIN_CHANGE",
                        "message": "Unbind or use /api/bridge/bind with force_rebind=true to change api_origin.",
                    },
                )
            b["api_origin"] = new_orig
        if payload.web_origin is not None:
            b["web_origin"] = payload.web_origin.strip().rstrip("/")
        if payload.ca_bundle is not None:
            b["ca_bundle"] = payload.ca_bundle.strip()
        if payload.library_id is not None:
            b["library_id"] = payload.library_id.strip()
        if payload.selected_library_ids is not None:
            b["selected_library_ids"] = [x.strip() for x in payload.selected_library_ids if x.strip()]
        if payload.auto_prewarm_translation is not None:
            b["auto_prewarm_translation"] = payload.auto_prewarm_translation
        if payload.auto_prewarm_visual_map is not None:
            b["auto_prewarm_visual_map"] = payload.auto_prewarm_visual_map
        if payload.max_prewarm_per_day is not None:
            b["max_prewarm_per_day"] = max(0, min(100, payload.max_prewarm_per_day))
        if payload.version_watch_enabled is not None:
            b["version_watch_enabled"] = payload.version_watch_enabled
        config.save(cfg)
        return bridge.status()

    @application.post("/api/bridge/send/{pid:path}")
    def bridge_send(pid: str, payload: SendIn | None = None):
        p = payload or SendIn()
        try:
            return bridge.send_to_academate(
                pid, version=p.version, force=p.force, readd=p.readd, library_id=p.library_id
            )
        except bridge.BridgeError as ex:
            raise HTTPException(ex.status_code, {"code": ex.code, "message": str(ex)}) from ex

    @application.post("/api/bridge/sync")
    def bridge_sync(full_reset: bool = False, check_versions: bool = False):
        try:
            res = bridge.run_reset_recovery() if full_reset else bridge.poll_changes_once()
            ver = bridge.check_version_updates() if check_versions else []
            return {"sync": res, "version_updates": ver}
        except bridge.BridgeError as ex:
            raise HTTPException(ex.status_code, {"code": ex.code, "message": str(ex)}) from ex

    @application.get("/api/bridge/migrations/{source_paper_id}")
    def bridge_migration_preview(source_paper_id: str, target_paper_id: str = Query(...)):
        try:
            return bridge.annotation_migration_preview(source_paper_id, target_paper_id)
        except bridge.BridgeError as ex:
            raise HTTPException(ex.status_code, {"code": ex.code, "message": str(ex)}) from ex

    @application.post("/api/bridge/migrations/{source_paper_id}/copy")
    def bridge_migration_copy(source_paper_id: str, payload: MigrationCopyIn):
        try:
            return bridge.annotation_migration_copy(
                source_paper_id, payload.target_paper_id, payload.source_annotation_ids
            )
        except bridge.BridgeError as ex:
            raise HTTPException(ex.status_code, {"code": ex.code, "message": str(ex)}) from ex

    # Signed single-use POST action callback (used by ntfy action buttons; non-cookie).
    @application.post("/api/actions/import")
    async def action_import(request: Request):
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "INVALID_JSON") from None
        ident = bridge.bound_identity()
        if not ident:
            raise HTTPException(409, "BRIDGE_NOT_BOUND")
        ok, reason = security.verify_and_consume_action_capability(body, ident, "import")
        if not ok:
            raise HTTPException(401 if reason in ("INVALID_SIGNATURE", "EXPIRED", "IDENTITY_MISMATCH") else 409, reason)
        try:
            return bridge.send_to_academate(body["arxiv_id"], version=body.get("version") or None)
        except bridge.BridgeError as ex:
            raise HTTPException(ex.status_code, {"code": ex.code, "message": str(ex)}) from ex

    # ------------------------------------------------------------------ Unified Deep Read BFF

    def _call_reader(fn, *args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except bridge.BridgeError as ex:
            raise HTTPException(ex.status_code, {"code": ex.code, "message": str(ex)}) from ex

    @application.get("/api/reader/desk")
    def reader_desk(limit: int = 80, q: str | None = None, library_id: str | None = None):
        return _call_reader(reader.reading_desk, limit=limit, q=q, library_id=library_id)

    @application.post("/api/reader/import")
    def reader_import(payload: ReaderImportIn):
        return _call_reader(reader.import_and_open, payload.source, force=payload.force)

    @application.get("/api/reader/doc/{target:path}")
    async def reader_doc(target: str):
        doc = _call_reader(reader.get_document, target)
        if doc.get("mode") == "local_preview" and doc.get("local_card") and not doc["local_card"].get("fig"):
            try:
                await asyncio.wait_for(figures.ensure([doc["local_card"]["id"]]), 2.5)
                refreshed = rank.cards_for([doc["local_card"]["id"]])
                if refreshed:
                    doc["local_card"] = refreshed[0]
            except Exception:
                pass
        return doc

    @application.get("/api/reader/papers/{paper_id}/versions")
    def reader_versions(paper_id: str, check: bool = False):
        return _call_reader(reader.get_versions, paper_id, check=check)

    @application.post("/api/reader/papers/{paper_id}/upgrade")
    def reader_upgrade(paper_id: str, payload: ReaderUpgradeIn):
        return _call_reader(reader.upgrade, paper_id, version=payload.version, force=payload.force)

    @application.get("/api/reader/papers/{paper_id}/blocks")
    def reader_blocks(paper_id: str, after: str | None = None, limit: int = 100):
        return _call_reader(reader.get_blocks, paper_id, after=after, limit=limit)

    @application.get("/api/reader/papers/{paper_id}/progress")
    def reader_progress(paper_id: str):
        return _call_reader(reader.get_translation_progress, paper_id)

    @application.post("/api/reader/papers/{paper_id}/translations/remaining", status_code=202)
    def reader_translate_remaining(paper_id: str):
        return _call_reader(reader.translate_remaining, paper_id)

    @application.get("/api/reader/papers/{paper_id}/annotations")
    def reader_annotations(paper_id: str):
        return {"items": _call_reader(reader.get_annotations, paper_id)}

    @application.post("/api/reader/papers/{paper_id}/annotations", status_code=201)
    def reader_create_annotation(paper_id: str, payload: ReaderAnnotationCreateIn):
        return _call_reader(reader.create_annotation, paper_id, payload.model_dump())

    @application.post("/api/reader/annotations/{annotation_id}/comments", status_code=201)
    def reader_add_comment(annotation_id: str, payload: ReaderCommentIn):
        return _call_reader(reader.add_comment, annotation_id, payload.body, paper_id=payload.paper_id)

    @application.post("/api/reader/annotations/{annotation_id}/questions", status_code=202)
    def reader_add_question(annotation_id: str, payload: ReaderQuestionIn):
        return _call_reader(reader.add_question, annotation_id, payload.body, paper_id=payload.paper_id)

    @application.delete("/api/reader/annotations/{annotation_id}", status_code=204)
    def reader_delete_annotation(annotation_id: str, paper_id: str | None = None):
        _call_reader(reader.delete_annotation, annotation_id, paper_id=paper_id)
        return Response(status_code=204)

    @application.get("/api/reader/papers/{paper_id}/visual-map")
    def reader_visual_map(paper_id: str):
        return _call_reader(reader.get_visual_map, paper_id)

    @application.post("/api/reader/papers/{paper_id}/visual-map", status_code=202)
    def reader_generate_visual_map(paper_id: str):
        return _call_reader(reader.generate_visual_map, paper_id)

    @application.post("/api/reader/paper-map-questions/{question_id}/answer", status_code=202)
    def reader_answer_map_question(question_id: str):
        return _call_reader(reader.answer_map_question, question_id)

    @application.post("/api/reader/paper-map-nodes/{node_id}/follow-ups", status_code=202)
    def reader_followup_map_node(node_id: str, payload: ReaderFollowupIn):
        return _call_reader(reader.followup_map_node, node_id, payload.question)

    @application.get("/api/reader/papers/{paper_id}/bibliography")
    def reader_bibliography(paper_id: str):
        return _call_reader(reader.get_bibliography, paper_id)

    @application.patch("/api/reader/papers/{paper_id}/preferences")
    def reader_preferences(paper_id: str, payload: ReaderPreferencesIn):
        return _call_reader(
            reader.update_preferences,
            paper_id,
            is_favorite=payload.is_favorite,
            is_pinned=payload.is_pinned,
        )

    @application.put("/api/reader/papers/{paper_id}/reading-state")
    def reader_reading_state(paper_id: str, payload: ReaderStateIn):
        return _call_reader(
            reader.update_reading_state,
            paper_id,
            block_id=payload.block_id,
            progress=payload.progress,
            revision=payload.revision,
        )

    @application.get("/api/reader/papers/{paper_id}/blocks/{block_id}/render-assets/{asset_name}")
    def reader_render_asset(paper_id: str, block_id: str, asset_name: str):
        content, media_type, headers = _call_reader(reader.proxy_render_asset, paper_id, block_id, asset_name)
        return Response(content=content, media_type=media_type, headers=headers)

    @application.get("/api/reader/papers/{paper_id}/assets/{asset_path:path}")
    def reader_asset(paper_id: str, asset_path: str):
        content, media_type, headers = _call_reader(reader.proxy_asset, paper_id, asset_path)
        return Response(content=content, media_type=media_type, headers=headers)

    # ------------------------------------------------------------------ unified engine control plane

    @application.get("/api/engine/overview")
    def engine_overview():
        return _call_reader(engine.overview)

    @application.post("/api/engine/bootstrap")
    def engine_bootstrap(payload: engine.BootstrapIn):
        return _call_reader(engine.bootstrap, payload)

    @application.put("/api/engine/ai")
    def engine_ai(payload: engine.AiIn):
        return _call_reader(engine.update_ai, payload)

    @application.post("/api/engine/ai/test")
    def engine_ai_test(payload: engine.AiTestIn | None = None):
        return _call_reader(engine.test_ai, payload or engine.AiTestIn())

    @application.post("/api/engine/translation-prompt/reset")
    def engine_reset_prompt():
        return _call_reader(engine.request, "POST", "/api/v2/settings/translation-prompt/reset")

    @application.post("/api/engine/paper-map-questions", status_code=201)
    def engine_add_question(payload: engine.QuestionIn):
        return _call_reader(engine.request, "POST", "/api/v2/settings/paper-map-questions", json_body=payload.model_dump())

    @application.delete("/api/engine/paper-map-questions/{question_key}")
    def engine_delete_question(question_key: str):
        return _call_reader(engine.delete_question, question_key)

    @application.get("/api/engine/libraries")
    def engine_libraries():
        return _call_reader(engine.libraries)

    @application.post("/api/engine/libraries", status_code=201)
    def engine_create_library(payload: engine.LibraryIn, response: Response):
        data = _call_reader(engine.create_library, payload)
        response.headers["ETag"] = f'"{data["revision"]}"'
        return data

    @application.patch("/api/engine/libraries/{library_id}")
    def engine_rename_library(library_id: str, payload: engine.RenameLibraryIn, response: Response):
        data = _call_reader(engine.rename_library, library_id, payload)
        response.headers["ETag"] = f'"{data["revision"]}"'
        return data

    @application.delete("/api/engine/libraries/{library_id}/items/{item_id}", status_code=204)
    def engine_delete_library_item(library_id: str, item_id: str):
        _call_reader(engine.delete_library_item, library_id, item_id)
        return Response(status_code=204)

    # ------------------------------------------------------------------ digest & notifications

    @application.get("/api/briefing")
    def unified_briefing(request: Request, tier: str | None = None, unread_only: bool = False,
                         limit: int = 50, after_seq: int = 0):
        policy = security.get_app_security_policy(request.app)
        is_session = policy.mode == "trusted_loopback" or security.verify_session_token(
            request.cookies.get(security.SESSION_COOKIE)
        )
        return _call_reader(briefing.list_briefing, tier=tier, unread_only=unread_only, limit=limit,
                            after_seq=after_seq, include_private=is_session)

    @application.get("/api/notify/deliveries")
    def notify_deliveries(limit: int = 30):
        return briefing.recent_deliveries(limit)

    @application.get("/api/digest/inbox")
    def digest_inbox(
        request: Request,
        after_seq: int = 0,
        unread_only: bool = False,
        limit: int = 50,
    ):
        policy = security.get_app_security_policy(request.app)
        is_session = (policy.mode == "trusted_loopback") or security.verify_session_token(
            request.cookies.get(security.SESSION_COOKIE)
        )
        return notify.list_inbox(
            after_seq=after_seq, unread_only=unread_only, limit=limit, include_private=is_session
        )

    @application.post("/api/digest/{seq}/read")
    def digest_mark_read(seq: int):
        return {"updated": notify.mark_read(seq)}

    @application.post("/api/digest/read-all")
    def digest_mark_all_read():
        return {"updated": notify.mark_read(None)}

    @application.get("/api/digest/events")
    async def digest_events(request: Request, cursor: int = 0):
        last_id = request.headers.get("last-event-id")
        start_seq = int(last_id) if (last_id and last_id.isdigit()) else cursor
        policy = security.get_app_security_policy(request.app)
        is_session = (policy.mode == "trusted_loopback") or security.verify_session_token(
            request.cookies.get(security.SESSION_COOKIE)
        )
        return StreamingResponse(
            notify.sse_digest_stream(
                request, jobs.stop_event(), after_seq=start_seq, include_private=is_session
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @application.get("/api/digest/feed.atom")
    def digest_atom(request: Request, tier: str | None = None, limit: int = 30):
        cfg = config.load()
        base = cfg.get("public_origin") or f"{request.url.scheme}://{request.headers.get('host', '127.0.0.1:8765')}"
        tiers_set = {t.strip().upper() for t in tier.split(",") if t.strip()} if tier else None
        xml_body = notify.build_atom_feed(base, tiers=tiers_set, limit=max(1, min(100, limit)))
        return Response(xml_body.encode("utf-8"), media_type="application/atom+xml; charset=utf-8")

    @application.post("/api/digest/run-now")
    def digest_run_now():
        s_seqs = notify.evaluate_s_tier_matches()
        a_seqs = notify.generate_daily_digest()
        deliv = notify.process_pending_deliveries()
        return {"s_enqueued": s_seqs, "a_enqueued": a_seqs, "delivery": deliv}

    @application.get("/api/notify/vapid")
    def notify_vapid():
        return {"public_key": notify.vapid_public_key()}

    @application.get("/api/notify/endpoints")
    def notify_list_endpoints():
        return {"items": notify.list_endpoints()}

    @application.post("/api/notify/endpoints", status_code=201)
    def notify_upsert_endpoint(payload: EndpointIn):
        try:
            return notify.upsert_endpoint(
                channel=payload.channel,
                label=payload.label,
                endpoint_config=payload.config,
                tiers=payload.tiers,
                endpoint_id=payload.endpoint_id,
                enabled=payload.enabled,
            )
        except ValueError as ex:
            raise HTTPException(400, str(ex)) from ex

    @application.delete("/api/notify/endpoints/{endpoint_id}", status_code=204)
    def notify_delete_endpoint(endpoint_id: str):
        if not notify.delete_endpoint(endpoint_id):
            raise HTTPException(404, "ENDPOINT_NOT_FOUND")
        return Response(status_code=204)

    @application.post("/api/notify/test")
    def notify_test():
        seq = notify.enqueue_digest(
            dedup_key=f"SYSTEM:test:{datetime.now(UTC).isoformat()}",
            tier="SYSTEM",
            reason_kind="test",
            title="PaperLoom 推送通道测试",
            public_summary="如果你看到这条通知，说明 PaperLoom 推送链路已就绪（点击直达首页）。",
            action_url="/",
        )
        res = notify.process_pending_deliveries()
        return {"seq": seq, "delivery": res}

    # ------------------------------------------------------------------ events / library / export

    FLAGS = {
        "like": ("liked", 1), "unlike": ("liked", 0),
        "save": ("saved", 1), "unsave": ("saved", 0),
        "hide": ("hidden", 1), "unhide": ("hidden", 0),
    }

    @application.post("/api/event")
    def event(e: EventIn):
        now = datetime.now(UTC).isoformat(timespec="seconds")
        with db.writer() as w:
            w.execute(
                "INSERT INTO events(ts,id,kind,dwell,text) VALUES(?,?,?,?,?)",
                (now, e.id, e.kind, e.dwell, e.text),
            )
            if e.kind in FLAGS or e.kind == "comment":
                w.execute("INSERT OR IGNORE INTO interactions(id, updated) VALUES(?,?)", (e.id, now))
            if e.kind in FLAGS:
                col, val = FLAGS[e.kind]
                extra = {"liked": ", liked_at=?", "saved": ", saved_at=?"}.get(col, "")
                args = [val, now] + ([now] if extra else []) + [e.id]
                w.execute(f"UPDATE interactions SET {col}=?, updated=?{extra} WHERE id=?", args)
            elif e.kind == "comment":
                w.execute(
                    "UPDATE interactions SET comment=?, updated=? WHERE id=?",
                    ((e.text or "").strip() or None, now, e.id),
                )
        return {"ok": True}

    def _library(kind: str) -> list[dict]:
        con = db.connect()
        try:
            if kind == "deep":
                ident = bridge.bound_identity() or ""
                ids = [
                    r["arxiv_id"]
                    for r in con.execute(
                        "SELECT DISTINCT arxiv_id FROM paper_links WHERE bound_identity=? ORDER BY updated_at DESC",
                        (ident,),
                    )
                ]
            else:
                cond = {
                    "like": "liked=1",
                    "save": "saved=1",
                    "note": "comment IS NOT NULL AND comment!=''",
                    "hidden": "hidden=1",
                }.get(kind, "liked=1 OR saved=1 OR (comment IS NOT NULL AND comment!='')")
                ids = [
                    r["id"]
                    for r in con.execute(f"SELECT id FROM interactions WHERE {cond} ORDER BY updated DESC")
                ]
        finally:
            con.close()
        return rank.cards_for(ids)

    @application.get("/api/library")
    def library(kind: str = "all"):
        return {"cards": _library(kind)}

    def _bibtex(c: dict) -> str:
        year = (c["published"] or "0000")[:4]
        last = (c["first_author"].split() or ["anon"])[-1]
        first_word = re.sub(r"[^A-Za-z]", "", (c["title"].split() or ["x"])[0]).lower()
        key = re.sub(r"[^A-Za-z0-9]", "", f"{last}{year}{first_word}")
        def esc(s: str | None) -> str:
            return (s or "").replace("{", "\\{").replace("}", "\\}")
        lines = [
            f"@misc{{{key},",
            f"  title = {{{esc(c['title'])}}},",
            f"  author = {{{' and '.join(c['authors'])}}},",
            f"  year = {{{year}}},",
            f"  eprint = {{{c['id']}}},",
            "  archivePrefix = {arXiv},",
            f"  primaryClass = {{{c['primary']}}},",
            f"  url = {{{c['arxiv_url']}}},",
        ]
        if c.get("doi"):
            lines.append(f"  doi = {{{c['doi']}}},")
        if c.get("venue"):
            lines.append(f"  note = {{{esc(c['venue'])}}},")
        return "\n".join(lines) + "\n}\n"

    @application.get("/api/export")
    def export(kind: str = "all", fmt: str = "bibtex"):
        cards = _library(kind)
        stamp = datetime.now().strftime("%Y%m%d")
        if fmt == "json":
            body, mt, ext = json.dumps(cards, ensure_ascii=False, indent=2), "application/json", "json"
        elif fmt == "csv":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["arxiv_id", "title", "authors", "published", "venue", "citations", "liked", "saved", "note", "url"])
            for c in cards:
                w.writerow([
                    c["id"], c["title"], "; ".join(c["authors"]), c["published"], c["venue"],
                    c["citations"], int(c["liked"]), int(c["saved"]), c["note"], c["arxiv_url"],
                ])
            body, mt, ext = "\ufeff" + buf.getvalue(), "text/csv", "csv"
        elif fmt == "md":
            parts = [f"# PaperLoom 导出 {stamp}\n"]
            for c in cards:
                flags = " ".join(x for x, y in (("❤", c["liked"]), ("★", c["saved"])) if y)
                parts.append(
                    f"## {c['title']} {flags}\n\n- arXiv: [{c['id']}]({c['arxiv_url']}) · {c['published']}"
                    + (f" · {c['venue']}" if c["venue"] else "")
                    + f"\n- Authors: {', '.join(c['authors'][:8])}{' et al.' if c['n_authors'] > 8 else ''}\n"
                    + (f"- 笔记: {c['note']}\n" if c["note"] else "")
                    + f"\n> {c['tldr']}\n\n{c['abstract']}\n"
                )
            body, mt, ext = "\n".join(parts), "text/markdown", "md"
        else:
            body, mt, ext = "\n".join(_bibtex(c) for c in cards), "application/x-bibtex", "bib"
        return Response(
            body.encode("utf-8"),
            media_type=f"{mt}; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="paperloom-{kind}-{stamp}.{ext}"'},
        )

    # ------------------------------------------------------------------ web UI (iOS/macOS PWA)

    @application.get("/p/{pid:path}")
    def share(pid: str):
        return RedirectResponse(f"/?p={pid}")

    @application.get("/sw.js")
    def service_worker():
        return FileResponse(
            config.WEB / "sw.js",
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
        )

    def _serve_spa():
        return FileResponse(config.WEB / "index.html", headers={"Cache-Control": "no-cache"})

    @application.get("/")
    def index():
        return _serve_spa()

    @application.get("/read")
    @application.get("/read/{target:path}")
    @application.get("/library")
    @application.get("/briefing")
    @application.get("/settings")
    def spa_routes(target: str | None = None):
        return _serve_spa()

    application.mount("/", StaticFiles(directory=config.WEB), name="web")

    @application.exception_handler(Exception)
    async def err(_req, ex):
        log.exception("unhandled")
        return JSONResponse({"error": repr(ex)}, status_code=500)

    return application


app = create_app(enable_background=True)
