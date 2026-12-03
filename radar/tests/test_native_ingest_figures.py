"""Tests for PaperLoom 2.0 native arXiv HTML/PDF compiler & bulletproof figure pipeline:
- <img> PNG/JPEG, <object type="image/svg+xml"> (DeepSeek-R1 style), inline <svg>, multi-panel subfigures
- SVG XSS sanitization & viewBox synthesis
- Embedded PDF figure -> PyMuPDF PNG rasterization (never serves raw PDF to <img>)
- Automatic PDF figure backfill when HTML <figure> has zero resolved images
- Tier 2 full PyMuPDF structured PDF extraction fallback
- Upgraded Discover figures.py <object data="...svg"> cover figure support
"""
from __future__ import annotations

import io

import httpx
import pymupdf
from PIL import Image

from paperscroll import config, db, figures, ingest, reader


def _make_png_bytes(w: int = 160, h: int = 100, color=(40, 120, 200), mode="RGB") -> bytes:
    im = Image.new(mode, (w, h), color)
    buf = io.BytesIO()
    if mode == "CMYK":
        im.save(buf, format="JPEG")
    else:
        im.save(buf, format="PNG")
    return buf.getvalue()


def _make_synthetic_pdf_bytes() -> bytes:
    """Create a realistic 2-page PDF with headings, body paragraphs, and a drawn diagram above Figure 2."""
    doc = pymupdf.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((72, 72), "1 Introduction", fontsize=15)
    p1.insert_text(
        (72, 102),
        "Modern reasoning models benefit strongly from structured reinforcement learning across math and code benchmarks.",
        fontsize=10.5,
    )
    # Draw a crisp diagram block on page 1
    p1.draw_rect(pymupdf.Rect(90, 160, 480, 310), color=(0.8, 0.2, 0.1), fill=(0.95, 0.93, 0.9), width=2)
    p1.insert_text((180, 240), "Synthetic Pipeline Diagram", fontsize=13)
    p1.insert_text((80, 336), "Figure 2: Multi-stage training pipeline recovered cleanly from PDF.", fontsize=10)

    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((72, 72), "2 Experiments", fontsize=15)
    p2.insert_text(
        (72, 102),
        "Our evaluation demonstrates a 14.2% gain on AIME and strong generalization across out-of-distribution tasks.",
        fontsize=10.5,
    )
    p2.insert_text((72, 150), "References", fontsize=14)
    p2.insert_text((72, 178), "[1] A. Researcher. Scaling Reasoning. arXiv:2402.03300, 2024.", fontsize=9.5)
    data = doc.tobytes()
    doc.close()
    return data


def _make_sample_html() -> str:
    return """<!doctype html>
<html><body>
<article class="ltx_document">
  <h1 class="ltx_title ltx_title_document">Unified Reasoning with <math><semantics><annotation encoding="application/x-tex">\\alpha</annotation></semantics></math>-Policy</h1>
  <div class="ltx_authors"><span class="ltx_personname">Alice Chen</span><span class="ltx_personname">Bob Li</span></div>
  <div class="ltx_abstract"><h6 class="ltx_title ltx_title_abstract">Abstract</h6><p class="ltx_p">We study <math><semantics><annotation encoding="application/x-tex">\\beta_1 = 0.9</annotation></semantics></math> scaling laws.</p></div>

  <section class="ltx_section" id="S1">
    <h2 class="ltx_title ltx_title_section"><span class="ltx_tag ltx_tag_section">1 </span>Introduction</h2>
    <div class="ltx_para">
      <p class="ltx_p">We optimize <math><semantics><annotation encoding="application/x-tex">\\mathcal{L}(\\theta)</annotation></semantics></math> over reasoning traces.</p>
      <figure class="ltx_figure" id="S1.F1">
        <div class="ltx_flex_figure">
          <figure class="ltx_figure ltx_figure_panel" id="S1.F1.p1">
            <object class="ltx_graphics" data="2601.12345v1/plot_a.svg" type="image/svg+xml"></object>
            <figcaption class="ltx_caption">(a) AIME accuracy</figcaption>
          </figure>
          <figure class="ltx_figure ltx_figure_panel" id="S1.F1.p2">
            <img class="ltx_graphics" src="2601.12345v1/plot_b.png" alt="b">
            <figcaption class="ltx_caption">(b) Response length</figcaption>
          </figure>
        </div>
        <figcaption class="ltx_caption"><span class="ltx_tag ltx_tag_figure">Figure 1: </span>Training dynamics across two panels.</figcaption>
      </figure>
    </div>
    <table class="ltx_equation ltx_eqn_table">
      <tr class="ltx_eqn_row">
        <td><math><semantics><annotation encoding="application/x-tex">J(\\theta) = \\mathbb{E}[r(x, y)]</annotation></semantics></math></td>
        <td><span class="ltx_tag ltx_tag_equation">(1)</span></td>
      </tr>
    </table>
    <figure class="ltx_figure" id="S1.F2">
      <!-- Intentionally missing image tag to exercise automatic PDF figure backfill! -->
      <figcaption class="ltx_caption"><span class="ltx_tag ltx_tag_figure">Figure 2: </span>Multi-stage training pipeline recovered cleanly from PDF.</figcaption>
    </figure>
    <figure class="ltx_figure" id="S1.F3">
      <svg width="200" height="120" xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script><rect x="5" y="5" width="190" height="110" fill="none" stroke="black" onload="evil()"/></svg>
      <figcaption class="ltx_caption"><span class="ltx_tag ltx_tag_figure">Figure 3: </span>Inline TikZ diagram sanitized.</figcaption>
    </figure>
    <figure class="ltx_table" id="S1.T1">
      <figcaption class="ltx_caption"><span class="ltx_tag ltx_tag_table">Table 1: </span>Main benchmark results.</figcaption>
      <table class="ltx_tabular">
        <tr><th>Model</th><th>Score</th></tr>
        <tr><td>Ours</td><td><math><semantics><annotation encoding="application/x-tex">92.4\\%</annotation></semantics></math></td></tr>
      </table>
    </figure>
  </section>

  <section class="ltx_bibliography">
    <ul class="ltx_biblist">
      <li class="ltx_bibitem" id="bib1"><span class="ltx_tag ltx_tag_bibitem">[1]</span> DeepSeek-AI. DeepSeekMath. <a href="https://arxiv.org/abs/2402.03300">arXiv:2402.03300</a>, 2024.</li>
    </ul>
  </section>
</article>
</body></html>"""


def test_svg_sanitizer_strips_scripts_events_external_links_and_adds_viewbox():
    dirty = (
        b'<svg width="320" height="180" xmlns="http://www.w3.org/2000/svg">'
        b'<script>alert("xss")</script>'
        b'<foreignObject><div>bad</div></foreignObject>'
        b'<a href="https://evil.example/x"><rect width="100" height="100" onclick="steal()"/></a>'
        b'<use href="#valid-internal"/>'
        b'</svg>'
    )
    clean = figures.sanitize_svg_bytes(dirty)
    assert clean is not None
    txt = clean.decode("utf-8")
    assert "script" not in txt.lower()
    assert "foreignobject" not in txt.lower()
    assert "onclick" not in txt.lower()
    assert "evil.example" not in txt
    assert "#valid-internal" in txt
    assert 'viewBox="0 0 320 180"' in txt


def test_asset_normalizer_rasterizes_pdf_and_converts_cmyk(tmp_path):
    pdf_bytes = _make_synthetic_pdf_bytes()
    res_pdf = ingest._normalize_and_save_asset(
        pdf_bytes, content_type="application/pdf", source_hint="fig1.pdf", dest_dir=tmp_path, stem="fig_pdf"
    )
    assert res_pdf is not None
    assert res_pdf["mime_type"] == "image/png"
    assert res_pdf["path"].endswith(".png")
    assert (tmp_path / res_pdf["path"]).exists()
    assert res_pdf["width"] > 100 and res_pdf["height"] > 100

    cmyk_bytes = _make_png_bytes(180, 120, color=(10, 40, 80, 0), mode="CMYK")
    res_cmyk = ingest._normalize_and_save_asset(
        cmyk_bytes, content_type="image/jpeg", source_hint="fig_cmyk.jpg", dest_dir=tmp_path, stem="fig_cmyk"
    )
    assert res_cmyk is not None
    assert res_cmyk["mime_type"] in {"image/png", "image/jpeg"}
    im = Image.open(tmp_path / res_cmyk["path"])
    assert im.mode == "RGB"

    # Tiny spacer icon should be rejected
    tiny = _make_png_bytes(10, 10)
    assert ingest._normalize_and_save_asset(tiny, content_type="image/png", source_hint="dot.png", dest_dir=tmp_path, stem="dot") is None


def test_native_html_compile_handles_object_svg_subfigures_inline_svg_and_pdf_backfill(isolated_env, monkeypatch):
    svg_plot = b'<svg width="240" height="160" xmlns="http://www.w3.org/2000/svg"><rect width="240" height="160" fill="#eee"/><circle cx="120" cy="80" r="40" fill="#c23b22"/></svg>'
    png_plot = _make_png_bytes(220, 150)
    pdf_bytes = _make_synthetic_pdf_bytes()
    html_text = _make_sample_html()

    def _mock_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u.endswith("/html/2601.12345v1") or u.endswith("/html/2601.12345"):
            return httpx.Response(200, text=html_text, headers={"content-type": "text/html"})
        if u.endswith("plot_a.svg"):
            return httpx.Response(200, content=svg_plot, headers={"content-type": "image/svg+xml"})
        if u.endswith("plot_b.png"):
            return httpx.Response(200, content=png_plot, headers={"content-type": "image/png"})
        if u.endswith(".pdf"):
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        return httpx.Response(404)

    orig_client = httpx.Client

    def _patched_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_mock_handler)
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(ingest.httpx, "Client", _patched_client)
    monkeypatch.setattr("paperscroll.arxiv.hydrate_ids", lambda *a, **kw: None)

    res = reader.import_paper("2601.12345", version=1, sync_compile=True)
    pid = res["paper_id"]
    assert pid == "2601.12345v1"

    doc = reader.get_document(pid)
    assert doc["mode"] == "native"
    assert doc["paper"]["source_kind"] == "html"
    assert doc["paper"]["figure_count"] == 4  # 2 subfigures + 1 PDF backfill + 1 inline SVG!
    assert len(doc["outline"]) == 1

    blocks = reader.get_blocks(pid, limit=100)["items"]
    fig_blocks = [b for b in blocks if b["block_type"] == "FIGURE"]
    assert len(fig_blocks) == 3  # Subfigure panels are NOT double-emitted as top-level figures!

    # Figure 1: <object type="image/svg+xml"> + <img> PNG subfigures
    f1_assets = fig_blocks[0]["render_payload"]["assets"]
    assert len(f1_assets) == 2
    assert f1_assets[0]["mime_type"] == "image/svg+xml"
    assert "(a)" in f1_assets[0].get("caption", "")
    assert f1_assets[1]["mime_type"] == "image/png"
    assert "(b)" in f1_assets[1].get("caption", "")

    # Figure 2: missing in HTML -> automatically recovered via PyMuPDF PDF crop backfill!
    f2_assets = fig_blocks[1]["render_payload"]["assets"]
    assert len(f2_assets) == 1
    assert f2_assets[0]["mime_type"] == "image/png"
    assert f2_assets[0]["source"] == "pdf_backfill"

    # Figure 3: inline SVG sanitized (zero <script>, zero onload!)
    f3_assets = fig_blocks[2]["render_payload"]["assets"]
    assert len(f3_assets) == 1
    raw_svg, ct, hdrs = reader.serve_asset(pid, f3_assets[0]["path"])
    assert ct == "image/svg+xml"
    assert b"alert(1)" not in raw_svg
    assert b"onload" not in raw_svg
    assert "sandbox" not in hdrs.get("Content-Security-Policy", "")

    # Inline & display math extracted cleanly from LaTeXML x-tex annotations
    para = next(b for b in blocks if b["block_type"] == "PARAGRAPH")
    assert "$\\mathcal{L}(\\theta)$" in para["source_text"]
    eq = next(b for b in blocks if b["block_type"] == "EQUATION")
    assert "J(\\theta)" in eq["render_payload"]["latex"]
    assert eq["display_number"] == "1"

    # Table HTML preserved with inline math
    tbl = next(b for b in blocks if b["block_type"] == "TABLE")
    assert "r-table" in tbl["render_payload"]["table_html"]
    assert "92.4" in tbl["render_payload"]["table_html"]

    # Bibliography arXiv ID extracted
    bib = reader.get_bibliography(pid)
    assert bib["count"] == 1
    assert bib["items"][0]["arxiv_id"] == "2402.03300"


def test_tier2_pdf_fallback_compiles_when_html_unavailable(isolated_env, monkeypatch):
    pdf_bytes = _make_synthetic_pdf_bytes()

    def _mock_handler(req: httpx.Request) -> httpx.Response:
        if str(req.url).endswith(".pdf"):
            return httpx.Response(200, content=pdf_bytes, headers={"content-type": "application/pdf"})
        return httpx.Response(404)

    orig_client = httpx.Client
    monkeypatch.setattr(
        ingest.httpx,
        "Client",
        lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(_mock_handler)}),
    )
    monkeypatch.setattr("paperscroll.arxiv.hydrate_ids", lambda *a, **kw: None)

    res = reader.import_paper("2509.99999", version=1, sync_compile=True)
    doc = reader.get_document(res["paper_id"])
    assert doc["mode"] == "native"
    assert doc["paper"]["source_kind"] == "pdf"
    blocks = reader.get_blocks(res["paper_id"])["items"]
    assert any(b["block_type"] == "SECTION" for b in blocks)
    assert any(b["block_type"] == "PARAGRAPH" for b in blocks)
    figs = [b for b in blocks if b["block_type"] == "FIGURE"]
    assert len(figs) == 1
    assert len(figs[0]["render_payload"]["assets"]) == 1
    assert figs[0]["render_payload"]["assets"][0]["mime_type"] == "image/png"

    bib = reader.get_bibliography(res["paper_id"])
    assert any(e["arxiv_id"] == "2402.03300" for e in bib["items"])


async def test_discover_figures_extracts_and_serves_object_svg(isolated_env, monkeypatch):
    html = (
        '<article class="ltx_document">'
        '<figure class="ltx_figure"><object class="ltx_graphics" data="2501.12948v2/plot.svg" type="image/svg+xml"></object></figure>'
        "</article>"
    )
    url, _ = figures.parse_html(html, "https://arxiv.org/html/2501.12948")
    assert url == "https://arxiv.org/html/2501.12948v2/plot.svg"

    # Insert paper with SVG fig_url and verify image_payload serves clean sanitized SVG
    with db.writer() as con:
        con.execute(
            "INSERT INTO papers(id, title, fig_state, fig_url, added) VALUES('2501.12948', 'R1', 1, ?, ?)",
            (url, db.now_iso()),
        )
    dirty_svg = b'<svg width="100" height="80" xmlns="http://www.w3.org/2000/svg"><script>x()</script><rect width="90" height="70"/></svg>'
    orig_async = httpx.AsyncClient
    monkeypatch.setattr(
        figures.httpx,
        "AsyncClient",
        lambda *a, **kw: orig_async(*a, **{**kw, "transport": httpx.MockTransport(lambda _r: httpx.Response(200, content=dirty_svg, headers={"content-type": "image/svg+xml"}))}),
    )
    payload = await figures.image_payload("2501.12948")
    assert payload is not None
    raw, mt = payload
    assert mt == "image/svg+xml"
    assert b"script" not in raw
    assert (config.fig_dir() / "2501.12948.svg").exists()
