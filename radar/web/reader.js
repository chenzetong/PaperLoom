/* PaperLoom 2.0 Native Reading Library, Collections & 3-Pane Deep Read Studio.
 * Self-contained bilingual reader with vendored KaTeX math, bulletproof archival figure plates
 * & PDF figure recovery, dual side/stacked bilingual layouts, interactive SVG Paper Map,
 * contextual AI Q&A, bibliography import, and real-time Taste Loop synchronization. */
(() => {
  "use strict";

  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];

  // ---------------------------------------------------------------- KaTeX & Rich Text Helpers
  function renderKatex(tex, displayMode, esc) {
    const clean = String(tex || "").trim();
    if (!clean) return "";
    if (window.katex && typeof window.katex.renderToString === "function") {
      try {
        return window.katex.renderToString(clean, {
          displayMode: !!displayMode,
          throwOnError: false,
          strict: false,
          trust: false,
        });
      } catch {}
    }
    return `<code class="r-tex-fallback">${esc(clean)}</code>`;
  }

  function renderMathInEscapedHTML(text, esc) {
    // Tokenize display $$...$$ and inline $...$ cleanly without touching currency like "$5 and $10".
    const src = String(text || "");
    const re = /\$\$([\s\S]+?)\$\$|\$([^\n$]{1,420}?)\$/g;
    let out = "", last = 0, m;
    while ((m = re.exec(src)) !== null) {
      if (m.index > last) out += esc(src.slice(last, m.index));
      if (m[1] != null) {
        out += renderKatex(m[1], true, esc);
      } else {
        const inner = m[2];
        // Heuristic: avoid turning "$5 million" into math unless it contains TeX tokens/operators
        if (/^\d+(?:[.,]\d+)?\s+[a-zA-Z]{2,}/.test(inner) && !/[\\^_{}=<>+\-*/]/.test(inner)) {
          out += esc(m[0]);
        } else {
          out += renderKatex(inner, false, esc);
        }
      }
      last = re.lastIndex;
    }
    if (last < src.length) out += esc(src.slice(last));
    return out;
  }

  function applyHighlightsWithMath(rawText, highlights, esc) {
    const text = String(rawText || "").normalize("NFC");
    if (!text) return "";
    if (!highlights || !highlights.length) return renderMathInEscapedHTML(text, esc);

    const ranges = [];
    for (const h of highlights) {
      let st = typeof h.resolved_start_offset === "number" ? h.resolved_start_offset : h.selector?.start_offset;
      let en = typeof h.resolved_end_offset === "number" ? h.resolved_end_offset : h.selector?.end_offset;
      if (typeof st !== "number" || typeof en !== "number" || st < 0 || en <= st || en > text.length) {
        const q = (h.selector?.exact_quote || "").normalize("NFC");
        if (q) {
          const idx = text.indexOf(q);
          if (idx >= 0) { st = idx; en = idx + q.length; }
        }
      }
      if (typeof st === "number" && typeof en === "number" && st >= 0 && en > st && en <= text.length) {
        ranges.push({ st, en, id: h.id });
      }
    }
    if (!ranges.length) return renderMathInEscapedHTML(text, esc);
    ranges.sort((a, b) => a.st - b.st || b.en - a.en);

    let out = "", pos = 0;
    for (const r of ranges) {
      if (r.st < pos) continue;
      if (r.st > pos) out += renderMathInEscapedHTML(text.slice(pos, r.st), esc);
      out += `<mark class="r-hl" data-ann-id="${esc(r.id)}">${renderMathInEscapedHTML(text.slice(r.st, r.en), esc)}</mark>`;
      pos = r.en;
    }
    if (pos < text.length) out += renderMathInEscapedHTML(text.slice(pos), esc);
    return out;
  }

  function renderMarkdownMath(rawText, esc) {
    const s = String(rawText || "").trim();
    if (!s) return "";
    // Preserve KaTeX segments first, then apply light Markdown formatting safely
    const mathTokens = [];
    const masked = s.replace(/\$\$([\s\S]+?)\$\$|\$([^\n$]{1,420}?)\$/g, (full, disp, inl) => {
      const idx = mathTokens.length;
      mathTokens.push(disp != null ? renderKatex(disp, true, esc) : renderKatex(inl, false, esc));
      return `@@MATH_${idx}@@`;
    });
    let html = esc(masked)
      .replace(/`([^`\n]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>")
      .replace(/\n{2,}/g, "<br><br>")
      .replace(/\n/g, "<br>");
    html = html.replace(/@@MATH_(\d+)@@/g, (_, i) => mathTokens[Number(i)] || "");
    return html;
  }

  function enhanceTableHTMLWithMath(tableHtml, esc) {
    if (!tableHtml) return "";
    const tmp = document.createElement("div");
    tmp.innerHTML = tableHtml;
    const tbl = tmp.querySelector("table");
    if (!tbl) return "";
    tbl.className = "r-table";
    tbl.querySelectorAll("th, td").forEach((cell) => {
      const raw = cell.textContent || "";
      if (raw.includes("$")) cell.innerHTML = renderMathInEscapedHTML(raw, esc);
    });
    return tbl.outerHTML;
  }

  function blockTranslationText(block) {
    const tr = block && block.translation;
    if (!tr) return "";
    if (tr.translated_text && String(tr.translated_text).trim()) return String(tr.translated_text).trim();
    const tp = tr.translated_payload;
    if (!tp || typeof tp !== "object") return "";
    if (typeof tp.text === "string" && tp.text.trim()) return tp.text.trim();
    if (typeof tp.title === "string" && tp.title.trim()) return tp.title.trim();
    if (typeof tp.caption === "string" && tp.caption.trim()) return tp.caption.trim();
    if (Array.isArray(tp.items) && tp.items.length) return tp.items.map((x) => (typeof x === "string" ? x : x?.text || "")).filter(Boolean).join("\n");
    return "";
  }

  function assetUrl(paperId, relPath) {
    const safeRel = String(relPath || "").split("/").filter(Boolean).map(encodeURIComponent).join("/");
    return `/api/reader/papers/${encodeURIComponent(paperId)}/assets/${safeRel}`;
  }

  function stageBadge(stage, mapReady) {
    const ready = ["READING_READY", "SEMANTIC_READY", "KNOWLEDGE_READY"].includes(stage);
    if (mapReady) return { text: "精读+理解图", cls: "map" };
    if (ready) return { text: "精读就绪", cls: "ready" };
    if (stage === "FAILED") return { text: "解析异常", cls: "tier-s" };
    return { text: stage === "COMPILING" ? "正在解析…" : "排队解析中", cls: "busy" };
  }

  function sourceKindLabel(kind) {
    return { html: "arXiv HTML", ar5iv: "ar5iv HTML", pdf: "PDF 解析" }[kind] || "原生解析";
  }

  const NODE_TYPE_META = {
    problem: { label: "核心问题", cls: "t-problem", stroke: "#C23B22", fill: "rgba(194,59,34,.09)" },
    method: { label: "关键方法", cls: "t-method", stroke: "#3A538B", fill: "rgba(58,83,139,.09)" },
    insight: { label: "核心洞察", cls: "t-insight", stroke: "#A57216", fill: "rgba(165,114,22,.10)" },
    experiment: { label: "实验验证", cls: "t-experiment", stroke: "#2A6848", fill: "rgba(42,104,72,.09)" },
    limitation: { label: "局限边界", cls: "t-limitation", stroke: "#7C7466", fill: "rgba(124,116,102,.10)" },
  };

  function renderPaperMapGraphSVG(nodes, edges, esc) {
    if (!nodes || !nodes.length) return "";
    const shown = nodes.slice(0, 7);
    const W = 326, boxW = 286, boxH = 44, gapY = 26, padX = 20, padY = 14;
    const H = padY * 2 + shown.length * boxH + Math.max(0, shown.length - 1) * gapY;
    const pos = {};
    shown.forEach((n, i) => { pos[n.id] = { x: padX, y: padY + i * (boxH + gapY), idx: i }; });

    const edgeLines = [];
    const seenPairs = new Set();
    for (const e of (edges || [])) {
      const sid = e.source || e.source_node_id, tid = e.target || e.target_node_id;
      const a = pos[sid], b = pos[tid];
      if (!a || !b || sid === tid) continue;
      const key = `${sid}->${tid}`;
      if (seenPairs.has(key)) continue;
      seenPairs.add(key);
      const rel = String(e.relation || e.label || e.edge_type || "").slice(0, 8);
      if (b.idx === a.idx + 1) {
        const cx = padX + boxW / 2;
        const y1 = a.y + boxH, y2 = b.y - 3;
        edgeLines.push(`<line x1="${cx}" y1="${y1}" x2="${cx}" y2="${y2}" stroke="var(--muted)" stroke-width="1.3" marker-end="url(#pm-arr)"/>`);
        if (rel) edgeLines.push(`<text x="${cx + 8}" y="${(y1 + y2) / 2 + 3}" font-size="10" fill="var(--muted)" font-family="var(--mono)">${esc(rel)}</text>`);
      } else {
        const sx = padX + boxW, sy = a.y + boxH / 2, ty = b.y + boxH / 2;
        const bend = Math.min(W - 4, sx + 14);
        edgeLines.push(`<path d="M ${sx} ${sy} C ${bend} ${sy}, ${bend} ${ty}, ${sx + 3} ${ty}" fill="none" stroke="var(--rule)" stroke-width="1.2" stroke-dasharray="3 2" marker-end="url(#pm-arr)"/>`);
      }
    }
    // If model returned no sequential edges, connect cleanly in order
    if (!edgeLines.length && shown.length > 1) {
      for (let i = 0; i < shown.length - 1; i++) {
        const cx = padX + boxW / 2;
        const y1 = padY + i * (boxH + gapY) + boxH;
        const y2 = padY + (i + 1) * (boxH + gapY) - 3;
        edgeLines.push(`<line x1="${cx}" y1="${y1}" x2="${cx}" y2="${y2}" stroke="var(--rule)" stroke-width="1.2" marker-end="url(#pm-arr)"/>`);
      }
    }

    const nodeRects = shown.map((n) => {
      const p = pos[n.id];
      const nt = String(n.node_type || n.concept_type || "insight").toLowerCase();
      const meta = NODE_TYPE_META[nt] || NODE_TYPE_META.insight;
      const lbl = String(n.label || "").slice(0, 22);
      return `
        <g class="pm-gnode" data-focus-node="${esc(n.id)}">
          <rect x="${p.x}" y="${p.y}" width="${boxW}" height="${boxH}" rx="6" fill="${meta.fill}" stroke="${meta.stroke}" stroke-width="1.4"/>
          <text x="${p.x + 11}" y="${p.y + 15}" font-size="9.5" font-weight="600" fill="${meta.stroke}" font-family="var(--mono)">${esc(meta.label)}</text>
          <text x="${p.x + 11}" y="${p.y + 33}" font-size="13" font-weight="600" fill="var(--ink)" font-family="var(--sans)">${esc(lbl)}</text>
        </g>`;
    }).join("");

    return `
      <div class="pm-graph" aria-label="论文逻辑脉络图">
        <svg viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg">
          <defs>
            <marker id="pm-arr" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
              <path d="M 0 1.5 L 8 5 L 0 8.5 z" fill="var(--muted)"/>
            </marker>
          </defs>
          ${edgeLines.join("")}
          ${nodeRects}
        </svg>
      </div>`;
  }

  window.createPaperLoomReader = function createPaperLoomReader(ctx) {
    const { api, toast, esc, openViewer, openSheet, closeSheet, navigate, sendEvent, refreshHomePulse, openUrl, openDetail, openDeepReadById } = ctx;
    const viewEl = $("#view-reader");
    const deskEl = $("#reader-desk");
    const studioEl = $("#reader-studio");
    const selPop = $("#sel-pop");

    const st = {
      subview: "desk",
      deskTab: "deep",
      deskFilter: "all",
      deskQuery: "",
      deskLibraryId: "",
      savedKind: "like",
      savedCards: [],
      deskData: null,
      target: null,
      from: "desk",
      doc: null,
      versionInfo: null,
      blocks: [],
      nextCursor: null,
      loadingBlocks: false,
      annotations: [],
      visualMap: null,
      bib: null,
      mode: (() => { try { return JSON.parse(localStorage.getItem("pl.rmode") || '"bi"'); } catch { return "bi"; } })(),
      biLayout: (() => { try { return JSON.parse(localStorage.getItem("pl.bilayout") || '"side"'); } catch { return "side"; } })(),
      inspTab: "map",
      annFilter: "all",
      showToc: true,
      showInsp: true,
      activeBlockId: null,
      lastProgressSent: -1,
      progressRevision: 0,
      pendingSel: null,
      timers: new Set(),
      blockIO: null,
      progTimer: null,
    };

    function clearTimers() {
      for (const id of st.timers) clearTimeout(id);
      st.timers.clear();
      if (st.progTimer) { clearTimeout(st.progTimer); st.progTimer = null; }
      if (st.blockIO) { st.blockIO.disconnect(); st.blockIO = null; }
    }
    function schedule(fn, ms) {
      const id = setTimeout(() => { st.timers.delete(id); fn(); }, ms);
      st.timers.add(id);
      return id;
    }
    function hideSelPop() {
      selPop.classList.add("hidden");
      st.pendingSel = null;
    }
    function setFocusMode(isStudio) {
      viewEl.classList.toggle("studio-active", isStudio);
      document.body.classList.toggle("studio-focus", isStudio);
      deskEl.classList.toggle("hidden", isStudio);
      studioEl.classList.toggle("hidden", !isStudio);
    }

    // ---------------------------------------------------------------- UNIFIED READING LIBRARY & DESK (/read)
    async function openDesk(opts = {}) {
      flushReadingState();
      clearTimers();
      hideSelPop();
      st.subview = "desk";
      st.target = null;
      if (opts.tab && ["deep", "saved", "anchors"].includes(opts.tab)) st.deskTab = opts.tab;
      setFocusMode(false);
      if (!st.deskData) deskEl.innerHTML = `<div class="empty">正在整理你的精读文库…</div>`;
      await fetchDeskAndRender();
    }

    async function fetchDeskAndRender() {
      try {
        const qs = new URLSearchParams({ limit: "100" });
        if (st.deskQuery.trim()) qs.set("q", st.deskQuery.trim());
        if (st.deskLibraryId) qs.set("library_id", st.deskLibraryId);
        const [desk, libRes] = await Promise.all([
          api(`/api/reader/desk?${qs.toString()}`, { timeout: 15000 }),
          st.deskTab === "saved" ? api(`/api/library?kind=${encodeURIComponent(st.savedKind)}`) : Promise.resolve(null),
        ]);
        st.deskData = desk;
        if (libRes) st.savedCards = libRes.cards || [];
        renderDesk();
      } catch (e) {
        if (e.message !== "AUTH_REQUIRED") deskEl.innerHTML = `<div class="empty">加载失败：${esc(e.message)}</div>`;
      }
    }

    function renderDesk() {
      const data = st.deskData || { bridge: {}, items: [], recent_anchors: [], saved_fallback: [], libraries: [], taste_summary: {} };
      const b = data.bridge || {};
      const ts = data.taste_summary || {};
      const items = data.items || [];
      const libs = data.libraries || [];
      const anchors = data.recent_anchors || [];

      const tasteBar = `
        <div class="taste-loop-bar">
          <div class="taste-loop-stats">
            <span>原生精读 <b>${ts.linked_papers ?? items.length}</b> 篇（<b>${ts.ready_papers ?? 0}</b> 篇就绪 · <b>${ts.cached_figures ?? 0}</b> 张高清本地插图）</span>
            <span>品味锚点 <b>${ts.synced_anchors ?? anchors.length}</b> 条 → 实时校准发现流</span>
          </div>
          <div class="btn-row">
            ${ts.unread_briefings ? `<button class="btn xs accent" id="desk-go-brief">${ts.unread_briefings} 条未读精选 →</button>` : ""}
            <button class="btn xs subtle" id="desk-sync-btn">检查论文新版</button>
          </div>
        </div>`;

      let tabBody = "";
      if (st.deskTab === "deep") {
        const filtered = items.filter((it) => {
          if (st.deskFilter === "ready") return it.ready;
          if (st.deskFilter === "busy") return !it.ready;
          if (st.deskFilter === "fav") return it.is_favorite;
          return true;
        });

        const libBar = `
          <div class="lib-pills" id="desk-lib-pills">
            <button class="lib-pill ${!st.deskLibraryId ? "on" : ""}" data-lid="">全部文集</button>
            ${libs.map((l) => `<button class="lib-pill ${st.deskLibraryId === l.id ? "on" : ""}" data-lid="${esc(l.id)}">${esc(l.name)}${l.item_count ? ` (${l.item_count})` : ""}</button>`).join("")}
            <button class="lib-pill" id="desk-new-lib">+ 新建文集</button>
          </div>`;

        const cardsHTML = filtered.length ? `
          <div class="desk-grid">
            ${filtered.map((it) => {
              const sb = stageBadge(it.processing_stage, it.map_ready);
              const progPct = it.progress_observed && it.progress != null ? Math.round(it.progress * 100) : 0;
              const authors = it.n_authors > 2 ? `${esc(it.first_author)} 等 ${it.n_authors} 人` : (it.authors || []).map(esc).join(", ");
              const rmLib = st.deskLibraryId || (it.library_ids && it.library_ids[0]) || b.library_id || "lib_default";
              const pid = it.paper_id || it.academate_paper_id;
              return `
                <article class="desk-card">
                  <div class="desk-card-top">
                    <span>arXiv:${esc(it.arxiv_id)} ${esc(it.arxiv_version || "")}${it.source_kind && it.ready ? " · " + esc(sourceKindLabel(it.source_kind)) : ""}${it.venue ? " · " + esc(it.venue) : ""}</span>
                    <div style="display:flex;align-items:center;gap:6px">
                      <span class="pill-badge ${sb.cls}">${esc(sb.text)}</span>
                      <button class="star-btn ${it.is_favorite ? "on" : ""}" data-fav-pid="${esc(pid)}" data-fav-val="${it.is_favorite ? "1" : "0"}" title="星标收藏">${it.is_favorite ? "★" : "☆"}</button>
                    </div>
                  </div>
                  <div class="desk-card-body" data-open-pid="${esc(pid)}">
                    ${it.fig ? `<img class="desk-thumb" src="${esc(it.fig)}" alt="" loading="lazy" onerror="this.remove()">` : ""}
                    <div style="min-width:0;flex:1">
                      <h3 lang="en">${esc(it.title)}</h3>
                      <div class="desk-authors">${authors}${it.published ? " · " + esc(it.published) : ""}</div>
                    </div>
                  </div>
                  <div class="desk-prog-track" title="阅读进度 ${progPct}%"><div class="desk-prog-fill" style="width:${progPct}%"></div></div>
                  <div class="desk-card-foot">
                    <span>${it.progress_observed ? `已读 ${progPct}%` : "尚未开始"}${it.translation_pct ? ` · 译文 ${it.translation_pct}%` : ""}${it.figure_count ? ` · ${it.figure_count} 图` : ""}${it.user_ann_count ? ` · ${it.user_ann_count} 批注` : ""}</span>
                    <div class="btn-row">
                      <button class="btn xs subtle" data-rm-lib="${esc(rmLib)}" data-rm-item="${esc(pid)}" title="从文集移除">移出</button>
                      <button class="btn xs ${it.ready ? "accent" : "subtle"}" data-open-pid="${esc(pid)}">${it.ready ? "进入精读 →" : "查看进度 →"}</button>
                    </div>
                  </div>
                </article>`;
            }).join("")}
          </div>` : `<div class="empty">${items.length || st.deskQuery || st.deskLibraryId ? "当前筛选条件下暂无论文" : "精读文库还空着 — 从「发现」点击精读，或在上方粘贴任意 arXiv ID 秒速开启双语精读。"}</div>`;

        const savedQueue = !st.deskQuery && !st.deskLibraryId && (data.saved_fallback || []).length ? `
          <div style="margin-top:26px">
            <div style="display:flex;justify-content:space-between;align-items:baseline;border-bottom:1.5px solid var(--ink);padding-bottom:6px;margin-bottom:12px">
              <h2 style="margin:0;font-family:var(--serif);font-size:22px">待送精读 · 来自发现页收藏</h2>
              <button class="btn xs subtle" data-desk-tab="saved">查看全部收藏 →</button>
            </div>
            <div class="desk-grid">
              ${data.saved_fallback.slice(0, 4).map((c) => `
                <article class="desk-card">
                  <div class="desk-card-top"><span>arXiv:${esc(c.arxiv_id)}${c.venue ? " · " + esc(c.venue) : ""}</span><span>${esc(c.published)}</span></div>
                  <div class="desk-card-body" data-open-url="${esc(c.app_reader_url)}">
                    ${c.fig ? `<img class="desk-thumb" src="${esc(c.fig)}" alt="" loading="lazy" onerror="this.remove()">` : ""}
                    <div style="min-width:0;flex:1"><h3 lang="en">${esc(c.title)}</h3><div class="desk-authors">${esc(c.first_author)}${c.n_authors > 1 ? ` 等 ${c.n_authors} 人` : ""}</div></div>
                  </div>
                  <div class="desk-card-foot">
                    <span>${c.liked ? "♥ 喜欢 " : ""}${c.saved ? "★ 收藏" : ""}</span>
                    <div class="btn-row">
                      <button class="btn xs accent" data-send-aid="${esc(c.arxiv_id)}">开始精读 →</button>
                    </div>
                  </div>
                </article>`).join("")}
            </div>
          </div>` : "";

        tabBody = `
          ${libBar}
          <div class="desk-controls">
            <div class="seg" id="desk-filter-seg">
              <button data-f="all" class="${st.deskFilter === "all" ? "on" : ""}">全部 (${items.length})</button>
              <button data-f="ready" class="${st.deskFilter === "ready" ? "on" : ""}">已就绪</button>
              <button data-f="busy" class="${st.deskFilter === "busy" ? "on" : ""}">解析中</button>
              <button data-f="fav" class="${st.deskFilter === "fav" ? "on" : ""}">收藏 ★</button>
            </div>
            <input class="desk-search" id="desk-search-inp" value="${esc(st.deskQuery)}" placeholder="搜索标题、作者或 arXiv ID…">
          </div>
          ${cardsHTML}
          ${savedQueue}`;
      } else if (st.deskTab === "saved") {
        tabBody = `
          <div class="desk-controls">
            <div class="seg" id="saved-kind-seg">
              <button data-k="like" class="${st.savedKind === "like" ? "on" : ""}">喜欢</button>
              <button data-k="save" class="${st.savedKind === "save" ? "on" : ""}">收藏</button>
              <button data-k="note" class="${st.savedKind === "note" ? "on" : ""}">有笔记</button>
              <button data-k="deep" class="${st.savedKind === "deep" ? "on" : ""}">已精读</button>
              <button data-k="hidden" class="${st.savedKind === "hidden" ? "on" : ""}">不想看</button>
            </div>
          </div>
          <div class="export-bar">
            <span style="font-family:var(--mono);font-size:12px;color:var(--muted)">书目导出</span>
            <select id="exp-kind"><option value="all">喜欢 + 收藏</option><option value="deep">仅已精读</option><option value="like">仅喜欢</option><option value="save">仅收藏</option></select>
            <select id="exp-fmt"><option value="bibtex">BibTeX</option><option value="md">Markdown</option><option value="csv">CSV</option><option value="json">JSON</option></select>
            <button id="exp-go" class="btn xs">下载导出</button>
          </div>
          <div class="lib-list" id="saved-lib-list">
            ${st.savedCards.length ? st.savedCards.map((c, i) => `
              <div class="lib-item">
                <div class="lib-item-main" data-saved-detail="${i}">
                  <div class="t" lang="en"><span class="marks">${c.liked ? "♥" : ""}${c.saved ? "❘" : ""}</span>${esc(c.title)}</div>
                  <div class="s">${esc(c.first_author)}${c.n_authors > 1 ? " et al." : ""} · ${esc(c.published)} · ${esc(c.id)}${c.academate ? ` · 精读：${esc(c.academate.ready ? "就绪" : c.academate.processing_stage)}` : ""}</div>
                  ${c.note ? `<div class="n">${esc(c.note)}</div>` : ""}
                </div>
                <div class="btn-row">
                  <button class="btn xs ${c.academate ? "accent" : "subtle"}" data-saved-read="${i}">${c.academate ? "进入精读 →" : "开始精读 →"}</button>
                </div>
              </div>`).join("") : `<div class="empty">该分类下暂无记录</div>`}
          </div>`;
      } else {
        tabBody = anchors.length ? `
          <div class="anchor-grid">
            ${anchors.map((a) => {
              const km = { ai_question: "AI 提问", comment: "批注笔记", highlight: "原文划线" }[a.kind] || a.kind;
              return `
                <button class="anchor-card ${a.kind === "ai_question" ? "qa" : ""}" data-open-url="${esc(a.app_reader_url)}">
                  <span class="anchor-kind">${esc(km)}</span>
                  <span class="anchor-text">${esc(a.text)}</span>
                  <span class="anchor-paper">《${esc(a.paper_title)}》</span>
                </button>`;
            }).join("")}
          </div>` : `<div class="empty">暂无精读批注 — 在精读室中划线或向 AI 提问后，会自动汇集在这里并实时校准你的发现品味。</div>`;
      }

      deskEl.innerHTML = `
        <div class="desk-head">
          <div>
            <div class="kicker">Native Library &amp; Deep Read · 原生精读文库</div>
            <h1>精读</h1>
          </div>
          <form class="desk-import" id="desk-import-form">
            <input id="desk-import-input" placeholder="粘贴 arXiv ID 或链接，秒速解析双语精读（如 2501.12948）">
            <button type="submit" class="btn small accent">导入精读</button>
          </form>
        </div>
        ${tasteBar}
        <div class="desk-org-tabs" id="desk-org-tabs">
          <button data-desk-tab="deep" class="${st.deskTab === "deep" ? "on" : ""}">正在精读 (${items.length})</button>
          <button data-desk-tab="saved" class="${st.deskTab === "saved" ? "on" : ""}">发现收藏与导出</button>
          <button data-desk-tab="anchors" class="${st.deskTab === "anchors" ? "on" : ""}">品味批注墙 (${anchors.length})</button>
        </div>
        ${tabBody}`;

      bindDeskEvents(items);
    }

    function bindDeskEvents(items) {
      $("#desk-go-brief", deskEl)?.addEventListener("click", () => navigate("/briefing"));
      $("#desk-sync-btn", deskEl)?.addEventListener("click", async () => {
        toast("正在通过 arXiv OAI-PMH 检查论文新版…", 2200);
        try {
          const r = await api("/api/bridge/sync?check_versions=true", { method: "POST" });
          const n = (r.version_updates || []).length;
          toast(n ? `发现 ${n} 篇论文发布新版，已推送至精选简报` : "所有精读论文均已是最新版本");
          await fetchDeskAndRender();
          refreshHomePulse();
        } catch (e) { toast("检查失败：" + e.message); }
      });
      $("#desk-import-form", deskEl)?.addEventListener("submit", async (e) => {
        e.preventDefault();
        const val = $("#desk-import-input", deskEl).value.trim();
        if (!val) return toast("请输入 arXiv ID 或链接");
        await doQuickImport(val, false);
      });
      $$("[data-desk-tab]", deskEl).forEach((b) => b.addEventListener("click", async () => {
        st.deskTab = b.dataset.deskTab;
        if (st.deskTab === "saved") {
          const r = await api(`/api/library?kind=${encodeURIComponent(st.savedKind)}`).catch(() => ({ cards: [] }));
          st.savedCards = r.cards || [];
        }
        renderDesk();
      }));

      $("#desk-filter-seg", deskEl)?.addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        st.deskFilter = b.dataset.f;
        renderDesk();
      });
      $("#desk-lib-pills", deskEl)?.addEventListener("click", (e) => {
        const b = e.target.closest("[data-lid]"); if (!b) return;
        st.deskLibraryId = b.dataset.lid;
        fetchDeskAndRender();
      });
      $("#desk-new-lib", deskEl)?.addEventListener("click", async () => {
        const name = prompt("新建精读文集名称：");
        if (!name || !name.trim()) return;
        try { await api("/api/engine/libraries", { method: "POST", body: { name: name.trim() } }); toast("文集已创建"); fetchDeskAndRender(); }
        catch (err) { toast("创建失败：" + err.message); }
      });
      let searchT = 0;
      $("#desk-search-inp", deskEl)?.addEventListener("input", (e) => {
        st.deskQuery = e.target.value;
        clearTimeout(searchT);
        searchT = setTimeout(() => fetchDeskAndRender(), 260);
      });

      $$("[data-open-pid]", deskEl).forEach((el) => el.addEventListener("click", () => {
        navigate("/read/" + encodeURIComponent(el.dataset.openPid), { from: "desk" });
      }));
      $$("[data-open-url]", deskEl).forEach((el) => el.addEventListener("click", () => {
        navigate(el.dataset.openUrl, { from: "desk" });
      }));
      $$("[data-send-aid]", deskEl).forEach((el) => el.addEventListener("click", () => {
        doQuickImport(el.dataset.sendAid, false);
      }));
      $$("[data-fav-pid]", deskEl).forEach((btn) => btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        const pid = btn.dataset.favPid, nextFav = btn.dataset.favVal !== "1";
        try {
          await api(`/api/reader/papers/${encodeURIComponent(pid)}/preferences`, { method: "PATCH", body: { is_favorite: nextFav } });
          const row = items.find((x) => (x.paper_id || x.academate_paper_id) === pid);
          if (row) row.is_favorite = nextFav;
          renderDesk();
          toast(nextFav ? "已加星标收藏" : "已取消星标");
        } catch (err) { toast("操作失败：" + err.message); }
      }));
      $$("[data-rm-item]", deskEl).forEach((btn) => btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        if (!confirm("确认将该论文从当前文集移出吗？若无其他文集引用，本地缓存数据与图片将一并清理。")) return;
        try {
          await api(`/api/engine/libraries/${encodeURIComponent(btn.dataset.rmLib)}/items/${encodeURIComponent(btn.dataset.rmItem)}`, { method: "DELETE" });
          toast("已从文集移出");
          fetchDeskAndRender();
          refreshHomePulse();
        } catch (err) { toast("移出失败：" + err.message); }
      }));

      $("#saved-kind-seg", deskEl)?.addEventListener("click", async (e) => {
        const b = e.target.closest("button"); if (!b) return;
        st.savedKind = b.dataset.k;
        const r = await api(`/api/library?kind=${encodeURIComponent(st.savedKind)}`).catch(() => ({ cards: [] }));
        st.savedCards = r.cards || [];
        renderDesk();
      });
      $$("[data-saved-detail]", deskEl).forEach((el) => el.addEventListener("click", () => {
        openDetail(st.savedCards[+el.dataset.savedDetail]);
      }));
      $$("[data-saved-read]", deskEl).forEach((el) => el.addEventListener("click", () => {
        const c = st.savedCards[+el.dataset.savedRead];
        if (c.academate?.academate_paper_id) navigate("/read/" + encodeURIComponent(c.academate.academate_paper_id), { from: "desk" });
        else openDeepReadById(c.id, c.version, "desk");
      }));
      $("#exp-go", deskEl)?.addEventListener("click", async () => {
        const kind = $("#exp-kind", deskEl).value, fmt = $("#exp-fmt", deskEl).value;
        const r = await api(`/api/export?kind=${kind}&fmt=${fmt}`, { raw: true });
        const text = await r.text();
        const ext = { bibtex: "bib", md: "md", csv: "csv", json: "json" }[fmt];
        const a = document.createElement("a");
        a.href = URL.createObjectURL(new Blob([text], { type: "text/plain;charset=utf-8" }));
        a.download = `paperloom-${kind}-${new Date().toISOString().slice(0, 10)}.${ext}`;
        a.click();
      });
    }

    async function doQuickImport(source, force) {
      toast("正在解析论文全文与高清插图…", 2200);
      try {
        const res = await api("/api/reader/import", { method: "POST", body: { source, force }, timeout: 35000 });
        refreshHomePulse();
        navigate(res.app_reader_url || `/read/${encodeURIComponent(res.target_id)}`, { from: "desk" });
      } catch (e) {
        toast("导入失败：" + e.message);
      }
    }

    // ---------------------------------------------------------------- PAPER STUDIO (/read/:id)
    function isReadyMode(mode) { return mode === "native" || mode === "academate"; }

    async function openPaper(targetId, opts = {}) {
      flushReadingState();
      clearTimers();
      hideSelPop();
      st.subview = "studio";
      st.target = targetId;
      st.from = opts.from || "desk";
      st.doc = null;
      st.versionInfo = null;
      st.blocks = [];
      st.nextCursor = null;
      st.annotations = [];
      st.visualMap = null;
      st.bib = null;
      st.activeBlockId = null;
      st.lastProgressSent = -1;
      setFocusMode(true);
      studioEl.innerHTML = `<div class="empty" style="margin-top:12vh">正在展开原生精读室…</div>`;

      try {
        const encTarget = String(targetId).split("/").map(encodeURIComponent).join("/");
        const doc = await api(`/api/reader/doc/${encTarget}`, { timeout: 25000 });
        st.doc = doc;
        st.progressRevision = Number(doc.reading_state?.revision ?? doc.link?.progress_revision ?? 0);
        const title = doc.paper?.title || doc.local_card?.title || targetId;
        document.title = `${title} · PaperLoom 精读`;

        if (isReadyMode(doc.mode)) {
          renderStudioShell();
          await Promise.all([loadBlocksPage(null), loadAnnotations(), loadVisualMap()]);
          const tp = doc.translation_progress;
          if (tp && (tp.running > 0 || (doc.ai_configured && tp.pending > 0 && tp.succeeded > 0))) {
            schedule(() => pollTranslationProgress(doc.target_id), 3500);
          }
          if (opts.checkVersions) checkArxivVersions(true);
          if (doc.reading_state?.block_id) schedule(() => scrollToBlock(doc.reading_state.block_id, false), 150);
        } else if (doc.mode === "compiling" || doc.mode === "failed") {
          renderCompilingStudio();
          if (doc.mode === "compiling") schedule(() => pollCompiling(targetId), 1800);
        } else {
          renderLocalPreviewStudio();
        }
      } catch (e) {
        if (e.message !== "AUTH_REQUIRED") {
          studioEl.innerHTML = `
            <div style="padding:40px 20px;max-width:600px;margin:0 auto;text-align:center">
              <div class="kicker">PaperLoom Reader</div>
              <h2 style="font-family:var(--serif)">未能打开这篇论文</h2>
              <p style="color:var(--muted)">${esc(e.message)}</p>
              <div class="btn-row" style="justify-content:center;margin-top:16px">
                <button class="btn small" id="r-err-back">返回精读文库</button>
                <button class="btn small subtle" id="r-err-home">回到发现页</button>
              </div>
            </div>`;
          $("#r-err-back", studioEl)?.addEventListener("click", () => navigate("/read"));
          $("#r-err-home", studioEl)?.addEventListener("click", () => navigate("/"));
        }
      }
    }

    async function pollCompiling(targetId) {
      if (st.subview !== "studio" || st.target !== targetId) return;
      try {
        const encTarget = String(targetId).split("/").map(encodeURIComponent).join("/");
        const doc = await api(`/api/reader/doc/${encTarget}`, { timeout: 15000 });
        st.doc = doc;
        if (isReadyMode(doc.mode)) {
          toast("论文全文与高清插图解析就绪！");
          renderStudioShell();
          await Promise.all([loadBlocksPage(null), loadAnnotations(), loadVisualMap()]);
          if (doc.ai_configured) schedule(() => pollTranslationProgress(doc.target_id), 3500);
          refreshHomePulse();
          return;
        }
        renderCompilingStudio();
        if (doc.mode === "compiling") schedule(() => pollCompiling(targetId), 2000);
      } catch { schedule(() => pollCompiling(targetId), 3500); }
    }

    function backFromStudio() {
      flushReadingState();
      clearTimers();
      hideSelPop();
      if (st.from === "feed") navigate("/");
      else if (st.from === "briefing") navigate("/briefing");
      else navigate("/read");
    }

    function renderLocalCardBody(c) {
      if (!c) return "";
      const g = c.glance || {};
      const rows = [["问题", g.problem], ["方法", g.method], ["结果", g.result]].filter(([, t]) => t);
      return `
        ${c.fig ? `<figure class="r-fig"><div class="r-fig-plate"><img src="${esc(c.fig)}" alt="Key figure" data-zoom="${esc(c.fig)}"><span class="r-fig-zoom-tag">放大 ⤢</span></div></figure>` : ""}
        ${rows.length ? `
          <div class="r-callout" style="margin:16px 0">
            <div class="r-callout-head">速览 · At a Glance</div>
            ${rows.map(([l, t]) => `<p style="margin:6px 0;font-family:var(--serif);line-height:1.58"><b style="color:var(--red);margin-right:8px">${l}</b>${esc(t)}</p>`).join("")}
          </div>` : ""}
        ${c.abstract ? `<div class="r-abstract"><div class="r-abstract-lbl">Abstract</div><div lang="en">${renderMathInEscapedHTML(c.abstract, esc)}</div></div>` : ""}`;
    }

    function renderCompilingStudio() {
      const doc = st.doc, p = doc.paper || {}, c = doc.local_card;
      const stage = String(p.processing_stage || "QUEUED").toUpperCase();
      const failed = stage === "FAILED";
      const idx = stage === "COMPILING" ? 1 : stage === "READING_READY" ? 2 : 0;
      const title = p.title && !p.title.startsWith("arXiv:") ? p.title : (c?.title || p.title || st.target);
      studioEl.innerHTML = `
        <div class="studio-bar">
          <div class="studio-bar-left">
            <button class="btn xs subtle" id="st-back">← 返回</button>
            <span class="studio-title" lang="en">${esc(title)}</span>
          </div>
          <div class="studio-bar-right">
            <span class="pill-badge ${failed ? "tier-s" : "busy"}">${esc(failed ? "解析失败" : "原生解析中")}</span>
            <button class="btn xs subtle" id="st-recheck">刷新状态</button>
          </div>
        </div>
        <div class="r-canvas">
          <div class="r-doc single-col">
            <div class="compiling-card">
              <div class="kicker">${failed ? "Compile Failed · 解析受阻" : "Native Compiler · 原生秒速解析中"}</div>
              <h2 style="margin:0;font-family:var(--serif);font-size:26px">${failed ? "本次解析未成功，可一键重试或切换 PDF 引擎" : "正在解析 arXiv 结构、公式与高清本地插图"}</h2>
              <p style="margin:0;color:var(--ink-2);font-size:14px;line-height:1.65">
                ${failed
                  ? esc(p.error_message || "arXiv 源站暂时超时或文档结构异常，请点击下方按钮重试。")
                  : "PaperLoom 原生引擎优先抓取 arXiv 官方 HTML + SVG/PNG 高清插图，缺失图自动从官方 PDF 补全，通常 2–5 秒即可进入双语精读。"}
              </p>
              ${failed ? `
                <div class="btn-row">
                  <button class="btn small accent" id="st-retry-auto">重新自动解析</button>
                  <button class="btn small subtle" id="st-retry-pdf">改用 PDF 引擎解析</button>
                  ${p.pdf_url ? `<button class="btn small subtle" data-u="${esc(p.pdf_url)}">查看原 PDF ↗</button>` : ""}
                </div>` : `
                <div class="compiling-steps">
                  <span class="c-step ${idx > 0 ? "done" : "now"}">1. 获取 arXiv 源文档</span>
                  <span class="c-step ${idx > 1 ? "done" : idx === 1 ? "now" : ""}">2. 缓存高清图片 &amp; KaTeX 公式</span>
                  <span class="c-step ${idx >= 2 ? "done" : ""}">3. 进入双语精读室</span>
                </div>
                <div class="btn-row">${p.pdf_url ? `<button class="btn xs subtle" data-u="${esc(p.pdf_url)}">先看 arXiv PDF ↗</button>` : ""}</div>`}
            </div>
            <header class="r-header">
              <div class="r-folio"><span>arXiv:${esc(p.arxiv_id || c?.id || "")} ${esc(p.arxiv_version || "")}</span>${c?.venue ? `<span>${esc(c.venue)}</span>` : ""}</div>
              <h1 lang="en">${esc(title)}</h1>
              ${c ? `<div class="r-authors">${c.authors.map(esc).join(", ")}</div>` : ""}
            </header>
            ${renderLocalCardBody(c)}
          </div>
        </div>`;
      $("#st-back", studioEl)?.addEventListener("click", backFromStudio);
      $("#st-recheck", studioEl)?.addEventListener("click", () => pollCompiling(st.target));
      $("#st-retry-auto", studioEl)?.addEventListener("click", () => triggerRecompile(doc.target_id, "auto"));
      $("#st-retry-pdf", studioEl)?.addEventListener("click", () => triggerRecompile(doc.target_id, "pdf"));
      $$("[data-u]", studioEl).forEach((b) => b.addEventListener("click", () => openUrl(b.dataset.u)));
      $$("[data-zoom]", studioEl).forEach((img) => img.addEventListener("click", () => openViewer(img.dataset.zoom)));
    }

    async function triggerRecompile(paperId, source) {
      toast(source === "pdf" ? "已切换为 PDF 引擎重新解析…" : "已提交重新解析全文与插图…", 2400);
      try {
        await api(`/api/reader/papers/${encodeURIComponent(paperId)}/recompile`, { method: "POST", body: { source } });
        openPaper(paperId, { from: st.from });
      } catch (err) { toast("重解析失败：" + err.message); }
    }

    function renderLocalPreviewStudio() {
      const doc = st.doc, c = doc.local_card;
      studioEl.innerHTML = `
        <div class="studio-bar">
          <div class="studio-bar-left">
            <button class="btn xs subtle" id="st-back">← 返回</button>
            <span class="studio-title" lang="en">${esc(c.title)}</span>
          </div>
          <div class="studio-bar-right">
            <button class="btn xs accent" id="lp-send-am">开启原生双语精读 + 理解图 →</button>
            <button class="btn xs subtle" data-u="${esc(c.pdf_url)}">PDF ↗</button>
            <button class="btn xs subtle" data-u="${esc(c.html_url)}">HTML ↗</button>
          </div>
        </div>
        <div class="r-canvas">
          <div class="r-doc single-col">
            <header class="r-header">
              <div class="r-folio"><span>arXiv:${esc(c.id)}</span><span>${esc(c.primary)}</span><span>${esc(c.published)}</span>${c.venue ? `<span>${esc(c.venue)}</span>` : ""}</div>
              <h1 lang="en">${esc(c.title)}</h1>
              <div class="r-authors">${c.authors.map(esc).join(", ")}</div>
            </header>
            ${renderLocalCardBody(c)}
            <section style="margin-top:24px;padding-top:18px;border-top:1.5px solid var(--ink)">
              <div class="kicker">Marginalia · 阅读笔记</div>
              <h3 style="font-family:var(--serif);margin:4px 0 8px">我的阅读笔记（同步校准发现与每日精选）</h3>
              <textarea id="lp-note" rows="4" placeholder="记录核心洞察、疑问或复现要点…">${esc(c.note || "")}</textarea>
              <div class="btn-row" style="margin-top:10px">
                <button class="btn small" id="lp-save-note">保存笔记</button>
                <button class="btn small subtle" id="lp-like">${c.liked ? "♥ 已喜欢" : "♡ 喜欢"}</button>
                <button class="btn small subtle" id="lp-save">${c.saved ? "★ 已收藏" : "☆ 收藏"}</button>
              </div>
            </section>
          </div>
        </div>`;
      $("#st-back", studioEl)?.addEventListener("click", backFromStudio);
      $("#lp-send-am", studioEl)?.addEventListener("click", () => doQuickImport(c.id, false));
      $$("[data-u]", studioEl).forEach((b) => b.addEventListener("click", () => openUrl(b.dataset.u)));
      $$("[data-zoom]", studioEl).forEach((img) => img.addEventListener("click", () => openViewer(img.dataset.zoom)));
      $("#lp-save-note", studioEl)?.addEventListener("click", async () => {
        c.note = $("#lp-note", studioEl).value.trim();
        await sendEvent(c.id, "comment", { text: c.note });
        toast("笔记已保存");
      });
      $("#lp-like", studioEl)?.addEventListener("click", async (e) => {
        c.liked = !c.liked; await sendEvent(c.id, c.liked ? "like" : "unlike");
        e.currentTarget.textContent = c.liked ? "♥ 已喜欢" : "♡ 喜欢";
      });
      $("#lp-save", studioEl)?.addEventListener("click", async (e) => {
        c.saved = !c.saved; await sendEvent(c.id, c.saved ? "save" : "unsave");
        e.currentTarget.textContent = c.saved ? "★ 已收藏" : "☆ 收藏";
      });
    }

    // ---------------------------------------------------------------- Full 3-Pane Native Studio
    function renderTasteImpactHTML() {
      const ti = st.doc?.taste_impact;
      if (!ti) return "";
      const prog = ti.progress_observed && ti.progress != null ? ` · 已读 ${Math.round(ti.progress * 100)}%` : "";
      return `
        <div class="r-impact-bar" id="r-impact-bar">
          <span>品味闭环：已贡献 <b>${ti.anchor_count}</b> 条锚点（${ti.highlight_count} 划线 · ${ti.comment_count} 批注 · ${ti.qa_count} 问答）${prog} → 实时校准发现流与每日推送</span>
        </div>`;
    }

    function renderVersionBannerHTML() {
      const vi = st.versionInfo;
      if (!vi || !vi.has_update) return "";
      return `
        <div class="r-ver-banner">
          <span><b>发现 arXiv 新版本 ${esc(vi.latest_version)}</b>（当前阅读 ${esc(vi.current_version)}），可一键导入新版并自动迁移已有划线批注。</span>
          <button class="btn xs accent" id="r-upgrade-ver" data-ver="${esc(vi.latest_version)}">升级至 ${esc(vi.latest_version)} →</button>
        </div>`;
    }

    function renderStudioShell() {
      const doc = st.doc, p = doc.paper || {}, c = doc.local_card;
      const isFav = !!(p.is_favorite ?? doc.link?.is_favorite);
      const tp = doc.translation_progress;
      const transPct = tp && tp.eligible > 0 ? Math.round((tp.succeeded / tp.eligible) * 100) : 0;
      const transText = tp && tp.eligible > 0 ? (transPct >= 100 ? "全文已译" : `译文 ${transPct}%`) : "精读就绪";
      const editions = doc.editions || [];
      const isSide = st.mode === "bi" && st.biLayout === "side";

      studioEl.innerHTML = `
        <div class="studio-bar">
          <div class="studio-bar-left">
            <button class="btn xs subtle" id="st-back">← 返回</button>
            <span class="studio-title" lang="en" title="${esc(p.title || "")}">${esc(p.title || st.target)}</span>
            <span class="pill-badge ${transPct >= 100 ? "ready" : "busy"}" id="st-trans-pill">${esc(transText)}</span>
          </div>
          <div class="studio-bar-right">
            <div class="mode-seg" id="st-mode-seg" role="group" aria-label="显示语言模式">
              <button data-m="bi" class="${st.mode === "bi" ? "on" : ""}">双语</button>
              <button data-m="en" class="${st.mode === "en" ? "on" : ""}">原文</button>
              <button data-m="zh" class="${st.mode === "zh" ? "on" : ""}">译文</button>
            </div>
            ${st.mode === "bi" ? `<button class="btn xs subtle" id="st-layout-btn" title="切换双语并排或上下对照">${st.biLayout === "side" ? "并排" : "上下"}</button>` : ""}
            <button class="btn xs subtle" id="st-trans-btn" title="翻译全文或补译未完成段落">补译</button>
            <button class="btn xs subtle" id="st-reparse-btn" title="重新解析正文与修复插图">重解析</button>
            <button class="btn xs subtle" id="st-fav" title="收藏/取消收藏">${isFav ? "★" : "☆"}</button>
            <button class="btn xs subtle" id="st-ver-btn" title="检查 arXiv 新版本">版本</button>
            <button class="btn xs subtle" id="st-toc-btn">目录</button>
            <button class="btn xs subtle" id="st-insp-btn">图谱/批注</button>
          </div>
        </div>
        <div class="r-progress-rail"><div class="r-progress-fill" id="r-progress-fill"></div></div>
        <div class="studio-body ${st.showToc ? "" : "hide-toc"} ${st.showInsp ? "" : "hide-insp"}" id="st-body">
          <aside class="r-toc-pane" id="r-toc-pane">
            <div class="r-pane-head">
              <span class="kicker">Contents · 目录</span>
              <button class="r-pane-close" data-close-pane="toc">收起</button>
            </div>
            <div class="toc-list" id="r-toc-list"></div>
          </aside>

          <section class="r-canvas" id="r-canvas">
            <article class="r-doc ${isSide ? "" : "single-col"}" id="r-doc">
              <div id="r-ver-slot">${renderVersionBannerHTML()}</div>
              <header class="r-header">
                <div class="r-folio">
                  <span>arXiv:${esc(p.arxiv_id || "")} ${esc(p.arxiv_version || "")}</span>
                  <span class="pill-badge">${esc(sourceKindLabel(p.source_kind))}</span>
                  ${p.figure_count ? `<span>${p.figure_count} 张本地缓存图</span>` : ""}
                  ${c?.venue ? `<span>${esc(c.venue)}</span>` : ""}
                  ${c?.published ? `<span>${esc(c.published)}</span>` : ""}
                  ${editions.length > 1 ? `
                    <span style="display:inline-flex;gap:4px;align-items:center">
                      ${editions.map((ed) => `<button class="ev-pill" style="${ed.is_current ? "border-color:var(--red);color:var(--red);font-weight:700" : ""}" data-ed-url="${esc(ed.app_reader_url)}">${esc(ed.arxiv_version)}</button>`).join("")}
                      <button class="ev-pill" id="r-open-mig">迁移批注</button>
                    </span>` : ""}
                  <span style="margin-left:auto;display:flex;gap:6px">
                    ${p.pdf_url ? `<button class="ev-pill" data-u="${esc(p.pdf_url)}">arXiv PDF ↗</button>` : ""}
                    ${p.html_url ? `<button class="ev-pill" data-u="${esc(p.html_url)}">arXiv HTML ↗</button>` : ""}
                  </span>
                </div>
                <h1 lang="en">${renderMathInEscapedHTML(p.title || c?.title || "", esc)}</h1>
                <div class="r-authors">${(p.authors || []).map((a) => esc(typeof a === "string" ? a : a.name)).join(", ") || (c ? c.authors.map(esc).join(", ") : "")}</div>
                <div id="r-impact-slot">${renderTasteImpactHTML()}</div>
                ${p.abstract ? `<div class="r-abstract"><div class="r-abstract-lbl">Abstract · 摘要</div><div lang="en">${renderMathInEscapedHTML(p.abstract, esc)}</div></div>` : ""}
              </header>
              <div class="r-blocks" id="r-blocks"><div class="empty">正在载入论文正文…</div></div>
              <div id="r-more-wrap" style="text-align:center;margin-top:28px"></div>
            </article>
          </section>

          <aside class="r-insp-pane" id="r-insp-pane">
            <div class="r-pane-head">
              <span class="kicker">Inspector · 研读助手</span>
              <button class="r-pane-close" data-close-pane="insp">收起</button>
            </div>
            <div class="insp-tabs" id="r-insp-tabs">
              <button data-tab="map" class="${st.inspTab === "map" ? "on" : ""}">理解图</button>
              <button data-tab="notes" class="${st.inspTab === "notes" ? "on" : ""}">批注/AI</button>
              <button data-tab="refs" class="${st.inspTab === "refs" ? "on" : ""}">文献</button>
            </div>
            <div class="insp-body" id="r-insp-body"></div>
          </aside>
        </div>`;

      renderOutline();
      bindStudioEvents();
    }

    async function checkArxivVersions(silent = false) {
      if (!st.doc) return;
      const pid = st.doc.target_id;
      if (!silent) toast("正在通过 OAI-PMH 检查 arXiv 最新版本…", 2000);
      try {
        const vi = await api(`/api/reader/papers/${encodeURIComponent(pid)}/versions?check=true`, { timeout: 20000 });
        st.versionInfo = vi;
        const slot = $("#r-ver-slot", studioEl);
        if (slot) {
          slot.innerHTML = renderVersionBannerHTML();
          $("#r-upgrade-ver", slot)?.addEventListener("click", (e) => doUpgradeVersion(e.currentTarget.dataset.ver, false));
        }
        if (!silent) toast(vi.has_update ? `发现新版本 ${vi.latest_version}` : `当前已是最新版本 (${vi.current_version})`);
      } catch (err) {
        if (!silent) toast("版本检查失败：" + err.message);
      }
    }

    async function doUpgradeVersion(ver, force) {
      if (!st.doc) return;
      const pid = st.doc.target_id;
      toast(`正在导入新版 ${ver}…`, 2200);
      try {
        const r = await api(`/api/reader/papers/${encodeURIComponent(pid)}/upgrade`, { method: "POST", body: { version: ver, force }, timeout: 30000 });
        toast(`新版 ${ver} 已入库，正在跳转`);
        refreshHomePulse();
        navigate(r.app_reader_url || `/read/${encodeURIComponent(r.target_paper_id)}`, { from: st.from });
      } catch (e) { toast("升级失败：" + e.message); }
    }

    async function openMigrationSheet() {
      const editions = st.doc?.editions || [];
      const curPid = st.doc?.target_id;
      const others = editions.filter((e) => (e.paper_id || e.academate_paper_id) !== curPid);
      if (!others.length) return toast("暂无可迁移的同论文其他版本");
      const src = others[0];
      const srcPid = src.paper_id || src.academate_paper_id;
      openSheet(`<div class="kicker">Annotation Migration · 批注跨版本迁移</div><h3>从 ${esc(src.arxiv_version)} 迁移划线批注至当前版本</h3><div class="empty" style="padding:24px 0">正在比对可迁移批注…</div>`);
      try {
        const prev = await api(`/api/bridge/migrations/${encodeURIComponent(srcPid)}?target_paper_id=${encodeURIComponent(curPid)}`);
        const cands = prev.candidates || [];
        if (!cands.length) {
          openSheet(`<div class="kicker">Annotation Migration</div><h3>无可迁移的新批注</h3><p style="color:var(--muted)">版本 ${esc(src.arxiv_version)} 的批注均已同步或暂无批注。</p><button class="btn small" id="mig-close">关闭</button>`);
          $("#mig-close").onclick = closeSheet;
          return;
        }
        openSheet(`
          <div class="kicker">Annotation Migration · 批注跨版本迁移</div>
          <h3>从 ${esc(src.arxiv_version)} 复制批注 (${cands.length} 条可用)</h3>
          <div style="display:flex;flex-direction:column;gap:8px;max-height:46vh;overflow-y:auto;margin:10px 0">
            ${cands.map((c) => {
              const id = c.source_annotation_id || c.id;
              return `<label class="chk" style="align-items:flex-start;padding:8px;background:var(--paper-2);border-radius:4px">
                <input type="checkbox" class="mig-chk" value="${esc(id)}" checked>
                <span style="font-size:13px">${esc(c.exact_quote || c.body || id)}</span>
              </label>`;
            }).join("")}
          </div>
          <div class="btn-row"><button class="btn small accent" id="mig-go">复制到当前版本</button><button class="btn small subtle" id="mig-cancel">取消</button></div>`);
        $("#mig-cancel").onclick = closeSheet;
        $("#mig-go").onclick = async () => {
          const ids = $$(".mig-chk:checked").map((x) => x.value);
          if (!ids.length) return toast("请至少选择一条批注");
          try {
            const res = await api(`/api/bridge/migrations/${encodeURIComponent(srcPid)}/copy`, {
              method: "POST",
              body: { target_paper_id: curPid, source_annotation_ids: ids },
            });
            closeSheet();
            toast(`已迁移 ${res.copied || ids.length} 条批注`);
            await loadAnnotations();
          } catch (err) { toast("迁移失败：" + err.message); }
        };
      } catch (err) {
        openSheet(`<div class="kicker">Annotation Migration</div><h3>迁移预览失败</h3><p style="color:var(--muted)">${esc(err.message)}</p>`);
      }
    }

    function openReparseSheet() {
      const pid = st.doc?.target_id;
      if (!pid) return;
      openSheet(`
        <div class="kicker">Native Compiler · 重新解析与插图修复</div>
        <h3>选择解析策略</h3>
        <p style="font-size:13.5px;color:var(--ink-2);line-height:1.6">
          已有中文译文和划线批注将尽可能保留。若原论文 HTML 排版有缺失，可切换为 PyMuPDF PDF 解析引擎直接提取全部文字与插图。
        </p>
        <div class="btn-row" style="margin-top:12px">
          <button class="btn small accent" id="rp-auto">自动解析（HTML 优先 + PDF 补图）</button>
          <button class="btn small subtle" id="rp-pdf">强制使用 PDF 引擎解析</button>
          <button class="btn small subtle" id="rp-cancel">取消</button>
        </div>`);
      $("#rp-cancel").onclick = closeSheet;
      $("#rp-auto").onclick = () => { closeSheet(); triggerRecompile(pid, "auto"); };
      $("#rp-pdf").onclick = () => { closeSheet(); triggerRecompile(pid, "pdf"); };
    }

    function bindStudioEvents() {
      const pid = st.doc.target_id;
      $("#st-back", studioEl)?.addEventListener("click", backFromStudio);
      $$("[data-u]", studioEl).forEach((b) => b.addEventListener("click", () => openUrl(b.dataset.u)));
      $$("[data-ed-url]", studioEl).forEach((b) => b.addEventListener("click", () => navigate(b.dataset.edUrl, { from: st.from })));
      $("#r-open-mig", studioEl)?.addEventListener("click", openMigrationSheet);
      $("#st-ver-btn", studioEl)?.addEventListener("click", () => checkArxivVersions(false));
      $("#st-reparse-btn", studioEl)?.addEventListener("click", openReparseSheet);

      $("#st-mode-seg", studioEl)?.addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        st.mode = b.dataset.m;
        try { localStorage.setItem("pl.rmode", JSON.stringify(st.mode)); } catch {}
        renderStudioShell();
        renderBlocks();
        renderInspector();
      });
      $("#st-layout-btn", studioEl)?.addEventListener("click", () => {
        st.biLayout = st.biLayout === "side" ? "stack" : "side";
        try { localStorage.setItem("pl.bilayout", JSON.stringify(st.biLayout)); } catch {}
        renderStudioShell();
        renderBlocks();
        renderInspector();
      });
      $("#st-fav", studioEl)?.addEventListener("click", async (e) => {
        const cur = !!(st.doc.paper?.is_favorite ?? st.doc.link?.is_favorite);
        const nxt = !cur;
        try {
          await api(`/api/reader/papers/${encodeURIComponent(pid)}/preferences`, { method: "PATCH", body: { is_favorite: nxt } });
          if (st.doc.paper) st.doc.paper.is_favorite = nxt;
          if (st.doc.link) st.doc.link.is_favorite = nxt;
          e.currentTarget.textContent = nxt ? "★" : "☆";
          toast(nxt ? "已收藏这篇论文" : "已取消收藏");
        } catch (err) { toast("操作失败：" + err.message); }
      });
      $("#st-trans-btn", studioEl)?.addEventListener("click", async () => {
        try {
          const r = await api(`/api/reader/papers/${encodeURIComponent(pid)}/translations/remaining`, { method: "POST" });
          const q = Number(r.queued || 0);
          toast(q > 0 ? `已启动翻译 ${q} 个段落，译文将自动刷新显示` : "全文译文已全部就绪");
          if (q > 0) schedule(() => pollTranslationProgress(pid), 2800);
        } catch (err) {
          toast("补译失败：" + err.message, 4000);
          if (err.code === "AI_NOT_CONFIGURED") navigate("/settings#engine");
        }
      });

      const tocPane = $("#r-toc-pane", studioEl), inspPane = $("#r-insp-pane", studioEl), stBody = $("#st-body", studioEl);
      const isDesktop = () => window.innerWidth >= 1120;
      $("#st-toc-btn", studioEl)?.addEventListener("click", () => {
        if (isDesktop()) { st.showToc = !st.showToc; stBody.classList.toggle("hide-toc", !st.showToc); }
        else { inspPane.classList.remove("open"); tocPane.classList.toggle("open"); }
      });
      $("#st-insp-btn", studioEl)?.addEventListener("click", () => {
        if (isDesktop()) { st.showInsp = !st.showInsp; stBody.classList.toggle("hide-insp", !st.showInsp); }
        else { tocPane.classList.remove("open"); inspPane.classList.toggle("open"); }
      });
      $$("[data-close-pane]", studioEl).forEach((b) => b.addEventListener("click", () => {
        tocPane.classList.remove("open"); inspPane.classList.remove("open");
      }));

      $("#r-insp-tabs", studioEl)?.addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        st.inspTab = b.dataset.tab;
        $$("#r-insp-tabs button", studioEl).forEach((x) => x.classList.toggle("on", x === b));
        if (st.inspTab === "refs" && !st.bib) loadBibliography();
        else renderInspector();
      });

      const canvas = $("#r-canvas", studioEl);
      const progFill = $("#r-progress-fill", studioEl);
      canvas.addEventListener("mouseup", () => schedule(checkTextSelection, 20));
      canvas.addEventListener("touchend", () => schedule(checkTextSelection, 120));
      canvas.addEventListener("scroll", () => {
        hideSelPop();
        if (progFill) {
          const max = Math.max(1, canvas.scrollHeight - canvas.clientHeight);
          progFill.style.width = Math.min(100, Math.max(0, (canvas.scrollTop / max) * 100)).toFixed(1) + "%";
        }
      }, { passive: true });
    }

    async function pollTranslationProgress(pid) {
      if (st.subview !== "studio" || st.doc?.target_id !== pid) return;
      try {
        const tp = await api(`/api/reader/papers/${encodeURIComponent(pid)}/progress`);
        const prevDone = st.doc.translation_progress?.succeeded || 0;
        st.doc.translation_progress = tp;
        const pill = $("#st-trans-pill", studioEl);
        if (pill && tp.eligible > 0) {
          const pct = Math.round((tp.succeeded / tp.eligible) * 100);
          pill.textContent = pct >= 100 ? "全文已译" : `译文 ${pct}%`;
          pill.className = `pill-badge ${pct >= 100 ? "ready" : "busy"}`;
        }
        if (tp.succeeded > prevDone) {
          // Incrementally refresh visible translated blocks without losing scroll position
          const res = await api(`/api/reader/papers/${encodeURIComponent(pid)}/blocks?limit=${Math.max(120, st.blocks.length)}`, { timeout: 20000 });
          if (res?.items?.length) {
            const byId = Object.fromEntries(res.items.map((x) => [x.id, x]));
            st.blocks = st.blocks.map((b) => byId[b.id] || b);
            renderBlocks();
          }
        }
        if (tp.running > 0 || (tp.pending > 0 && tp.succeeded > prevDone)) {
          schedule(() => pollTranslationProgress(pid), 3500);
        } else if (tp.succeeded > prevDone && tp.pending === 0) {
          toast("全文中文译文已全部就绪");
        }
      } catch {}
    }

    function renderOutline() {
      const box = $("#r-toc-list", studioEl);
      if (!box) return;
      const items = st.doc?.outline || [];
      if (!items.length) { box.innerHTML = `<div style="font-size:12.5px;color:var(--muted);padding:10px 4px">暂无目录结构</div>`; return; }
      box.innerHTML = items.map((it) => {
        const lvl = Math.min(3, Math.max(1, Number(it.heading_level || 1)));
        return `<button class="toc-item l${lvl}" data-jump-bid="${esc(it.id)}">${it.display_number ? `<span class="toc-num">${esc(it.display_number)}</span>` : ""}${esc(it.title || "")}</button>`;
      }).join("");
      $$("[data-jump-bid]", box).forEach((b) => b.addEventListener("click", () => {
        $("#r-toc-pane", studioEl)?.classList.remove("open");
        scrollToBlock(b.dataset.jumpBid, true);
      }));
    }

    async function loadBlocksPage(cursor) {
      if (st.loadingBlocks || !st.doc) return;
      st.loadingBlocks = true;
      const pid = st.doc.target_id;
      try {
        const q = cursor ? `?after=${encodeURIComponent(cursor)}&limit=120` : "?limit=120";
        const res = await api(`/api/reader/papers/${encodeURIComponent(pid)}/blocks${q}`, { timeout: 25000 });
        const existingIds = new Set(st.blocks.map((x) => x.id));
        for (const b of (res.items || [])) { if (!existingIds.has(b.id)) st.blocks.push(b); }
        st.nextCursor = res.next_cursor || null;
        renderBlocks();
      } catch (e) { toast("加载正文失败：" + e.message); }
      finally { st.loadingBlocks = false; }
    }

    function blockAnnotationsFor(blockId) {
      return st.annotations.filter((a) => a.block_id === blockId && a.annotation_type !== "AI_RESPONSE");
    }

    function collectPaperGallery(pid) {
      const items = [];
      for (const b of st.blocks) {
        if (b.block_type !== "FIGURE" && b.block_type !== "TABLE") continue;
        const rp = b.render_payload || {};
        for (const a of (rp.assets || [])) {
          if (a && a.path) items.push({ src: assetUrl(pid, a.path), caption: a.caption || rp.caption || b.source_text || "" });
        }
      }
      return items;
    }

    function renderSingleBlock(b, pid) {
      const rp = b.render_payload || {};
      const type = String(b.block_type || "PARAGRAPH").toUpperCase();
      const srcText = String(b.source_text || "");
      const zhText = blockTranslationText(b);
      const bAnns = blockAnnotationsFor(b.id);
      const srcHls = bAnns.filter((a) => a.is_highlighted && a.target === "SOURCE");
      const zhHls = bAnns.filter((a) => a.is_highlighted && a.target === "TRANSLATION");
      const mode = st.mode;
      const biCls = (mode === "bi" && st.biLayout === "side") ? "r-bi side" : "r-bi";
      const zhPlaceholder = b.translation_status === "running"
        ? "正在生成中文译文…"
        : st.doc?.ai_configured
          ? "等待翻译（可点顶部「补译」）"
          : "尚未配置 AI 翻译模型（可前往 设置 → AI 与精读引擎）";

      let inner = "";
      if (type === "SECTION") {
        const lvl = Math.min(4, Math.max(2, Number(b.heading_level || 1) + 1));
        const num = b.display_number ? `<span class="sec-num">${esc(b.display_number)}</span>` : "";
        inner = `<div class="r-sec"><h${lvl} lang="en">${num}${renderMathInEscapedHTML(rp.title || srcText, esc)}</h${lvl}>${zhText && mode !== "en" ? `<div class="r-sec-zh">${renderMathInEscapedHTML(zhText, esc)}</div>` : ""}</div>`;
      } else if (type === "EQUATION" || type === "LATEX_BLOCK") {
        const tex = rp.latex || srcText;
        const eqNum = rp.display_number || b.display_number || "";
        inner = `
          <div class="r-eq">
            <div class="r-eq-row">
              <div class="r-eq-math">${renderKatex(tex, true, esc)}</div>
              ${eqNum ? `<span class="r-eq-num">(${esc(eqNum)})</span>` : ""}
            </div>
            <div class="r-eq-foot"><button class="r-b-btn" data-toggle-tex="${esc(b.id)}">LaTeX 源码</button></div>
            <pre class="r-tex-raw hidden" id="tex-${esc(b.id)}">${esc(tex)}</pre>
          </div>`;
      } else if (type === "FIGURE") {
        const assets = Array.isArray(rp.assets) ? rp.assets.filter((a) => a && a.path) : [];
        const gridCls = assets.length >= 3 ? "r-fig-grid multi-3" : assets.length === 2 ? "r-fig-grid multi-2" : "r-fig-grid";
        const capEn = rp.caption || srcText;
        const figLabel = b.display_number ? `Figure ${b.display_number}` : "Figure";
        const hasPdfBackfill = assets.some((a) => a.source === "pdf_backfill");
        const stageHTML = assets.length
          ? `<div class="${gridCls}">${assets.map((a) => {
              const u = assetUrl(pid, a.path);
              return `
                <div class="r-fig-item">
                  <div class="r-fig-plate" data-fig-zoom="${esc(u)}" data-fig-cap="${esc(a.caption || capEn)}">
                    <img src="${esc(u)}" alt="${esc(a.caption || figLabel)}" loading="lazy" decoding="async" data-fig-bid="${esc(b.id)}">
                    <span class="r-fig-zoom-tag">放大 ⤢</span>
                  </div>
                  ${a.caption ? `<div class="r-fig-subcap">${renderMathInEscapedHTML(a.caption, esc)}</div>` : ""}
                </div>`;
            }).join("")}</div>`
          : `<div class="r-fig-fallback">
              <span>原 HTML 中未包含此图的可渲染资源</span>
              <div class="btn-row">
                <button class="btn xs accent" data-recover-fig="${esc(b.id)}">从原 PDF 提取插图</button>
                ${st.doc?.paper?.pdf_url ? `<button class="btn xs subtle" data-u="${esc(st.doc.paper.pdf_url)}">打开原 PDF ↗</button>` : ""}
              </div>
            </div>`;
        inner = `
          <figure class="r-fig">
            <div class="r-fig-head">
              <span>${esc(figLabel)}${assets.length > 1 ? ` · ${assets.length} 幅子图` : ""}${hasPdfBackfill ? " · PDF 补全" : ""}</span>
              <button class="r-b-btn" data-recover-fig="${esc(b.id)}" title="若图片显示异常，直接从官方 PDF 裁剪高清图">PDF 补图</button>
            </div>
            ${stageHTML}
            <figcaption>
              ${mode !== "zh" && capEn ? `<div class="r-en" data-target="SOURCE">${applyHighlightsWithMath(capEn, srcHls, esc)}</div>` : ""}
              ${mode !== "en" && zhText ? `<div class="r-zh" data-target="TRANSLATION">${applyHighlightsWithMath(zhText, zhHls, esc)}</div>` : ""}
            </figcaption>
          </figure>`;
      } else if (type === "TABLE") {
        let tbl = "";
        if (rp.table_html) {
          tbl = `<div class="r-table-wrap">${enhanceTableHTMLWithMath(rp.table_html, esc)}</div>`;
        } else if (Array.isArray(rp.rows) && rp.rows.length) {
          tbl = `<div class="r-table-wrap"><table class="r-table">${rp.rows.map((row, ri) =>
            `<tr>${(Array.isArray(row) ? row : []).map((cell) => ri === 0 ? `<th>${renderMathInEscapedHTML(cell, esc)}</th>` : `<td>${renderMathInEscapedHTML(cell, esc)}</td>`).join("")}</tr>`
          ).join("")}</table></div>`;
        } else {
          tbl = `<div class="r-en" data-target="SOURCE">${renderMathInEscapedHTML(srcText, esc)}</div>`;
        }
        const tAssets = Array.isArray(rp.assets) ? rp.assets.filter((a) => a && a.path) : [];
        const tImgs = tAssets.length
          ? `<div class="r-fig-grid">${tAssets.map((a) => `<div class="r-fig-plate" data-fig-zoom="${esc(assetUrl(pid, a.path))}"><img src="${esc(assetUrl(pid, a.path))}" alt="Table figure" loading="lazy"><span class="r-fig-zoom-tag">放大 ⤢</span></div>`).join("")}</div>`
          : "";
        inner = `
          <div class="r-fig">
            ${rp.caption ? `<figcaption style="border-top:0;padding-top:0;padding-bottom:6px;border-bottom:1px dashed var(--rule)">
              ${mode !== "zh" ? `<div class="r-en" data-target="SOURCE">${applyHighlightsWithMath(rp.caption, srcHls, esc)}</div>` : ""}
              ${mode !== "en" && zhText ? `<div class="r-zh" data-target="TRANSLATION">${applyHighlightsWithMath(zhText, zhHls, esc)}</div>` : ""}
            </figcaption>` : ""}
            ${tImgs}${tbl}
          </div>`;
      } else if (type === "THEOREM" || type === "ALGORITHM") {
        const head = [rp.display_name, rp.title].filter(Boolean).join(" · ") || type;
        inner = `
          <div class="r-callout ${type === "THEOREM" ? "thm" : "alg"}">
            <div class="r-callout-head">${renderMathInEscapedHTML(head, esc)}</div>
            <div class="${biCls}">
              ${mode !== "zh" ? `<div class="r-en" data-target="SOURCE" lang="en">${applyHighlightsWithMath(srcText, srcHls, esc)}</div>` : ""}
              ${mode !== "en" ? `<div class="r-zh ${zhText ? "" : "pending"}" data-target="TRANSLATION">${zhText ? applyHighlightsWithMath(zhText, zhHls, esc) : esc(zhPlaceholder)}</div>` : ""}
            </div>
          </div>`;
      } else if (type === "CODE") {
        inner = `<pre class="r-code">${esc(rp.code || srcText)}</pre>`;
      } else if (type === "LIST") {
        const tag = rp.environment === "enumerate" ? "ol" : "ul";
        const items = Array.isArray(rp.items) && rp.items.length ? rp.items : srcText.split(/\n+/).filter(Boolean);
        inner = `
          <div class="${biCls}">
            ${mode !== "zh" ? `<${tag} class="r-list r-en" data-target="SOURCE" lang="en">${items.map((x) => `<li>${renderMathInEscapedHTML(typeof x === "string" ? x : x?.text || "", esc)}</li>`).join("")}</${tag}>` : ""}
            ${mode !== "en" ? `<div class="r-zh ${zhText ? "" : "pending"}" data-target="TRANSLATION">${zhText ? applyHighlightsWithMath(zhText, zhHls, esc).replace(/\n/g, "<br>") : esc(zhPlaceholder)}</div>` : ""}
          </div>`;
      } else if (type === "BIBLIOGRAPHY") {
        inner = `<div class="r-sec"><h3><span class="sec-num">Ref</span>References · 参考文献</h3><p style="font-size:13px;color:var(--muted);margin:6px 0 0">点击右侧「文献」标签可检索并一键导入任意引用论文进入原生精读。</p></div>`;
      } else {
        inner = `
          <div class="${biCls}">
            ${mode !== "zh" ? `<div class="r-en" data-target="SOURCE" lang="en">${applyHighlightsWithMath(srcText, srcHls, esc)}</div>` : ""}
            ${mode !== "en" ? `<div class="r-zh ${zhText ? "" : "pending"}" data-target="TRANSLATION">${zhText ? applyHighlightsWithMath(zhText, zhHls, esc) : esc(zhPlaceholder)}</div>` : ""}
          </div>`;
      }

      const showTools = type !== "SECTION" && type !== "BIBLIOGRAPHY";
      return `
        <div class="r-block" data-bid="${esc(b.id)}" id="blk-${esc(b.id)}">
          ${inner}
          ${showTools ? `
            <div class="r-b-tools">
              ${bAnns.length ? `<button class="r-b-badge" data-show-banns="${esc(b.id)}">${bAnns.length} 条批注</button>` : ""}
              <button class="r-b-btn" data-b-act="comment" data-bid="${esc(b.id)}">批注</button>
              <button class="r-b-btn" data-b-act="question" data-bid="${esc(b.id)}">问 AI</button>
            </div>` : ""}
        </div>`;
    }

    async function handleRecoverFigure(bid, btn) {
      if (!st.doc) return;
      const pid = st.doc.target_id;
      if (btn) { btn.disabled = true; btn.textContent = "提取中…"; }
      toast("正在从官方 PDF 定位并提取高清插图…", 2800);
      try {
        const res = await api(`/api/reader/papers/${encodeURIComponent(pid)}/blocks/${encodeURIComponent(bid)}/recover-figure`, { method: "POST", timeout: 45000 });
        const blk = st.blocks.find((x) => x.id === bid);
        if (blk && res.asset) {
          blk.render_payload = blk.render_payload || {};
          const cur = (blk.render_payload.assets || []).filter((a) => a.path !== res.asset.path);
          blk.render_payload.assets = [res.asset, ...cur];
          renderBlocks();
          toast("已从官方 PDF 成功恢复高清插图！");
        }
      } catch (err) {
        toast("PDF 补图失败：" + err.message, 4000);
        if (btn) { btn.disabled = false; btn.textContent = "PDF 补图"; }
      }
    }

    function renderBlocks() {
      const host = $("#r-blocks", studioEl);
      if (!host || !st.doc) return;
      const pid = st.doc.target_id;
      if (!st.blocks.length) { host.innerHTML = `<div class="empty">暂未解析出正文段落</div>`; return; }
      host.innerHTML = st.blocks.map((b) => renderSingleBlock(b, pid)).join("");

      const more = $("#r-more-wrap", studioEl);
      if (more) {
        more.innerHTML = st.nextCursor
          ? `<button class="btn small subtle" id="r-load-more">继续加载后续段落</button>`
          : `<div class="colophon">— 全文终 · End of Paper —</div>`;
        $("#r-load-more", more)?.addEventListener("click", () => loadBlocksPage(st.nextCursor));
      }

      const gallery = collectPaperGallery(pid);
      $$("[data-fig-zoom]", host).forEach((plate) => plate.addEventListener("click", () => {
        openViewer(plate.dataset.figZoom, { gallery, caption: plate.dataset.figCap || "" });
      }));
      // Resilient onerror handler: never display broken browser image icons!
      $$("img[data-fig-bid]", host).forEach((img) => {
        img.addEventListener("error", () => {
          const bid = img.dataset.figBid;
          const plate = img.closest(".r-fig-plate");
          if (!plate) return;
          plate.classList.remove("r-fig-plate");
          plate.removeAttribute("data-fig-zoom");
          plate.innerHTML = `
            <div class="r-fig-fallback">
              <span>插图加载失败（可能网络中断或原图异常）</span>
              <div class="btn-row">
                <button class="btn xs subtle" data-retry-src="${esc(img.src)}">重试</button>
                <button class="btn xs accent" data-recover-fig="${esc(bid)}">从原 PDF 补图</button>
              </div>
            </div>`;
          $("[data-retry-src]", plate)?.addEventListener("click", () => renderBlocks());
          $("[data-recover-fig]", plate)?.addEventListener("click", (e) => handleRecoverFigure(bid, e.currentTarget));
        }, { once: true });
      });

      $$("[data-recover-fig]", host).forEach((b) => b.addEventListener("click", () => handleRecoverFigure(b.dataset.recoverFig, b)));
      $$("[data-u]", host).forEach((b) => b.addEventListener("click", () => openUrl(b.dataset.u)));
      $$("[data-toggle-tex]", host).forEach((b) => b.addEventListener("click", () => {
        $(`#tex-${CSS.escape(b.dataset.toggleTex)}`, host)?.classList.toggle("hidden");
      }));
      $$("[data-b-act]", host).forEach((b) => b.addEventListener("click", () => openBlockActionSheet(b.dataset.bid, b.dataset.bAct, null)));
      $$("[data-show-banns], mark.r-hl", host).forEach((el) => el.addEventListener("click", () => switchInspectorTab("notes", true)));

      setupBlockObserver();
    }

    function setupBlockObserver() {
      if (st.blockIO) st.blockIO.disconnect();
      const canvas = $("#r-canvas", studioEl);
      const blocks = $$(".r-block", studioEl);
      if (!canvas || !blocks.length) return;
      const outlineIds = new Set((st.doc?.outline || []).map((o) => o.id));
      st.blockIO = new IntersectionObserver((entries) => {
        for (const en of entries) {
          if (!en.isIntersecting) continue;
          const bid = en.target.dataset.bid;
          st.activeBlockId = bid;
          if (outlineIds.has(bid)) $$("#r-toc-list .toc-item", studioEl).forEach((x) => x.classList.toggle("on", x.dataset.jumpBid === bid));
          const idx = st.blocks.findIndex((b) => b.id === bid);
          if (idx >= 0) {
            const prog = Math.min(1, Math.max(0.02, (idx + 1) / Math.max(1, st.blocks.length)));
            scheduleReadingStateSync(bid, prog);
          }
          if (st.nextCursor && idx >= st.blocks.length - 12 && !st.loadingBlocks) loadBlocksPage(st.nextCursor);
        }
      }, { root: canvas, rootMargin: "-15% 0px -65% 0px", threshold: 0 });
      blocks.forEach((el) => st.blockIO.observe(el));
    }

    let pendingProg = null;
    function scheduleReadingStateSync(blockId, progress) {
      if (!st.doc || !isReadyMode(st.doc.mode)) return;
      pendingProg = { paperId: st.doc.target_id, blockId, progress };
      if (st.progTimer) return;
      st.progTimer = setTimeout(() => { st.progTimer = null; flushReadingState(); }, 3500);
    }

    async function flushReadingState() {
      if (!pendingProg) return;
      const p = pendingProg;
      pendingProg = null;
      if (Math.abs(p.progress - st.lastProgressSent) < 0.02 && st.lastProgressSent >= 0) return;
      try {
        const r = await api(`/api/reader/papers/${encodeURIComponent(p.paperId)}/reading-state`, {
          method: "PUT",
          body: { block_id: p.blockId, progress: Number(p.progress.toFixed(4)), revision: st.progressRevision },
          timeout: 10000,
        });
        st.lastProgressSent = p.progress;
        if (r && typeof r.revision === "number") st.progressRevision = r.revision;
      } catch {}
    }
    window.addEventListener("pagehide", () => { flushReadingState(); });

    function scrollToBlock(blockId, flash = true) {
      const el = $(`#blk-${CSS.escape(blockId)}`, studioEl);
      if (!el) {
        if (st.nextCursor) loadBlocksPage(st.nextCursor).then(() => scrollToBlock(blockId, flash));
        return;
      }
      el.scrollIntoView({ behavior: "smooth", block: "center" });
      if (flash) {
        el.classList.remove("flash"); void el.offsetWidth; el.classList.add("flash");
        schedule(() => el.classList.remove("flash"), 1400);
      }
    }

    function switchInspectorTab(tab, openMobile = false) {
      st.inspTab = tab;
      $$("#r-insp-tabs button", studioEl).forEach((x) => x.classList.toggle("on", x.dataset.tab === tab));
      if (openMobile && window.innerWidth < 1120) {
        $("#r-toc-pane", studioEl)?.classList.remove("open");
        $("#r-insp-pane", studioEl)?.classList.add("open");
      } else if (window.innerWidth >= 1120 && !st.showInsp) {
        st.showInsp = true;
        $("#st-body", studioEl)?.classList.remove("hide-insp");
      }
      if (tab === "refs" && !st.bib) loadBibliography();
      else renderInspector();
    }

    // ---------------------------------------------------------------- Selection Popover & Annotations
    function checkTextSelection() {
      if (st.subview !== "studio" || !isReadyMode(st.doc?.mode)) { hideSelPop(); return; }
      const sel = window.getSelection();
      if (!sel || sel.isCollapsed || !sel.rangeCount) { hideSelPop(); return; }
      const rawQuote = sel.toString();
      if (!rawQuote || rawQuote.trim().length < 2) { hideSelPop(); return; }
      const range = sel.getRangeAt(0);
      const anc = range.commonAncestorContainer.nodeType === 1 ? range.commonAncestorContainer : range.commonAncestorContainer.parentElement;
      const targetEl = anc?.closest("[data-target]");
      const blockEl = targetEl?.closest(".r-block");
      if (!targetEl || !blockEl) { hideSelPop(); return; }

      const target = targetEl.dataset.target;
      const blockId = blockEl.dataset.bid;
      const block = st.blocks.find((b) => b.id === blockId);
      if (!block) { hideSelPop(); return; }

      const exactQuote = rawQuote.normalize("NFC").trim();
      const fullText = (target === "SOURCE" ? (block.render_payload?.caption || block.source_text || "") : blockTranslationText(block)).normalize("NFC");
      const idx = fullText.indexOf(exactQuote);
      const s0 = idx >= 0 ? idx : null;
      const e0 = idx >= 0 ? idx + exactQuote.length : null;
      st.pendingSel = {
        blockId,
        target,
        selector: {
          version: 1, block_id: blockId, start_offset: s0, end_offset: e0,
          exact_quote: exactQuote.slice(0, 1200),
        },
      };
      const rect = range.getBoundingClientRect();
      selPop.style.left = Math.min(window.innerWidth - 125, Math.max(125, rect.left + rect.width / 2)) + "px";
      selPop.style.top = Math.max(66, rect.top - 10) + "px";
      selPop.classList.remove("hidden");
    }

    selPop.addEventListener("mousedown", (e) => e.preventDefault());
    document.addEventListener("mousedown", (e) => { if (!selPop.classList.contains("hidden") && !selPop.contains(e.target)) hideSelPop(); });
    selPop.addEventListener("click", async (e) => {
      const b = e.target.closest("button"); if (!b || !st.pendingSel) return;
      const selInfo = st.pendingSel;
      hideSelPop();
      window.getSelection()?.removeAllRanges();
      if (b.dataset.sel === "copy") {
        try { await navigator.clipboard.writeText(selInfo.selector.exact_quote); toast("已复制选中引文"); } catch {}
        return;
      }
      if (b.dataset.sel === "highlight") {
        await submitAnnotation({
          block_id: selInfo.blockId, annotation_type: "HIGHLIGHT", target: selInfo.target,
          is_highlighted: true, selector: selInfo.selector,
        });
      } else openBlockActionSheet(selInfo.blockId, b.dataset.sel, selInfo);
    });

    function openBlockActionSheet(blockId, kind, selInfo) {
      const isQ = kind === "question";
      const quote = selInfo?.selector?.exact_quote || "";
      openSheet(`
        <div class="kicker">${isQ ? "Ask AI · 段落提问" : "Marginalia · 段落批注"}</div>
        <h3>${isQ ? "针对此段向 AI 提问" : "添加阅读批注"}</h3>
        ${quote ? `<div class="ann-quote" style="margin-bottom:10px">“${esc(quote)}”</div>` : ""}
        <textarea id="r-act-text" rows="4" placeholder="${isQ ? "输入问题（将结合上下文作答，并实时同步校准品味）…" : "写下你的想法（将实时同步校准发现与每日推送）…"}"></textarea>
        <div class="btn-row" style="margin-top:12px">
          <button class="btn small accent" id="r-act-submit">${isQ ? "发送提问" : "保存批注"}</button>
          <button class="btn small subtle" id="r-act-cancel">取消</button>
        </div>`);
      $("#r-act-cancel").onclick = closeSheet;
      $("#r-act-submit").onclick = async () => {
        const text = $("#r-act-text").value.trim();
        if (!text) return toast("请输入内容");
        closeSheet();
        await submitAnnotation({
          block_id: selInfo ? selInfo.blockId : blockId,
          annotation_type: isQ ? "QUESTION" : "COMMENT",
          target: selInfo ? selInfo.target : "SOURCE",
          is_highlighted: !!selInfo,
          selector: selInfo ? selInfo.selector : undefined,
          body: text,
        });
        switchInspectorTab("notes", false);
      };
    }

    async function refreshTasteImpact() {
      if (!st.doc) return;
      try {
        const enc = String(st.doc.target_id).split("/").map(encodeURIComponent).join("/");
        const fresh = await api(`/api/reader/doc/${enc}`, { timeout: 10000 });
        if (fresh?.taste_impact) {
          st.doc.taste_impact = fresh.taste_impact;
          const slot = $("#r-impact-slot", studioEl);
          if (slot) slot.innerHTML = renderTasteImpactHTML();
        }
      } catch {}
    }

    async function submitAnnotation(payload) {
      if (!st.doc) return;
      const pid = st.doc.target_id;
      try {
        await api(`/api/reader/papers/${encodeURIComponent(pid)}/annotations`, { method: "POST", body: payload });
        toast(payload.annotation_type === "HIGHLIGHT" ? "已划线并实时同步至品味模型" : "已保存并实时同步至品味模型");
        await loadAnnotations();
        refreshTasteImpact();
        refreshHomePulse();
      } catch (e) { toast("提交失败：" + e.message); }
    }

    async function loadAnnotations() {
      if (!st.doc) return;
      const pid = st.doc.target_id;
      try {
        const r = await api(`/api/reader/papers/${encodeURIComponent(pid)}/annotations`);
        st.annotations = r.items || [];
        renderBlocks();
        if (st.inspTab === "notes") renderInspector();
        const hasPendingQA = st.annotations.some((a) =>
          ["pending", "running"].includes(String(a.ai_status || "").toLowerCase())
        );
        if (hasPendingQA) schedule(() => loadAnnotations(), 2600);
      } catch {}
    }

    async function loadVisualMap() {
      if (!st.doc) return;
      const pid = st.doc.target_id;
      try {
        st.visualMap = await api(`/api/reader/papers/${encodeURIComponent(pid)}/visual-map`);
        if (st.inspTab === "map") renderInspector();
        const pm = st.visualMap?.paper_map;
        const mstat = String(pm?.status || "").toUpperCase();
        const qBusy = (pm?.questions || []).some((q) => ["PENDING", "RUNNING"].includes(String(q.status || "").toUpperCase()));
        const fBusy = (pm?.nodes || []).some((n) => (n.follow_ups || []).some((f) => ["PENDING", "RUNNING"].includes(String(f.status || "").toUpperCase())));
        if (["PENDING", "RUNNING"].includes(mstat) || qBusy || fBusy) schedule(() => loadVisualMap(), 3000);
      } catch {}
    }

    async function loadBibliography() {
      if (!st.doc) return;
      const body = $("#r-insp-body", studioEl);
      if (body) body.innerHTML = `<div class="empty">正在载入参考文献…</div>`;
      try {
        st.bib = await api(`/api/reader/papers/${encodeURIComponent(st.doc.target_id)}/bibliography`);
        renderInspector();
      } catch (e) { if (body) body.innerHTML = `<div class="empty">加载失败：${esc(e.message)}</div>`; }
    }

    function renderInspector() {
      const body = $("#r-insp-body", studioEl);
      if (!body || !st.doc) return;
      if (st.inspTab === "map") renderMapInspector(body);
      else if (st.inspTab === "notes") renderNotesInspector(body);
      else renderBibInspector(body);
    }

    function renderMapInspector(body) {
      const pid = st.doc.target_id, env = st.visualMap;
      if (!env) { body.innerHTML = `<div class="empty">正在加载理解图…</div>`; return; }
      const pm = env.paper_map || {};
      const mstat = String(pm.status || "NOT_STARTED").toUpperCase();
      const configured = env.configured ?? st.doc.ai_configured;

      if (mstat === "NOT_STARTED") {
        body.innerHTML = `
          <div class="status-box">${configured ? "点击下方一键提炼本论文的核心脉络图、方法逻辑与关键问题（全部锚定原文段落）。" : "请先在「设置 → AI 与精读引擎」配置统一 AI 模型与 API Key。"}</div>
          ${configured ? `<button class="btn small accent" id="map-gen-btn">生成论文理解图</button>` : `<button class="btn small subtle" id="map-go-ai">配置 AI 模型 →</button>`}`;
        $("#map-gen-btn", body)?.addEventListener("click", async () => {
          try { await api(`/api/reader/papers/${encodeURIComponent(pid)}/visual-map`, { method: "POST" }); toast("理解图已开始生成"); loadVisualMap(); }
          catch (e) { toast("生成失败：" + e.message); }
        });
        $("#map-go-ai", body)?.addEventListener("click", () => navigate("/settings#engine"));
        return;
      }

      if (mstat === "PENDING" || mstat === "RUNNING") {
        body.innerHTML = `
          <div class="status-box sage"><b>正在构建论文理解图…</b><br>AI 正在通读全文提取逻辑脉络与证据段落，完成后将自动展示。</div>`;
        return;
      }

      if (mstat === "FAILED") {
        body.innerHTML = `
          <div class="status-box warm"><b>理解图生成失败：</b>${esc(pm.error_message || "请检查 AI 配置后重试")}</div>
          <button class="btn small accent" id="map-regen-btn">重试生成理解图</button>`;
        $("#map-regen-btn", body)?.addEventListener("click", async () => {
          try { await api(`/api/reader/papers/${encodeURIComponent(pid)}/visual-map`, { method: "POST" }); toast("已重新提交生成"); loadVisualMap(); }
          catch (e) { toast("失败：" + e.message); }
        });
        return;
      }

      const qs = pm.questions || [], nodes = pm.nodes || [], edges = pm.edges || [];
      body.innerHTML = `
        <div class="btn-row" style="justify-content:space-between">
          <span class="pill-badge map">PAPER MAP · 已就绪</span>
          <button class="btn xs subtle" id="map-regen-btn">重新生成</button>
        </div>
        ${pm.summary_zh ? `<div class="pm-summary">${renderMarkdownMath(pm.summary_zh, esc)}</div>` : ""}
        ${renderPaperMapGraphSVG(nodes, edges, esc)}
        ${qs.length ? `<div class="kicker" style="margin-top:4px">核心研读问题 (${qs.length})</div>` : ""}
        ${qs.map((q) => {
          const busy = ["PENDING", "RUNNING"].includes(String(q.status || "").toUpperCase());
          const qText = q.text || q.question_text || "";
          const qAns = q.answer || q.answer_text || "";
          return `
            <div class="map-card">
              <div class="map-q">${esc(qText)}</div>
              ${q.rationale ? `<div class="map-rat">${esc(q.rationale)}</div>` : ""}
              ${qAns ? `<div class="map-ans">${renderMarkdownMath(qAns, esc)}</div>` : `<div><button class="btn xs ${busy ? "subtle" : "accent"}" data-ans-qid="${esc(q.id)}" ${busy ? "disabled" : ""}>${busy ? "AI 作答中…" : "生成回答"}</button></div>`}
              ${(q.evidence_block_ids || []).length ? `<div class="ev-pills">${q.evidence_block_ids.slice(0, 5).map((bid, i) => `<button class="ev-pill" data-jump="${esc(bid)}">定位证据 #${i + 1}</button>`).join("")}</div>` : ""}
            </div>`;
        }).join("")}
        ${nodes.length ? `<div class="kicker" style="margin-top:6px">脉络节点详解 (${nodes.length})</div>` : ""}
        ${nodes.map((n) => {
          const nt = String(n.node_type || n.concept_type || "insight").toLowerCase();
          const meta = NODE_TYPE_META[nt] || NODE_TYPE_META.insight;
          const desc = n.summary || n.body || "";
          const fus = n.follow_ups || [];
          return `
            <div class="map-node ${meta.cls}" id="pm-node-${esc(n.id)}">
              <div class="map-node-type">${esc(meta.label)}</div>
              <div class="map-node-lbl">${esc(n.label)}</div>
              ${desc ? `<div class="map-node-body">${renderMarkdownMath(desc, esc)}</div>` : ""}
              ${(n.evidence_block_ids || []).length ? `<div class="ev-pills">${n.evidence_block_ids.slice(0, 4).map((bid, i) => `<button class="ev-pill" data-jump="${esc(bid)}">原文 #${i + 1}</button>`).join("")}</div>` : ""}
              ${fus.map((f) => `<div class="map-fu"><b>问：${esc(f.question)}</b><div>${f.answer ? renderMarkdownMath(f.answer, esc) : "AI 正在思考回答…"}</div></div>`).join("")}
              <form class="inline-form" data-follow-nid="${esc(n.id)}"><input placeholder="围绕此节点继续追问 AI…"><button type="submit" class="btn xs subtle">追问</button></form>
            </div>`;
        }).join("")}`;

      $("#map-regen-btn", body)?.addEventListener("click", async () => {
        try { await api(`/api/reader/papers/${encodeURIComponent(pid)}/visual-map`, { method: "POST" }); toast("已提交重新生成理解图"); loadVisualMap(); }
        catch (e) { toast("失败：" + e.message); }
      });
      $$("[data-focus-node]", body).forEach((g) => g.addEventListener("click", () => {
        const card = $(`#pm-node-${CSS.escape(g.dataset.focusNode)}`, body);
        if (card) card.scrollIntoView({ behavior: "smooth", block: "center" });
      }));
      $$("[data-jump]", body).forEach((b) => b.addEventListener("click", () => { $("#r-insp-pane", studioEl)?.classList.remove("open"); scrollToBlock(b.dataset.jump, true); }));
      $$("[data-ans-qid]", body).forEach((b) => b.addEventListener("click", async () => {
        b.disabled = true; b.textContent = "作答中…";
        try { await api(`/api/reader/paper-map-questions/${encodeURIComponent(b.dataset.ansQid)}/answer`, { method: "POST" }); loadVisualMap(); }
        catch (e) { toast("失败：" + e.message); b.disabled = false; }
      }));
      $$("[data-follow-nid]", body).forEach((f) => f.addEventListener("submit", async (e) => {
        e.preventDefault();
        const inp = $("input", f), q = inp.value.trim();
        if (!q) return;
        try { await api(`/api/reader/paper-map-nodes/${encodeURIComponent(f.dataset.followNid)}/follow-ups`, { method: "POST", body: { question: q, paper_id: pid } }); inp.value = ""; toast("已提交追问"); loadVisualMap(); }
        catch (err) { toast("追问失败：" + err.message); }
      }));
    }

    function renderNotesInspector(body) {
      const pid = st.doc.target_id, all = st.annotations || [];
      const shown = all.filter((a) => st.annFilter === "qa" ? a.annotation_type === "QUESTION" : st.annFilter === "hl" ? a.annotation_type !== "QUESTION" : true);

      body.innerHTML = `
        <div class="ann-composer">
          <div class="seg" id="ann-comp-kind">
            <button data-k="QUESTION" class="on">向全文提问 AI</button>
            <button data-k="COMMENT">记全文笔记</button>
          </div>
          <textarea id="ann-comp-txt" rows="3" placeholder="输入问题或笔记（将自动回灌校准发现流与每日推送）…"></textarea>
          <button class="btn xs accent" id="ann-comp-go">发送</button>
        </div>
        <div class="seg" id="ann-flt">
          <button data-f="all" class="${st.annFilter === "all" ? "on" : ""}">全部 (${all.length})</button>
          <button data-f="hl" class="${st.annFilter === "hl" ? "on" : ""}">划线/笔记</button>
          <button data-f="qa" class="${st.annFilter === "qa" ? "on" : ""}">AI 问答</button>
        </div>
        ${shown.length ? shown.map((a) => {
          const quote = a.selector?.exact_quote || "";
          const isQ = a.annotation_type === "QUESTION";
          const aiAns = a.ai_answer || a.ai_response?.body || "";
          const qaPending = isQ && !aiAns && ["pending", "running"].includes(String(a.ai_status || "").toLowerCase());
          return `
            <div class="ann-card">
              <div class="ann-meta">
                <span>${esc(isQ ? "AI 提问" : a.is_highlighted ? "划线批注" : "笔记")}</span>
                <div style="display:flex;gap:8px;align-items:center">
                  ${a.block_id ? `<button class="ev-pill" data-jump="${esc(a.block_id)}">定位原文</button>` : ""}
                  <button class="ev-pill" data-del-aid="${esc(a.id)}">删除</button>
                </div>
              </div>
              ${quote ? `<div class="ann-quote" ${a.block_id ? `data-jump="${esc(a.block_id)}"` : ""}>“${esc(quote)}”</div>` : ""}
              ${a.body ? `<div class="ann-body">${renderMarkdownMath(a.body, esc)}</div>` : ""}
              ${(a.comments || []).map((c) => `<div class="ann-cmt">${renderMarkdownMath(c.body, esc)}</div>`).join("")}
              ${aiAns ? `<div class="ann-ai">${renderMarkdownMath(aiAns, esc)}</div>` : qaPending ? `<div class="ann-ai">AI 正在结合论文上下文作答…</div>` : ""}
              ${!isQ ? `<form class="inline-form" data-cmt-aid="${esc(a.id)}"><input placeholder="补充批注…"><button type="submit" class="btn xs subtle">添加</button></form>` : ""}
            </div>`;
        }).join("") : `<div class="empty" style="padding:28px 0">选中正文文字即可划线、批注或向 AI 提问</div>`}`;

      let compKind = "QUESTION";
      $("#ann-comp-kind", body)?.addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        compKind = b.dataset.k; $$("#ann-comp-kind button", body).forEach((x) => x.classList.toggle("on", x === b));
      });
      $("#ann-comp-go", body)?.addEventListener("click", async () => {
        const txt = $("#ann-comp-txt", body).value.trim();
        if (!txt) return toast("请输入内容");
        $("#ann-comp-txt", body).value = "";
        await submitAnnotation({ annotation_type: compKind, target: "PAPER", body: txt, is_highlighted: false });
      });
      $("#ann-flt", body)?.addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        st.annFilter = b.dataset.f; renderInspector();
      });
      $$("[data-jump]", body).forEach((b) => b.addEventListener("click", () => { $("#r-insp-pane", studioEl)?.classList.remove("open"); scrollToBlock(b.dataset.jump, true); }));
      $$("[data-del-aid]", body).forEach((b) => b.addEventListener("click", async () => {
        try {
          await api(`/api/reader/annotations/${encodeURIComponent(b.dataset.delAid)}?paper_id=${encodeURIComponent(pid)}`, { method: "DELETE" });
          toast("已删除并同步更新品味"); await loadAnnotations(); refreshTasteImpact(); refreshHomePulse();
        } catch (err) { toast("删除失败：" + err.message); }
      }));
      $$("[data-cmt-aid]", body).forEach((f) => f.addEventListener("submit", async (e) => {
        e.preventDefault();
        const inp = $("input", f), val = inp.value.trim();
        if (!val) return;
        try {
          await api(`/api/reader/annotations/${encodeURIComponent(f.dataset.cmtAid)}/comments`, { method: "POST", body: { body: val, paper_id: pid } });
          inp.value = ""; await loadAnnotations(); refreshTasteImpact(); toast("已添加批注");
        } catch (err) { toast("失败：" + err.message); }
      }));
    }

    function renderBibInspector(body) {
      const entries = st.bib?.items || st.bib?.entries || [];
      body.innerHTML = `<input id="bib-q" placeholder="搜索作者、标题或年份 (${entries.length} 篇)…"><div id="bib-items" style="display:flex;flex-direction:column;gap:8px"></div>`;
      const draw = (q) => {
        const term = (q || "").trim().toLowerCase();
        const list = term ? entries.filter((e) => JSON.stringify(e).toLowerCase().includes(term)) : entries;
        $("#bib-items", body).innerHTML = list.length ? list.slice(0, 150).map((e, i) => {
          const text = e.raw_text || e.formatted_text || e.title || "";
          const aid = e.arxiv_id || e.eprint || "";
          return `
            <div class="ref-card">
              <div class="ann-meta">
                <span>${esc(e.marker || `[${i + 1}]`)}${e.year ? " · " + esc(e.year) : ""}</span>
                <div style="display:flex;gap:6px">
                  ${aid ? `<button class="ev-pill" data-imp-eprint="${esc(aid)}">导入精读</button>` : ""}
                  ${e.url ? `<button class="ev-pill" data-u="${esc(e.url)}">链接 ↗</button>` : ""}
                </div>
              </div>
              <div style="font-size:13px;line-height:1.52;color:var(--ink-2)">${esc(text)}</div>
            </div>`;
        }).join("") : `<div class="empty" style="padding:24px 0">无匹配参考文献</div>`;
        $$("[data-imp-eprint]", body).forEach((b) => b.addEventListener("click", () => doQuickImport(b.dataset.impEprint, false)));
        $$("[data-u]", body).forEach((b) => b.addEventListener("click", () => openUrl(b.dataset.u)));
      };
      draw("");
      $("#bib-q", body).addEventListener("input", (e) => draw(e.target.value));
    }

    return {
      openDesk,
      openPaper,
      leave() { flushReadingState(); clearTimers(); hideSelPop(); setFocusMode(false); },
      isStudioOpen() { return st.subview === "studio"; },
    };
  };
})();
