"""Paths, editable config (data/config.json), and environment overrides."""
from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"

EMBED_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DEFAULT_GEN_ID = "minilm-l12-v2:384:v1"
DEFAULT_EMBED_DIM = 384
DEFAULT_CATEGORIES = ["cs.AI", "cs.LG", "cs.CV", "cs.CL", "cs.RO", "cs.IR", "cs.SD", "eess.AS", "eess.IV"]

DEFAULTS: dict = {
    "categories": list(DEFAULT_CATEGORIES),
    "window_days": 90,
    "s2_api_key": "",
    "openalex_api_key": "",
    "sync_times": ["12:35", "23:30"],
    "digest_time": "12:45",
    "version_check_time": "09:15",
    "tz": "Asia/Shanghai",
    "host": "127.0.0.1",
    "port": 8765,
    "public_origin": "",
    "allowed_origins": [],
    "trust_proxy": False,
    "embed_model": EMBED_MODEL,
    "auth": {
        "mode": "trusted_loopback",  # trusted_loopback | authenticated
        "password_hash": "",
        "session_ttl_seconds": 604800,  # 7 days
        "cookie_secure": "auto",  # auto | true | false
    },
    "bridge": {
        "api_origin": "",
        "web_origin": "",
        "ca_bundle": "",
        "library_id": "lib_default",
        "selected_library_ids": ["lib_default"],
        "auto_prewarm_translation": True,
        "auto_prewarm_visual_map": True,
        "max_prewarm_per_day": 10,
        "sse_enabled": False,
        "version_watch_enabled": True,
        "version_watch_concurrency": 2,
    },
    "reader": {
        "default_library_id": "lib_default",
        "automatic_translation_enabled": True,
        "auto_prewarm_translation": True,
        "auto_prewarm_visual_map": True,
        "max_prewarm_per_day": 10,
        "version_watch_enabled": True,
        "translation_system_prompt": "",
    },
    "taste": {
        "enable_abandoned_import_penalty": False,
        "micro_z_threshold": 2.0,
        "qa_urgent_z": 3.5,
        "qa_urgent_cos": 0.72,
        "max_per_anchor_cluster": 2,
        "max_micro_only_per_batch": 2,
        "negative_keywords": "",
    },
    "notify": {
        "dnd_start": "23:00",
        "dnd_end": "08:00",
        "daily_top_k": 5,
        "redact_private_notes": True,
        "vapid_subject": "mailto:paperloom@localhost",
    },
    "llm_judge": {
        "enabled": False,
        "provider": "openai_compatible",
        "api_base": "",
        "model": "",
        "api_key_enc": "",
        "max_candidates": 25,
        "max_input_tokens": 1200,
        "max_output_tokens": 300,
        "max_concurrency": 2,
        "timeout_seconds": 20,
        "max_retries": 1,
        "max_daily_calls": 30,
        "allow_private_notes_to_remote_llm": False,
        "trusted_local_hosts": [],
        "manifesto": "",
    },
}

_lock = threading.Lock()


class ConfigError(RuntimeError):
    """Raised when config.json exists but cannot be read or parsed."""


def validate_hhmm(value: str) -> str:
    """Validate strict 24-hour HH:MM (00:00..23:59)."""
    raw = (value or "").strip()
    parts = raw.split(":")
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()) or len(parts[0]) != 2 or len(parts[1]) != 2:
        raise ValueError(f"Invalid HH:MM time: {value!r}")
    hh, mm = int(parts[0]), int(parts[1])
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"Out-of-range HH:MM time: {value!r}")
    return f"{hh:02d}:{mm:02d}"


def data_dir() -> Path:
    raw = os.environ.get("PAPERLOOM_DATA") or os.environ.get("PAPERSCROLL_DATA")
    return Path(raw) if raw else (ROOT / "data")


def db_path() -> Path:
    return data_dir() / "paperscroll.db"


def fig_dir() -> Path:
    return data_dir() / "figs"


def reader_assets_dir() -> Path:
    return data_dir() / "reader_assets"


def model_dir() -> Path:
    return data_dir() / "models"


def log_path() -> Path:
    return data_dir() / "paperscroll.log"


def config_path() -> Path:
    return data_dir() / "config.json"


def master_key_path() -> Path:
    return data_dir() / ".master.key"


def lock_path() -> Path:
    return data_dir() / ".radar.lock"


# Legacy module-level aliases kept updated when accessed via helpers; prefer functions above for tests.
DATA = data_dir()
DB_PATH = db_path()
FIG_DIR = fig_dir()
MODEL_DIR = model_dir()
LOG_PATH = log_path()
CONFIG_PATH = config_path()


def refresh_paths() -> None:
    """Recompute module-level path aliases (used after changing PAPERLOOM_DATA in tests)."""
    global DATA, DB_PATH, FIG_DIR, MODEL_DIR, LOG_PATH, CONFIG_PATH
    DATA = data_dir()
    DB_PATH = db_path()
    FIG_DIR = fig_dir()
    MODEL_DIR = model_dir()
    LOG_PATH = log_path()
    CONFIG_PATH = config_path()


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _bool_env(name: str) -> bool | None:
    val = os.environ.get(name)
    if val is None or val == "":
        return None
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _apply_env(cfg: dict) -> dict:
    if os.environ.get("RADAR_HOST"):
        cfg["host"] = os.environ["RADAR_HOST"].strip()
    if os.environ.get("RADAR_PORT"):
        cfg["port"] = int(os.environ["RADAR_PORT"])
    if os.environ.get("RADAR_PUBLIC_ORIGIN"):
        cfg["public_origin"] = os.environ["RADAR_PUBLIC_ORIGIN"].strip().rstrip("/")
    if os.environ.get("ALLOWED_ORIGINS"):
        cfg["allowed_origins"] = [
            x.strip().rstrip("/") for x in os.environ["ALLOWED_ORIGINS"].split(",") if x.strip()
        ]
    tp = _bool_env("TRUST_PROXY")
    if tp is not None:
        cfg["trust_proxy"] = tp
    if os.environ.get("TZ"):
        cfg["tz"] = os.environ["TZ"].strip()
    if os.environ.get("EMBED_MODEL"):
        cfg["embed_model"] = os.environ["EMBED_MODEL"].strip()
    if os.environ.get("AUTH_MODE"):
        cfg["auth"]["mode"] = os.environ["AUTH_MODE"].strip().lower()
    if os.environ.get("RADAR_PASSWORD_HASH"):
        cfg["auth"]["password_hash"] = os.environ["RADAR_PASSWORD_HASH"].strip()
    if os.environ.get("ACADEMATE_API_ORIGIN"):
        cfg["bridge"]["api_origin"] = os.environ["ACADEMATE_API_ORIGIN"].strip().rstrip("/")
    if os.environ.get("ACADEMATE_WEB_ORIGIN"):
        cfg["bridge"]["web_origin"] = os.environ["ACADEMATE_WEB_ORIGIN"].strip().rstrip("/")
    if os.environ.get("ACADEMATE_CA_BUNDLE"):
        cfg["bridge"]["ca_bundle"] = os.environ["ACADEMATE_CA_BUNDLE"].strip()
    return cfg


def tzinfo(cfg: dict | None = None) -> ZoneInfo:
    name = (cfg or load()).get("tz") or "UTC"
    try:
        return ZoneInfo(name)
    except Exception:
        return ZoneInfo("UTC")


def load() -> dict:
    d = data_dir()
    d.mkdir(parents=True, exist_ok=True)
    cp = config_path()
    cfg = copy.deepcopy(DEFAULTS)
    if cp.exists():
        try:
            parsed = json.loads(cp.read_text(encoding="utf-8"))
        except Exception as ex:
            raise ConfigError(f"Failed to read/parse {cp}: {ex}") from ex
        if not isinstance(parsed, dict):
            raise ConfigError(f"Invalid config root in {cp}: expected JSON object")
        cfg = _deep_merge(cfg, parsed)
    else:
        save(cfg)
    return _apply_env(cfg)


def save(cfg: dict) -> None:
    with _lock:
        d = data_dir()
        d.mkdir(parents=True, exist_ok=True)
        cp = config_path()
        tmp = cp.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(cp)
