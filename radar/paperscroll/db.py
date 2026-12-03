"""SQLite storage: papers + FTS5 + PaperLoom closed-loop tables, WAL concurrency, and online backup."""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from . import config

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS papers(
  rid INTEGER PRIMARY KEY,
  id TEXT UNIQUE NOT NULL,
  version INTEGER,
  title TEXT, abstract TEXT, authors TEXT,
  categories TEXT, primary_cat TEXT,
  published TEXT, updated TEXT,
  comment TEXT, journal_ref TEXT, doi TEXT,
  s2_at TEXT, tldr TEXT, venue TEXT, citations INTEGER,
  fig_state INTEGER DEFAULT 0,          -- 0 unchecked, 1 has figure, 2 no html/figure, 3 fetch error
  fig_url TEXT, affiliations TEXT,
  emb BLOB,
  added TEXT
);
CREATE INDEX IF NOT EXISTS papers_pub ON papers(published);
CREATE INDEX IF NOT EXISTS papers_s2 ON papers(s2_at);

CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  title, abstract, content='papers', content_rowid='rid', tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS papers_ai AFTER INSERT ON papers BEGIN
  INSERT INTO fts(rowid, title, abstract) VALUES (new.rid, new.title, new.abstract);
END;
CREATE TRIGGER IF NOT EXISTS papers_ad AFTER DELETE ON papers BEGIN
  INSERT INTO fts(fts, rowid, title, abstract) VALUES ('delete', old.rid, old.title, old.abstract);
END;
CREATE TRIGGER IF NOT EXISTS papers_au AFTER UPDATE OF title, abstract ON papers BEGIN
  INSERT INTO fts(fts, rowid, title, abstract) VALUES ('delete', old.rid, old.title, old.abstract);
  INSERT INTO fts(rowid, title, abstract) VALUES (new.rid, new.title, new.abstract);
END;

CREATE TABLE IF NOT EXISTS interactions(
  id TEXT PRIMARY KEY,
  liked INTEGER DEFAULT 0, saved INTEGER DEFAULT 0, hidden INTEGER DEFAULT 0,
  comment TEXT, liked_at TEXT, saved_at TEXT, updated TEXT
);
CREATE TABLE IF NOT EXISTS seen(id TEXT PRIMARY KEY, ts TEXT);
CREATE TABLE IF NOT EXISTS events(ts TEXT, id TEXT, kind TEXT, dwell REAL, text TEXT);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);

-- PaperLoom closed-loop tables ------------------------------------------------

CREATE TABLE IF NOT EXISTS paper_links (
  bound_identity TEXT NOT NULL,
  arxiv_id TEXT NOT NULL,
  arxiv_version TEXT NOT NULL,
  academate_paper_id TEXT NOT NULL,
  library_item_id TEXT NOT NULL,
  source_origin TEXT NOT NULL,           -- 'radar' | 'academate_manual'
  processing_stage TEXT DEFAULT '',
  reading_status TEXT DEFAULT 'UNREAD',
  is_favorite INTEGER DEFAULT 0,         -- workspace-scoped in AcadeMate
  progress REAL,                         -- NULL = unobserved
  progress_revision INTEGER DEFAULT 0,
  progress_observed INTEGER DEFAULT 0,
  progress_updated_at TEXT,
  user_ann_count INTEGER DEFAULT 0,      -- excludes AI_RESPONSE
  user_qa_count INTEGER DEFAULT 0,
  prewarm_authorized INTEGER DEFAULT 0,
  map_ready INTEGER DEFAULT 0,
  bib_synced INTEGER DEFAULT 0,
  last_ann_sync_at TEXT,
  last_version_checked_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (bound_identity, academate_paper_id),
  UNIQUE (bound_identity, library_item_id)
);
CREATE INDEX IF NOT EXISTS idx_paper_links_arxiv ON paper_links(arxiv_id);

CREATE TABLE IF NOT EXISTS paper_link_libraries (
  bound_identity TEXT NOT NULL,
  library_item_id TEXT NOT NULL,
  library_id TEXT NOT NULL,
  PRIMARY KEY (bound_identity, library_item_id, library_id)
);

CREATE TABLE IF NOT EXISTS bridge_operations (
  op_id TEXT PRIMARY KEY,
  bound_identity TEXT NOT NULL,
  arxiv_id TEXT NOT NULL,
  arxiv_version TEXT,
  academate_paper_id TEXT,
  library_id TEXT,
  source_str TEXT,
  op_type TEXT NOT NULL,                 -- 'import' | 'visual_map' | 'translate_remaining'
  idempotency_key TEXT UNIQUE NOT NULL,
  remote_job_id TEXT,
  budget_date TEXT,
  budget_reserved INTEGER DEFAULT 0,
  status TEXT NOT NULL,                  -- 'pending' | 'submitted' | 'succeeded' | 'failed'
  attempts INTEGER DEFAULT 0,
  last_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bridge_ops_paper ON bridge_operations(bound_identity, academate_paper_id, op_type);

CREATE TABLE IF NOT EXISTS annotation_index (
  bound_identity TEXT NOT NULL,
  annotation_id TEXT NOT NULL,
  academate_paper_id TEXT NOT NULL,
  last_revision INTEGER NOT NULL,
  content_hash TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (bound_identity, annotation_id)
);
CREATE INDEX IF NOT EXISTS idx_ann_index_paper ON annotation_index(bound_identity, academate_paper_id);

CREATE TABLE IF NOT EXISTS taste_anchors (
  id TEXT PRIMARY KEY,                   -- 'topic:{slug}' | 'hl:{ann_id}' | 'cmt:{cmt_id}' | 'qa:{ann_id}'
  bound_identity TEXT,
  kind TEXT NOT NULL,                    -- 'topic' | 'highlight' | 'comment' | 'ai_question'
  arxiv_id TEXT,
  academate_paper_id TEXT,
  paper_title TEXT,
  text TEXT NOT NULL,
  weight REAL NOT NULL DEFAULT 1.0,
  active INTEGER DEFAULT 1,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_taste_anchors_paper ON taste_anchors(bound_identity, academate_paper_id);

CREATE TABLE IF NOT EXISTS embedding_generations (
  gen_id TEXT PRIMARY KEY,
  model_id TEXT NOT NULL,
  dim INTEGER NOT NULL,
  text_schema TEXT NOT NULL,
  status TEXT NOT NULL,                  -- 'building' | 'active' | 'retired'
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_embeddings (
  gen_id TEXT NOT NULL,
  arxiv_id TEXT NOT NULL,
  emb BLOB NOT NULL,
  PRIMARY KEY (gen_id, arxiv_id)
);
CREATE TABLE IF NOT EXISTS anchor_embeddings (
  gen_id TEXT NOT NULL,
  anchor_id TEXT NOT NULL,
  emb BLOB NOT NULL,
  ref_mean REAL,
  ref_std REAL,
  ref_count INTEGER DEFAULT 0,
  stats_updated_at TEXT,
  PRIMARY KEY (gen_id, anchor_id)
);

CREATE TABLE IF NOT EXISTS paper_author_edges (
  bound_identity TEXT NOT NULL,
  academate_paper_id TEXT NOT NULL,
  author_norm TEXT NOT NULL,
  display_name TEXT NOT NULL,
  edge_kind TEXT NOT NULL,               -- 'paper_author' | 'cited_author'
  PRIMARY KEY (bound_identity, academate_paper_id, author_norm, edge_kind)
);
CREATE INDEX IF NOT EXISTS idx_author_edges_norm ON paper_author_edges(author_norm);

CREATE TABLE IF NOT EXISTS llm_judgments (
  arxiv_id TEXT NOT NULL,
  paper_version INTEGER NOT NULL,
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  rubric_hash TEXT NOT NULL,
  taste_gen_hash TEXT NOT NULL,
  score REAL NOT NULL,
  reason_zh TEXT NOT NULL,
  tags_json TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (arxiv_id, paper_version, provider, model, rubric_hash, taste_gen_hash)
);

CREATE TABLE IF NOT EXISTS digest_items (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  dedup_key TEXT UNIQUE NOT NULL,
  tier TEXT NOT NULL,                    -- 'S' | 'A' | 'SYSTEM'
  reason_kind TEXT NOT NULL,
  arxiv_id TEXT,
  title TEXT NOT NULL,
  public_summary TEXT NOT NULL,
  private_context TEXT,
  action_url TEXT,
  read_at TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_digest_items_arxiv ON digest_items(arxiv_id);

CREATE TABLE IF NOT EXISTS notification_endpoints (
  endpoint_id TEXT PRIMARY KEY,
  channel TEXT NOT NULL,                 -- 'webpush' | 'bark' | 'ntfy' | 'telegram' | 'feishu' | 'smtp'
  label TEXT NOT NULL,
  config_enc TEXT NOT NULL,
  tiers_json TEXT NOT NULL,
  enabled INTEGER DEFAULT 1,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS delivery_receipts (
  digest_seq INTEGER NOT NULL,
  endpoint_id TEXT NOT NULL,
  status TEXT NOT NULL,                  -- 'pending' | 'sending' | 'accepted_by_provider' | 'failed' | 'suppressed_dnd'
  attempts INTEGER DEFAULT 0,
  next_attempt_at TEXT,
  lease_until TEXT,
  last_error TEXT,
  sent_at TEXT,
  PRIMARY KEY (digest_seq, endpoint_id)
);
CREATE INDEX IF NOT EXISTS idx_receipts_pending ON delivery_receipts(status, next_attempt_at);

CREATE TABLE IF NOT EXISTS daily_budgets (
  budget_date TEXT NOT NULL,
  category TEXT NOT NULL,                -- 'prewarm' | 'llm_judge'
  used INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (budget_date, category)
);

CREATE TABLE IF NOT EXISTS api_tokens (
  token_id TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  scope TEXT NOT NULL,                   -- 'feed:read' | 'digest:read'
  token_hash TEXT UNIQUE NOT NULL,
  revoked_at TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS action_nonces (
  nonce TEXT PRIMARY KEY,
  expires_at TEXT NOT NULL,
  consumed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduled_runs (
  job_name TEXT NOT NULL,
  run_bucket TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'completed', -- 'running' | 'completed' | 'failed'
  attempts INTEGER NOT NULL DEFAULT 1,
  started_at TEXT,
  finished_at TEXT,
  last_error TEXT,
  ran_at TEXT NOT NULL,
  PRIMARY KEY (job_name, run_bucket)
);

CREATE TABLE IF NOT EXISTS bridge_state (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- Native PaperLoom Deep Read tables (unified, zero external engine) -----------

CREATE TABLE IF NOT EXISTS reader_libraries (
  library_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  is_default INTEGER NOT NULL DEFAULT 0,
  revision INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reader_papers (
  paper_id TEXT PRIMARY KEY,
  arxiv_id TEXT NOT NULL,
  arxiv_version TEXT NOT NULL DEFAULT 'v1',
  source_kind TEXT NOT NULL DEFAULT 'html',  -- 'html' | 'ar5iv' | 'pdf' | 'pending'
  title TEXT NOT NULL DEFAULT '',
  abstract TEXT NOT NULL DEFAULT '',
  authors_json TEXT NOT NULL DEFAULT '[]',
  processing_stage TEXT NOT NULL DEFAULT 'QUEUED', -- 'QUEUED' | 'COMPILING' | 'READING_READY' | 'FAILED'
  error_message TEXT,
  is_favorite INTEGER NOT NULL DEFAULT 0,
  is_pinned INTEGER NOT NULL DEFAULT 0,
  reading_status TEXT NOT NULL DEFAULT 'UNREAD',
  progress REAL,
  last_block_id TEXT,
  progress_revision INTEGER NOT NULL DEFAULT 0,
  progress_observed INTEGER NOT NULL DEFAULT 0,
  progress_updated_at TEXT,
  map_ready INTEGER NOT NULL DEFAULT 0,
  figure_count INTEGER NOT NULL DEFAULT 0,
  outline_json TEXT NOT NULL DEFAULT '[]',
  bib_json TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reader_papers_arxiv ON reader_papers(arxiv_id);

CREATE TABLE IF NOT EXISTS reader_library_items (
  library_id TEXT NOT NULL,
  paper_id TEXT NOT NULL,
  added_at TEXT NOT NULL,
  PRIMARY KEY (library_id, paper_id)
);
CREATE INDEX IF NOT EXISTS idx_reader_lib_items_paper ON reader_library_items(paper_id);

CREATE TABLE IF NOT EXISTS reader_blocks (
  paper_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  block_id TEXT NOT NULL,
  block_type TEXT NOT NULL,                  -- 'SECTION' | 'PARAGRAPH' | 'EQUATION' | 'FIGURE' | 'TABLE' | 'THEOREM' | 'ALGORITHM' | 'LIST' | 'CODE' | 'BIBLIOGRAPHY'
  heading_level INTEGER,
  display_number TEXT,
  source_text TEXT NOT NULL DEFAULT '',
  render_payload_json TEXT NOT NULL DEFAULT '{}',
  translated_text TEXT,
  translation_status TEXT NOT NULL DEFAULT 'pending', -- 'pending' | 'running' | 'succeeded' | 'failed' | 'skipped'
  translation_error TEXT,
  PRIMARY KEY (paper_id, block_id)
);
CREATE INDEX IF NOT EXISTS idx_reader_blocks_seq ON reader_blocks(paper_id, seq);

CREATE TABLE IF NOT EXISTS reader_annotations (
  annotation_id TEXT PRIMARY KEY,
  paper_id TEXT NOT NULL,
  block_id TEXT NOT NULL,
  target TEXT NOT NULL DEFAULT 'SOURCE',     -- 'SOURCE' | 'TRANSLATION'
  annotation_type TEXT NOT NULL DEFAULT 'HIGHLIGHT', -- 'HIGHLIGHT' | 'COMMENT' | 'QUESTION'
  is_highlighted INTEGER NOT NULL DEFAULT 1,
  exact_quote TEXT NOT NULL DEFAULT '',
  start_offset INTEGER,
  end_offset INTEGER,
  body TEXT NOT NULL DEFAULT '',
  ai_answer TEXT,
  ai_status TEXT,                            -- NULL | 'pending' | 'running' | 'succeeded' | 'failed'
  revision INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reader_ann_paper ON reader_annotations(paper_id, created_at);

CREATE TABLE IF NOT EXISTS reader_annotation_comments (
  comment_id TEXT PRIMARY KEY,
  annotation_id TEXT NOT NULL,
  paper_id TEXT NOT NULL,
  body TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reader_ann_cmt ON reader_annotation_comments(annotation_id, created_at);

CREATE TABLE IF NOT EXISTS reader_paper_maps (
  paper_id TEXT PRIMARY KEY,
  status TEXT NOT NULL DEFAULT 'NOT_STARTED', -- 'NOT_STARTED' | 'PENDING' | 'RUNNING' | 'COMPLETED' | 'FAILED'
  summary_zh TEXT NOT NULL DEFAULT '',
  nodes_json TEXT NOT NULL DEFAULT '[]',
  edges_json TEXT NOT NULL DEFAULT '[]',
  error_message TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reader_map_questions (
  question_id TEXT PRIMARY KEY,
  paper_id TEXT NOT NULL,
  question_key TEXT NOT NULL,
  dimension TEXT NOT NULL DEFAULT 'custom',
  text TEXT NOT NULL,
  rationale TEXT NOT NULL DEFAULT '',
  answer TEXT NOT NULL DEFAULT '',
  evidence_block_ids_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'PENDING',    -- 'PENDING' | 'RUNNING' | 'COMPLETED' | 'FAILED'
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reader_map_q_paper ON reader_map_questions(paper_id);

CREATE TABLE IF NOT EXISTS reader_map_followups (
  followup_id TEXT PRIMARY KEY,
  paper_id TEXT NOT NULL,
  node_id TEXT NOT NULL,
  question TEXT NOT NULL,
  answer TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'PENDING',    -- 'PENDING' | 'RUNNING' | 'COMPLETED' | 'FAILED'
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reader_map_fu_node ON reader_map_followups(paper_id, node_id);

CREATE TABLE IF NOT EXISTS reader_custom_questions (
  question_key TEXT PRIMARY KEY,
  dimension TEXT NOT NULL DEFAULT 'custom',
  text TEXT NOT NULL,
  created_at TEXT NOT NULL
);
"""

_write_lock = threading.RLock()


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect() -> sqlite3.Connection:
    config.data_dir().mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(config.db_path(), timeout=30, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init() -> None:
    with _write_lock:
        con = connect()
        try:
            con.executescript(SCHEMA)
            cols = {r["name"] for r in con.execute("PRAGMA table_info(papers)")}
            for col, typ in (("oa_at", "TEXT"), ("oa_venue", "TEXT"), ("source", "TEXT")):
                if col not in cols:
                    con.execute(f"ALTER TABLE papers ADD COLUMN {col} {typ}")
            con.execute("CREATE INDEX IF NOT EXISTS papers_oa ON papers(oa_at)")

            for tbl, add_cols in (
                ("paper_links", (("prewarm_authorized", "INTEGER DEFAULT 0"), ("last_ann_sync_at", "TEXT"))),
                (
                    "bridge_operations",
                    (
                        ("library_id", "TEXT"),
                        ("source_str", "TEXT"),
                        ("budget_date", "TEXT"),
                        ("budget_reserved", "INTEGER DEFAULT 0"),
                    ),
                ),
                ("delivery_receipts", (("lease_until", "TEXT"),)),
                (
                    "scheduled_runs",
                    (
                        ("status", "TEXT NOT NULL DEFAULT 'completed'"),
                        ("attempts", "INTEGER NOT NULL DEFAULT 1"),
                        ("started_at", "TEXT"),
                        ("finished_at", "TEXT"),
                        ("last_error", "TEXT"),
                    ),
                ),
            ):
                tcols = {r["name"] for r in con.execute(f"PRAGMA table_info({tbl})")}
                for col, typ in add_cols:
                    if col not in tcols:
                        con.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {typ}")

            # Ensure an active embedding generation exists and backfill legacy papers.emb ONLY into its original MiniLM generation.
            active = con.execute(
                "SELECT gen_id, model_id, dim FROM embedding_generations WHERE status='active' LIMIT 1"
            ).fetchone()
            if active is None:
                stamp = now_iso()
                con.execute(
                    "INSERT OR IGNORE INTO embedding_generations(gen_id, model_id, dim, text_schema, status, created_at) "
                    "VALUES(?, ?, ?, ?, 'active', ?)",
                    (config.DEFAULT_GEN_ID, config.EMBED_MODEL, config.DEFAULT_EMBED_DIM, "title+abs1200", stamp),
                )
                con.execute(
                    "INSERT OR IGNORE INTO kv(k, v) VALUES('active_gen_id', ?)",
                    (config.DEFAULT_GEN_ID,),
                )
                active_gen = config.DEFAULT_GEN_ID
                active_model = config.EMBED_MODEL
                active_dim = config.DEFAULT_EMBED_DIM
            else:
                active_gen = active["gen_id"]
                active_model = active["model_id"]
                active_dim = int(active["dim"])
                con.execute(
                    "INSERT INTO kv(k, v) VALUES('active_gen_id', ?) "
                    "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                    (active_gen,),
                )

            # Backfill legacy PaperScroll papers.emb ONLY into the known original MiniLM generation (never mix generations).
            if (
                active_gen == config.DEFAULT_GEN_ID
                and active_model == config.EMBED_MODEL
                and active_dim == config.DEFAULT_EMBED_DIM
            ):
                expected_bytes = config.DEFAULT_EMBED_DIM * 4
                con.execute(
                    "INSERT OR IGNORE INTO paper_embeddings(gen_id, arxiv_id, emb) "
                    "SELECT ?, id, emb FROM papers WHERE emb IS NOT NULL AND length(emb)=?",
                    (config.DEFAULT_GEN_ID, expected_bytes),
                )

            # Seed default native reading library & non-destructively migrate any legacy AcadeMate links.
            stamp = now_iso()
            con.execute(
                "INSERT OR IGNORE INTO reader_libraries(library_id, name, is_default, revision, created_at, updated_at) "
                "VALUES('lib_default', '默认精读文集', 1, 1, ?, ?)",
                (stamp, stamp),
            )
            _migrate_legacy_academate_rows(con, stamp)
            con.commit()
        finally:
            con.close()


def _migrate_legacy_academate_rows(con: sqlite3.Connection, stamp: str) -> None:
    """Non-destructively migrate legacy AcadeMate paper_links & taste_anchors to native PaperLoom storage."""
    legacy_links = con.execute(
        "SELECT * FROM paper_links WHERE bound_identity != 'native'"
    ).fetchall()
    for row in legacy_links:
        aid = str(row["arxiv_id"] or "").strip()
        if not aid:
            continue
        ver = str(row["arxiv_version"] or "v1").strip() or "v1"
        if not ver.startswith("v"):
            ver = f"v{ver}"
        pid = f"{aid.replace('/', '__')}{ver}"
        prow = con.execute("SELECT title, abstract, authors FROM papers WHERE id=?", (aid,)).fetchone()
        title = (prow["title"] if prow else None) or f"arXiv:{aid}"
        abstract = (prow["abstract"] if prow else None) or ""
        authors_json = (prow["authors"] if prow else None) or "[]"
        con.execute(
            "INSERT OR IGNORE INTO reader_papers("
            "paper_id, arxiv_id, arxiv_version, source_kind, title, abstract, authors_json, "
            "processing_stage, is_favorite, reading_status, progress, progress_revision, "
            "progress_observed, progress_updated_at, map_ready, created_at, updated_at) "
            "VALUES(?, ?, ?, 'pending', ?, ?, ?, 'QUEUED', ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (
                pid, aid, ver, title, abstract, authors_json,
                int(row["is_favorite"] or 0),
                row["reading_status"] or "UNREAD",
                row["progress"],
                int(row["progress_revision"] or 0),
                int(row["progress_observed"] or 0),
                row["progress_updated_at"],
                row["created_at"] or stamp,
                stamp,
            ),
        )
        con.execute(
            "INSERT OR IGNORE INTO reader_library_items(library_id, paper_id, added_at) "
            "VALUES('lib_default', ?, ?)",
            (pid, row["created_at"] or stamp),
        )
        con.execute(
            "INSERT OR IGNORE INTO paper_links("
            "bound_identity, arxiv_id, arxiv_version, academate_paper_id, library_item_id, "
            "source_origin, processing_stage, reading_status, is_favorite, progress, "
            "progress_revision, progress_observed, progress_updated_at, user_ann_count, "
            "user_qa_count, prewarm_authorized, map_ready, bib_synced, created_at, updated_at) "
            "VALUES('native', ?, ?, ?, ?, 'native', 'QUEUED', ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, 0, ?, ?)",
            (
                aid, ver, pid, pid,
                row["reading_status"] or "UNREAD",
                int(row["is_favorite"] or 0),
                row["progress"],
                int(row["progress_revision"] or 0),
                int(row["progress_observed"] or 0),
                row["progress_updated_at"],
                int(row["user_ann_count"] or 0),
                int(row["user_qa_count"] or 0),
                row["created_at"] or stamp,
                stamp,
            ),
        )
        con.execute(
            "INSERT OR IGNORE INTO paper_link_libraries(bound_identity, library_item_id, library_id) "
            "VALUES('native', ?, 'lib_default')",
            (pid,),
        )
    con.execute(
        "UPDATE taste_anchors SET bound_identity='native' "
        "WHERE bound_identity IS NOT NULL AND bound_identity != 'native'"
    )


@contextmanager
def writer():
    """Serialise writes across threads; commits on success, rolls back on exception."""
    with _write_lock:
        con = connect()
        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()


def kv_get(key: str, default=None):
    con = connect()
    try:
        row = con.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return row["v"] if row else default
    finally:
        con.close()


def kv_set(key: str, value) -> None:
    with writer() as con:
        if value is None:
            con.execute("DELETE FROM kv WHERE k=?", (key,))
        else:
            con.execute(
                "INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (key, value),
            )


def bridge_get(key: str, default=None):
    con = connect()
    try:
        row = con.execute("SELECT v FROM bridge_state WHERE k=?", (key,)).fetchone()
        return row["v"] if row else default
    finally:
        con.close()


def bridge_set(key: str, value: str | None) -> None:
    with writer() as con:
        if value is None:
            con.execute("DELETE FROM bridge_state WHERE k=?", (key,))
        else:
            con.execute(
                "INSERT INTO bridge_state(k,v,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated_at=excluded.updated_at",
                (key, value, now_iso()),
            )


def backup_to(dest: Path) -> Path:
    """Create a WAL-consistent online SQLite snapshot using SQLite's native backup API."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with _write_lock:
        src = connect()
        dst = sqlite3.connect(dest)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
    return dest
