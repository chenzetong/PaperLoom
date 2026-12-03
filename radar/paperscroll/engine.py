"""Unified PaperLoom Engine & AI Control Plane (100% native, zero external AcadeMate sidecar)."""
from __future__ import annotations

import threading
import uuid
from typing import Any

from pydantic import BaseModel, Field, SecretStr

from . import bridge, config, db, reader, reader_ai, security

_ai_lock = threading.Lock()
SUPPORTED_ENGINE_PROVIDERS = reader_ai.SUPPORTED_AI_PROVIDERS


class AiIn(BaseModel):
    provider: str | None = Field(default=None, max_length=64)
    api_base: str | None = Field(default=None, max_length=500)
    model: str | None = Field(default=None, max_length=160)
    api_key: SecretStr | None = None
    sync_to_engine: bool = True
    sync_to_judge: bool = True
    judge_enabled: bool | None = None
    judge_api_base: str | None = Field(default=None, max_length=500)
    judge_model: str | None = Field(default=None, max_length=160)
    judge_api_key: SecretStr | None = None
    judge_manifesto: str | None = Field(default=None, max_length=4000)
    judge_max_candidates: int | None = Field(default=None, ge=1, le=50)
    judge_max_daily_calls: int | None = Field(default=None, ge=0, le=200)
    judge_allow_private_notes: bool | None = None
    judge_trusted_local_hosts: list[str] | None = None
    automatic_translation_enabled: bool | None = None
    automatic_ai_repair_enabled: bool | None = None
    translation_system_prompt: str | None = Field(default=None, min_length=20, max_length=8000)


class AiTestIn(BaseModel):
    provider: str | None = Field(default=None, max_length=64)
    api_base: str | None = Field(default=None, max_length=500)
    model: str | None = Field(default=None, max_length=160)
    api_key: SecretStr | None = None


class QuestionIn(BaseModel):
    text: str = Field(..., min_length=8, max_length=500)
    dimension: str | None = Field(default="自定义", max_length=40)


class LibraryIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)


class RenameLibraryIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    revision: int = Field(default=1, ge=1)


def _validate_provider(raw: str | None) -> str:
    norm = reader_ai.normalize_provider(raw)
    if norm not in SUPPORTED_ENGINE_PROVIDERS:
        raise bridge.BridgeError(
            "UNSUPPORTED_ENGINE_PROVIDER",
            "PaperLoom 统一 AI 引擎支持 OpenAI 兼容网关（openai_compatible）、OpenAI（openai）、DeepSeek（deepseek）或智谱 GLM（glm）。",
            422,
        )
    return norm


def _judge_summary(cfg: dict[str, Any]) -> dict[str, Any]:
    j = dict(cfg.get("llm_judge") or {})
    enc = j.pop("api_key_enc", "")
    j["has_api_key"] = bool(enc)
    j["provider"] = reader_ai.normalize_provider(j.get("provider"))
    return j


def overview() -> dict[str, Any]:
    cfg = config.load()
    conn = bridge.status()
    rt = reader_ai.resolve_ai_runtime()
    rcfg = cfg.get("reader") or {}
    judge = _judge_summary(cfg)
    masked = rt["api_key"][-4:] if len(rt["api_key"]) >= 4 else ""

    engine_settings = {
        "llm_configured": rt["configured"],
        "llm_provider": rt["provider"] if rt["configured"] else None,
        "automatic_translation_enabled": bool(rcfg.get("automatic_translation_enabled", True)),
        "translation_system_prompt": reader_ai.effective_translation_prompt(cfg),
    }
    engine_credential = {
        "credential": {
            "configured": rt["configured"],
            "provider": rt["provider"],
            "api_base": rt["api_base"],
            "model": rt["model"],
            "masked_suffix": masked,
        }
    }
    return {
        "mode": "native",
        "connection": conn,
        "ai": {
            "judge": judge,
            "engine_settings": engine_settings,
            "engine_credential": engine_credential,
            "supported_providers": list(SUPPORTED_ENGINE_PROVIDERS),
            "engine_status_warning": None,
            "configured": rt["configured"],
        },
        "libraries": bridge.list_libraries(),
        "default_library_id": conn["library_id"],
        "selected_library_ids": conn["selected_library_ids"],
        "paper_map_questions": reader_ai.list_all_map_questions(),
    }


def update_ai(payload: AiIn) -> dict[str, Any]:
    norm_prov = _validate_provider(payload.provider) if payload.provider is not None else None
    with _ai_lock:
        cfg = config.load()
        judge = cfg["llm_judge"]
        rcfg = cfg["reader"]

        if norm_prov is not None:
            judge["provider"] = norm_prov
        for key in ("api_base", "model", "api_key"):
            val = getattr(payload, "judge_" + key)
            if val is None:
                val = getattr(payload, key)
            if val is None:
                continue
            if key == "api_key":
                secret = val.get_secret_value().strip()
                if secret:
                    judge["api_key_enc"] = security.encrypt_secret(secret, aad="llm_judge_key")
            elif key == "api_base":
                judge["api_base"] = val.strip().rstrip("/")
            else:
                judge["model"] = val.strip()

        for field, key in (
            ("judge_enabled", "enabled"),
            ("judge_manifesto", "manifesto"),
            ("judge_max_candidates", "max_candidates"),
            ("judge_max_daily_calls", "max_daily_calls"),
            ("judge_allow_private_notes", "allow_private_notes_to_remote_llm"),
            ("judge_trusted_local_hosts", "trusted_local_hosts"),
        ):
            val = getattr(payload, field)
            if val is not None:
                judge[key] = (
                    [h.strip().lower() for h in val if h.strip()]
                    if key == "trusted_local_hosts"
                    else val
                )

        if payload.automatic_translation_enabled is not None:
            rcfg["automatic_translation_enabled"] = bool(payload.automatic_translation_enabled)
        if payload.translation_system_prompt is not None:
            rcfg["translation_system_prompt"] = payload.translation_system_prompt.strip()

        cfg["llm_judge"] = judge
        cfg["reader"] = rcfg
        config.save(cfg)
    return overview()


def test_ai(payload: AiTestIn) -> dict[str, Any]:
    prov = _validate_provider(payload.provider) if payload.provider is not None else None
    key = payload.api_key.get_secret_value().strip() if payload.api_key else None
    try:
        return reader_ai.probe_ai(
            provider=prov,
            api_base=payload.api_base,
            model=payload.model,
            api_key=key,
        )
    except ValueError as ex:
        raise bridge.BridgeError("INVALID_AI_API_BASE", str(ex), 422) from ex


def reset_translation_prompt() -> dict[str, str]:
    with _ai_lock:
        cfg = config.load()
        cfg["reader"]["translation_system_prompt"] = ""
        config.save(cfg)
    return {"system_prompt": reader_ai.DEFAULT_TRANSLATION_PROMPT}


def add_question(payload: QuestionIn) -> dict[str, Any]:
    text = payload.text.strip()
    dim = (payload.dimension or "自定义").strip() or "自定义"
    qkey = f"usr_{uuid.uuid4().hex[:10]}"
    with db.writer() as con:
        con.execute(
            "INSERT INTO reader_custom_questions(question_key, dimension, text, created_at) VALUES(?, ?, ?, ?)",
            (qkey, dim, text, db.now_iso()),
        )
    return {"questions": reader_ai.list_all_map_questions()}


def delete_question(question_key: str) -> dict[str, Any]:
    key = reader._validate_id(question_key, "question_key")
    with db.writer() as con:
        con.execute("DELETE FROM reader_custom_questions WHERE question_key=?", (key,))
    return {"questions": reader_ai.list_all_map_questions()}


def libraries() -> dict[str, Any]:
    return {"items": bridge.list_libraries()}


def create_library(payload: LibraryIn) -> dict[str, Any]:
    name = payload.name.strip()
    if not name:
        raise bridge.BridgeError("INVALID_NAME", "文集名称不能为空", 400)
    lid = f"lib_{uuid.uuid4().hex[:10]}"
    now = db.now_iso()
    with db.writer() as con:
        con.execute(
            "INSERT INTO reader_libraries(library_id, name, is_default, revision, created_at, updated_at) "
            "VALUES(?, ?, 0, 1, ?, ?)",
            (lid, name, now, now),
        )
    return {"id": lid, "name": name, "is_default": False, "revision": 1, "item_count": 0}


def rename_library(library_id: str, payload: RenameLibraryIn) -> dict[str, Any]:
    lid = reader._validate_id(library_id, "library_id")
    name = payload.name.strip()
    if not name:
        raise bridge.BridgeError("INVALID_NAME", "文集名称不能为空", 400)
    now = db.now_iso()
    with db.writer() as con:
        row = con.execute("SELECT revision, is_default FROM reader_libraries WHERE library_id=?", (lid,)).fetchone()
        if not row:
            raise bridge.BridgeError("LIBRARY_NOT_FOUND", "文集不存在", 404)
        new_rev = int(row["revision"]) + 1
        con.execute(
            "UPDATE reader_libraries SET name=?, revision=?, updated_at=? WHERE library_id=?",
            (name, new_rev, now, lid),
        )
    return {"id": lid, "name": name, "is_default": bool(row["is_default"]), "revision": new_rev}


def delete_library_item(library_id: str, item_id: str) -> None:
    lid = reader._validate_id(library_id, "library_id")
    pid = reader._validate_id(item_id, "item_id")
    with db.writer() as con:
        con.execute("DELETE FROM reader_library_items WHERE library_id=? AND paper_id=?", (lid, pid))
        con.execute(
            "DELETE FROM paper_link_libraries WHERE bound_identity='native' AND library_id=? AND library_item_id=?",
            (lid, pid),
        )
        remaining = con.execute("SELECT 1 FROM reader_library_items WHERE paper_id=? LIMIT 1", (pid,)).fetchone()
    if not remaining:
        reader.delete_paper(pid)
