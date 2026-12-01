"""One-shot idempotent cold-start hydration: pull existing AcadeMate libraries, annotations, and bibliography into Radar.

Enforces the single-process writer boundary:
- Offline mode (default): acquires Radar's advisory process lock (refuses to run concurrently with a live Radar server).
- Live mode (`--api-url http://127.0.0.1:8765`): triggers `/api/bridge/sync?full_reset=true` through the running Radar server.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "radar"))

import httpx

from paperscroll import bridge, db, embed, security


def _run_via_api(api_url: str, password: str | None) -> dict:
    base = api_url.rstrip("/")
    with httpx.Client(base_url=base, timeout=300.0) as cli:
        if password:
            lr = cli.post("/api/auth/login", json={"password": password})
            if lr.status_code != 200:
                raise RuntimeError(f"Radar login failed: HTTP {lr.status_code} {lr.text[:200]}")
        sr = cli.post("/api/bridge/sync", params={"full_reset": "true"})
        if sr.status_code != 200:
            raise RuntimeError(f"Bridge cold-start sync failed: HTTP {sr.status_code} {sr.text[:200]}")
        st = cli.get("/api/bridge/status")
        return {"cold_start": sr.json(), "bridge_status": st.json() if st.status_code == 200 else {}}


def _run_offline() -> dict:
    security.acquire_process_lock()
    try:
        security.ensure_master_key()
        db.init()
        embed.INDEX.reload()
        res = bridge.run_reset_recovery()
        embed.embed_pending(None, None)
        embed.embed_anchors_pending()
        embed.INDEX.reload()
        embed.refresh_anchor_ref_stats()
        return {"cold_start": res, "bridge_status": bridge.status()}
    finally:
        security.release_process_lock()


def main() -> None:
    parser = argparse.ArgumentParser(description="Cold-start hydrate Radar from AcadeMate.")
    parser.add_argument(
        "--api-url",
        default="",
        help="Running Radar URL (e.g. http://127.0.0.1:8765). If omitted, runs offline under Radar's process lock.",
    )
    parser.add_argument(
        "--password",
        default="",
        help="Optional Radar login password when --api-url uses AUTH_MODE=authenticated.",
    )
    args = parser.parse_args()
    out = _run_via_api(args.api_url, args.password or None) if args.api_url else _run_offline()
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
