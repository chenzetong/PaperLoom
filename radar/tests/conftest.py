"""Shared test fixtures: isolated PAPERLOOM_DATA, deterministic lightweight encoder, clean singletons."""
from __future__ import annotations

import hashlib
import re

import numpy as np
import pytest

from paperscroll import bridge, config, db, embed, jobs, notify, security


def _deterministic_encoder(texts: list[str], model_id: str) -> np.ndarray:
    """Fast bag-of-tokens hashed unit vectors with distinct dimension per model_id for tests."""
    dim = 48 if "48d" in model_id or "bge" in model_id else 32
    out = np.zeros((len(texts), dim), dtype=np.float32)
    for row_i, txt in enumerate(texts):
        toks = re.findall(r"[a-z0-9]+", (txt or "").lower())
        if not toks:
            out[row_i, 0] = 1.0
            continue
        for tok in toks:
            h = int(hashlib.sha256(f"{model_id}:{tok}".encode()).hexdigest(), 16)
            idx = h % dim
            sign = 1.0 if ((h >> 8) & 1) else -1.0
            out[row_i, idx] += sign
        norm = float(np.linalg.norm(out[row_i]))
        if norm > 1e-9:
            out[row_i] /= norm
        else:
            out[row_i, 0] = 1.0
    return out


@pytest.fixture()
def isolated_env(tmp_path, monkeypatch):
    data_root = tmp_path / "data"
    monkeypatch.setenv("PAPERLOOM_DATA", str(data_root))
    monkeypatch.delenv("AUTH_MODE", raising=False)
    monkeypatch.delenv("RADAR_HOST", raising=False)
    monkeypatch.delenv("RADAR_PASSWORD_HASH", raising=False)
    monkeypatch.delenv("TRUST_PROXY", raising=False)
    monkeypatch.delenv("ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("PAPERLOOM_MASTER_KEY", raising=False)
    for name in ("ACADEMATE_AUTO_USERNAME", "ACADEMATE_AUTO_PASSWORD", "ACADEMATE_API_ORIGIN",
                 "ACADEMATE_WEB_ORIGIN", "ACADEMATE_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TZ", "Asia/Shanghai")

    config.refresh_paths()
    security.reset_master_key_cache()
    embed.set_encoder_override(_deterministic_encoder)
    embed.reset_model_cache()
    bridge.set_transport_override(None)
    bridge.set_digest_callback(notify.enqueue_digest)
    notify.set_test_overrides()
    bridge._active_paper_hints.clear()
    bridge._unknown_ann_pending.clear()
    bridge._last_full_ann_sweep = 0.0
    bridge._identity_epoch = 0

    # Initialize default 32-d generation matching _deterministic_encoder
    db.init()
    with db.writer() as con:
        con.execute("UPDATE embedding_generations SET dim=32 WHERE status='active'")
    embed.INDEX.reload()

    yield data_root

    jobs.stop()
    security.release_process_lock()
    bridge.set_transport_override(None)
    notify.set_test_overrides()
    embed.set_encoder_override(None)
