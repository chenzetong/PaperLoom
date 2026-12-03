"""Key figure + affiliations from arXiv's official HTML version, with SVG/PDF-safe local caching."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import etree

from . import config, db

log = logging.getLogger("paperscroll.fig")
UA = "PaperLoom/2.0 (personal research reader)"
_ALLOWED_FIG_HOSTS = frozenset({"arxiv.org", "export.arxiv.org", "static.arxiv.org", "ar5iv.labs.arxiv.org"})
_NUM_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)")


def is_safe_arxiv_url(url: str | None) -> bool:
    """Restrict figure fetches & redirects strictly to official arXiv/ar5iv HTTPS/HTTP hosts (SSRF guard)."""
    if not url:
        return False
    try:
        p = urlsplit(url)
    except Exception:
        return False
    if p.scheme not in {"https", "http"} or not p.hostname or p.username or p.password:
        return False
    host = p.hostname.lower().rstrip(".")
    return host in _ALLOWED_FIG_HOSTS or host.endswith(".arxiv.org")


# Legacy private alias kept for tests.
_is_safe_arxiv_url = is_safe_arxiv_url


def sanitize_svg_bytes(raw: bytes) -> bytes | None:
    """Sanitize untrusted SVG XML: drop scripts/foreignObject/event attrs/external hrefs; ensure viewBox."""
    if not raw or len(raw) > 15_000_000:
        return None
    try:
        parser = etree.XMLParser(resolve_entities=False, no_network=True, recover=True, huge_tree=False)
        root = etree.fromstring(raw, parser=parser)
    except Exception:
        return None
    if root is None:
        return None
    tag_local = etree.QName(root).localname.lower() if isinstance(root.tag, str) else ""
    if tag_local != "svg":
        return None

    # Strip dangerous subtrees.
    bad_tags = {"script", "foreignobject", "iframe", "object", "embed", "audio", "video"}
    to_remove = []
    for el in root.iter():
        if not isinstance(el.tag, str):
            continue
        lname = etree.QName(el).localname.lower()
        if lname in bad_tags:
            to_remove.append(el)
            continue
        for attr in list(el.attrib.keys()):
            al = etree.QName(attr).localname.lower() if attr.startswith("{") else attr.lower()
            val = (el.attrib.get(attr) or "").strip()
            if al.startswith("on"):
                del el.attrib[attr]
            elif al in {"href", "src"}:
                vl = val.lower()
                if not (vl.startswith("#") or vl.startswith("data:image/")):
                    del el.attrib[attr]
            elif "javascript:" in val.lower() or "vbscript:" in val.lower():
                del el.attrib[attr]
    for el in to_remove:
        parent = el.getparent()
        if parent is not None:
            parent.remove(el)

    # Ensure scalable viewBox when width & height are numeric.
    if not root.get("viewBox") and not root.get("viewbox"):
        mw = _NUM_RE.match(root.get("width") or "")
        mh = _NUM_RE.match(root.get("height") or "")
        if mw and mh:
            w, h = float(mw.group(1)), float(mh.group(1))
            if w > 0 and h > 0:
                root.set("viewBox", f"0 0 {w:g} {h:g}")

    out = etree.tostring(root, encoding="utf-8", xml_declaration=True)
    return out


class _Parser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, str]] = []
        self.fig_depth = None
        self.fig_img = None
        self.first_img = None
        self.aff_depth = None
        self.affs: list[str] = []
        self._buf: list[str] = []
        self.done = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        self.stack.append((tag, cls))
        depth = len(self.stack)
        if tag == "figure" and "ltx_figure" in cls and "ltx_table" not in cls and self.fig_img is None:
            self.fig_depth = depth
        if tag == "img" and a.get("src"):
            src = a["src"]
            if self.fig_depth is not None and self.fig_img is None:
                self.fig_img = src
            if self.first_img is None and "ltx_graphics" in cls:
                self.first_img = src
        elif tag == "object" and a.get("data"):
            obj_type = (a.get("type") or "").lower()
            src = a["data"]
            is_graphic = "ltx_graphics" in cls or "svg" in obj_type or src.lower().endswith((".svg", ".png", ".jpg", ".jpeg", ".webp"))
            if is_graphic:
                if self.fig_depth is not None and self.fig_img is None:
                    self.fig_img = src
                if self.first_img is None and "ltx_graphics" in cls:
                    self.first_img = src
        if self.aff_depth is None and ("ltx_role_affiliation" in cls or "ltx_role_address" in cls):
            self.aff_depth = depth
            self._buf = []
        if tag in ("br",) and self.aff_depth is not None:
            self._buf.append("\n")
        if tag == "img":
            self.stack.pop()  # void element

    def handle_endtag(self, tag):
        if not self.stack:
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                depth = i + 1
                if self.aff_depth is not None and depth <= self.aff_depth:
                    txt = "".join(self._buf)
                    txt = re.sub(r"Affiliation:\s*", "\n", txt.replace("\xa0", " "))
                    txt = re.sub(r"[*†‡§¶∗]\s*(Equal|Corresponding|Project|Work done)[^\n]*", "", txt, flags=re.I)
                    for part in re.split(r"\n|;", txt):
                        part = re.sub(r"^[\s\d*†‡§¶,∗♠♣♡♢♮\[\]()]+", "", part).strip(" ,[]")
                        if 3 < len(part) < 160 and "@" not in part and not re.search(r"[{}\\]", part) and len(re.findall(r"[A-Za-z\u4e00-\u9fff]", part)) >= 4:
                            self.affs.append(part)
                    self.aff_depth = None
                if self.fig_depth is not None and depth <= self.fig_depth:
                    self.fig_depth = None
                del self.stack[i:]
                return

    def handle_data(self, data):
        if self.aff_depth is not None:
            self._buf.append(data)


def parse_html(html: str, base: str) -> tuple[str | None, list[str]]:
    p = _Parser()
    try:
        p.feed(html[:3_000_000])
    except Exception:
        pass
    src = p.fig_img or p.first_img
    url = urljoin(base, src) if src else None
    if url and not is_safe_arxiv_url(url):
        url = None
    affs, seen = [], set()
    for a in p.affs:
        k = a.lower()
        if k not in seen:
            seen.add(k)
            affs.append(a)
    return url, affs[:6]


async def fetch_one(client: httpx.AsyncClient, pid: str) -> None:
    state, fig, affs = 3, None, []
    try:
        r = await client.get(f"https://arxiv.org/html/{pid}", timeout=12)
        if r.status_code == 200 and "ltx_document" in r.text[:200000]:
            fig, affs = parse_html(r.text, str(r.url))
            state = 1 if fig else 2
        elif r.status_code in (404, 200):
            state = 2
    except Exception as ex:
        log.info("html fetch failed %s: %r", pid, ex)
    with db.writer() as w:
        w.execute("UPDATE papers SET fig_state=?, fig_url=?, affiliations=? WHERE id=?",
                  (state, fig, json.dumps(affs, ensure_ascii=False) if affs else None, pid))


async def ensure(pids: list[str]) -> None:
    """Fetch figure/affiliations for papers not yet checked (or errored), in parallel."""
    if not pids:
        return
    con = db.connect()
    try:
        q = ",".join("?" * len(pids))
        todo = [r["id"] for r in con.execute(f"SELECT id FROM papers WHERE id IN ({q}) AND fig_state IN (0,3)", pids)]
    finally:
        con.close()
    if not todo:
        return
    async with httpx.AsyncClient(headers={"User-Agent": UA}, follow_redirects=True) as client:
        await asyncio.gather(*(fetch_one(client, p) for p in todo))


def _safe(pid: str) -> str:
    return re.sub(r"[^0-9A-Za-z._-]", "_", pid)


def _rasterize_pdf_bytes(data: bytes) -> bytes | None:
    try:
        import pymupdf
        doc = pymupdf.open(stream=data, filetype="pdf")
        try:
            if doc.page_count < 1:
                return None
            pix = doc[0].get_pixmap(dpi=180, alpha=False)
            return pix.tobytes("jpeg", jpg_quality=85)
        finally:
            doc.close()
    except Exception:
        return None


async def image_payload(pid: str) -> tuple[bytes, str] | None:
    """Return (bytes, media_type) of the key figure (JPEG or sanitized SVG), cached on disk."""
    fig_dir = config.fig_dir()
    fig_dir.mkdir(parents=True, exist_ok=True)
    jpg_path = fig_dir / f"{_safe(pid)}.jpg"
    svg_path = fig_dir / f"{_safe(pid)}.svg"
    if jpg_path.exists():
        return jpg_path.read_bytes(), "image/jpeg"
    if svg_path.exists():
        return svg_path.read_bytes(), "image/svg+xml"

    con = db.connect()
    try:
        row = con.execute("SELECT fig_url FROM papers WHERE id=?", (pid,)).fetchone()
    finally:
        con.close()
    if not row or not row["fig_url"] or not is_safe_arxiv_url(row["fig_url"]):
        return None
    target_url = row["fig_url"]
    async with httpx.AsyncClient(headers={"User-Agent": UA}, follow_redirects=False) as client:
        r = None
        for _ in range(4):
            if not is_safe_arxiv_url(target_url):
                return None
            try:
                r = await client.get(target_url, timeout=20)
            except Exception:
                return None
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                target_url = urljoin(str(r.url), r.headers["location"])
                continue
            break
        if r is None or r.status_code != 200:
            return None

    data = r.content
    ct = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
    head = data[:256].lstrip()

    # Handle vector SVG (e.g. arXiv HTML <object data="...svg">).
    if ct == "image/svg+xml" or target_url.lower().endswith(".svg") or head.startswith((b"<svg", b"<?xml")):
        clean = sanitize_svg_bytes(data)
        if clean:
            svg_path.write_bytes(clean)
            return clean, "image/svg+xml"
        return None

    # Handle embedded PDF figures via PyMuPDF rasterization.
    if ct == "application/pdf" or data.startswith(b"%PDF-"):
        jpg = _rasterize_pdf_bytes(data)
        if jpg:
            jpg_path.write_bytes(jpg)
            return jpg, "image/jpeg"
        return None

    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data))
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
        im.thumbnail((1280, 1280))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=84, optimize=True)
        out_bytes = out.getvalue()
    except Exception:
        return None
    jpg_path.write_bytes(out_bytes)
    return out_bytes, "image/jpeg"


async def image_bytes(pid: str) -> bytes | None:
    """Backward-compatible helper returning raw bytes of the cached key figure."""
    res = await image_payload(pid)
    return res[0] if res else None
