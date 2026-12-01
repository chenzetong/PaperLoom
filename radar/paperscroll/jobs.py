"""Background lifecycle: arXiv pipeline, pruning exemptions, retryable due-window TZ scheduler, bridge SSE, and push workers."""
from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime, timedelta

from . import arxiv, bridge, config, db, embed, enrich, notify, openalex, security

log = logging.getLogger("paperscroll.jobs")

STATUS: dict = {
    "state": "idle",
    "step": "",
    "ingest": "",
    "embed": "",
    "s2": "",
    "openalex": "",
    "last_sync": None,
    "last_error": None,
}
_stop = threading.Event()
_run_lock = threading.Lock()
_threads_lock = threading.Lock()
_threads: list[threading.Thread] = []


def stop_event() -> threading.Event:
    return _stop


def request_stop() -> None:
    """Signal SSE streams & background workers to exit immediately (safe to call before Uvicorn drains requests)."""
    _stop.set()


def spawn_tracked(fn, name: str) -> threading.Thread:
    """Launch a tracked daemon thread that stop() will join cleanly."""
    t = threading.Thread(target=fn, name=name, daemon=True)
    with _threads_lock:
        _threads[:] = [x for x in _threads if x.is_alive()]
        _threads.append(t)
    t.start()
    return t


def _utc(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _claim_scheduled_run(
    job_name: str,
    bucket: str,
    *,
    now: datetime | None = None,
    max_attempts: int = 3,
    stale_running_sec: int = 1800,
) -> bool:
    """Claim a due scheduled slot with retryable running/completed/failed states.
    Never permanently consumes a slot if execution fails or was interrupted by a crash.
    """
    ref = now or datetime.now(UTC)
    now_iso = ref.isoformat(timespec="seconds")
    stale_before = (ref - timedelta(seconds=stale_running_sec)).isoformat(timespec="seconds")
    with db.writer() as con:
        row = con.execute(
            "SELECT status, attempts, started_at FROM scheduled_runs WHERE job_name=? AND run_bucket=?",
            (job_name, bucket),
        ).fetchone()
        if row is None:
            con.execute(
                "INSERT INTO scheduled_runs(job_name, run_bucket, status, attempts, started_at, finished_at, last_error, ran_at) "
                "VALUES(?, ?, 'running', 1, ?, NULL, NULL, ?)",
                (job_name, bucket, now_iso, now_iso),
            )
            return True
        st = row["status"]
        att = int(row["attempts"] or 0)
        if st == "completed":
            return False
        if st == "running" and (row["started_at"] or "") > stale_before:
            return False
        if att >= max_attempts:
            return False
        con.execute(
            "UPDATE scheduled_runs SET status='running', attempts=attempts+1, started_at=?, "
            "finished_at=NULL, ran_at=? WHERE job_name=? AND run_bucket=?",
            (now_iso, now_iso, job_name, bucket),
        )
        return True


def _finish_scheduled_run(job_name: str, bucket: str, *, ok: bool, error: str | None = None) -> None:
    now_iso = db.now_iso()
    with db.writer() as con:
        con.execute(
            "UPDATE scheduled_runs SET status=?, finished_at=?, last_error=? WHERE job_name=? AND run_bucket=?",
            (
                "completed" if ok else "failed",
                now_iso,
                None if ok else security.redact_text(error or "unknown error")[:300],
                job_name,
                bucket,
            ),
        )


def _is_due_today(local_now: datetime, hhmm: str) -> bool:
    try:
        valid = config.validate_hhmm(hhmm)
    except ValueError:
        return False
    hh, mm = int(valid[:2]), int(valid[3:])
    target = local_now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return local_now >= target


def prune_old_papers(window_days: int, *, now: datetime | None = None) -> int:
    """Drop papers older than window+2 days EXCEPT ALL interactions (incl. hidden), AcadeMate paper_links, and 30d digests."""
    ref = now or datetime.now(UTC)
    cutoff = (ref - timedelta(days=window_days + 2)).isoformat()
    digest_keep = (ref - timedelta(days=30)).isoformat()
    with db.writer() as w:
        cur = w.execute(
            "DELETE FROM papers WHERE published < ? "
            "AND id NOT IN (SELECT id FROM interactions) "
            "AND id NOT IN (SELECT arxiv_id FROM paper_links) "
            "AND id NOT IN (SELECT arxiv_id FROM digest_items WHERE arxiv_id IS NOT NULL AND created_at >= ?)",
            (cutoff, digest_keep),
        )
        w.execute("DELETE FROM paper_embeddings WHERE arxiv_id NOT IN (SELECT id FROM papers)")
        return cur.rowcount


def run_pipeline(full: bool = False, *, scheduled_bucket: str | None = None) -> bool:
    if not _run_lock.acquire(blocking=False):
        if scheduled_bucket:
            _finish_scheduled_run("arxiv_sync", scheduled_bucket, ok=False, error="pipeline_busy")
        return False
    ok = False
    err_msg: str | None = None
    try:
        cfg = config.load()
        cats = cfg["categories"]
        window = int(cfg["window_days"])
        now = datetime.now(UTC)
        STATUS.update(state="running", last_error=None)

        synced_cats = set(json.loads(db.kv_get("synced_cats") or "[]"))
        new_cats = [c for c in cats if c not in synced_cats]
        old_cats = [c for c in cats if c in synced_cats]
        con = db.connect()
        try:
            latest = con.execute("SELECT MAX(published) AS m FROM papers").fetchone()["m"]
        finally:
            con.close()

        STATUS["step"] = "arXiv"

        def prog(s):
            STATUS["ingest"] = s

        if new_cats:
            arxiv.ingest(new_cats, now - timedelta(days=window), now, progress=prog)
            db.kv_set("synced_cats", json.dumps(sorted(synced_cats | set(new_cats))))
        if old_cats:
            since = (_utc(latest) - timedelta(days=3)) if (latest and not full) else now - timedelta(days=window)
            arxiv.ingest(old_cats, since, now, progress=prog)

        STATUS["step"] = "embedding"
        embed.embed_pending(_stop, STATUS)
        embed.embed_anchors_pending()

        STATUS["step"] = "pruning"
        prune_old_papers(window, now=now)
        embed.INDEX.reload()
        embed.refresh_anchor_ref_stats()

        STATUS["last_sync"] = datetime.now(config.tzinfo(cfg)).isoformat(timespec="minutes")
        db.kv_set("last_sync", STATUS["last_sync"])

        STATUS["step"] = "OpenAlex"
        openalex.enrich_pending(_stop, STATUS)
        embed.INDEX.reload()

        STATUS["step"] = "Semantic Scholar"
        enrich.enrich_pending(_stop, STATUS)
        embed.INDEX.reload()

        STATUS["step"] = "notify"
        notify.evaluate_s_tier_matches(since_hours=24.0)
        notify.process_pending_deliveries()

        STATUS.update(state="idle", step="")
        ok = True
        return True
    except Exception as ex:
        log.exception("pipeline failed")
        err_msg = repr(ex)
        STATUS.update(state="error", last_error=security.redact_text(err_msg))
        return False
    finally:
        _run_lock.release()
        if scheduled_bucket:
            _finish_scheduled_run("arxiv_sync", scheduled_bucket, ok=ok, error=err_msg)


def trigger(full: bool = False, *, scheduled_bucket: str | None = None) -> bool:
    if _run_lock.locked():
        return False
    spawn_tracked(lambda: run_pipeline(full=full, scheduled_bucket=scheduled_bucket), "paperloom-pipeline")
    return True


def run_scheduler_tick(*, now_utc: datetime | None = None) -> dict:
    """Evaluate all due today slots; resilient to brief downtime, busy pipeline, and transient errors."""
    cfg = config.load()
    ref_utc = now_utc or datetime.now(UTC)
    local_now = ref_utc.astimezone(config.tzinfo(cfg))
    day_str = local_now.strftime("%Y-%m-%d")
    ran: list[str] = []

    for hhmm in cfg.get("sync_times") or []:
        if _is_due_today(local_now, str(hhmm)):
            bucket = f"{day_str} {hhmm}"
            if not _run_lock.locked() and _claim_scheduled_run("arxiv_sync", bucket, now=ref_utc):
                if trigger(scheduled_bucket=bucket):
                    ran.append(f"arxiv_sync:{bucket}")
                else:
                    _finish_scheduled_run("arxiv_sync", bucket, ok=False, error="pipeline_busy")

    digest_t = str(cfg.get("digest_time") or "12:45")
    if _is_due_today(local_now, digest_t):
        if _claim_scheduled_run("daily_digest", day_str, now=ref_utc):
            try:
                notify.generate_daily_digest(now_dt=ref_utc)
                notify.process_pending_deliveries(now_dt=ref_utc)
                _finish_scheduled_run("daily_digest", day_str, ok=True)
                ran.append(f"daily_digest:{day_str}")
            except Exception as ex:
                log.warning("Scheduled daily digest failed: %r", ex)
                _finish_scheduled_run("daily_digest", day_str, ok=False, error=repr(ex))

    ver_t = str(cfg.get("version_check_time") or "09:15")
    if _is_due_today(local_now, ver_t):
        if _claim_scheduled_run("version_watch", day_str, now=ref_utc):
            try:
                bridge.check_version_updates()
                bridge.check_session_expiry_alert()
                notify.process_pending_deliveries(now_dt=ref_utc)
                _finish_scheduled_run("version_watch", day_str, ok=True)
                ran.append(f"version_watch:{day_str}")
            except Exception as ex:
                log.warning("Scheduled version watch failed: %r", ex)
                _finish_scheduled_run("version_watch", day_str, ok=False, error=repr(ex))

    return {"ran": ran}


def _scheduler() -> None:
    while not _stop.is_set():
        try:
            run_scheduler_tick()
        except Exception as ex:
            log.warning("Scheduler tick error: %r", ex)
        _stop.wait(20.0)


def start(*, enable_background: bool = True) -> None:
    _stop.clear()
    with _threads_lock:
        _threads.clear()
    bridge.set_digest_callback(notify.enqueue_digest)
    STATUS["last_sync"] = db.kv_get("last_sync")
    embed.INDEX.reload()
    embed.refresh_anchor_ref_stats()
    if not enable_background:
        return

    spawn_tracked(lambda: embed.model(), "paperloom-embed-warm")
    spawn_tracked(_scheduler, "paperloom-scheduler")
    spawn_tracked(lambda: bridge.recover_pending_operations(), "paperloom-bridge-recover")
    spawn_tracked(lambda: bridge.sse_loop(_stop), "paperloom-bridge-sse")
    spawn_tracked(lambda: notify.delivery_loop(_stop), "paperloom-notify-delivery")
    spawn_tracked(lambda: notify.telegram_poll_loop(_stop), "paperloom-tg-poll")

    cfg = config.load()
    last = STATUS["last_sync"]
    stale = True
    if last:
        try:
            dt = datetime.fromisoformat(last)
            now_ref = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
            stale = (now_ref - dt) > timedelta(hours=12)
        except Exception:
            stale = True
    synced = set(json.loads(db.kv_get("synced_cats") or "[]"))
    if stale or set(cfg["categories"]) - synced:
        trigger()


def stop() -> None:
    _stop.set()
    with _threads_lock:
        live = list(_threads)
    for t in live:
        t.join(timeout=4.0)
    with _threads_lock:
        _threads.clear()
