"""Harvest arXiv OAI-PMH metadata, upsert, and hydrate by ID (Atom fallback)."""
from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime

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


OAI_URL = "https://oaipmh.arxiv.org/oai"
OAI_NS = {"o": "http://www.openarchives.org/OAI/2.0/", "r": "http://arxiv.org/OAI/arXivRaw/"}
_PHYSICS = {"astro-ph", "cond-mat", "gr-qc", "hep-ex", "hep-lat", "hep-ph", "hep-th",
            "math-ph", "nlin", "nucl-ex", "nucl-th", "physics", "quant-ph"}
_OTHER_ARCHIVES = {"cs", "math", "stat", "eess", "econ", "q-bio", "q-fin"}
_ACCENTS = {'"': "\u0308", "'": "\u0301", "~": "\u0303", "c": "\u0327", "`": "\u0300",
            "^": "\u0302", "v": "\u030c", "u": "\u0306", "H": "\u030b", "=": "\u0304", ".": "\u0307"}


def category_to_oai_set(cat: str) -> str:
    archive, _, sub = cat.strip().partition(".")
    if archive not in _PHYSICS | _OTHER_ARCHIVES or (sub and not re.fullmatch(r"[A-Za-z-]+", sub)):
        raise ValueError(f"Unknown arXiv category: {cat}")
    prefix = f"physics:{archive}" if archive in _PHYSICS else archive
    return f"{prefix}:{sub}" if sub and archive in _PHYSICS else (f"{archive}:{archive}:{sub}" if sub else prefix)


def decode_tex_accents(text: str) -> str:
    def accent(match):
        letter = match.group(2) or match.group(3)
        return unicodedata.normalize("NFC", letter + _ACCENTS[match.group(1)])
    text = re.sub(r"\\([\"'~c`^vuH=.])\s*(?:\{([A-Za-z])\}|([A-Za-z]))", accent, text)
    for command, value in {"o": "ø", "O": "Ø", "l": "ł", "L": "Ł", "ss": "ß", "ae": "æ", "oe": "œ"}.items():
        text = re.sub(r"\\" + command + r"(?![A-Za-z])", lambda _, value=value: value, text)
    return _clean(text.replace("{", "").replace("}", ""))


def parse_oai_authors(text: str) -> list[dict]:
    # Separate author names only outside (possibly nested) affiliation parentheses.
    parts, start, depth = [], 0, 0
    for match in re.finditer(r"[()]|,|\band\b", text):
        token = match.group()
        if token == "(":
            depth += 1
        elif token == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            parts.append(text[start:match.start()])
            start = match.end()
    parts.append(text[start:])
    authors = []
    for part in parts:
        name, affiliations, start, depth = [], [], 0, 0
        for i, char in enumerate(part):
            if char == "(":
                if depth == 0:
                    name.append(part[start:i])
                    start = i + 1
                depth += 1
            elif char == ")" and depth:
                depth -= 1
                if depth == 0:
                    affiliations.append(decode_tex_accents(part[start:i]))
                    start = i + 1
        name.append(part[start:])
        clean_name = decode_tex_accents(" ".join(name))
        if clean_name:
            authors.append({"name": clean_name, "aff": [a for a in affiliations if a]})
    return authors


def _oai_version_date(value: str) -> str:
    if not value.strip():
        return ""
    parsed = parsedate_to_datetime(value.strip())
    return parsed.replace(tzinfo=parsed.tzinfo or UTC).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_oai_record(record_el: ET.Element) -> tuple[dict | None, str | None]:
    header = record_el.find("o:header", OAI_NS)
    stamp = record_el.findtext("o:header/o:datestamp", namespaces=OAI_NS)
    if header is not None and header.get("status") == "deleted":
        return None, stamp
    raw = record_el.find("o:metadata/r:arXivRaw", OAI_NS)
    if raw is None:
        return None, stamp

    def field(name):
        return _clean(raw.findtext(f"r:{name}", namespaces=OAI_NS))

    aid = field("id")
    if not aid:
        return None, stamp
    versions = {}
    for version in raw.findall("r:version", OAI_NS):
        number = int(version.get("version", "v1").removeprefix("v"))
        versions[number] = _oai_version_date(version.findtext("r:date", default="", namespaces=OAI_NS))
    newest = max(versions, default=1)
    cats = field("categories").split()
    return {
        "id": aid, "version": newest, "title": field("title"), "abstract": field("abstract"),
        "authors": parse_oai_authors(field("authors")), "categories": cats,
        "primary_cat": cats[0] if cats else "", "published": versions.get(1, ""),
        "updated": versions.get(newest) or (f"{stamp}T00:00:00Z" if stamp else ""),
        "comment": field("comments"), "journal_ref": field("journal-ref"), "doi": field("doi"),
    }, stamp


class OAITransportError(RuntimeError):
    """Transient failures for which GetRecord may fall back to the Atom API."""


def _retry_after(value: str, attempt: int) -> float:
    try:
        return max(0, float(value))
    except ValueError:
        try:
            return max(0, (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds())
        except (ValueError, TypeError):
            return min(60, 2 ** attempt)


def _oai_get(client: httpx.Client, params: dict) -> ET.Element:
    for attempt in range(4):
        delay = 2 ** attempt
        try:
            response = client.get(OAI_URL, params=params, timeout=90)
        except httpx.TransportError as exc:
            last = type(exc).__name__
        else:
            if response.is_success:
                root = ET.fromstring(response.content)
                error = root.find("o:error", OAI_NS)
                if error is not None and error.get("code") not in {"noRecordsMatch", "idDoesNotExist"}:
                    raise RuntimeError(f"arXiv OAI error {error.get('code')}: {_clean(error.text)}")
                return root
            last = f"HTTP {response.status_code}"
            if response.status_code != 429 and response.status_code < 500:
                raise RuntimeError(f"arXiv OAI failed: {last}")
            delay = _retry_after(response.headers.get("Retry-After", ""), attempt)
        if attempt < 3:
            time.sleep(delay)
    raise OAITransportError(f"arXiv OAI failed after 4 attempts: {last}")


class _OAIRecords:
    """Iterable retaining server harvest dates, including empty/deleted-only pages."""

    def __init__(self, params: dict, client, progress):
        self.params, self.client, self.progress = params, client, progress
        self.response_date = ""
        self.max_datestamp = ""

    def __iter__(self):
        own = self.client is None
        client = self.client or httpx.Client(headers={"User-Agent": UA}, follow_redirects=True)
        params, count = self.params, 0
        try:
            while True:
                root = _oai_get(client, params)
                self.response_date = max(self.response_date, root.findtext("o:responseDate", default="", namespaces=OAI_NS))
                for record in root.findall("o:ListRecords/o:record", OAI_NS):
                    paper, stamp = parse_oai_record(record)
                    self.max_datestamp = max(self.max_datestamp, stamp or "")
                    if paper:
                        count += 1
                        yield paper, stamp
                if self.progress:
                    self.progress(count)
                token = root.findtext("o:ListRecords/o:resumptionToken", default="", namespaces=OAI_NS).strip()
                if not token:
                    break
                params = {"verb": "ListRecords", "resumptionToken": token}
                time.sleep(DELAY)
        finally:
            if own:
                client.close()


def fetch_oai_records(oai_set: str, from_date: str, until_date: str | None = None, *, client=None, progress=None):
    """Yield (paper, datestamp); response_date and max_datestamp remain available after iteration."""
    params = {"verb": "ListRecords", "metadataPrefix": "arXivRaw", "set": oai_set, "from": from_date}
    if until_date:
        params["until"] = until_date
    return _OAIRecords(params, client, progress)


def oai_watermarks() -> dict[str, str]:
    return json.loads(db.kv_get("oai_watermarks") or "{}")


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
       OR (excluded.source = 'arxiv' AND (
           (excluded.doi != '' AND excluded.doi IS NOT papers.doi)
           OR (excluded.journal_ref != '' AND excluded.journal_ref IS NOT papers.journal_ref)
           OR (excluded.comment != '' AND excluded.comment IS NOT papers.comment)
       ))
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
    """Hydrate explicit IDs using OAI GetRecord; Atom is a transient-failure fallback."""
    clean_ids = list(dict.fromkeys(re.sub(r"v\d+$", "", i.strip()) for i in arxiv_ids if i and i.strip()))
    if not clean_ids:
        return []
    out: list[dict] = []
    own = client is None
    cli = client or httpx.Client(headers={"User-Agent": UA}, follow_redirects=True)
    try:
        for index, aid in enumerate(clean_ids):
            if index:
                time.sleep(0.25)
            try:
                root = _oai_get(cli, {"verb": "GetRecord", "identifier": f"oai:arXiv.org:{aid}",
                                      "metadataPrefix": "arXivRaw"})
            except OAITransportError:
                log.warning("arXiv OAI GetRecord unavailable; trying Atom metadata fallback")
                root = _get(cli, {"id_list": aid, "max_results": 1})
                out.extend(p for e in root.findall("a:entry", NS) if (p := parse_entry(e)))
            else:
                for record in root.findall("o:GetRecord/o:record", OAI_NS):
                    paper, _ = parse_oai_record(record)
                    if paper:
                        out.append(paper)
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


def ingest(cats: list[str], since: datetime, until: datetime | None = None, progress=None,
           *, full: bool = False, window_days: int | None = None) -> int:
    """Increment metadata watermarks independently of the submission freshness window.

    `since` is always the submission cutoff; window_days is accepted for callers
    carrying pipeline options, without changing an explicitly supplied cutoff.
    """
    cutoff = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    now = datetime.now(UTC)
    until_day = until.astimezone(UTC).date().isoformat() if until and until < now - timedelta(days=1) else None
    watermarks = oai_watermarks()
    seen_run_ids = set()
    n = 0
    for cat in dict.fromkeys(cats):
        oai_from = (since.date().isoformat() if full or cat not in watermarks else
                    (date.fromisoformat(watermarks[cat]) - timedelta(days=2)).isoformat())
        records = fetch_oai_records(category_to_oai_set(cat), oai_from, until_day,
                                    progress=lambda count, cat=cat: progress and progress(f"{cat} {count}"))
        max_stamp, batch = "", []
        con = db.connect()
        try:
            for paper, stamp in records:
                max_stamp = max(max_stamp, stamp or "")
                categories = paper["categories"]
                if cat not in categories and not ("." not in cat and any(c.startswith(cat + ".") for c in categories)):
                    continue
                if paper["id"] in seen_run_ids:
                    continue
                if paper["published"] < cutoff and not con.execute("SELECT 1 FROM papers WHERE id=?", (paper["id"],)).fetchone():
                    continue
                seen_run_ids.add(paper["id"])
                batch.append({**paper, "authors": json.dumps(paper["authors"], ensure_ascii=False),
                              "categories": " ".join(categories), "added": db.now_iso(), "source": "arxiv"})
                if len(batch) >= 500:
                    n += _upsert_batch(batch)
                    batch = []
            n += _upsert_batch(batch)
        finally:
            con.close()
        # Empty pages still advance via responseDate; failures above never advance this category.
        next_stamp = max(max_stamp, getattr(records, "max_datestamp", ""), getattr(records, "response_date", "")[:10])
        if next_stamp:
            # A deliberately historical harvest must not skip the unrequested interval up to today.
            if until_day:
                next_stamp = min(next_stamp, until_day)
            watermarks[cat] = max(watermarks.get(cat, ""), next_stamp)
            db.kv_set("oai_watermarks", json.dumps(watermarks, sort_keys=True))
        log.info("ingested OAI set %s from %s, total %d", cat, oai_from, n)
    return n
