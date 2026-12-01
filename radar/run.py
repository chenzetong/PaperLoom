"""Start the PaperLoom Radar server (single-process guarded, log-redacted, graceful SSE drain)."""
from __future__ import annotations

import atexit
import logging
import logging.handlers
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from paperscroll import config, jobs, security

config.data_dir().mkdir(parents=True, exist_ok=True)
if sys.stdout is None or sys.stderr is None:
    _out = open(config.data_dir() / "server-console.log", "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or _out
    sys.stderr = sys.stderr or _out

os.environ.setdefault("HF_HOME", str(config.data_dir() / "hf"))
logging.getLogger("httpx").setLevel(logging.WARNING)

_fmt = security.RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
_redact = security.RedactingFilter()
_file_handler = logging.handlers.RotatingFileHandler(
    config.log_path(), maxBytes=2_000_000, backupCount=3, encoding="utf-8"
)
_stream_handler = logging.StreamHandler()
for _h in (_file_handler, _stream_handler):
    _h.setFormatter(_fmt)
    _h.addFilter(_redact)

logging.basicConfig(level=logging.INFO, handlers=[_file_handler, _stream_handler])

import uvicorn  # noqa: E402

from paperscroll.main import app  # noqa: E402


class PaperLoomServer(uvicorn.Server):
    """Signal SSE & background workers BEFORE Uvicorn drains open connections."""

    def handle_exit(self, sig, frame) -> None:
        jobs.request_stop()
        super().handle_exit(sig, frame)


def main() -> None:
    cfg = config.load()
    security.validate_startup_security(cfg)
    security.ensure_master_key()
    security.acquire_process_lock()
    atexit.register(security.release_process_lock)
    uv_cfg = uvicorn.Config(
        app,
        host=cfg["host"],
        port=int(cfg["port"]),
        workers=1,
        log_level="warning",
        timeout_graceful_shutdown=10,
    )
    server = PaperLoomServer(uv_cfg)
    server.run()


if __name__ == "__main__":
    main()
