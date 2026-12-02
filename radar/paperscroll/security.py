"""Security boundary: process lock, AES-GCM secrets, frozen auth policy, Host/CSRF checks, scoped tokens, HMAC nonces, log redaction."""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from . import config, db

log = logging.getLogger("paperscroll.security")

SESSION_COOKIE = "paperloom_session"
_DUMMY_HASH = (
    "scrypt$16384$8$1$cGFwZXJsb29wLWR1bW15LXNhbHQ=$"
    "3yR5m0pC7n8p9vV5F4mX2q1aS8dL6kH9jG2fB4cN7xM="
)
_LOCK_HANDLE = None
_LOCK_MUTEX = threading.Lock()
_MASTER_KEY_LOCK = threading.Lock()
_CACHED_MASTER_KEY: tuple[str, str, bytes] | None = None

_SECRET_PATTERNS = [
    (re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s,;\"']+"), r"\1<redacted>"),
    (re.compile(r"(?i)(cookie\s*[:=]\s*)[^\r\n]+"), r"\1<redacted>"),
    (re.compile(r"(?i)([?&](?:token|sig|api_key|key|password|refresh_token|access_token)=)[^&\s\"']+"), r"\1<redacted>"),
    (re.compile(r"(?i)(\"(?:password|refresh_token|access_token|api_key|bot_token|device_key)\"\s*:\s*\")[^\"]*(\")"), r"\1<redacted>\2"),
    (re.compile(r"\b(?:pl_tok_|ap_i2_|ap2[ar]_|sk-)[A-Za-z0-9_\-]{12,}\b"), "<redacted-token>"),
    (re.compile(r"\bbot\d{6,}:[A-Za-z0-9_\-]{20,}\b"), "bot<redacted>"),
    (re.compile(r"(?i)(https?://[^/\s\"']+(?:/open-apis/bot/v2/hook|/api/webhooks|/hook|/push)/)[^\s\"'?#]+"), r"\1<redacted>"),
]


class SecurityConfigError(RuntimeError):
    """Raised when server security configuration violates fail-closed startup invariants."""


@dataclass(frozen=True)
class SecurityPolicy:
    """Immutable listener-lifetime security settings frozen at startup."""

    mode: str
    host: str
    port: int
    trust_proxy: bool
    public_origin: str
    allowed_origins: frozenset[str]
    allowed_hosts: frozenset[str]
    password_hash: str
    session_ttl_seconds: int
    cookie_secure: str


# ------------------------------------------------------------------ log redaction

def redact_text(text: str) -> str:
    out = str(text)
    for rx, repl in _SECRET_PATTERNS:
        out = rx.sub(repl, out)
    return out


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        redacted = redact_text(msg)
        if redacted != msg:
            record.msg = redacted
            record.args = ()
        if record.exc_text:
            record.exc_text = redact_text(record.exc_text)
        return True


class RedactingFormatter(logging.Formatter):
    """Formatter that redacts both message text and formatted exception tracebacks."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record))


# ------------------------------------------------------------------ single-process advisory lock

def acquire_process_lock() -> bool:
    """Ensure only one Radar writer process owns DATA (auto-released by OS on crash).
    Returns True if this call acquired the lock, False if already held by this process.
    """
    global _LOCK_HANDLE
    with _LOCK_MUTEX:
        if _LOCK_HANDLE is not None:
            return False
        path = config.lock_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+", encoding="utf-8")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as ex:
            fh.close()
            raise RuntimeError(f"Another PaperLoom Radar process is already running (lock: {path})") from ex
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n")
        fh.flush()
        _LOCK_HANDLE = fh
        return True


def release_process_lock() -> None:
    global _LOCK_HANDLE
    with _LOCK_MUTEX:
        if _LOCK_HANDLE is None:
            return
        fh = _LOCK_HANDLE
        _LOCK_HANDLE = None
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            fh.close()


# ------------------------------------------------------------------ master key & AES-256-GCM

def reset_master_key_cache() -> None:
    global _CACHED_MASTER_KEY
    with _MASTER_KEY_LOCK:
        _CACHED_MASTER_KEY = None


def _read_existing_master_key(path) -> bytes:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    try:
        text = path.read_text(encoding="utf-8").strip()
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except Exception as ex:
        raise SecurityConfigError(f"Corrupted master key file {path}: {ex}") from ex
    if len(raw) != 32:
        raise SecurityConfigError(
            f"Invalid master key length in {path} ({len(raw)} bytes; expected 32). "
            "Refusing to overwrite existing key file."
        )
    return raw


def ensure_master_key() -> bytes:
    """Initialize or load the 32-byte master key atomically; never silently overwrite corrupted keys."""
    global _CACHED_MASTER_KEY
    env_key = os.environ.get("PAPERLOOM_MASTER_KEY", "").strip()
    path = config.master_key_path()
    cache_id = (env_key, str(path))

    with _MASTER_KEY_LOCK:
        if _CACHED_MASTER_KEY is not None and _CACHED_MASTER_KEY[:2] == cache_id:
            return _CACHED_MASTER_KEY[2]

        if env_key:
            raw: bytes | None = None
            try:
                decoded = base64.urlsafe_b64decode(env_key + "=" * (-len(env_key) % 4))
                if len(decoded) >= 32:
                    raw = decoded[:32]
            except Exception:
                raw = None
            if raw is None:
                raw = hashlib.sha256(env_key.encode("utf-8")).digest()
            _CACHED_MASTER_KEY = (*cache_id, raw)
            return raw

        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            raw = _read_existing_master_key(path)
            _CACHED_MASTER_KEY = (*cache_id, raw)
            return raw

        raw = secrets.token_bytes(32)
        encoded = base64.urlsafe_b64encode(raw).decode("ascii")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raw = _read_existing_master_key(path)
            _CACHED_MASTER_KEY = (*cache_id, raw)
            return raw
        try:
            os.write(fd, encoded.encode("ascii"))
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        _CACHED_MASTER_KEY = (*cache_id, raw)
        return raw


def _master_key() -> bytes:
    return ensure_master_key()


def _subkey(purpose: bytes) -> bytes:
    return hmac.new(_master_key(), b"paperloom:" + purpose, hashlib.sha256).digest()


def encrypt_secret(plaintext: str, *, aad: str = "") -> str:
    nonce = secrets.token_bytes(12)
    ct = AESGCM(_subkey(b"secrets")).encrypt(nonce, plaintext.encode("utf-8"), aad.encode("utf-8"))
    return "enc:v1:" + base64.urlsafe_b64encode(nonce + ct).decode("ascii")


def decrypt_secret(ciphertext: str, *, aad: str = "") -> str:
    if not ciphertext.startswith("enc:v1:"):
        raise ValueError("invalid secret envelope")
    raw = base64.urlsafe_b64decode(ciphertext[7:].encode("ascii"))
    if len(raw) < 28:
        raise ValueError("truncated secret envelope")
    pt = AESGCM(_subkey(b"secrets")).decrypt(raw[:12], raw[12:], aad.encode("utf-8"))
    return pt.decode("utf-8")


# ------------------------------------------------------------------ passwords & session cookies

def hash_password(password: str) -> str:
    if len(password) < 8:
        raise ValueError("password must be at least 8 characters")
    salt = secrets.token_bytes(16)
    n, r, p = 16384, 8, 1
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)
    return f"scrypt${n}${r}${p}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}"


def verify_password(password: str, stored_hash: str) -> bool:
    target = stored_hash or _DUMMY_HASH
    try:
        scheme, n_s, r_s, p_s, salt_b64, dk_b64 = target.split("$", 5)
        if scheme != "scrypt":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(dk_b64)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(expected),
        )
        ok = hmac.compare_digest(actual, expected)
        return ok and bool(stored_hash)
    except Exception:
        return False


def _session_generation() -> int:
    return int(db.kv_get("auth_session_gen") or "1")


def revoke_all_sessions() -> None:
    db.kv_set("auth_session_gen", str(_session_generation() + 1))


def issue_session_token(ttl_seconds: int = 604800) -> str:
    exp = int(time.time()) + max(300, int(ttl_seconds))
    payload = json.dumps({"exp": exp, "gen": _session_generation(), "sid": secrets.token_hex(8)}, separators=(",", ":"))
    b64 = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
    sig = hmac.new(_subkey(b"session"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_session_token(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    b64, sig = token.rsplit(".", 1)
    expected = hmac.new(_subkey(b"session"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False
    try:
        raw = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4))
        data = json.loads(raw)
        if int(data.get("exp", 0)) <= int(time.time()):
            return False
        if int(data.get("gen", -1)) != _session_generation():
            return False
        return True
    except Exception:
        return False


# ------------------------------------------------------------------ scoped read-only API tokens

VALID_TOKEN_SCOPES = frozenset({"feed:read", "digest:read"})


def _hash_api_token(raw: str) -> str:
    return hashlib.sha256(b"paperloom:api_token:" + raw.encode("utf-8")).hexdigest()


def create_api_token(label: str, scope: str) -> dict:
    if scope not in VALID_TOKEN_SCOPES:
        raise ValueError(f"unsupported token scope: {scope}")
    label = label.strip()[:80] or scope
    token_id = uuid.uuid4().hex[:16]
    raw = "pl_tok_" + secrets.token_urlsafe(32)
    created = db.now_iso()
    with db.writer() as con:
        con.execute(
            "INSERT INTO api_tokens(token_id, label, scope, token_hash, revoked_at, created_at) VALUES(?,?,?,?,NULL,?)",
            (token_id, label, scope, _hash_api_token(raw), created),
        )
    return {"token_id": token_id, "label": label, "scope": scope, "token": raw, "created_at": created}


def list_api_tokens() -> list[dict]:
    con = db.connect()
    try:
        rows = con.execute(
            "SELECT token_id, label, scope, revoked_at, created_at FROM api_tokens ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


def revoke_api_token(token_id: str) -> bool:
    with db.writer() as con:
        cur = con.execute(
            "UPDATE api_tokens SET revoked_at=? WHERE token_id=? AND revoked_at IS NULL",
            (db.now_iso(), token_id),
        )
        return cur.rowcount > 0


def verify_api_token(raw: str | None, required_scope: str) -> bool:
    if not raw or not raw.startswith("pl_tok_"):
        return False
    digest = _hash_api_token(raw)
    con = db.connect()
    try:
        row = con.execute(
            "SELECT scope, revoked_at FROM api_tokens WHERE token_hash=?", (digest,)
        ).fetchone()
        if not row or row["revoked_at"] is not None:
            return False
        return row["scope"] == required_scope
    finally:
        con.close()


# ------------------------------------------------------------------ single-use HMAC action capabilities

def sign_action_capability(
    *,
    bound_identity: str,
    op: str,
    arxiv_id: str,
    version: str = "",
    ttl_seconds: int = 72 * 3600,
) -> dict:
    exp = int(time.time()) + max(60, int(ttl_seconds))
    nonce = secrets.token_urlsafe(18)
    payload = {
        "bound_identity": bound_identity,
        "op": op,
        "arxiv_id": arxiv_id,
        "version": version,
        "exp": exp,
        "nonce": nonce,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sig = hmac.new(_subkey(b"action_cap"), canonical, hashlib.sha256).hexdigest()
    return {**payload, "sig": sig}


def verify_and_consume_action_capability(body: dict, expected_bound_identity: str, expected_op: str) -> tuple[bool, str]:
    """Verify HMAC signature, bound identity, expiry, and atomically consume single-use nonce."""
    try:
        sig = str(body.get("sig") or "")
        payload = {
            "bound_identity": str(body.get("bound_identity") or ""),
            "op": str(body.get("op") or ""),
            "arxiv_id": str(body.get("arxiv_id") or ""),
            "version": str(body.get("version") or ""),
            "exp": int(body.get("exp") or 0),
            "nonce": str(body.get("nonce") or ""),
        }
    except Exception:
        return False, "INVALID_PAYLOAD"

    if not payload["nonce"] or not payload["arxiv_id"] or not sig:
        return False, "MISSING_FIELDS"
    if payload["op"] != expected_op:
        return False, "OP_MISMATCH"
    if payload["bound_identity"] != expected_bound_identity:
        return False, "IDENTITY_MISMATCH"
    now_ts = int(time.time())
    if payload["exp"] <= now_ts:
        return False, "EXPIRED"

    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    expected_sig = hmac.new(_subkey(b"action_cap"), canonical, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return False, "INVALID_SIGNATURE"

    exp_iso = datetime.fromtimestamp(payload["exp"], tz=UTC).isoformat(timespec="seconds")
    now_iso = db.now_iso()
    with db.writer() as con:
        con.execute("DELETE FROM action_nonces WHERE expires_at < ?", (now_iso,))
        cur = con.execute(
            "INSERT OR IGNORE INTO action_nonces(nonce, expires_at, consumed_at) VALUES(?,?,?)",
            (payload["nonce"], exp_iso, now_iso),
        )
        if cur.rowcount != 1:
            return False, "NONCE_REPLAYED"
    return True, "OK"


# ------------------------------------------------------------------ startup invariants, Host validation & middleware

def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower().strip("[]")
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _parse_authority_host(authority: str) -> str | None:
    """Strictly parse Host / X-Forwarded-Host authority -> normalized lowercase hostname (or None if invalid)."""
    raw = (authority or "").strip()
    if not raw or any(ch in raw for ch in (" ", "\t", "\r", "\n", "/", "@", "\\", "?", "#")):
        return None
    try:
        p = urlsplit(f"http://{raw}")
        if not p.hostname or p.path or p.query or p.fragment or p.username or p.password:
            return None
        _ = p.port  # validate port syntax if present
        return p.hostname.lower()
    except Exception:
        return None


def validate_startup_security(cfg: dict) -> SecurityPolicy:
    """Validate fail-closed startup invariants and return an immutable SecurityPolicy."""
    acfg = cfg.get("auth") or {}
    mode = str(acfg.get("mode") or "").strip().lower()
    if mode not in {"trusted_loopback", "authenticated"}:
        raise SecurityConfigError(f"Unsupported AUTH_MODE: {mode!r}")

    host = str(cfg.get("host") or "127.0.0.1").strip()
    port = int(cfg.get("port") or 8765)
    trust_proxy = bool(cfg.get("trust_proxy"))
    public_origin = str(cfg.get("public_origin") or "").strip().rstrip("/")
    pw_hash = str(acfg.get("password_hash") or "").strip()

    if mode == "trusted_loopback":
        if not _is_loopback_host(host):
            raise SecurityConfigError(
                f"AUTH_MODE=trusted_loopback forbids binding non-loopback host '{host}'. "
                "Set AUTH_MODE=authenticated and configure RADAR_PASSWORD_HASH."
            )
        if trust_proxy:
            raise SecurityConfigError(
                "AUTH_MODE=trusted_loopback forbids TRUST_PROXY=true. "
                "Set AUTH_MODE=authenticated behind a reverse proxy."
            )
    else:
        if not pw_hash:
            raise SecurityConfigError(
                "AUTH_MODE=authenticated requires RADAR_PASSWORD_HASH (or auth.password_hash in config.json)."
            )

    explicit_origins: set[str] = set()
    allowed_hosts: set[str] = {"localhost", "127.0.0.1", "::1"}
    if public_origin:
        p = urlsplit(public_origin)
        if p.scheme in {"http", "https"} and p.netloc and p.hostname:
            explicit_origins.add(f"{p.scheme}://{p.netloc}")
            allowed_hosts.add(p.hostname.lower())
    for raw_orig in cfg.get("allowed_origins") or []:
        o = str(raw_orig or "").strip().rstrip("/")
        if not o or o == "*":
            continue
        p = urlsplit(o)
        if p.scheme in {"http", "https"} and p.netloc and p.hostname:
            explicit_origins.add(f"{p.scheme}://{p.netloc}")
            allowed_hosts.add(p.hostname.lower())

    if mode == "trusted_loopback":
        # Loopback-only host allowlist: reject foreign Host headers (DNS rebinding defense).
        loopback_hosts = {"localhost", "127.0.0.1", "::1"}
        if _is_loopback_host(host):
            loopback_hosts.add(host.strip("[]").lower())
        allowed_hosts = loopback_hosts
        # Pre-populate standard loopback origins for the configured port.
        for lh in ("127.0.0.1", "localhost", "[::1]"):
            explicit_origins.add(f"http://{lh}:{port}")
            explicit_origins.add(f"http://{lh}")
    else:
        if host and host not in {"0.0.0.0", "::", ""}:
            allowed_hosts.add(host.strip("[]").lower())

    return SecurityPolicy(
        mode=mode,
        host=host,
        port=port,
        trust_proxy=trust_proxy,
        public_origin=public_origin,
        allowed_origins=frozenset(explicit_origins),
        allowed_hosts=frozenset(allowed_hosts),
        password_hash=pw_hash,
        session_ttl_seconds=int(acfg.get("session_ttl_seconds", 604800)),
        cookie_secure=str(acfg.get("cookie_secure", "auto")).lower(),
    )


def _is_testclient_request(request: Request) -> bool:
    return bool(request.client and request.client.host == "testclient")


def _validate_request_authority(request: Request, policy: SecurityPolicy) -> tuple[bool, str]:
    """Validate Host / X-Forwarded-Host against policy. Returns (ok, normalized_origin)."""
    raw_host = request.headers.get("host") or ""
    if policy.trust_proxy and request.headers.get("x-forwarded-host"):
        raw_host = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
    hostname = _parse_authority_host(raw_host)
    if not hostname:
        return False, ""

    is_test = _is_testclient_request(request) and hostname == "testserver"
    if policy.mode == "trusted_loopback":
        if not (_is_loopback_host(hostname) or is_test):
            return False, ""
    else:
        # In authenticated mode, enforce allowed_hosts whenever non-wildcard host or explicit origins exist.
        if not (hostname in policy.allowed_hosts or _is_loopback_host(hostname) or is_test):
            # Allow direct LAN/IP access only when no explicit public_origin/allowed_origins were configured
            # AND listener is bound to wildcard 0.0.0.0/::.
            has_explicit_public = bool(policy.public_origin or policy.allowed_origins)
            if has_explicit_public or policy.host not in {"0.0.0.0", "::"}:
                return False, ""

    proto = request.headers.get("x-forwarded-proto") if policy.trust_proxy else None
    scheme = (proto or request.url.scheme or "http").split(",")[0].strip().lower()
    if scheme not in {"http", "https"}:
        return False, ""
    return True, f"{scheme}://{raw_host.strip()}"


def allowed_origins(request: Request, policy: SecurityPolicy, validated_origin: str) -> set[str]:
    origins = set(policy.allowed_origins)
    if validated_origin:
        origins.add(validated_origin)
    if _is_testclient_request(request):
        origins.add("http://testserver")
        origins.add("https://testserver")
    return origins


def _check_csrf(request: Request, allowed: set[str]) -> bool:
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return True
    sfs = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if sfs == "cross-site":
        return False
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if origin:
        return origin in allowed
    referer = (request.headers.get("referer") or "").strip()
    if referer:
        p = urlsplit(referer)
        ref_origin = f"{p.scheme}://{p.netloc}"
        return ref_origin in allowed
    return sfs in {"", "same-origin", "none"}


def _extract_bearer(request: Request) -> str | None:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


def get_app_security_policy(app) -> SecurityPolicy:
    pol = getattr(app.state, "security_policy", None)
    if isinstance(pol, SecurityPolicy):
        return pol
    pol = validate_startup_security(config.load())
    app.state.security_policy = pol
    return pol


class SecurityMiddleware(BaseHTTPMiddleware):
    """Enforces frozen security policy, Host validation, explicit CORS, session/scoped-token auth, and CSRF."""

    async def dispatch(self, request: Request, call_next):
        try:
            policy = get_app_security_policy(request.app)
        except Exception as ex:
            log.error("Security policy unavailable; failing closed: %r", ex)
            return JSONResponse({"error": "SECURITY_POLICY_UNAVAILABLE"}, status_code=500)

        if policy.mode not in {"trusted_loopback", "authenticated"}:
            return JSONResponse({"error": "INVALID_AUTH_MODE"}, status_code=500)

        host_ok, validated_origin = _validate_request_authority(request, policy)
        if not host_ok:
            return JSONResponse({"error": "HOST_NOT_ALLOWED"}, status_code=403)

        path = request.url.path
        method = request.method.upper()
        origin = (request.headers.get("origin") or "").strip().rstrip("/")
        allowed = allowed_origins(request, policy, validated_origin)

        # Preflight CORS handling with explicit origin allowlist (never '*').
        if method == "OPTIONS":
            if origin and origin not in allowed:
                return JSONResponse({"error": "CORS_ORIGIN_DENIED"}, status_code=403)
            headers = {
                "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, Authorization, Last-Event-ID",
                "Access-Control-Allow-Credentials": "true",
                "Vary": "Origin",
            }
            if origin:
                headers["Access-Control-Allow-Origin"] = origin
            return JSONResponse({}, status_code=204, headers=headers)

        if origin and origin not in allowed and path.startswith("/api/"):
            return JSONResponse({"error": "CORS_ORIGIN_DENIED"}, status_code=403)

        is_api = path.startswith("/api/")
        public_api = (
            (method == "POST" and path == "/api/auth/login")
            or (method == "GET" and path == "/api/auth/status")
            or (method == "POST" and path == "/api/actions/import")
        )

        if is_api and not public_api and policy.mode == "authenticated":
            has_session = verify_session_token(request.cookies.get(SESSION_COOKIE))
            bearer = _extract_bearer(request)
            query_tok = request.query_params.get("token")

            authorized = False
            used_cookie = False

            if has_session:
                authorized = True
                used_cookie = True
            elif method in {"GET", "HEAD"} and path == "/api/digest/feed.atom":
                authorized = verify_api_token(bearer or query_tok, "feed:read")
            elif method in {"GET", "HEAD"} and path in {"/api/digest/inbox", "/api/digest/events", "/api/briefing"}:
                authorized = verify_api_token(bearer or query_tok, "digest:read")

            if not authorized:
                return JSONResponse(
                    {"error": "AUTHENTICATION_REQUIRED"},
                    status_code=401,
                    headers={"Cache-Control": "no-store"},
                )
            if used_cookie and not _check_csrf(request, allowed):
                return JSONResponse({"error": "CSRF_ORIGIN_INVALID"}, status_code=403)
        elif (
            is_api
            and policy.mode == "trusted_loopback"
            and method not in {"GET", "HEAD", "OPTIONS"}
            and path != "/api/actions/import"
        ):
            if not _check_csrf(request, allowed):
                return JSONResponse({"error": "CSRF_ORIGIN_INVALID"}, status_code=403)

        resp = await call_next(request)
        if origin and origin in allowed:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Access-Control-Allow-Credentials"] = "true"
            resp.headers["Vary"] = "Origin"
        if is_api:
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp
