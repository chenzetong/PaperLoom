"""Fetch paper metadata from the arXiv API (export.arxiv.org), upsert, and hydrate by ID."""
from __future__ import annotations

import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta

import httpx

from . import db

log = logging.getLogger("paperscroll.arxiv")

API = "https://export.arxiv.org/api/query"
NS = {
    "a": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
    "os": "http://a9.com/-/spec/opensearch/1.1/",
}
PAGE = 1000
DELAY = 3.2
UA = "paperloom/0.2 (personal paper reader)"

_ID_RE = re.compile(r"arxiv\.org/abs/(.+?)(?:v(\d+))?$")


def _clean(s: str | None) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def parse_entry(e: ET.Element) -> dict | None:
    raw = e.findtext("a:id", default="", namespaces=NS)
    m = _ID_RE.search(raw)
    if not m:
        return None
    authors = []
    for a in e.findall("a:author", NS):
        name = _clean(a.findtext("a:name", default="", namespaces=NS))
        aff = [_clean(x.text) for x in a.findall("arxiv:affiliation", NS) if x.text]
        authors.append({"name": name, "aff": aff})
    cats = [c.get("term") for c in e.findall("a:category", NS) if c.get("term")]
    prim = e.find("arxiv:primary_category", NS)
    return {
        "id": m.group(1),
        "version": int(m.group(2) or 1),
        "title": _clean(e.findtext("a:title", namespaces=NS)),
        "abstract": _clean(e.findtext("a:summary", namespaces=NS)),
        "authors": authors,
        "categories": cats,
        "primary_cat": prim.get("term") if prim is not None else (cats[0] if cats else ""),
        "published": e.findtext("a:published", default="", namespaces=NS),
        "updated": e.findtext("a:updated", default="", namespaces=NS),
        "comment": _clean(e.findtext("arxiv:comment", default="", namespaces=NS)),
        "journal_ref": _clean(e.findtext("arxiv:journal_ref", default="", namespaces=NS)),
        "doi": _clean(e.findtext("arxiv:doi", default="", namespaces=NS)),
    }


def _get(client: httpx.Client, params: dict) -> ET.Element:
    last = None
    for attempt in range(6):
        try:
            r = client.get(API, params=params, timeout=90)
            if r.status_code == 200:
                return ET.fromstring(r.content)
            last = f"HTTP {r.status_code}"
        except Exception as ex:
            last = repr(ex)
        time.sleep(min(60, 5 * 2 ** attempt))
    raise RuntimeError(f"arXiv API failed: {last}")


def fetch_window(cats: list[str], start: datetime, end: datetime, progress=None):
    q = "(" + " OR ".join(f"cat:{c}" for c in cats) + ")"
    q += f" AND submittedDate:[{start:%Y%m%d%H%M} TO {end:%Y%m%d%H%M}]"
    pos, total, empty_retries = 0, None, 0
    with httpx.Client(headers={"User-Agent": UA}, follow_redirects=True) as client:
        while True:
            root = _get(
                client,
                {
                    "search_query": q,
                    "start": pos,
                    "max_results": PAGE,
                    "sortBy": "submittedDate",
                    "sortOrder": "descending",
                },
            )
            total = int(root.findtext("os:totalResults", default="0", namespaces=NS))
            entries = root.findall("a:entry", NS)
            if not entries and pos < total and empty_retries < 3:
                empty_retries += 1
                time.sleep(DELAY * 3)
                continue
            empty_retries = 0
            for e in entries:
                p = parse_entry(e)
                if p:
                    yield p
            pos += len(entries)
            if progress:
                progress(pos, total)
            if not entries or pos >= total:
                break
            time.sleep(DELAY)
        time.sleep(DELAY)


UPSERT = """
INSERT INTO papers(id, version, title, abstract, authors, categories, primary_cat, published, updated,
                   comment, journal_ref, doi, added, source)
VALUES(:id, :version, :title, :abstract, :authors, :categories, :primary_cat, :published, :updated,
       :comment, :journal_ref, :doi, :added, :source)
ON CONFLICT(id) DO UPDATE SET
  version=MAX(papers.version, excluded.version),
  title=CASE WHEN excluded.title != '' AND excluded.title NOT LIKE 'arXiv:%' THEN excluded.title ELSE papers.title END,
  abstract=CASE WHEN excluded.abstract != '' THEN excluded.abstract ELSE papers.abstract END,
  authors=CASE WHEN excluded.authors != '[]' AND excluded.authors != '' THEN excluded.authors ELSE papers.authors END,
  categories=CASE WHEN excluded.categories != '' THEN excluded.categories ELSE papers.categories END,
  primary_cat=CASE WHEN excluded.primary_cat != '' THEN excluded.primary_cat ELSE papers.primary_cat END,
  published=CASE WHEN excluded.published != '' AND (papers.source = 'academate_sync' OR excluded.source = 'arxiv' OR papers.published = '') THEN excluded.published ELSE papers.published END,
  updated=excluded.updated,
  comment=COALESCE(NULLIF(excluded.comment, ''), papers.comment),
  journal_ref=COALESCE(NULLIF(excluded.journal_ref, ''), papers.journal_ref),
  doi=COALESCE(NULLIF(excluded.doi, ''), papers.doi),
  source=CASE WHEN excluded.source = 'arxiv' THEN 'arxiv' ELSE COALESCE(papers.source, excluded.source) END,
  emb=CASE WHEN papers.abstract IS (CASE WHEN excluded.abstract != '' THEN excluded.abstract ELSE papers.abstract END)
           AND papers.title IS (CASE WHEN excluded.title != '' AND excluded.title NOT LIKE 'arXiv:%' THEN excluded.title ELSE papers.title END)
      THEN papers.emb ELSE NULL END
WHERE excluded.version > papers.version
   OR (
     excluded.version = papers.version
     AND (
       (papers.title LIKE 'arXiv:%' AND excluded.title != '' AND excluded.title NOT LIKE 'arXiv:%')
       OR (papers.abstract = '' AND excluded.abstract != '')
       OR (papers.authors IN ('[]', '') AND excluded.authors NOT IN ('[]', ''))
       OR (papers.categories = '' AND excluded.categories != '')
       OR (papers.source = 'academate_sync' AND excluded.source = 'arxiv')
     )
   )
"""


def _upsert_batch(batch: list[dict]) -> int:
    if not batch:
        return 0
    with db.writer() as con:
        ids = [p["id"] for p in batch]
        q = ",".join("?" * len(ids))
        prev = {
            r["id"]: (r["title"], r["abstract"])
            for r in con.execute(f"SELECT id, title, abstract FROM papers WHERE id IN ({q})", ids)
        }
        con.executemany(UPSERT, batch)
        after = {
            r["id"]: (r["title"], r["abstract"])
            for r in con.execute(f"SELECT id, title, abstract FROM papers WHERE id IN ({q})", ids)
        }
        changed = [pid for pid in ids if pid in prev and after.get(pid) != prev[pid]]
        if changed:
            cq = ",".join("?" * len(changed))
            con.execute(f"DELETE FROM paper_embeddings WHERE arxiv_id IN ({cq})", changed)
            con.execute(f"UPDATE papers SET emb=NULL WHERE id IN ({cq})", changed)
    return len(batch)


def upsert_paper_record(record: dict, *, source: str = "academate_sync") -> None:
    """Upsert a single canonical paper record (used when reverse-hydrating from AcadeMate)."""
    now_iso = db.now_iso()
    authors = record.get("authors") or []
    if authors and isinstance(authors[0], str):
        authors = [{"name": a, "aff": []} for a in authors]
    cats = record.get("categories") or []
    if isinstance(cats, list):
        cats_str = " ".join(cats)
        primary = record.get("primary_cat") or (cats[0] if cats else "")
    else:
        cats_str = str(cats)
        primary = record.get("primary_cat") or (cats_str.split()[0] if cats_str.split() else "")
    row = {
        "id": record["id"],
        "version": int(record.get("version") or 1),
        "title": _clean(record.get("title")),
        "abstract": _clean(record.get("abstract")),
        "authors": json.dumps(authors, ensure_ascii=False),
        "categories": cats_str,
        "primary_cat": primary,
        "published": record.get("published") or now_iso,
        "updated": record.get("updated") or record.get("published") or now_iso,
        "comment": _clean(record.get("comment")),
        "journal_ref": _clean(record.get("journal_ref")),
        "doi": _clean(record.get("doi")),
        "added": now_iso,
        "source": source,
    }
    _upsert_batch([row])


_MODERN_ARXIV_RE = re.compile(r"(?<![0-9A-Za-z])(\d{2})(0[1-9]|1[0-2])\.(\d{4,5})(?:v\d+)?(?![0-9A-Za-z])")
_LEGACY_ARXIV_RE = re.compile(
    r"(?<![0-9A-Za-z/])((?:cs|math|stat|cond-mat|astro-ph|hep-th|hep-ph|hep-ex|hep-lat|gr-qc|quant-ph|"
    r"physics|q-bio|q-fin|nlin|nucl-th|nucl-ex)(?:\.[A-Za-z\-]+)?/\d{7})(?:v\d+)?(?![0-9A-Za-z])"
)


def extract_arxiv_ids(raw_text: str, *, max_ids: int = 100) -> list[str]:
    """Extract canonical bare arXiv IDs from free text, URLs (abs/pdf/html), or BibTeX blocks."""
    text = raw_text or ""
    matches: list[tuple[int, str]] = []
    for m in _MODERN_ARXIV_RE.finditer(text):
        yy = int(m.group(1))
        # Modern arXiv identifiers began in 0704 (April 2007).
        if yy < 7:
            continue
        matches.append((m.start(), f"{m.group(1)}{m.group(2)}.{m.group(3)}"))
    for m in _LEGACY_ARXIV_RE.finditer(text):
        matches.append((m.start(), m.group(1)))
    matches.sort(key=lambda x: x[0])
    out: list[str] = []
    seen: set[str] = set()
    for _, aid in matches:
        if aid not in seen:
            seen.add(aid)
            out.append(aid)
            if len(out) >= max_ids:
                break
    return out


def fetch_by_ids(arxiv_ids: list[str], client: httpx.Client | None = None) -> list[dict]:
    """Fetch canonical metadata from arXiv by explicit bare IDs (batched in chunks of 50)."""
    clean_ids = list(dict.fromkeys(re.sub(r"v\d+$", "", i.strip()) for i in arxiv_ids if i and i.strip()))
    if not clean_ids:
        return []
    out: list[dict] = []
    own = client is None
    cli = client or httpx.Client(headers={"User-Agent": UA}, follow_redirects=True)
    try:
        for idx in range(0, len(clean_ids), 50):
            chunk = clean_ids[idx : idx + 50]
            root = _get(cli, {"id_list": ",".join(chunk), "max_results": len(chunk)})
            for e in root.findall("a:entry", NS):
                p = parse_entry(e)
                if p:
                    out.append(p)
            if idx + 50 < len(clean_ids):
                time.sleep(DELAY)
    finally:
        if own:
            cli.close()
    return out


def hydrate_ids(arxiv_ids: list[str], *, source: str = "academate_sync", client: httpx.Client | None = None) -> int:
    """Fetch and upsert missing papers by arXiv ID so linked works have canonical cards & embeddings."""
    if not arxiv_ids:
        return 0
    con = db.connect()
    try:
        q = ",".join("?" * len(arxiv_ids))
        existing = {r["id"] for r in con.execute(f"SELECT id FROM papers WHERE id IN ({q})", arxiv_ids)}
    finally:
        con.close()
    missing = [i for i in dict.fromkeys(arxiv_ids) if i not in existing]
    if not missing:
        return 0
    fetched = fetch_by_ids(missing, client=client)
    now_iso = db.now_iso()
    batch = []
    for p in fetched:
        p["authors"] = json.dumps(p["authors"], ensure_ascii=False)
        p["categories"] = " ".join(p["categories"])
        p["added"] = now_iso
        p["source"] = source
        batch.append(p)
    return _upsert_batch(batch)


def ingest(cats: list[str], since: datetime, until: datetime | None = None, progress=None) -> int:
    until = until or datetime.now(UTC)
    now_iso = db.now_iso()
    n = 0
    slice_end = until
    while slice_end > since:
        slice_start = max(since, slice_end - timedelta(days=7))
        batch = []
        for p in fetch_window(
            cats,
            slice_start,
            slice_end,
            progress=(lambda a, b, s=slice_start: progress and progress(f"{s:%m-%d} {a}/{b}")),
        ):
            p["authors"] = json.dumps(p["authors"], ensure_ascii=False)
            p["categories"] = " ".join(p["categories"])
            p["added"] = now_iso
            p["source"] = "arxiv"
            batch.append(p)
            if len(batch) >= 500:
                n += _upsert_batch(batch)
                batch = []
        if batch:
            n += _upsert_batch(batch)
        log.info("ingested slice %s..%s, total %d", slice_start.date(), slice_end.date(), n)
        slice_end = slice_start
    return n
