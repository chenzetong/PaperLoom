"""Authoritative in-process mock of AcadeMate Paper Server v2 HTTP/SSE endpoints for pytest.

Mirrors exact upstream contracts from `academate-paper-server/`:
- `v2_auth.py:383`: rejects Authorization / Cookie headers on anonymous login/refresh routes
- `client_sessions.py:85,499`: `ap2a_`/`ap2r_` tokens; replaying consumed refresh token revokes session family
- `v2_libraries.py:516,536`: import returns FETCH_METADATA/FETCH_SOURCE jobs; library-items checks ?library_id=
- `annotations.py:711`: GET /annotations emits UPDATE changes at same revision (anti-loop test)
- `v2_sync.py:541`: unwritten reading-state returns progress=0, revision=0, updated_at=None
- `papers.py:1369,1675`: bibliography uses `persons` with `role`; translations/remaining returns real counters
- `v2_annotation_migrations.py:389`: POST /api/v2/papers/{source}/annotation-migrations with Idempotency-Key
"""
from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs

import httpx


class MockAcadeMateServer:
    def __init__(
        self,
        *,
        server_id: str = "srv-001",
        user_id: str = "user-001",
        workspace_id: str = "ws-001",
        password: str = "academate-pass",
    ):
        self.server_id = server_id
        self.user_id = user_id
        self.workspace_id = workspace_id
        self.password = password

        self.sessions: dict[str, dict] = {}
        self.access_tokens: dict[str, str] = {}
        self.refresh_tokens: dict[str, dict] = {}

        self.libraries: dict[str, dict] = {
            "lib-default": self._library("lib-default", "Default", True),
        }
        self.papers: dict[str, dict] = {}
        self.items: dict[str, dict] = {}
        self.lib_entries: dict[str, list[str]] = {"lib-default": []}
        self.annotations: dict[str, list[dict]] = {}
        self.reading_states: dict[str, dict] = {}
        self.bibliographies: dict[str, list[dict]] = {}
        self.maps: dict[str, dict] = {}
        self.outlines: dict[str, list[dict]] = {}
        self.blocks: dict[str, list[dict]] = {}
        self.translation_progress: dict[str, dict] = {}
        self.assets: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.render_assets: dict[tuple[str, str, str], tuple[bytes, str]] = {}
        self.jobs: dict[str, dict] = {}
        self.import_receipts: dict[tuple[str, str], dict] = {}
        self.latest_arxiv_versions: dict[str, str] = {}
        self.changes: list[dict] = []
        self.retained_after: int = 0

        self.automatic_translation_enabled: bool = False
        self.automatic_ai_repair_enabled: bool = True
        self.default_translation_prompt = "Translate this research paper faithfully, preserving its technical terminology and mathematical notation."
        self.translation_system_prompt = self.default_translation_prompt
        self.paper_map_questions: list[dict] = []
        self.credential: dict | None = None
        self.owner_required = False
        self.setup_state_version = 0
        self.allowed_installation_modes = ["SINGLE_USER"]
        self.installation_mode: str | None = None
        self.bootstrap_token = "bootstrap-test-proof"
        self.translation_configured: bool = True
        self.map_configured: bool = True
        self.fail_next_refresh_network: bool = False
        self.fail_next_import_network: bool = False
        self.fail_next_annotations_status: int | None = None
        self.on_library_items_hook = None
        self.sse_script: list[str] | None = None
        self.calls: list[tuple[str, str]] = []
        self.detailed_calls: list[dict] = []

    def _iso(self, dt: datetime | None = None) -> str:
        return (dt or datetime.now(UTC)).isoformat().replace("+00:00", "Z")

    def _library(self, lib_id: str, name: str, is_default: bool) -> dict:
        return {"id": lib_id, "name": name, "is_default": is_default, "workspace_id": self.workspace_id,
                "revision": 1, "permissions": {"read": True, "import": True, "manage": True, "remove": True}}

    def add_library(self, lib_id: str, name: str = "Extra", is_default: bool = False) -> None:
        self.libraries[lib_id] = self._library(lib_id, name, is_default)
        self.lib_entries.setdefault(lib_id, [])

    def _write_credential(self, body: dict) -> dict:
        self.credential = {
            "id": "credential-default", "provider": body["provider"], "api_base": body.get("api_base"),
            "model": body.get("model"), "configured": True, "masked_suffix": body["api_key"][-4:],
            "requires_reentry": False, "updated_at": self._iso(),
        }
        return self.credential

    def _check_revision(self, req: httpx.Request, lib: dict) -> httpx.Response | None:
        value = req.headers.get("if-match")
        if value is None:
            return httpx.Response(428, json={"code": "IF_MATCH_REQUIRED"})
        if not value.startswith('"') or not value.endswith('"') or not value[1:-1].isdigit():
            return httpx.Response(422, json={"code": "IF_MATCH_INVALID"})
        if int(value[1:-1]) != lib["revision"]:
            return httpx.Response(409, json={"code": "REVISION_CONFLICT"})
        return None

    def append_change(self, rtype: str, rid: str, ctype: str = "update", revision: int | None = None) -> int:
        seq = len(self.changes) + 1
        ev = {
            "cursor": str(seq),
            "resource_type": rtype,
            "resource_id": rid,
            "change_type": ctype,
            "occurred_at": self._iso(),
            "revision": revision,
        }
        self.changes.append(ev)
        return seq

    def add_paper(
        self,
        arxiv_id: str,
        *,
        version: str = "v1",
        title: str | None = None,
        abstract: str = "Abstract text.",
        authors: list[str] | None = None,
        categories: list[str] | None = None,
        stage: str = "READING_READY",
        library_id: str = "lib-default",
        is_favorite: bool = False,
    ) -> tuple[str, str]:
        pid = f"p-{arxiv_id}-{version}"
        iid = f"li-{arxiv_id}-{version}"
        t = title if title is not None else f"Paper {arxiv_id}"
        self.papers[pid] = {
            "id": pid,
            "arxiv_id": arxiv_id,
            "arxiv_version": version,
            "title": t,
            "abstract": abstract,
            "authors": [{"name": a} for a in (authors or ["Alice Smith"])],
            "categories": categories if categories is not None else ["cs.AI"],
            "primary_category": (categories[0] if categories else "cs.AI"),
            "processing_stage": stage,
            "submitted_at": self._iso(),
        }
        self.items[iid] = {
            "id": iid,
            "library_id": library_id,
            "paper_id": pid,
            "arxiv_id": arxiv_id,
            "arxiv_version": version,
            "title": t,
            "processing_stage": stage,
            "reading_status": "UNREAD",
            "is_favorite": is_favorite,
            "updated_at": self._iso(),
        }
        self.lib_entries.setdefault(library_id, [])
        if iid not in self.lib_entries[library_id]:
            self.lib_entries[library_id].append(iid)
        return pid, iid

    def _issue_pair(self, sid: str) -> dict:
        now = datetime.now(UTC)
        at = "ap2a_" + secrets.token_urlsafe(32)
        rt = "ap2r_" + secrets.token_urlsafe(32)
        self.access_tokens[at] = sid
        self.refresh_tokens[rt] = {"session_id": sid, "consumed": False}
        return {
            "token_type": "bearer",
            "access_token": at,
            "expires_at": self._iso(now + timedelta(minutes=15)),
            "refresh_token": rt,
            "refresh_expires_at": self._iso(now + timedelta(days=7)),
            "session_id": sid,
            "server_id": self.server_id,
            "user_id": self.user_id,
            "active_workspace_id": self.workspace_id,
        }

    def _check_auth(self, req: httpx.Request) -> str | None:
        auth = req.headers.get("authorization") or ""
        if not auth.startswith("Bearer "):
            return None
        tok = auth[7:].strip()
        sid = self.access_tokens.get(tok)
        if not sid or self.sessions.get(sid, {}).get("revoked"):
            return None
        return sid

    def _item_in_library(self, iid: str, lib_id: str | None) -> str | None:
        if lib_id:
            return lib_id if iid in self.lib_entries.get(lib_id, []) else None
        for lid in sorted(self.lib_entries):
            if iid in self.lib_entries[lid]:
                return lid
        return None

    def handle(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        method = req.method.upper()
        qs = parse_qs(req.url.query.decode("utf-8")) if req.url.query else {}
        self.calls.append((method, path))
        self.detailed_calls.append(
            {
                "method": method,
                "path": path,
                "host": req.url.host,
                "port": req.url.port,
                "authorization": req.headers.get("authorization"),
                "if_match": req.headers.get("if-match"),
                "query": qs,
            }
        )

        # Mirror v2_auth.py:383: anonymous auth endpoints MUST reject Authorization and Cookie headers!
        if path in ("/api/v2/auth/sessions", "/api/v2/auth/refresh", "/api/v2/setup/status", "/api/v2/setup/owner"):
            if req.headers.get("authorization") is not None:
                return httpx.Response(401, json={"code": "UNEXPECTED_AUTHORIZATION"})
            if req.headers.get("cookie") is not None:
                return httpx.Response(401, json={"code": "INVALID_COOKIE_TRANSPORT"})

        if method == "GET" and path == "/api/v2/setup/status":
            return httpx.Response(200, json={
                "setup_state": "AWAITING_OWNER" if self.owner_required else "READY",
                "state_version": self.setup_state_version, "installation_mode": self.installation_mode,
                "allowed_installation_modes": self.allowed_installation_modes,
                "owner_required": self.owner_required, "mutations_open": self.owner_required,
                "external_toolchain": None,
            })

        if method == "POST" and path == "/api/v2/setup/owner":
            body = json.loads(req.content or b"{}")
            if body.get("bootstrap_token") != self.bootstrap_token:
                return httpx.Response(401, json={"detail": "The setup proof is invalid."})
            if not self.owner_required:
                return httpx.Response(423, json={"detail": "Setup is closed."})
            if body.get("expected_state_version") != self.setup_state_version:
                return httpx.Response(409, json={"detail": "Setup state version changed."})
            if body.get("installation_mode") not in self.allowed_installation_modes or not body.get("password"):
                return httpx.Response(422, json={"detail": "Invalid owner input."})
            self.password = body["password"]
            self.installation_mode = body["installation_mode"]
            self.owner_required = False
            self.setup_state_version += 1
            credential = body.get("llm_credential")
            metadata = self._write_credential(credential) if credential else None
            return httpx.Response(200, json={"setup_state": "VERIFYING_RUNTIME", "state_version": self.setup_state_version,
                                           "installation_mode": self.installation_mode, "replayed": False,
                                           "llm_credential": metadata})

        if method == "POST" and path == "/api/v2/auth/sessions":
            body = json.loads(req.content or b"{}")
            if not body.get("client_name") or not body.get("device_name"):
                return httpx.Response(422, json={"code": "VALIDATION_ERROR"})
            if body.get("password") != self.password:
                return httpx.Response(401, json={"code": "INVALID_LOGIN"})
            sid = "sess-" + secrets.token_hex(6)
            self.sessions[sid] = {
                "revoked": False,
                "family_expires_at": self._iso(datetime.now(UTC) + timedelta(days=30)),
            }
            return httpx.Response(200, json=self._issue_pair(sid))

        if method == "POST" and path == "/api/v2/auth/refresh":
            body = json.loads(req.content or b"{}")
            rt = body.get("refresh_token") or ""
            if self.fail_next_refresh_network:
                self.fail_next_refresh_network = False
                rec = self.refresh_tokens.get(rt)
                if rec:
                    rec["consumed"] = True
                raise httpx.ReadTimeout("simulated timeout after server-side token rotation")
            rec = self.refresh_tokens.get(rt)
            if not rec:
                return httpx.Response(401, json={"code": "INVALID_REFRESH_TOKEN"})
            sid = rec["session_id"]
            if rec["consumed"] or self.sessions[sid]["revoked"]:
                self.sessions[sid]["revoked"] = True
                return httpx.Response(401, json={"code": "REFRESH_REUSED_FAMILY_REVOKED"})
            rec["consumed"] = True
            return httpx.Response(200, json=self._issue_pair(sid))

        sid = self._check_auth(req)
        if sid is None:
            return httpx.Response(401, json={"code": "AUTHENTICATION_REQUIRED"})

        if method == "DELETE" and path == "/api/v2/auth/sessions/current":
            self.sessions[sid]["revoked"] = True
            return httpx.Response(204)

        if method == "GET" and path == "/api/v2/me/sessions":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": sid,
                            "client_kind": "native",
                            "client_name": "PaperLoom Radar",
                            "device_name": "test",
                            "created_at": self._iso(),
                            "last_seen_at": self._iso(),
                            "expires_at": self.sessions[sid]["family_expires_at"],
                            "revoked": False,
                            "current": True,
                        }
                    ],
                    "next_cursor": None,
                },
            )

        if method == "GET" and path == "/api/v2/settings/status":
            return httpx.Response(
                200,
                json={
                    "automatic_translation_enabled": self.automatic_translation_enabled,
                    "translation_configured": self.translation_configured,
                    "llm_configured": True,
                    "environment": "test", "storage_backend": "local",
                    "llm_provider": (self.credential or {}).get("provider"),
                    "llm_model": (self.credential or {}).get("model"),
                    "repair_render_reasoning_effort": "medium", "translation_target_language": "zh",
                    "translation_max_attempts": 3, "qa_configured": True, "qa_max_attempts": 3,
                    "translation_system_prompt": self.translation_system_prompt,
                    "automatic_ai_repair_enabled": self.automatic_ai_repair_enabled,
                },
            )

        if path == "/api/v2/credentials/default":
            if method == "GET":
                return httpx.Response(200, json={"storage_mode": "protected", "credential": self.credential})
            if method == "PUT":
                body = json.loads(req.content or b"{}")
                if not body.get("provider") or not body.get("api_key"):
                    return httpx.Response(422, json={"detail": "Invalid credential."})
                return httpx.Response(200, json=self._write_credential(body))

        if method == "PUT" and path in ("/api/v2/settings/automatic-translation", "/api/v2/settings/automatic-ai-repair"):
            body = json.loads(req.content or b"{}")
            if not isinstance(body.get("enabled"), bool):
                return httpx.Response(422, json={"detail": "enabled is required"})
            field = "automatic_translation_enabled" if path.endswith("automatic-translation") else "automatic_ai_repair_enabled"
            setattr(self, field, body["enabled"])
            return httpx.Response(200, json={field: body["enabled"]})

        if method == "PUT" and path == "/api/v2/settings/translation-prompt":
            prompt = json.loads(req.content or b"{}").get("system_prompt") or ""
            if not 80 <= len(prompt.strip()) <= 8000:
                return httpx.Response(422, json={"detail": "Invalid translation prompt length."})
            self.translation_system_prompt = prompt.strip()
            return httpx.Response(200, json={"system_prompt": self.translation_system_prompt})

        if method == "POST" and path == "/api/v2/settings/translation-prompt/reset":
            self.translation_system_prompt = self.default_translation_prompt
            return httpx.Response(200, json={"system_prompt": self.translation_system_prompt})

        if path == "/api/v2/settings/paper-map-questions":
            if method == "POST":
                text = json.loads(req.content or b"{}").get("text") or ""
                if not 8 <= len(text.strip()) <= 500:
                    return httpx.Response(422, json={"detail": "Invalid question length."})
                self.paper_map_questions.append({"key": "user_" + secrets.token_hex(6), "text": text.strip(),
                                                 "dimension": "custom", "paper_types": [], "user_defined": True})
            return httpx.Response(201 if method == "POST" else 200, json={"questions": self.paper_map_questions})

        if method == "DELETE" and path.startswith("/api/v2/settings/paper-map-questions/"):
            key = path.rsplit("/", 1)[-1]
            if not any(q["key"] == key for q in self.paper_map_questions):
                return httpx.Response(404, json={"detail": "Question not found."})
            self.paper_map_questions = [q for q in self.paper_map_questions if q["key"] != key]
            return httpx.Response(200, json={"questions": self.paper_map_questions})

        if method == "GET" and path == "/api/v2/libraries":
            return httpx.Response(200, json={"items": list(self.libraries.values()), "next_cursor": None})

        if method == "POST" and path == "/api/v2/libraries":
            name = str(json.loads(req.content or b"{}").get("name") or "").strip()
            if not 1 <= len(name) <= 200:
                return httpx.Response(422, json={"code": "LIBRARY_NAME_REQUIRED"})
            lid = "lib-" + secrets.token_hex(6)
            self.add_library(lid, name)
            return httpx.Response(201, json=self.libraries[lid], headers={"ETag": '"1"'})

        if path.startswith("/api/v2/libraries/") and len(path.split("/")) == 5:
            lib = self.libraries.get(path.split("/")[4])
            if not lib:
                return httpx.Response(404, json={"code": "LIBRARY_NOT_FOUND"})
            if method == "PATCH":
                error = self._check_revision(req, lib)
                if error is not None:
                    return error
                name = str(json.loads(req.content or b"{}").get("name") or "").strip()
                if not 1 <= len(name) <= 200:
                    return httpx.Response(422, json={"code": "LIBRARY_NAME_REQUIRED"})
                lib.update(name=name, revision=lib["revision"] + 1)
            if method in {"GET", "PATCH"}:
                return httpx.Response(200, json=lib, headers={"ETag": f'"{lib["revision"]}"'})

        if method == "DELETE" and path.startswith("/api/v2/library-items/"):
            iid = path.split("/")[4]
            lid = (qs.get("library_id") or [None])[0]
            if lid not in self.libraries or not self._item_in_library(iid, lid):
                return httpx.Response(404, json={"code": "LIBRARY_ITEM_NOT_FOUND"})
            lib = self.libraries[lid]
            error = self._check_revision(req, lib)
            if error is not None:
                return error
            self.lib_entries[lid].remove(iid)
            lib["revision"] += 1
            self.append_change("library_item", iid, "delete")
            return httpx.Response(204, headers={"ETag": f'"{lib["revision"]}"'})

        if method == "GET" and path.startswith("/api/v2/libraries/") and path.endswith("/items"):
            lib_id = path.split("/")[4]
            if lib_id not in self.libraries:
                return httpx.Response(404, json={"code": "LIBRARY_NOT_FOUND"})
            if self.on_library_items_hook is not None:
                hook = self.on_library_items_hook
                self.on_library_items_hook = None
                hook(lib_id)
            all_ids = [iid for iid in self.lib_entries.get(lib_id, []) if iid in self.items]
            offset = int((qs.get("cursor") or ["0"])[0])
            page_size = min(2, int((qs.get("limit") or ["50"])[0]))
            chunk = [{**self.items[i], "library_id": lib_id} for i in all_ids[offset : offset + page_size]]
            nxt = str(offset + page_size) if offset + page_size < len(all_ids) else None
            return httpx.Response(200, json={"items": chunk, "next_cursor": nxt})

        if method == "POST" and path.startswith("/api/v2/libraries/") and path.endswith("/imports"):
            lib_id = path.split("/")[4]
            if lib_id not in self.libraries:
                return httpx.Response(404, json={"code": "LIBRARY_NOT_FOUND"})
            idem = req.headers.get("idempotency-key")
            if not idem:
                return httpx.Response(428, json={"code": "IDEMPOTENCY_KEY_REQUIRED"})
            body = json.loads(req.content or b"{}")
            source = str(body.get("source") or "").strip()
            if not source or "invalid" in source:
                return httpx.Response(422, json={"code": "ARXIV_IDENTIFIER_INVALID"})
            if self.fail_next_import_network:
                self.fail_next_import_network = False
                raise httpx.ReadTimeout("simulated timeout during import")
            if (lib_id, idem) in self.import_receipts:
                # Mirror libraries.py:370: replaying an old receipt returns prior item WITHOUT restoring removed membership!
                prev = self.import_receipts[(lib_id, idem)]
                return httpx.Response(202, json={"item": prev, "created": False, "job_ids": []})
            if "v" in source and source.split("v")[-1].isdigit():
                bare, vnum = source.rsplit("v", 1)
                ver = f"v{vnum}"
            else:
                bare, ver = source, "v1"
            pid = f"p-{bare}-{ver}"
            iid = f"li-{bare}-{ver}"
            created = iid not in self.items
            if created:
                # Mirror libraries.py:382: initial import starts with placeholder title & empty abstract
                self.add_paper(bare, version=ver, title=f"arXiv:{bare}", abstract="", stage="FETCHING", library_id=lib_id)
            else:
                if iid not in self.lib_entries.setdefault(lib_id, []):
                    self.lib_entries[lib_id].append(iid)
            jid1 = f"job-meta-{secrets.token_hex(4)}"
            jid2 = f"job-src-{secrets.token_hex(4)}"
            self.jobs[jid1] = {"id": jid1, "paper_id": pid, "type": "FETCH_METADATA", "status": "QUEUED"}
            self.jobs[jid2] = {"id": jid2, "paper_id": pid, "type": "FETCH_SOURCE", "status": "QUEUED"}
            item_resp = {**self.items[iid], "library_id": lib_id}
            self.import_receipts[(lib_id, idem)] = item_resp
            return httpx.Response(202, json={"item": item_resp, "created": created, "job_ids": [jid1, jid2]})

        if method == "GET" and path.startswith("/api/v2/libraries/") and path.endswith("/arxiv-versions"):
            parts = path.split("/")
            lib_id, item_id = parts[4], parts[6]
            if item_id not in self.items or not self._item_in_library(item_id, lib_id):
                return httpx.Response(404, json={"code": "LIBRARY_ITEM_NOT_FOUND"})
            item = self.items[item_id]
            aid = item["arxiv_id"]
            editions = [{**it, "library_id": lib_id} for it in self.items.values()
                        if it["arxiv_id"] == aid and self._item_in_library(it["id"], lib_id)]
            editions.sort(key=lambda it: -int(it["arxiv_version"].lstrip("v")))
            latest = max(self.latest_arxiv_versions.get(aid, "v0"), editions[0]["arxiv_version"],
                         key=lambda v: int(v.lstrip("v")))
            return httpx.Response(200, json={"latest_version": latest, "checked_at": self._iso(), "versions": editions})

        if method == "GET" and path.startswith("/api/v2/library-items/"):
            iid = path.split("/")[4]
            item = self.items.get(iid)
            if not item:
                return httpx.Response(404, json={"code": "LIBRARY_ITEM_NOT_FOUND"})
            req_lib = (qs.get("library_id") or [None])[0]
            vis_lib = self._item_in_library(iid, req_lib)
            if not vis_lib:
                return httpx.Response(404, json={"code": "LIBRARY_ITEM_NOT_FOUND"})
            return httpx.Response(200, json={**item, "library_id": vis_lib})

        if method == "GET" and path.startswith("/api/v2/me/library-items/") and path.endswith("/reading-state"):
            iid = path.split("/")[5]
            if iid not in self.items:
                return httpx.Response(404, json={"code": "LIBRARY_ITEM_NOT_FOUND"})
            rs = self.reading_states.get(iid) or {
                "library_item_id": iid,
                "block_id": None,
                "progress": 0.0,
                "revision": 0,
                "updated_at": None,
            }
            return httpx.Response(200, json=rs)

        if method == "PUT" and path.startswith("/api/v2/me/library-items/") and path.endswith("/reading-state"):
            iid = path.split("/")[5]
            body = json.loads(req.content or b"{}")
            cur = self.reading_states.get(iid) or {"revision": 0}
            if int(body.get("revision", -1)) != cur["revision"]:
                return httpx.Response(409, json={"code": "REVISION_CONFLICT"})
            nxt = {
                "library_item_id": iid,
                "block_id": body.get("block_id"),
                "progress": float(body["progress"]),
                "revision": cur["revision"] + 1,
                "updated_at": self._iso(),
            }
            self.reading_states[iid] = nxt
            self.append_change("reading_state", iid, "update", revision=nxt["revision"])
            return httpx.Response(200, json=nxt)

        if method == "GET" and path.startswith("/api/v2/jobs/"):
            jid = path.split("/")[4]
            j = self.jobs.get(jid)
            return httpx.Response(200, json=j) if j else httpx.Response(404, json={"code": "NOT_FOUND"})

        if method == "GET" and path.startswith("/api/v2/papers/"):
            parts = path.split("/")
            pid = parts[4]
            if pid not in self.papers:
                return httpx.Response(404, json={"code": "NOT_FOUND"})
            if len(parts) == 5:
                return httpx.Response(200, json=self.papers[pid])
            sub = parts[5]
            if sub == "annotations":
                if self.fail_next_annotations_status is not None:
                    code = self.fail_next_annotations_status
                    self.fail_next_annotations_status = None
                    return httpx.Response(code, json={"code": "TEMP_ERROR"})
                anns = self.annotations.get(pid, [])
                for a in anns:
                    self.append_change("annotation", a["id"], "update", revision=a["revision"])
                return httpx.Response(200, json=anns)
            if sub == "bibliography":
                return httpx.Response(200, json={"entries": self.bibliographies.get(pid, [])})
            if sub == "visual-map":
                return httpx.Response(200, json={"configured": self.map_configured, "paper_map": self.maps.get(pid)})
            if sub == "annotation-migrations":
                return httpx.Response(200, json={"candidates": [], "sections": []})
            if sub == "outline":
                return httpx.Response(200, json=self.outlines.get(pid, []))
            if sub == "progress":
                prog = self.translation_progress.get(
                    pid,
                    {"configured": True, "eligible": 2, "missing": 0, "pending": 0, "running": 0, "succeeded": 2, "failed": 0},
                )
                return httpx.Response(200, json=prog)
            if sub == "blocks" and len(parts) == 6:
                all_b = self.blocks.get(pid, [])
                after = (qs.get("after") or [None])[0]
                limit = int((qs.get("limit") or ["100"])[0])
                start = 0
                if after:
                    for i, blk in enumerate(all_b):
                        if blk.get("ordinal_path") == after or blk.get("id") == after:
                            start = i + 1
                            break
                chunk = all_b[start : start + limit]
                nxt = chunk[-1].get("ordinal_path", chunk[-1]["id"]) if (start + limit < len(all_b) and chunk) else None
                return httpx.Response(200, json={"items": chunk, "next_cursor": nxt})
            if sub == "assets" and len(parts) >= 7:
                rel = "/".join(parts[6:])
                hit = self.assets.get((pid, rel))
                if not hit:
                    return httpx.Response(404, json={"code": "ASSET_NOT_FOUND"})
                return httpx.Response(200, content=hit[0], headers={"Content-Type": hit[1]})
            if sub == "blocks" and len(parts) == 9 and parts[7] == "render-assets":
                bid, name = parts[6], parts[8]
                hit = self.render_assets.get((pid, bid, name))
                if not hit:
                    return httpx.Response(404, json={"code": "RENDER_ASSET_NOT_FOUND"})
                return httpx.Response(200, content=hit[0], headers={"Content-Type": hit[1]})

        if method == "PATCH" and path.startswith("/api/v2/papers/") and path.endswith("/preferences"):
            pid = path.split("/")[4]
            if pid not in self.papers:
                return httpx.Response(404, json={"code": "NOT_FOUND"})
            body = json.loads(req.content or b"{}")
            if "is_favorite" in body:
                self.papers[pid]["is_favorite"] = bool(body["is_favorite"])
                for it in self.items.values():
                    if it["paper_id"] == pid:
                        it["is_favorite"] = bool(body["is_favorite"])
            if "is_pinned" in body:
                self.papers[pid]["is_pinned"] = bool(body["is_pinned"])
            return httpx.Response(200, json=self.papers[pid])

        if method == "POST" and path == "/api/v2/annotations":
            body = json.loads(req.content or b"{}")
            pid = body.get("paper_id") or ""
            if pid not in self.papers:
                return httpx.Response(404, json={"code": "PAPER_NOT_FOUND"})
            aid = "ann-" + secrets.token_hex(6)
            now = self._iso()
            comments = []
            if body.get("initial_comment"):
                comments.append(
                    {
                        "id": "cmt-" + secrets.token_hex(4),
                        "annotation_id": aid,
                        "body": body["initial_comment"],
                        "revision": 1,
                        "created_at": now,
                        "updated_at": now,
                    }
                )
            ann = {
                "id": aid,
                "paper_id": pid,
                "block_id": body.get("block_id"),
                "parent_annotation_id": None,
                "anchor_annotation_id": None,
                "annotation_type": body.get("annotation_type", "ANNOTATION"),
                "target": body.get("target", "BLOCK"),
                "body": body.get("body", ""),
                "is_highlighted": bool(body.get("is_highlighted")),
                "creator_type": "USER",
                "selector": body.get("selector"),
                "revision": 1,
                "qa_status": "COMPLETED" if body.get("annotation_type") == "AI_QUESTION" else None,
                "created_at": now,
                "updated_at": now,
                "comments": comments,
            }
            self.annotations.setdefault(pid, []).append(ann)
            question = None
            if body.get("initial_question"):
                qid = "annq-" + secrets.token_hex(5)
                question = {
                    "id": qid,
                    "paper_id": pid,
                    "block_id": body.get("block_id"),
                    "parent_annotation_id": None,
                    "anchor_annotation_id": aid,
                    "annotation_type": "AI_QUESTION",
                    "target": body.get("target", "BLOCK"),
                    "body": body["initial_question"],
                    "is_highlighted": False,
                    "creator_type": "USER",
                    "selector": None,
                    "revision": 1,
                    "qa_status": "COMPLETED",
                    "created_at": now,
                    "updated_at": now,
                    "comments": [],
                }
                self.annotations[pid].append(question)
            return httpx.Response(201, json={"annotation": ann, "task_id": None, "question": question})

        if method == "POST" and path.startswith("/api/v2/annotations/") and path.endswith("/comments"):
            aid = path.split("/")[4]
            body = json.loads(req.content or b"{}")
            now = self._iso()
            for anns in self.annotations.values():
                for a in anns:
                    if a["id"] == aid:
                        cmt = {
                            "id": "cmt-" + secrets.token_hex(4),
                            "annotation_id": aid,
                            "body": body["body"],
                            "revision": 1,
                            "created_at": now,
                            "updated_at": now,
                        }
                        a.setdefault("comments", []).append(cmt)
                        a["revision"] = int(a.get("revision") or 1) + 1
                        return httpx.Response(201, json=cmt)
            return httpx.Response(404, json={"code": "ANNOTATION_NOT_FOUND"})

        if method == "POST" and path.startswith("/api/v2/annotations/") and path.endswith("/questions"):
            aid = path.split("/")[4]
            body = json.loads(req.content or b"{}")
            now = self._iso()
            for pid, anns in self.annotations.items():
                for a in anns:
                    if a["id"] == aid:
                        q = {
                            "id": "annq-" + secrets.token_hex(5),
                            "paper_id": pid,
                            "block_id": a.get("block_id"),
                            "parent_annotation_id": None,
                            "anchor_annotation_id": aid,
                            "annotation_type": "AI_QUESTION",
                            "target": a.get("target", "BLOCK"),
                            "body": body["body"],
                            "is_highlighted": False,
                            "creator_type": "USER",
                            "selector": None,
                            "revision": 1,
                            "qa_status": "QUEUED",
                            "created_at": now,
                            "updated_at": now,
                            "comments": [],
                        }
                        anns.append(q)
                        return httpx.Response(202, json={"question": q, "task_id": "tqa-1"})
            return httpx.Response(404, json={"code": "ANNOTATION_NOT_FOUND"})

        if method == "DELETE" and path.startswith("/api/v2/annotations/"):
            aid = path.split("/")[4]
            for pid, anns in self.annotations.items():
                kept = [a for a in anns if a["id"] != aid]
                if len(kept) != len(anns):
                    self.annotations[pid] = kept
                    return httpx.Response(204)
            return httpx.Response(404, json={"code": "ANNOTATION_NOT_FOUND"})

        if method == "POST" and path.startswith("/api/v2/paper-map-questions/") and path.endswith("/answer"):
            qid = path.split("/")[4]
            return httpx.Response(202, json={"map_id": "map-1", "question_id": qid, "task_id": "tmq-1", "generation": 1, "status": "QUEUED"})

        if method == "POST" and path.startswith("/api/v2/paper-map-nodes/") and path.endswith("/follow-ups"):
            nid = path.split("/")[4]
            body = json.loads(req.content or b"{}")
            return httpx.Response(
                202,
                json={"map_id": "map-1", "question_id": f"fq-{nid}", "question": body.get("question"), "task_id": "tmf-1", "status": "QUEUED"},
            )

        if method == "POST" and path.startswith("/api/v2/papers/") and path.endswith("/annotation-migrations"):
            pid = path.split("/")[4]
            if pid not in self.papers:
                return httpx.Response(404, json={"code": "NOT_FOUND"})
            if not req.headers.get("idempotency-key"):
                return httpx.Response(428, json={"code": "IDEMPOTENCY_KEY_REQUIRED"})
            body = json.loads(req.content or b"{}")
            ids = body.get("source_annotation_ids") or []
            return httpx.Response(
                200,
                json={"copied": len(ids), "skipped": 0, "target_paper_id": body.get("target_paper_id")},
            )

        if method == "POST" and path.startswith("/api/v2/papers/") and path.endswith("/visual-map"):
            pid = path.split("/")[4]
            self.maps[pid] = {"id": f"map-{pid}", "status": "QUEUED"}
            return httpx.Response(202, json={"map_id": f"map-{pid}", "task_id": f"tmap-{pid}", "generation": 1, "status": "QUEUED"})

        if method == "POST" and path.startswith("/api/v2/papers/") and path.endswith("/translations/remaining"):
            # Mirror papers.py:1675 PaperRemainingTranslationResponse exact fields!
            return httpx.Response(
                202,
                json={
                    "eligible": 10,
                    "queued": 10,
                    "created": 10,
                    "retried": 0,
                    "cached": 0,
                    "preserved": 0,
                    "in_flight": 0,
                },
            )

        if method == "GET" and path == "/api/v2/changes":
            if (qs.get("reset") or ["false"])[0].lower() == "true":
                return httpx.Response(
                    200,
                    json={"items": [], "next_cursor": str(len(self.changes)), "has_more": False, "full_sync_required": True},
                )
            cur = int((qs.get("cursor") or ["0"])[0])
            if cur < self.retained_after:
                return httpx.Response(410, json={"code": "SYNC_CURSOR_EXPIRED"})
            limit = int((qs.get("limit") or ["50"])[0])
            slice_items = self.changes[cur : cur + limit]
            nxt = cur + len(slice_items)
            return httpx.Response(
                200,
                json={"items": slice_items, "next_cursor": str(nxt), "has_more": nxt < len(self.changes), "full_sync_required": False},
            )

        if method == "GET" and path == "/api/v2/events":
            if self.sse_script is not None:
                body = "".join(self.sse_script)
                self.sse_script = None
                return httpx.Response(200, content=body.encode("utf-8"), headers={"Content-Type": "text/event-stream"})
            cur = int((qs.get("cursor") or ["0"])[0])
            if cur < self.retained_after:
                return httpx.Response(410, json={"code": "SYNC_CURSOR_EXPIRED"})
            slice_items = self.changes[cur:]
            nxt = str(len(self.changes))
            payload = json.dumps({"items": slice_items, "next_cursor": nxt, "has_more": False, "full_sync_required": False})
            body = f"id: {nxt}\nevent: changes\ndata: {payload}\n\n"
            return httpx.Response(200, content=body.encode("utf-8"), headers={"Content-Type": "text/event-stream"})

        return httpx.Response(404, json={"code": "NOT_FOUND", "path": path})

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)
