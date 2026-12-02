"""Single-origin engine setup and control plane over AcadeMate's public v2 API."""
from __future__ import annotations

import threading

import httpx
from pydantic import BaseModel, Field, SecretStr

from . import bridge, config, db, reader, security

_ai_lock = threading.Lock()


class LlmCredentialIn(BaseModel):
    provider: str
    api_key: SecretStr
    api_base: str
    model: str


class BootstrapIn(BaseModel):
    api_origin: str | None = None
    ca_bundle: str | None = None
    bootstrap_token: SecretStr
    username: str = "admin"
    display_name: str = "PaperLoom"
    password: SecretStr
    workspace_name: str = Field(default="PaperLoom", min_length=1, max_length=128)
    installation_mode: str = "personal"
    llm_credential: LlmCredentialIn | None = None
    sync_to_judge: bool = True


class AiIn(BaseModel):
    provider: str | None = None
    api_base: str | None = None
    model: str | None = None
    api_key: SecretStr | None = None
    sync_to_engine: bool = True
    sync_to_judge: bool = True
    automatic_translation_enabled: bool | None = None
    automatic_ai_repair_enabled: bool | None = None
    translation_system_prompt: str | None = Field(default=None, min_length=80, max_length=8000)
    judge_enabled: bool | None = None
    judge_api_base: str | None = None
    judge_model: str | None = None
    judge_api_key: SecretStr | None = None
    judge_manifesto: str | None = Field(default=None, max_length=4000)
    judge_max_candidates: int | None = Field(default=None, ge=1, le=50)
    judge_max_daily_calls: int | None = Field(default=None, ge=0, le=200)
    judge_allow_private_notes: bool | None = None
    judge_trusted_local_hosts: list[str] | None = None


class QuestionIn(BaseModel):
    text: str = Field(min_length=8, max_length=500)


class LibraryIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)


class RenameLibraryIn(LibraryIn):
    revision: int = Field(ge=1)


def _checked(response: httpx.Response) -> dict:
    if not response.is_success:
        # Setup/credential error bodies must never echo a submitted secret back to the browser.
        raise bridge.BridgeError("ENGINE_REQUEST_FAILED", f"Engine returned HTTP {response.status_code}",
                                 response.status_code if response.is_client_error or response.is_server_error else 502)
    return response.json() if response.content else {}


def request(method: str, path: str, **kwargs) -> dict:
    try:
        return _checked(bridge._api_request(method, path, **kwargs))
    except httpx.HTTPError as ex:
        raise bridge.BridgeError("ENGINE_UNREACHABLE", "Could not reach the reading engine", 502) from ex


def _judge_config() -> dict:
    judge = dict(config.load()["llm_judge"])
    judge["has_api_key"] = bool(judge.pop("api_key_enc", ""))
    judge.pop("api_key", None)
    return judge


def libraries() -> dict:
    bcfg = config.load()["bridge"]
    return {
        "items": bridge.list_libraries() if bridge.status()["bound"] else [],
        "default_library_id": bcfg["library_id"],
        "selected_library_ids": bcfg["selected_library_ids"],
    }


def overview() -> dict:
    connection = {**bridge.status(), "reachable": False, "setup": None}
    settings, credential, questions, libs = None, None, [], []
    if connection["bound"]:
        for path, key in (("/settings/status", "settings"), ("/credentials/default", "credential"),
                          ("/settings/paper-map-questions", "questions")):
            try:
                value = request("GET", "/api/v2" + path, timeout=5.0)
                connection["reachable"] = True
                if key == "settings":
                    settings = value
                elif key == "credential":
                    credential = value
                else:
                    questions = value.get("questions", [])
            except bridge.BridgeError:
                pass
        try:
            libs = bridge.list_libraries()
            connection["reachable"] = True
        except (bridge.BridgeError, httpx.HTTPError):
            pass
        # Refresh may have transitioned the persisted session to reauth_required.
        connection.update(bridge.status())
    elif connection["api_origin"]:
        try:
            bcfg = config.load()["bridge"]
            with bridge._make_client(connection["api_origin"], ca_bundle=bcfg["ca_bundle"],
                                     access_token=None, timeout=3.0) as cli:
                response = cli.get("/api/v2/setup/status")
                connection["reachable"] = True
                connection["setup"] = _checked(response)
        except (bridge.BridgeError, httpx.HTTPError, OSError):
            pass
    return {
        "connection": connection,
        "ai": {"judge": _judge_config(), "engine_settings": settings, "engine_credential": credential},
        "libraries": libs, "default_library_id": connection["library_id"],
        "selected_library_ids": connection["selected_library_ids"], "paper_map_questions": questions,
    }


def bootstrap(payload: BootstrapIn) -> dict:
    bcfg = config.load()["bridge"]
    origin = payload.api_origin if payload.api_origin is not None else bcfg["api_origin"]
    ca = payload.ca_bundle if payload.ca_bundle is not None else bcfg["ca_bundle"]
    body = payload.model_dump(exclude={"api_origin", "ca_bundle", "sync_to_judge", "llm_credential"})
    body["bootstrap_token"] = payload.bootstrap_token.get_secret_value()
    body["password"] = payload.password.get_secret_value()
    if payload.llm_credential:
        body["llm_credential"] = payload.llm_credential.model_dump()
        body["llm_credential"]["api_key"] = payload.llm_credential.api_key.get_secret_value()
    try:
        with bridge._make_client(origin, ca_bundle=ca, access_token=None, timeout=20.0) as cli:
            state = _checked(cli.get("/api/v2/setup/status"))
            modes = state.get("allowed_installation_modes") or []
            if not modes:
                raise bridge.BridgeError("SETUP_CLOSED", "Engine setup does not allow an installation mode", 409)
            body["installation_mode"] = payload.installation_mode if payload.installation_mode in modes else modes[0]
            body["expected_state_version"] = state["state_version"]
            _checked(cli.post("/api/v2/setup/owner", json=body))
        bridge.bind(username=payload.username, password=body["password"], api_origin=origin, ca_bundle=ca)
    except httpx.HTTPError as ex:
        raise bridge.BridgeError("ENGINE_UNREACHABLE", "Could not reach the reading engine", 502) from ex
    if payload.llm_credential and payload.sync_to_judge:
        return update_ai(AiIn(**payload.llm_credential.model_dump(), sync_to_engine=False))
    return overview()


def update_ai(payload: AiIn) -> dict:
    with _ai_lock:
        cfg = config.load()
        judge = cfg["llm_judge"]
        if payload.sync_to_judge:
            for key in ("api_base", "model", "api_key"):
                value = getattr(payload, "judge_" + key)
                if value is None:
                    value = getattr(payload, key)
                if value is None:
                    continue
                if key == "api_key":
                    if value.get_secret_value().strip():
                        judge["api_key_enc"] = security.encrypt_secret(value.get_secret_value().strip(), aad="llm_judge_key")
                else:
                    judge[key] = value.strip().rstrip("/") if key == "api_base" else value.strip()
            for field, key in (
                ("judge_enabled", "enabled"), ("judge_manifesto", "manifesto"),
                ("judge_max_candidates", "max_candidates"), ("judge_max_daily_calls", "max_daily_calls"),
                ("judge_allow_private_notes", "allow_private_notes_to_remote_llm"),
                ("judge_trusted_local_hosts", "trusted_local_hosts"),
            ):
                value = getattr(payload, field)
                if value is not None:
                    judge[key] = ([h.strip().lower() for h in value if h.strip()]
                                  if key == "trusted_local_hosts" else value)
        # Prepare encrypted local changes first, but commit only after all requested remote writes succeed.
        # The public v2 API has no multi-resource transaction; failures never commit a partial local config.
        if payload.sync_to_engine and bridge.status()["bound"]:
            if payload.api_key and payload.api_key.get_secret_value().strip() and payload.provider:
                request("PUT", "/api/v2/credentials/default", json_body={
                    "provider": payload.provider, "api_key": payload.api_key.get_secret_value(),
                    "api_base": payload.api_base, "model": payload.model,
                })
            for field, path, key in (
                ("automatic_translation_enabled", "automatic-translation", "enabled"),
                ("automatic_ai_repair_enabled", "automatic-ai-repair", "enabled"),
                ("translation_system_prompt", "translation-prompt", "system_prompt"),
            ):
                value = getattr(payload, field)
                if value is not None:
                    request("PUT", f"/api/v2/settings/{path}", json_body={key: value})
        if payload.sync_to_judge:
            # Reload unrelated config so a concurrent bridge refresh does not get overwritten.
            current = config.load()
            current["llm_judge"] = judge
            config.save(current)
    return overview()


def create_library(payload: LibraryIn) -> dict:
    return request("POST", "/api/v2/libraries", json_body={"name": payload.name})


def rename_library(library_id: str, payload: RenameLibraryIn) -> dict:
    lid = reader._validate_id(library_id, "library_id")
    return request("PATCH", f"/api/v2/libraries/{lid}", json_body={"name": payload.name},
                   extra_headers={"If-Match": f'"{payload.revision}"'})


def delete_library_item(library_id: str, item_id: str) -> None:
    lid = reader._validate_id(library_id, "library_id")
    iid = reader._validate_id(item_id, "item_id")
    # Match the real v2 removal contract: library-items + library_id + optimistic library revision.
    identity = bridge.bound_identity()
    lib = request("GET", f"/api/v2/libraries/{lid}")
    request("DELETE", f"/api/v2/library-items/{iid}", params={"library_id": lid},
            extra_headers={"If-Match": f'"{lib["revision"]}"'})
    # Wait for any in-flight sync snapshot before pruning, without holding sync locks during auth/HTTP.
    with bridge._sync_lock, bridge._reconcile_lock:
        with db.writer() as con:
            con.execute("DELETE FROM paper_link_libraries WHERE bound_identity=? AND library_item_id=? AND library_id=?",
                        (identity, iid, lid))
            remaining = con.execute(
                "SELECT 1 FROM paper_link_libraries WHERE bound_identity=? AND library_item_id=?", (identity, iid),
            ).fetchone()
            link = con.execute("SELECT * FROM paper_links WHERE bound_identity=? AND library_item_id=?", (identity, iid)).fetchone()
        if link and not remaining:
            bridge._purge_removed_item(identity, iid, link["academate_paper_id"], link["arxiv_id"])


def delete_question(question_key: str) -> dict:
    key = reader._validate_id(question_key, "question_key")
    return request("DELETE", f"/api/v2/settings/paper-map-questions/{key}")
