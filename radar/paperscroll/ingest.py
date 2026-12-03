"""Native PaperLoom arXiv document compiler & bulletproof figure asset pipeline.

Zero external sidecar or TeXLive required:
- Tier 1 (Primary): Official arXiv HTML (LaTeXML) -> ar5iv fallback.
  Captures <img>, <object type="image/svg+xml">, <embed>, inline <svg>, and subfigure panels,
  normalizing all assets into browser-guaranteed local PNG/JPEG/WebP/sanitized SVG.
- Automatic PDF Figure Backfill: If any HTML figure lacks a resolved image, downloads the
  official arXiv PDF once and crops/rasterizes the exact figure region via PyMuPDF.
- Tier 2 (Universal Fallback): Full PyMuPDF structured PDF extraction (column-aware sections,
  de-hyphenated paragraphs, figure crops, and references) so 100% of arXiv papers are readable.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from html import escape as html_escape
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
import pymupdf
from bs4 import BeautifulSoup, NavigableString, Tag
from PIL import Image

from . import arxiv, config, db, figures

log = logging.getLogger("paperscroll.ingest")
UA = "PaperLoom/2.0 (native paper reader)"

_ARXIV_ID_RE = re.compile(r"\b(\d{4}\.\d{4,5})(?:v\d+)?\b")
_DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s,;\"'<>]+)\b")
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
_FIG_NUM_RE = re.compile(r"(?:Figure|Fig\.?)\s*([A-Z]?\d+(?:\.\d+)?)", re.IGNORECASE)
_SEC_HEADING_RE = re.compile(
    r"^(?:(?:Appendix\s+)?[A-Z0-9]+(?:\.\d+)*\.?\s+\S+|Abstract|Introduction|Related Work|"
    r"Background|Method(?:s|ology)?|Approach|Experiments?|Results?|Evaluation|Discussion|"
    r"Conclusion(?:s)?|Limitations?|Broader Impact|Ethics Statement|Acknowledgments?|References)$",
    re.IGNORECASE,
)
_DATA_URI_RE = re.compile(r"^data:([^;,]+)(;base64)?,(.*)$", re.DOTALL | re.IGNORECASE)


def paper_id_for(arxiv_id: str, version: str | int | None = None) -> str:
    bare = re.sub(r"v\d+$", "", (arxiv_id or "").strip(), flags=re.IGNORECASE)
    safe_bare = bare.replace("/", "__")
    ver_str = normalize_version(version)
    return f"{safe_bare}{ver_str}"


def normalize_version(version: str | int | None) -> str:
    if version is None or version == "":
        return "v1"
    s = str(version).strip().lower()
    if s.startswith("v") and s[1:].isdigit():
        return f"v{max(1, int(s[1:]))}"
    if s.isdigit():
        return f"v{max(1, int(s))}"
    return "v1"


def asset_dir_for(paper_id: str) -> Path:
    d = config.reader_assets_dir() / paper_id
    d.mkdir(parents=True, exist_ok=True)
    return d


# ------------------------------------------------------------------ HTTP helpers (SSRF guarded)

def _safe_get(client: httpx.Client, url: str, *, timeout: float = 25.0) -> httpx.Response | None:
    target = url
    for _ in range(5):
        if not figures.is_safe_arxiv_url(target):
            log.warning("Blocked non-arXiv asset URL: %s", target)
            return None
        try:
            r = client.get(target, timeout=timeout, follow_redirects=False)
        except Exception as ex:
            log.debug("Fetch failed for %s: %r", target, ex)
            return None
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
            target = urljoin(str(r.url), r.headers["location"])
            continue
        return r
    return None


# ------------------------------------------------------------------ Bulletproof Asset Normalizer

def _normalize_and_save_asset(
    raw_bytes: bytes,
    *,
    content_type: str,
    source_hint: str,
    dest_dir: Path,
    stem: str,
) -> dict[str, Any] | None:
    """Convert any raw figure payload (SVG/PDF/PNG/JPEG/WebP/TIFF/CMYK) into a browser-safe local file."""
    if not raw_bytes or len(raw_bytes) > 25_000_000:
        return None
    ct = (content_type or "").split(";")[0].strip().lower()
    hint_lower = (source_hint or "").lower()
    head = raw_bytes[:512].lstrip()

    # 1. Vector SVG (never wrap in PDF/raster unless broken; strip dangerous tags, ensure viewBox)
    if (
        ct == "image/svg+xml"
        or hint_lower.endswith(".svg")
        or head.startswith(b"<svg")
        or (head.startswith(b"<?xml") and b"<svg" in raw_bytes[:4096])
    ):
        clean = figures.sanitize_svg_bytes(raw_bytes)
        if not clean:
            return None
        fname = f"{stem}.svg"
        (dest_dir / fname).write_bytes(clean)
        return {"path": fname, "mime_type": "image/svg+xml", "width": None, "height": None}

    # 2. Embedded PDF figure -> rasterize cleanly via PyMuPDF to 220 DPI PNG (never feed PDF to <img>!)
    if ct == "application/pdf" or hint_lower.endswith(".pdf") or raw_bytes.startswith(b"%PDF-"):
        try:
            doc = pymupdf.open(stream=raw_bytes, filetype="pdf")
            try:
                if doc.page_count < 1:
                    return None
                pix = doc[0].get_pixmap(dpi=220, alpha=False)
                if pix.width < 20 or pix.height < 20:
                    return None
                fname = f"{stem}.png"
                pix.save(str(dest_dir / fname))
                return {"path": fname, "mime_type": "image/png", "width": pix.width, "height": pix.height}
            finally:
                doc.close()
        except Exception as ex:
            log.debug("PDF figure rasterization failed (%s): %r", source_hint, ex)
            return None

    # 3. Raster image (PNG / JPEG / WebP / GIF / TIFF / CMYK) -> Pillow validation & web-safe normalization
    try:
        im = Image.open(io.BytesIO(raw_bytes))
        im.load()
        w, h = im.size
        if max(w, h) < 24 or (w * h) < 400:
            return None  # ignore tiny icons / LaTeXML spacer graphics

        fmt = (im.format or "").upper()
        # Keep animated GIFs intact if small and valid.
        if fmt == "GIF" and getattr(im, "is_animated", False):
            fname = f"{stem}.gif"
            (dest_dir / fname).write_bytes(raw_bytes)
            return {"path": fname, "mime_type": "image/gif", "width": w, "height": h}

        # Cap extreme pixel dimensions so iOS Safari never runs out of texture memory.
        max_dim = 2400
        if max(w, h) > max_dim:
            im.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
            w, h = im.size

        has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
        if fmt == "JPEG" and im.mode == "RGB" and max(w, h) <= max_dim:
            fname = f"{stem}.jpg"
            out = io.BytesIO()
            im.save(out, "JPEG", quality=88, optimize=True)
            (dest_dir / fname).write_bytes(out.getvalue())
            return {"path": fname, "mime_type": "image/jpeg", "width": w, "height": h}

        if has_alpha:
            im = im.convert("RGBA")
            fname = f"{stem}.png"
            out = io.BytesIO()
            im.save(out, "PNG", optimize=True)
            (dest_dir / fname).write_bytes(out.getvalue())
            return {"path": fname, "mime_type": "image/png", "width": w, "height": h}

        im = im.convert("RGB")
        # Prefer lossless PNG for crisp charts/diagrams, JPEG only for very large photographic images.
        out = io.BytesIO()
        im.save(out, "PNG", optimize=True)
        png_bytes = out.getvalue()
        if len(png_bytes) > 1_800_000:
            jpg_out = io.BytesIO()
            im.save(jpg_out, "JPEG", quality=88, optimize=True)
            fname = f"{stem}.jpg"
            (dest_dir / fname).write_bytes(jpg_out.getvalue())
            return {"path": fname, "mime_type": "image/jpeg", "width": w, "height": h}
        fname = f"{stem}.png"
        (dest_dir / fname).write_bytes(png_bytes)
        return {"path": fname, "mime_type": "image/png", "width": w, "height": h}
    except Exception as ex:
        log.debug("Raster asset normalization failed (%s): %r", source_hint, ex)
        return None


def _fetch_or_decode_asset(
    client: httpx.Client,
    spec: dict[str, Any],
    dest_dir: Path,
    stem: str,
) -> dict[str, Any] | None:
    kind = spec.get("kind")
    if kind == "inline_svg":
        svg_text = spec.get("svg") or ""
        if not svg_text:
            return None
        res = _normalize_and_save_asset(
            svg_text.encode("utf-8"),
            content_type="image/svg+xml",
            source_hint="inline.svg",
            dest_dir=dest_dir,
            stem=stem,
        )
        if res and spec.get("caption"):
            res["caption"] = spec["caption"]
        return res

    url = (spec.get("url") or "").strip()
    if not url:
        return None
    if url.lower().startswith("data:"):
        m = _DATA_URI_RE.match(url)
        if not m:
            return None
        mime, is_b64, payload = m.group(1), bool(m.group(2)), m.group(3)
        try:
            raw = base64.b64decode(payload) if is_b64 else payload.encode("utf-8")
        except Exception:
            return None
        res = _normalize_and_save_asset(raw, content_type=mime, source_hint=mime, dest_dir=dest_dir, stem=stem)
        if res and spec.get("caption"):
            res["caption"] = spec["caption"]
        return res

    # Remote arXiv / ar5iv asset with 1 retry.
    r = _safe_get(client, url, timeout=25.0)
    if r is None or r.status_code != 200:
        r = _safe_get(client, url, timeout=30.0)
    if r is None or r.status_code != 200:
        return None
    res = _normalize_and_save_asset(
        r.content,
        content_type=r.headers.get("content-type") or spec.get("mime_hint") or "",
        source_hint=url,
        dest_dir=dest_dir,
        stem=stem,
    )
    if res and spec.get("caption"):
        res["caption"] = spec["caption"]
    return res


# ------------------------------------------------------------------ LaTeXML HTML Parser (Tier 1)

def _clean_tex(tex: str) -> str:
    s = (tex or "").strip()
    s = re.sub(r"^\$+|\$+$", "", s).strip()
    s = re.sub(r"^\\displaystyle\s*", "", s).strip()
    s = re.sub(r"\s+", " ", s)
    return s


def _text_with_math(node: Tag | NavigableString | None, *, skip_classes: set[str] | None = None) -> str:
    """Extract clean readable text while converting <math> elements to $...$ using LaTeXML x-tex annotations."""
    if node is None:
        return ""
    if isinstance(node, NavigableString):
        return str(node)

    cls = set(node.get("class") or [])
    if skip_classes and (cls & skip_classes):
        return ""
    name = (node.name or "").lower()
    if name in {"script", "style", "noscript"}:
        return ""
    if name == "math":
        ann = node.find("annotation", attrs={"encoding": "application/x-tex"})
        if ann and ann.get_text():
            tex = _clean_tex(ann.get_text())
            if tex:
                return f"${tex}$"
        fallback = re.sub(r"\s+", " ", node.get_text(" ", strip=True))
        return f"${fallback}$" if fallback else ""
    if name == "br":
        return "\n"

    parts = [_text_with_math(child, skip_classes=skip_classes) for child in node.children]
    out = "".join(parts)
    if name in {"p", "div", "li"}:
        out = out.strip()
    return out


def _collapse_ws(text: str) -> str:
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    # Clean stray spaces before punctuation introduced by inline tags
    text = re.sub(r" +([,.;:!?\)])", r"\1", text)
    text = re.sub(r"\( +", "(", text)
    return text.strip()


def _extract_equation_tex(eq_tag: Tag) -> tuple[str, str]:
    """Extract display LaTeX and optional equation number from ltx_equation / ltx_eqn_table."""
    tag_el = eq_tag.select_one(".ltx_tag_equation, .ltx_tag_eqn")
    eq_num = _collapse_ws(tag_el.get_text(" ", strip=True)) if tag_el else ""
    eq_num = eq_num.strip("()")

    rows = eq_tag.select("tr.ltx_eqn_row, tr.ltx_equation")
    row_tex: list[str] = []
    if rows:
        for tr in rows:
            cell_tex = []
            for m in tr.select("math"):
                ann = m.find("annotation", attrs={"encoding": "application/x-tex"})
                t = _clean_tex(ann.get_text() if ann else m.get_text(" ", strip=True))
                if t:
                    cell_tex.append(t)
            if cell_tex:
                row_tex.append(" & ".join(cell_tex) if len(cell_tex) > 1 else cell_tex[0])
    if not row_tex:
        for m in eq_tag.select("math"):
            ann = m.find("annotation", attrs={"encoding": "application/x-tex"})
            t = _clean_tex(ann.get_text() if ann else m.get_text(" ", strip=True))
            if t:
                row_tex.append(t)

    if len(row_tex) > 1:
        tex = "\\begin{aligned}\n" + " \\\\\n".join(row_tex) + "\n\\end{aligned}"
    elif row_tex:
        tex = row_tex[0]
    else:
        tex = _collapse_ws(eq_tag.get_text(" ", strip=True))
    return tex, eq_num


def _collect_visual_specs(container: Tag, base_url: str, *, caption: str = "") -> list[dict[str, Any]]:
    """Collect every visual element (<img>, <object data>, <embed>, inline <svg>) inside a figure/panel."""
    specs: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    def _add(spec: dict[str, Any], dedup_key: str) -> None:
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        if caption and not spec.get("caption"):
            spec["caption"] = caption
        specs.append(spec)

    for el in container.find_all(["img", "object", "embed", "svg"]):
        tag = el.name.lower()
        if tag == "svg":
            # Skip nested SVGs inside another SVG or tiny UI icons
            if el.find_parent("svg") is not None:
                continue
            svg_str = str(el)
            if len(svg_str) < 80:
                continue
            h = hashlib.sha1(svg_str.encode("utf-8", errors="ignore")).hexdigest()[:16]
            _add({"kind": "inline_svg", "svg": svg_str}, f"svg:{h}")
        elif tag == "img":
            src = (el.get("src") or el.get("data-src") or "").strip()
            if not src or "arxiv-logo" in src.lower():
                continue
            full = src if src.lower().startswith("data:") else urljoin(base_url, src)
            _add({"kind": "url", "url": full, "mime_hint": ""}, f"url:{full}")
        elif tag in {"object", "embed"}:
            src = (el.get("data") or el.get("src") or "").strip()
            mime = (el.get("type") or "").strip().lower()
            cls = " ".join(el.get("class") or [])
            if not src:
                continue
            if (
                "ltx_graphics" in cls
                or mime.startswith("image/")
                or mime == "application/pdf"
                or src.lower().endswith((".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".pdf"))
            ):
                full = src if src.lower().startswith("data:") else urljoin(base_url, src)
                _add({"kind": "url", "url": full, "mime_hint": mime}, f"url:{full}")
    return specs


def _extract_figure_block(fig_tag: Tag, base_url: str) -> tuple[str, str, list[dict[str, Any]]]:
    """Extract (display_number, caption, visual_specs) from a top-level figure.ltx_figure."""
    # Main caption is the figcaption belonging to THIS figure, not nested subfigure panels.
    main_cap_tag = None
    for fc in fig_tag.find_all("figcaption"):
        if fc.find_parent("figure") == fig_tag:
            main_cap_tag = fc
            break

    disp_num = ""
    if main_cap_tag:
        tag_span = main_cap_tag.select_one(".ltx_tag_figure, .ltx_tag")
        if tag_span:
            m = _FIG_NUM_RE.search(tag_span.get_text(" ", strip=True))
            if m:
                disp_num = m.group(1)
        caption = _collapse_ws(_text_with_math(main_cap_tag))
    else:
        caption = ""
    if not disp_num and caption:
        m = _FIG_NUM_RE.search(caption)
        if m:
            disp_num = m.group(1)

    specs: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    panels = [
        p for p in fig_tag.select("figure.ltx_figure_panel, figure.ltx_figure")
        if p != fig_tag
    ]
    for panel in panels:
        p_cap_tag = panel.find("figcaption")
        p_cap = _collapse_ws(_text_with_math(p_cap_tag)) if p_cap_tag else ""
        for sp in _collect_visual_specs(panel, base_url, caption=p_cap):
            k = sp.get("url") or hashlib.sha1((sp.get("svg") or "").encode()).hexdigest()
            if k not in seen_urls:
                seen_urls.add(k)
                specs.append(sp)

    for sp in _collect_visual_specs(fig_tag, base_url):
        k = sp.get("url") or hashlib.sha1((sp.get("svg") or "").encode()).hexdigest()
        if k not in seen_urls:
            seen_urls.add(k)
            specs.append(sp)

    return disp_num, caption, specs


def _extract_table_block(tbl_fig: Tag, base_url: str) -> dict[str, Any]:
    """Extract clean sanitized HTML table + plain rows + caption + any embedded graphics."""
    cap_tag = None
    for fc in tbl_fig.find_all("figcaption"):
        if fc.find_parent("figure") == tbl_fig:
            cap_tag = fc
            break
    disp_num = ""
    if cap_tag:
        tag_span = cap_tag.select_one(".ltx_tag_table, .ltx_tag")
        if tag_span:
            m = re.search(r"([A-Z]?\d+(?:\.\d+)?)", tag_span.get_text(" ", strip=True))
            if m:
                disp_num = m.group(1)
        caption = _collapse_ws(_text_with_math(cap_tag))
    else:
        caption = ""

    tables = tbl_fig.select("table.ltx_tabular, table")
    rows_plain: list[list[str]] = []
    html_parts: list[str] = []
    if tables:
        main_tbl = tables[0]
        html_parts.append('<table class="r-table">')
        for ri, tr in enumerate(main_tbl.find_all("tr")):
            # Ignore nested layout tables
            if tr.find_parent("table") != main_tbl:
                continue
            cells = tr.find_all(["th", "td"], recursive=False)
            if not cells:
                continue
            row_txt: list[str] = []
            row_html: list[str] = []
            in_thead = tr.find_parent("thead") is not None
            for cell in cells:
                ctext = _collapse_ws(_text_with_math(cell))
                row_txt.append(ctext)
                tag = "th" if (cell.name == "th" or in_thead or ri == 0) else "td"
                attrs = []
                for span_attr in ("colspan", "rowspan"):
                    val = cell.get(span_attr)
                    if val and str(val).isdigit() and 1 < int(val) <= 30:
                        attrs.append(f'{span_attr}="{int(val)}"')
                attr_s = (" " + " ".join(attrs)) if attrs else ""
                row_html.append(f"<{tag}{attr_s}>{html_escape(ctext)}</{tag}>")
            if any(row_txt):
                rows_plain.append(row_txt)
                html_parts.append("<tr>" + "".join(row_html) + "</tr>")
        html_parts.append("</table>")

    visual_specs = _collect_visual_specs(tbl_fig, base_url)
    return {
        "display_number": disp_num,
        "caption": caption,
        "rows": rows_plain,
        "table_html": "".join(html_parts) if rows_plain else "",
        "visual_specs": visual_specs,
    }


def _extract_bibliography(soup: BeautifulSoup) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for idx, li in enumerate(soup.select("li.ltx_bibitem, .ltx_biblist > li"), start=1):
        tag_el = li.select_one(".ltx_tag_bibitem, .ltx_tag")
        marker = _collapse_ws(tag_el.get_text(" ", strip=True)) if tag_el else f"[{idx}]"
        raw = _collapse_ws(li.get_text(" ", strip=True))
        if not raw or len(raw) < 8:
            continue
        hrefs = [a.get("href") or "" for a in li.select("a[href]")]
        joined_links = " ".join(hrefs)
        aid_m = _ARXIV_ID_RE.search(joined_links) or _ARXIV_ID_RE.search(raw)
        doi_m = _DOI_RE.search(joined_links) or _DOI_RE.search(raw)
        yr_m = _YEAR_RE.search(raw)
        url = next((h for h in hrefs if h.startswith(("http://", "https://"))), "")
        entries.append({
            "key": li.get("id") or f"bib_{idx}",
            "marker": marker,
            "raw_text": raw[:800],
            "title": raw[:240],
            "year": yr_m.group(1) if yr_m else "",
            "arxiv_id": aid_m.group(1) if aid_m else "",
            "doi": doi_m.group(1).rstrip(".,)") if doi_m else "",
            "url": url,
        })
    return entries[:300]


def parse_arxiv_html(
    html: str,
    base_url: str,
    *,
    paper_id: str,
    client: httpx.Client,
    dest_dir: Path,
) -> dict[str, Any]:
    """Parse arXiv/ar5iv LaTeXML HTML into structured blocks, outline, bibliography, and local assets."""
    soup = BeautifulSoup(html, "lxml")
    doc_root = soup.select_one("article.ltx_document") or soup.select_one(".ltx_page_content") or soup.body
    if doc_root is None:
        return {"blocks": [], "outline": [], "bibliography": [], "figure_specs": []}

    title_el = doc_root.select_one("h1.ltx_title_document")
    title = _collapse_ws(_text_with_math(title_el)) if title_el else ""
    authors = [
        _collapse_ws(a.get_text(" ", strip=True))
        for a in doc_root.select(".ltx_authors .ltx_personname")
        if _collapse_ws(a.get_text(" ", strip=True))
    ]
    abs_el = doc_root.select_one("div.ltx_abstract")
    abstract = ""
    if abs_el:
        abstract = _collapse_ws(_text_with_math(abs_el, skip_classes={"ltx_title_abstract"}))

    blocks: list[dict[str, Any]] = []
    outline: list[dict[str, Any]] = []
    pending_figure_jobs: list[tuple[int, list[dict[str, Any]]]] = []
    seq = 0

    def _emit(
        btype: str,
        source_text: str,
        payload: dict[str, Any],
        *,
        heading_level: int | None = None,
        display_number: str | None = None,
    ) -> int:
        nonlocal seq
        seq += 1
        bid = f"b{seq:04d}"
        blk = {
            "seq": seq,
            "block_id": bid,
            "block_type": btype,
            "heading_level": heading_level,
            "display_number": display_number or "",
            "source_text": source_text,
            "render_payload": payload,
        }
        blocks.append(blk)
        if btype == "SECTION":
            outline.append({
                "id": bid,
                "title": payload.get("title") or source_text,
                "heading_level": heading_level or 1,
                "display_number": display_number or "",
            })
        return len(blocks) - 1

    def _walk(container: Tag) -> None:
        for child in container.children:
            if not isinstance(child, Tag):
                continue
            tag = (child.name or "").lower()
            cls = set(child.get("class") or [])

            # Skip front-matter already captured in header, nav, and footnotes.
            if cls & {"ltx_abstract", "ltx_authors", "ltx_dates", "ltx_title_document", "ltx_page_header", "ltx_page_footer", "ltx_TOC"}:
                continue
            if tag in {"nav", "header", "footer", "script", "style"}:
                continue

            # Bibliography section -> handled at end
            if "ltx_bibliography" in cls or tag == "section" and "ltx_bibliography" in cls:
                continue

            # Section / Subsection / Appendix containers
            if tag == "section" or (cls & {"ltx_section", "ltx_subsection", "ltx_subsubsection", "ltx_appendix", "ltx_chapter"}):
                heading = child.find(["h1", "h2", "h3", "h4", "h5", "h6"], recursive=False)
                if heading:
                    tag_span = heading.select_one(".ltx_tag")
                    disp = _collapse_ws(tag_span.get_text(" ", strip=True)) if tag_span else ""
                    htitle = _collapse_ws(_text_with_math(heading, skip_classes={"ltx_tag"}))
                    lvl = 1
                    if "ltx_subsection" in cls or heading.name == "h3":
                        lvl = 2
                    elif "ltx_subsubsection" in cls or heading.name in {"h4", "h5", "h6"}:
                        lvl = 3
                    if htitle:
                        _emit("SECTION", htitle, {"title": htitle}, heading_level=lvl, display_number=disp)
                _walk(child)
                continue

            # Table float
            if tag == "figure" and "ltx_table" in cls:
                tdata = _extract_table_block(child, base_url)
                vspecs = tdata.pop("visual_specs", [])
                if tdata["rows"] or tdata["caption"] or vspecs:
                    idx = _emit(
                        "TABLE",
                        tdata["caption"] or f"Table {tdata['display_number']}".strip(),
                        tdata,
                        display_number=tdata["display_number"],
                    )
                    if vspecs:
                        pending_figure_jobs.append((idx, vspecs))
                continue

            # Algorithm float
            if (tag == "figure" and "ltx_float_algorithm" in cls) or "ltx_algorithm" in cls:
                cap = child.find("figcaption")
                head = _collapse_ws(_text_with_math(cap)) if cap else "Algorithm"
                body = _collapse_ws(_text_with_math(child, skip_classes={"ltx_caption"}))
                if body:
                    _emit("ALGORITHM", body, {"display_name": "Algorithm", "title": head})
                continue

            # Figure float (top-level only!)
            if tag == "figure" and "ltx_figure" in cls and "ltx_figure_panel" not in cls:
                disp, cap, vspecs = _extract_figure_block(child, base_url)
                idx = _emit(
                    "FIGURE",
                    cap or (f"Figure {disp}" if disp else "Figure"),
                    {"caption": cap, "display_number": disp, "assets": [], "missing_assets": []},
                    display_number=disp,
                )
                pending_figure_jobs.append((idx, vspecs))
                continue

            # Display equation
            if (cls & {"ltx_equation", "ltx_eqn_table", "ltx_equationgroup"}) or (tag == "table" and "ltx_eqn_table" in cls):
                tex, eq_num = _extract_equation_tex(child)
                if tex:
                    _emit("EQUATION", tex, {"latex": tex, "display_number": eq_num}, display_number=eq_num)
                continue

            # Theorem / Lemma / Proposition / Proof
            if cls & {"ltx_theorem", "ltx_proof"}:
                head_el = child.select_one(".ltx_title_theorem, .ltx_title_proof, h6")
                head = _collapse_ws(_text_with_math(head_el)) if head_el else ("Proof" if "ltx_proof" in cls else "Theorem")
                body = _collapse_ws(_text_with_math(child, skip_classes={"ltx_title_theorem", "ltx_title_proof"}))
                if body:
                    _emit("THEOREM", body, {"display_name": head, "title": ""})
                continue

            # Code / verbatim listing
            if cls & {"ltx_listing", "ltx_verbatim"} or tag == "pre":
                code_txt = child.get_text("\n").strip()
                if code_txt:
                    _emit("CODE", code_txt, {"code": code_txt})
                continue

            # Lists
            if tag in {"ul", "ol"} and (cls & {"ltx_itemize", "ltx_enumerate"} or not (cls & {"ltx_biblist"})):
                items = [
                    _collapse_ws(_text_with_math(li))
                    for li in child.find_all("li", recursive=False)
                    if _collapse_ws(_text_with_math(li))
                ]
                if items:
                    env = "enumerate" if tag == "ol" else "itemize"
                    _emit("LIST", "\n".join(items), {"environment": env, "items": items})
                continue

            # Paragraph containers (LaTeXML often nests figures/equations/lists INSIDE div.ltx_para!)
            if tag == "div" and (cls & {"ltx_para", "ltx_logical-block", "ltx_paragraph", "ltx_subparagraph"}):
                # Check if direct heading exists (e.g. \paragraph{Title.})
                phead = child.find(["h4", "h5", "h6"], recursive=False)
                if phead:
                    htitle = _collapse_ws(_text_with_math(phead))
                    if htitle:
                        _emit("SECTION", htitle, {"title": htitle}, heading_level=3)
                _walk(child)
                continue

            if tag == "p" or "ltx_p" in cls:
                # If a <p> accidentally wraps block figures/equations, walk children instead.
                if child.find(["figure", "table"]):
                    _walk(child)
                    continue
                txt = _collapse_ws(_text_with_math(child))
                if txt and len(txt) >= 2:
                    _emit("PARAGRAPH", txt, {"text": txt})
                continue

            # Generic wrapper divs/spans containing deeper structure
            if tag in {"div", "main", "article"}:
                _walk(child)

    _walk(doc_root)
    bibliography = _extract_bibliography(soup)
    if bibliography:
        _emit("BIBLIOGRAPHY", f"References ({len(bibliography)})", {"count": len(bibliography)})

    # Download & normalize all figure assets concurrently!
    flat_tasks: list[tuple[int, int, dict[str, Any]]] = []
    for blk_idx, vspecs in pending_figure_jobs:
        for vi, sp in enumerate(vspecs):
            flat_tasks.append((blk_idx, vi, sp))

    results_by_block: dict[int, list[tuple[int, dict[str, Any]]]] = {}
    if flat_tasks:
        def _worker(task: tuple[int, int, dict[str, Any]]):
            bidx, vi, sp = task
            bid = blocks[bidx]["block_id"]
            stem = f"{bid}_{vi}"
            return bidx, vi, _fetch_or_decode_asset(client, sp, dest_dir, stem)

        with ThreadPoolExecutor(max_workers=6) as pool:
            for bidx, vi, asset in pool.map(_worker, flat_tasks):
                if asset:
                    results_by_block.setdefault(bidx, []).append((vi, asset))

    for blk_idx, _vspecs in pending_figure_jobs:
        saved = [a for _, a in sorted(results_by_block.get(blk_idx, []), key=lambda x: x[0])]
        blocks[blk_idx]["render_payload"]["assets"] = saved

    return {
        "title": title,
        "abstract": abstract,
        "authors": authors,
        "blocks": blocks,
        "outline": outline,
        "bibliography": bibliography,
    }


# ------------------------------------------------------------------ PyMuPDF PDF Figure Backfill & Tier 2 Fallback

def _ensure_local_pdf(client: httpx.Client, arxiv_id: str, version: str, dest_dir: Path) -> Path | None:
    pdf_path = dest_dir / "paper.pdf"
    if pdf_path.exists() and pdf_path.stat().st_size > 1024:
        return pdf_path
    bare = re.sub(r"v\d+$", "", arxiv_id, flags=re.IGNORECASE)
    for url in (f"https://arxiv.org/pdf/{bare}{version}.pdf", f"https://arxiv.org/pdf/{bare}.pdf"):
        r = _safe_get(client, url, timeout=45.0)
        if r is not None and r.status_code == 200 and r.content.startswith(b"%PDF-"):
            pdf_path.write_bytes(r.content)
            return pdf_path
    return None


def _crop_figure_from_pdf_doc(
    doc: pymupdf.Document,
    *,
    fig_num: str,
    caption_hint: str,
    dest_dir: Path,
    stem: str,
) -> dict[str, Any] | None:
    """Locate 'Figure N' / 'Fig. N' in the official PDF and render its crisp graphic region to PNG."""
    queries = []
    if fig_num:
        queries.extend([f"Figure {fig_num}:", f"Figure {fig_num}.", f"Fig. {fig_num}:", f"Fig. {fig_num}.", f"Figure {fig_num} "])
    if caption_hint:
        # Use a distinctive snippet from the caption as fallback search needle
        clean_cap = re.sub(r"\$[^$]+\$", " ", caption_hint)
        clean_cap = re.sub(r"^(?:Figure|Fig\.?)\s*[A-Z]?\d+[:.]?\s*", "", clean_cap, flags=re.IGNORECASE).strip()
        words = clean_cap.split()
        if len(words) >= 4:
            queries.append(" ".join(words[:6]))

    found_page = None
    cap_rect = None
    for page in doc:
        for q in queries:
            rects = page.search_for(q)
            if rects:
                found_page = page
                cap_rect = rects[0]
                break
        if found_page is not None:
            break

    if found_page is None or cap_rect is None:
        return None

    pw, ph = found_page.rect.width, found_page.rect.height
    margin = 18.0
    # Determine whether caption sits in single column or spans page width
    is_left_col = cap_rect.x1 < pw * 0.54
    is_right_col = cap_rect.x0 > pw * 0.46

    # Collect visual bounding boxes (images + vector drawings) above the caption on the same page
    visual_rects: list[pymupdf.Rect] = []
    for img in found_page.get_images(full=True):
        try:
            for r in found_page.get_image_rects(img[0]):
                if r.width >= 24 and r.height >= 24 and r.y1 <= cap_rect.y0 + 20:
                    visual_rects.append(r)
        except Exception:
            pass
    for d in found_page.get_drawings():
        r = d.get("rect")
        if r and r.width >= 12 and r.height >= 12 and r.y1 <= cap_rect.y0 + 16:
            # Skip full-page frames or thin header rules
            if r.width < pw * 0.96 and r.height < ph * 0.85:
                visual_rects.append(r)

    # Filter visual rects horizontally if clearly single-column
    if is_left_col:
        col_rects = [r for r in visual_rects if r.x0 < pw * 0.56]
        if col_rects:
            visual_rects = col_rects
    elif is_right_col:
        col_rects = [r for r in visual_rects if r.x1 > pw * 0.44]
        if col_rects:
            visual_rects = col_rects

    # Keep only rects reasonably near above the caption (within 58% of page height above caption)
    nearby = [r for r in visual_rects if r.y0 >= max(margin, cap_rect.y0 - ph * 0.62)]
    if nearby:
        x0 = max(margin, min(r.x0 for r in nearby) - 10)
        y0 = max(margin, min(r.y0 for r in nearby) - 10)
        x1 = min(pw - margin, max(r.x1 for r in nearby) + 10)
        y1 = min(ph - margin, max(max(r.y1 for r in nearby) + 8, cap_rect.y0 - 2))
    else:
        # Clean band above caption (or below if caption sits near top of page)
        if cap_rect.y0 > ph * 0.24:
            x0 = margin if not is_right_col else pw * 0.48
            x1 = (pw - margin) if not is_left_col else pw * 0.52
            y0 = max(margin, cap_rect.y0 - ph * 0.40)
            y1 = cap_rect.y0 + 4
        else:
            x0, x1 = margin, pw - margin
            y0 = cap_rect.y1 + 2
            y1 = min(ph - margin, cap_rect.y1 + ph * 0.42)

    if (x1 - x0) < 40 or (y1 - y0) < 35:
        return None
    clip = pymupdf.Rect(x0, y0, x1, y1)
    pix = found_page.get_pixmap(dpi=200, clip=clip, alpha=False)
    if pix.width < 30 or pix.height < 30:
        return None
    fname = f"{stem}.png"
    pix.save(str(dest_dir / fname))
    return {
        "path": fname,
        "mime_type": "image/png",
        "width": pix.width,
        "height": pix.height,
        "source": "pdf_backfill",
    }


def _backfill_missing_figures_from_pdf(
    blocks: list[dict[str, Any]],
    *,
    client: httpx.Client,
    arxiv_id: str,
    version: str,
    dest_dir: Path,
) -> int:
    """For every HTML FIGURE block that ended up with 0 images, automatically extract the real figure from PDF."""
    missing_indices = [
        i for i, b in enumerate(blocks)
        if b["block_type"] == "FIGURE" and not b["render_payload"].get("assets")
    ]
    if not missing_indices:
        return 0

    pdf_path = _ensure_local_pdf(client, arxiv_id, version, dest_dir)
    if not pdf_path:
        return 0

    recovered = 0
    doc = pymupdf.open(str(pdf_path))
    try:
        for idx in missing_indices:
            blk = blocks[idx]
            rp = blk["render_payload"]
            asset = _crop_figure_from_pdf_doc(
                doc,
                fig_num=blk.get("display_number") or rp.get("display_number") or "",
                caption_hint=rp.get("caption") or blk.get("source_text") or "",
                dest_dir=dest_dir,
                stem=f"{blk['block_id']}_pdf",
            )
            if asset:
                rp["assets"] = [asset]
                recovered += 1
    finally:
        doc.close()
    return recovered


def parse_arxiv_pdf(pdf_path: Path, *, dest_dir: Path) -> dict[str, Any]:
    """Tier 2 universal PDF parser: column-aware headings/paragraphs + figure crops + bibliography."""
    doc = pymupdf.open(str(pdf_path))
    blocks: list[dict[str, Any]] = []
    outline: list[dict[str, Any]] = []
    bibliography: list[dict[str, Any]] = []
    seq = 0
    seen_fig_nums: set[str] = set()
    in_references = False

    def _emit(btype: str, text: str, payload: dict[str, Any], *, heading_level: int | None = None, display_number: str = "") -> None:
        nonlocal seq
        seq += 1
        bid = f"b{seq:04d}"
        blocks.append({
            "seq": seq,
            "block_id": bid,
            "block_type": btype,
            "heading_level": heading_level,
            "display_number": display_number,
            "source_text": text,
            "render_payload": payload,
        })
        if btype == "SECTION":
            outline.append({"id": bid, "title": payload.get("title") or text, "heading_level": heading_level or 1, "display_number": display_number})

    try:
        # Estimate median body font size across first 4 pages
        sizes: list[float] = []
        for pno in range(min(4, doc.page_count)):
            d = doc[pno].get_text("dict")
            for b in d.get("blocks", []):
                if b.get("type") != 0:
                    continue
                for line in b.get("lines", []):
                    for sp in line.get("spans", []):
                        if len((sp.get("text") or "").strip()) >= 8:
                            sizes.append(round(float(sp.get("size") or 10.0), 1))
        sizes.sort()
        body_size = sizes[len(sizes) // 2] if sizes else 10.0

        for pno in range(doc.page_count):
            page = doc[pno]
            pw, ph = page.rect.width, page.rect.height
            pdict = page.get_text("dict")

            # Column-aware sorting: top full-width header, then left column, then right column
            text_blocks = [b for b in pdict.get("blocks", []) if b.get("type") == 0]
            def _col_key(b, _pw=pw, _ph=ph):
                x0, y0, x1, _y1 = b["bbox"]
                if (x1 - x0) > _pw * 0.58:
                    return (0 if y0 < _ph * 0.35 else 3, y0, x0)
                return (1 if x0 < _pw * 0.48 else 2, y0, x0)
            text_blocks.sort(key=_col_key)

            for tb in text_blocks:
                x0, y0, x1, y1 = tb["bbox"]
                # Skip running headers & page numbers at extreme top/bottom
                if y1 < ph * 0.055 or y0 > ph * 0.945:
                    continue

                lines_txt = []
                max_sz = 0.0
                for line in tb.get("lines", []):
                    lt = "".join(sp.get("text") or "" for sp in line.get("spans", []))
                    for sp in line.get("spans", []):
                        if (sp.get("text") or "").strip():
                            max_sz = max(max_sz, float(sp.get("size") or 0.0))
                    if lt.strip():
                        lines_txt.append(lt.strip())
                if not lines_txt:
                    continue

                # De-hyphenate wrapped lines
                joined = ""
                for lt in lines_txt:
                    if joined.endswith("-") and lt and lt[0].islower():
                        joined = joined[:-1] + lt
                    else:
                        joined = (joined + " " + lt).strip() if joined else lt
                joined = _collapse_ws(joined)
                if len(joined) < 3:
                    continue

                # Detect References section start
                if re.match(r"^(?:\d+\.?\s+)?References$", joined, re.IGNORECASE):
                    in_references = True
                    continue

                if in_references:
                    aid_m = _ARXIV_ID_RE.search(joined)
                    yr_m = _YEAR_RE.search(joined)
                    bibliography.append({
                        "key": f"bib_{len(bibliography) + 1}",
                        "marker": f"[{len(bibliography) + 1}]",
                        "raw_text": joined[:800],
                        "title": joined[:240],
                        "year": yr_m.group(1) if yr_m else "",
                        "arxiv_id": aid_m.group(1) if aid_m else "",
                        "doi": "",
                        "url": "",
                    })
                    continue

                # Detect Figure captions -> crop exact figure directly from PDF!
                fig_m = re.match(r"^(?:Figure|Fig\.?)\s*([A-Z]?\d+(?:\.\d+)?)\s*[:.]\s*(.+)", joined, re.IGNORECASE)
                if fig_m:
                    fnum = fig_m.group(1)
                    if fnum not in seen_fig_nums:
                        seen_fig_nums.add(fnum)
                        stem = f"pdf_fig_{fnum.replace('.', '_')}"
                        asset = _crop_figure_from_pdf_doc(
                            doc, fig_num=fnum, caption_hint=joined, dest_dir=dest_dir, stem=stem,
                        )
                        _emit(
                            "FIGURE",
                            joined,
                            {"caption": joined, "display_number": fnum, "assets": [asset] if asset else [], "missing_assets": []},
                            display_number=fnum,
                        )
                        continue

                # Detect section heading
                if len(joined) <= 140 and (max_sz >= body_size * 1.14 or _SEC_HEADING_RE.match(joined)):
                    if pno == 0 and y0 < ph * 0.25 and not _SEC_HEADING_RE.match(joined):
                        continue  # skip paper title/authors block on page 1
                    m_num = re.match(r"^((?:Appendix\s+)?[A-Z0-9]+(?:\.\d+)*)\.?\s+(.+)$", joined)
                    disp = m_num.group(1) if m_num else ""
                    title_clean = m_num.group(2) if m_num else joined
                    lvl = 2 if "." in disp else 1
                    _emit("SECTION", title_clean, {"title": title_clean}, heading_level=lvl, display_number=disp)
                    continue

                # Regular paragraph
                if len(joined) >= 20:
                    _emit("PARAGRAPH", joined, {"text": joined})

        if bibliography:
            _emit("BIBLIOGRAPHY", f"References ({len(bibliography)})", {"count": len(bibliography)})
    finally:
        doc.close()

    return {"blocks": blocks, "outline": outline, "bibliography": bibliography}


# ------------------------------------------------------------------ Top-level Compile Orchestrator

def _extract_cited_authors(bib: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Extract normalized author names from bibliography entries for Taste author-network scoring."""
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for entry in bib[:120]:
        raw = entry.get("raw_text") or ""
        # Typical format: "[1] First Author, Second Author, ..." before year or period
        head = re.sub(r"^\s*\[[^\]]+\]\s*", "", raw)
        head = re.split(r"\.\s+|\(\d{4}\)", head, maxsplit=1)[0]
        for part in re.split(r",|\band\b|&", head):
            name = re.sub(r"[^A-Za-z\s.-]", "", part).strip()
            if 4 <= len(name) <= 45 and " " in name:
                norm = re.sub(r"\s+", " ", name.lower()).strip()
                if norm not in seen:
                    seen.add(norm)
                    out.append((norm, name))
                    if len(out) >= 120:
                        return out
    return out


def compile_paper(
    paper_id: str,
    arxiv_id: str,
    arxiv_version: str = "v1",
    *,
    preferred_source: str = "auto",
) -> dict[str, Any]:
    """Compile an arXiv paper into native PaperLoom blocks, outline, bibliography, and local figures."""
    bare_id = re.sub(r"v\d+$", "", (arxiv_id or "").strip(), flags=re.IGNORECASE)
    ver = normalize_version(arxiv_version)
    dest_dir = asset_dir_for(paper_id)

    with db.writer() as con:
        con.execute(
            "UPDATE reader_papers SET processing_stage='COMPILING', error_message=NULL, updated_at=? WHERE paper_id=?",
            (db.now_iso(), paper_id),
        )
        con.execute(
            "UPDATE paper_links SET processing_stage='COMPILING', updated_at=? "
            "WHERE bound_identity='native' AND academate_paper_id=?",
            (db.now_iso(), paper_id),
        )

    # Ensure local metadata exists in papers table
    con = db.connect()
    try:
        prow = con.execute("SELECT title, abstract, authors, version FROM papers WHERE id=?", (bare_id,)).fetchone()
    finally:
        con.close()
    if prow is None:
        try:
            arxiv.hydrate_ids([bare_id], source="reader")
            con = db.connect()
            try:
                prow = con.execute("SELECT title, abstract, authors, version FROM papers WHERE id=?", (bare_id,)).fetchone()
            finally:
                con.close()
        except Exception as ex:
            log.info("Metadata hydrate skipped for %s: %r", bare_id, ex)

    meta_title = (prow["title"] if prow else None) or f"arXiv:{bare_id}"
    meta_abs = (prow["abstract"] if prow else None) or ""
    meta_authors: list[str] = []
    if prow and prow["authors"]:
        try:
            raw_a = json.loads(prow["authors"])
            meta_authors = [a.get("name") if isinstance(a, dict) else str(a) for a in raw_a if a]
        except Exception:
            meta_authors = []

    parsed: dict[str, Any] | None = None
    source_kind = "html"

    try:
        with httpx.Client(headers={"User-Agent": UA}, timeout=25.0) as client:
            if preferred_source != "pdf":
                html_candidates = [
                    ("html", f"https://arxiv.org/html/{bare_id}{ver}"),
                    ("html", f"https://arxiv.org/html/{bare_id}"),
                    ("ar5iv", f"https://ar5iv.labs.arxiv.org/html/{bare_id}"),
                ]
                for skind, hurl in html_candidates:
                    r = _safe_get(client, hurl, timeout=22.0)
                    if r is not None and r.status_code == 200 and "ltx_document" in r.text[:250_000]:
                        parsed = parse_arxiv_html(
                            r.text,
                            str(r.url),
                            paper_id=paper_id,
                            client=client,
                            dest_dir=dest_dir,
                        )
                        if parsed and parsed.get("blocks"):
                            source_kind = skind
                            # Automatically recover any HTML figures that failed LaTeXML rendering from official PDF!
                            recovered = _backfill_missing_figures_from_pdf(
                                parsed["blocks"],
                                client=client,
                                arxiv_id=bare_id,
                                version=ver,
                                dest_dir=dest_dir,
                            )
                            if recovered:
                                log.info("Recovered %d missing HTML figure(s) from PDF for %s", recovered, paper_id)
                            break

            if not parsed or not parsed.get("blocks"):
                pdf_path = _ensure_local_pdf(client, bare_id, ver, dest_dir)
                if pdf_path:
                    parsed = parse_arxiv_pdf(pdf_path, dest_dir=dest_dir)
                    source_kind = "pdf"

        if not parsed or not parsed.get("blocks"):
            raise RuntimeError(f"Could not extract content from arXiv HTML or PDF for {bare_id}{ver}")

        final_title = parsed.get("title") or meta_title
        final_abs = parsed.get("abstract") or meta_abs
        final_authors = parsed.get("authors") or meta_authors
        blocks = parsed["blocks"]
        outline = parsed.get("outline") or []
        bib = parsed.get("bibliography") or []
        fig_count = sum(len(b["render_payload"].get("assets") or []) for b in blocks if b["block_type"] == "FIGURE")

        now = db.now_iso()
        with db.writer() as con:
            # Preserve any existing translations when recompiling a paper
            old_trans = {
                r["source_text"][:200]: (r["translated_text"], r["translation_status"])
                for r in con.execute(
                    "SELECT source_text, translated_text, translation_status FROM reader_blocks "
                    "WHERE paper_id=? AND translated_text IS NOT NULL AND translated_text != ''",
                    (paper_id,),
                )
            }
            con.execute("DELETE FROM reader_blocks WHERE paper_id=?", (paper_id,))
            for b in blocks:
                btype = b["block_type"]
                eligible = btype in {"SECTION", "PARAGRAPH", "FIGURE", "TABLE", "THEOREM", "ALGORITHM", "LIST"} and bool((b["source_text"] or "").strip())
                prev = old_trans.get((b["source_text"] or "")[:200])
                t_text = prev[0] if prev else None
                t_status = prev[1] if prev else ("pending" if eligible else "skipped")
                con.execute(
                    "INSERT INTO reader_blocks("
                    "paper_id, seq, block_id, block_type, heading_level, display_number, "
                    "source_text, render_payload_json, translated_text, translation_status) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        paper_id,
                        b["seq"],
                        b["block_id"],
                        btype,
                        b.get("heading_level"),
                        b.get("display_number") or "",
                        b["source_text"],
                        json.dumps(b["render_payload"], ensure_ascii=False),
                        t_text,
                        t_status,
                    ),
                )

            con.execute(
                "UPDATE reader_papers SET source_kind=?, title=?, abstract=?, authors_json=?, "
                "processing_stage='READING_READY', error_message=NULL, figure_count=?, "
                "outline_json=?, bib_json=?, updated_at=? WHERE paper_id=?",
                (
                    source_kind,
                    final_title,
                    final_abs,
                    json.dumps(final_authors, ensure_ascii=False),
                    fig_count,
                    json.dumps(outline, ensure_ascii=False),
                    json.dumps(bib, ensure_ascii=False),
                    now,
                    paper_id,
                ),
            )
            con.execute(
                "UPDATE paper_links SET processing_stage='READING_READY', bib_synced=1, updated_at=? "
                "WHERE bound_identity='native' AND academate_paper_id=?",
                (now, paper_id),
            )

            # Sync paper authors + cited authors into paper_author_edges for Taste Engine
            con.execute(
                "DELETE FROM paper_author_edges WHERE bound_identity='native' AND academate_paper_id=?",
                (paper_id,),
            )
            for a in final_authors[:20]:
                norm = re.sub(r"\s+", " ", a.lower()).strip()
                if norm:
                    con.execute(
                        "INSERT OR IGNORE INTO paper_author_edges("
                        "bound_identity, academate_paper_id, author_norm, display_name, edge_kind) "
                        "VALUES('native', ?, ?, ?, 'paper_author')",
                        (paper_id, norm, a),
                    )
            for norm, disp in _extract_cited_authors(bib):
                con.execute(
                    "INSERT OR IGNORE INTO paper_author_edges("
                    "bound_identity, academate_paper_id, author_norm, display_name, edge_kind) "
                    "VALUES('native', ?, ?, ?, 'cited_author')",
                    (paper_id, norm, disp),
                )

        log.info(
            "Compiled %s via %s: %d blocks, %d figures, %d refs",
            paper_id, source_kind, len(blocks), fig_count, len(bib),
        )
        return {
            "paper_id": paper_id,
            "source_kind": source_kind,
            "blocks": len(blocks),
            "figures": fig_count,
            "references": len(bib),
        }
    except Exception as ex:
        log.exception("Native compile failed for %s", paper_id)
        now = db.now_iso()
        with db.writer() as con:
            con.execute(
                "UPDATE reader_papers SET processing_stage='FAILED', error_message=?, updated_at=? WHERE paper_id=?",
                (str(ex)[:400], now, paper_id),
            )
            con.execute(
                "UPDATE paper_links SET processing_stage='FAILED', updated_at=? "
                "WHERE bound_identity='native' AND academate_paper_id=?",
                (now, paper_id),
            )
        raise


def recover_figure_from_pdf(paper_id: str, block_id: str) -> dict[str, Any] | None:
    """On-demand figure recovery: download official PDF and crop/render the exact figure for block_id."""
    con = db.connect()
    try:
        prow = con.execute("SELECT arxiv_id, arxiv_version FROM reader_papers WHERE paper_id=?", (paper_id,)).fetchone()
        brow = con.execute(
            "SELECT display_number, source_text, render_payload_json FROM reader_blocks WHERE paper_id=? AND block_id=?",
            (paper_id, block_id),
        ).fetchone()
    finally:
        con.close()
    if not prow or not brow:
        return None
    rp = json.loads(brow["render_payload_json"] or "{}")
    dest_dir = asset_dir_for(paper_id)
    with httpx.Client(headers={"User-Agent": UA}, timeout=30.0) as client:
        pdf_path = _ensure_local_pdf(client, prow["arxiv_id"], prow["arxiv_version"], dest_dir)
        if not pdf_path:
            return None
    doc = pymupdf.open(str(pdf_path))
    try:
        asset = _crop_figure_from_pdf_doc(
            doc,
            fig_num=brow["display_number"] or rp.get("display_number") or "",
            caption_hint=rp.get("caption") or brow["source_text"] or "",
            dest_dir=dest_dir,
            stem=f"{block_id}_pdf",
        )
    finally:
        doc.close()
    if not asset:
        return None
    assets = list(rp.get("assets") or [])
    assets = [a for a in assets if a.get("path") != asset["path"]]
    assets.insert(0, asset)
    rp["assets"] = assets
    with db.writer() as con:
        con.execute(
            "UPDATE reader_blocks SET render_payload_json=? WHERE paper_id=? AND block_id=?",
            (json.dumps(rp, ensure_ascii=False), paper_id, block_id),
        )
    return asset
