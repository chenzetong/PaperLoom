/* PaperLoom Integrated Deep Read Workbench & Studio (same-origin BFF client).
 * Renders Reading Desk (/read) and full 3-pane Paper Studio (/read/:id) in PaperLoom's editorial style. */
(() => {
  "use strict";

  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];

  // Zero-dependency offline LaTeX display math formatter (used when compiled SVG render-asset is absent).
  const GREEK_AND_OPS = {
    alpha: "α", beta: "β", gamma: "γ", delta: "δ", epsilon: "ϵ", varepsilon: "ε",
    zeta: "ζ", eta: "η", theta: "θ", vartheta: "ϑ", iota: "ι", kappa: "κ",
    lambda: "λ", mu: "μ", nu: "ν", xi: "ξ", pi: "π", rho: "ρ", sigma: "σ",
    tau: "τ", upsilon: "υ", phi: "ϕ", varphi: "φ", chi: "χ", psi: "ψ", omega: "ω",
    Gamma: "Γ", Delta: "Δ", Theta: "Θ", Lambda: "Λ", Xi: "Ξ", Pi: "Π",
    Sigma: "Σ", Phi: "Φ", Psi: "Ψ", Omega: "Ω",
    sum: "∑", prod: "∏", int: "∫", partial: "∂", nabla: "∇", infty: "∞",
    approx: "≈", sim: "∼", simeq: "≃", equiv: "≡", neq: "≠", ne: "≠",
    le: "≤", leq: "≤", ge: "≥", geq: "≥", ll: "≪", gg: "≫",
    times: "×", cdot: "·", pm: "±", mp: "∓", circ: "∘", otimes: "⊗", oplus: "⊕",
    in: "∈", notin: "∉", subset: "⊂", subseteq: "⊆", supset: "⊃", cup: "∪", cap: "∩",
    forall: "∀", exists: "∃", to: "→", rightarrow: "→", leftarrow: "←",
    Rightarrow: "⇒", Leftarrow: "⇐", leftrightarrow: "↔", mapsto: "↦",
    ell: "ℓ", dots: "…", ldots: "…", cdots: "⋯", vdots: "⋮", ddots: "⋱",
    langle: "⟨", rangle: "⟩", mid: "|", quad: "  ", qquad: "    ",
  };
  const BB_MAP = { R: "ℝ", E: "𝔼", N: "ℕ", Z: "ℤ", Q: "ℚ", C: "ℂ", P: "ℙ", "1": "𝟙" };

  function formatLatex(rawTex, esc) {
    let s = esc(String(rawTex || "").trim());
    s = s.replace(/\\(?:left|right|big|Big|bigg|Bigg)\b/g, "");
    s = s.replace(/\\mathbb\{([A-Za-z0-9])\}/g, (_, c) => BB_MAP[c] || c);
    s = s.replace(/\\(?:text|mathrm|mathbf|boldsymbol|operatorname|mathcal|mathit)\{([^{}]+)\}/g, "$1");
    for (let pass = 0; pass < 3; pass++) {
      s = s.replace(/\\d?frac\{([^{}]+)\}\{([^{}]+)\}/g, '<span class="r-math-frac"><span>$1</span><span>$2</span></span>');
      s = s.replace(/\\sqrt\{([^{}]+)\}/g, "√($1)");
    }
    s = s.replace(/\\([A-Za-z]+)/g, (m, name) => (GREEK_AND_OPS[name] != null ? GREEK_AND_OPS[name] : m));
    s = s.replace(/\^\{([^{}]+)\}/g, "<sup>$1</sup>").replace(/\^([A-Za-z0-9+\-*])/g, "<sup>$1</sup>");
    s = s.replace(/_\{([^{}]+)\}/g, "<sub>$1</sub>").replace(/_([A-Za-z0-9])/g, "<sub>$1</sub>");
    s = s.replace(/\\[,;:! ]/g, " ").replace(/\\\\/g, "<br>");
    return s;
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
    if (Array.isArray(tp.segments) && tp.segments.length) return tp.segments.map((x) => (typeof x === "string" ? x : x?.text || "")).join("");
    return "";
  }

  function applyHighlights(rawText, highlights, esc) {
    const text = String(rawText || "").normalize("NFC");
    if (!highlights || !highlights.length || !text) return esc(text);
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
    if (!ranges.length) return esc(text);
    ranges.sort((a, b) => a.st - b.st || b.en - a.en);
    let out = "", pos = 0;
    for (const r of ranges) {
      if (r.st < pos) continue;
      if (r.st > pos) out += esc(text.slice(pos, r.st));
      out += `<mark class="r-hl" data-ann-id="${esc(r.id)}">${esc(text.slice(r.st, r.en))}</mark>`;
      pos = r.en;
    }
    if (pos < text.length) out += esc(text.slice(pos));
    return out;
  }

  function assetUrl(paperId, relPath) {
    const safeRel = String(relPath || "").split("/").filter(Boolean).map(encodeURIComponent).join("/");
    return `/api/reader/papers/${encodeURIComponent(paperId)}/assets/${safeRel}`;
  }
  function renderAssetUrl(paperId, blockId, name) {
    return `/api/reader/papers/${encodeURIComponent(paperId)}/blocks/${encodeURIComponent(blockId)}/render-assets/${encodeURIComponent(name)}`;
  }

  function stageLabel(stage, mapReady) {
    const ready = ["READING_READY", "SEMANTIC_READY", "KNOWLEDGE_READY"].includes(stage);
    if (mapReady) return { text: "精读+理解图就绪", cls: "map" };
    if (ready) return { text: "可精读", cls: "ready" };
    if (stage === "FAILED") return { text: "编译失败", cls: "" };
    return { text: stage ? `预热中 · ${stage}` : "编译预热中", cls: "busy" };
  }

  window.createPaperLoomReader = function createPaperLoomReader(ctx) {
    const { api, toast, esc, openViewer, openSheet, closeSheet, navigate, sendEvent, refreshResumeStrip, openUrl } = ctx;
    const viewEl = $("#view-reader");
    const deskEl = $("#reader-desk");
    const studioEl = $("#reader-studio");
    const selPop = $("#sel-pop");

    const st = {
      subview: "desk", // 'desk' | 'studio'
      deskFilter: "all",
      deskData: null,
      target: null,
      from: "desk",
      doc: null,
      blocks: [],
      nextCursor: null,
      loadingBlocks: false,
      annotations: [],
      visualMap: null,
      bib: null,
      mode: (() => { try { return JSON.parse(localStorage.getItem("pl.rmode") || '"bi"'); } catch { return "bi"; } })(),
      inspTab: "map", // 'map' | 'notes' | 'refs'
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

    // ---------------------------------------------------------------- Reading Desk (/read)
    async function openDesk() {
      flushReadingState();
      clearTimers();
      hideSelPop();
      st.subview = "desk";
      st.target = null;
      setFocusMode(false);
      deskEl.innerHTML = `<div class="empty">正在整理精读工作台…</div>`;
      try {
        st.deskData = await api("/api/reader/desk?limit=80", { timeout: 15000 });
        renderDesk();
      } catch (e) {
        if (e.message !== "AUTH_REQUIRED") deskEl.innerHTML = `<div class="empty">加载失败：${esc(e.message)}</div>`;
      }
    }

    function renderDesk() {
      const data = st.deskData || { bridge: {}, items: [], recent_anchors: [], saved_fallback: [] };
      const b = data.bridge || {};
      const items = data.items || [];
      const filtered = items.filter((it) => {
        if (st.deskFilter === "ready") return it.ready;
        if (st.deskFilter === "busy") return !it.ready;
        if (st.deskFilter === "fav") return it.is_favorite;
        return true;
      });

      const banner = !b.bound ? `
        <div class="status-box warm" style="margin-bottom:16px;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap">
          <span>尚未绑定 AcadeMate 精读引擎：可直接阅读下方收藏论文的本地排版视图，绑定后解锁双语全文、论文理解图与 AI 批注闭环。</span>
          <button class="btn xs accent" id="desk-go-settings">前往设置绑定 →</button>
        </div>` : "";

      const cardsHTML = filtered.length ? `
        <div class="desk-grid">
          ${filtered.map((it) => {
            const sb = stageLabel(it.processing_stage, it.map_ready);
            const progPct = it.progress_observed && it.progress != null ? Math.round(it.progress * 100) : 0;
            const authors = it.n_authors > 2
              ? `${esc(it.first_author)} 等 ${it.n_authors} 人`
              : (it.authors || []).map(esc).join(", ");
            return `
              <article class="desk-card">
                <div class="desk-card-top">
                  <span>arXiv:${esc(it.arxiv_id)} ${esc(it.arxiv_version || "")}${it.venue ? " · " + esc(it.venue) : ""}</span>
                  <div style="display:flex;align-items:center;gap:6px">
                    <span class="desk-badge ${sb.cls}">${esc(sb.text)}</span>
                    <button class="star-btn ${it.is_favorite ? "on" : ""}" data-fav-pid="${esc(it.academate_paper_id)}" data-fav-val="${it.is_favorite ? "1" : "0"}" title="收藏/取消收藏">${it.is_favorite ? "★" : "☆"}</button>
                  </div>
                </div>
                <div class="desk-card-body" data-open-pid="${esc(it.academate_paper_id)}">
                  ${it.fig ? `<img class="desk-thumb" src="${esc(it.fig)}" alt="" loading="lazy" onerror="this.remove()">` : ""}
                  <div style="min-width:0;flex:1">
                    <h3 lang="en">${esc(it.title)}</h3>
                    <div class="desk-authors">${authors}${it.published ? " · " + esc(it.published) : ""}</div>
                  </div>
                </div>
                <div class="desk-prog-track" title="阅读进度 ${progPct}%"><div class="desk-prog-fill" style="width:${progPct}%"></div></div>
                <div class="desk-card-foot">
                  <span>${it.progress_observed ? `已读 ${progPct}%` : "尚未开始"}${it.user_ann_count ? ` · ${it.user_ann_count} 批注` : ""}${it.user_qa_count ? ` · ${it.user_qa_count} 问答` : ""}</span>
                  <button class="btn xs ${it.ready ? "accent" : "subtle"}" data-open-pid="${esc(it.academate_paper_id)}">${it.ready ? "进入精读 →" : "查看进度 →"}</button>
                </div>
              </article>`;
          }).join("")}
        </div>` : `<div class="empty">${items.length ? "该筛选下暂无论文" : "精读工作台还空着 — 从发现页点击「精读」，或在上方输入 arXiv ID 导入第一篇论文。"}</div>`;

      const anchors = data.recent_anchors || [];
      const anchorsHTML = anchors.length ? `
        <div class="desk-section-title">
          <h2>近期批注与提问</h2>
          <span>实时校准 PaperLoom 发现品味</span>
        </div>
        <div class="anchor-grid">
          ${anchors.slice(0, 9).map((a) => {
            const km = { ai_question: "AI 提问", comment: "批注笔记", highlight: "原文划线" }[a.kind] || a.kind;
            return `
              <button class="anchor-card ${a.kind === "ai_question" ? "qa" : ""}" data-open-url="${esc(a.app_reader_url)}">
                <span class="anchor-kind">${esc(km)}</span>
                <span class="anchor-text">${esc(a.text)}</span>
                <span class="anchor-paper">《${esc(a.paper_title)}》</span>
              </button>`;
          }).join("")}
        </div>` : "";

      const saved = data.saved_fallback || [];
      const savedHTML = saved.length ? `
        <div class="desk-section-title">
          <h2>待送精读 · 来自发现页</h2>
          <span>${saved.length} 篇已喜欢 / 收藏</span>
        </div>
        <div class="desk-grid">
          ${saved.slice(0, 8).map((c) => `
            <article class="desk-card">
              <div class="desk-card-top">
                <span>arXiv:${esc(c.arxiv_id)}${c.venue ? " · " + esc(c.venue) : ""}</span>
                <span>${esc(c.published)}</span>
              </div>
              <div class="desk-card-body" data-open-url="${esc(c.app_reader_url)}">
                ${c.fig ? `<img class="desk-thumb" src="${esc(c.fig)}" alt="" loading="lazy" onerror="this.remove()">` : ""}
                <div style="min-width:0;flex:1">
                  <h3 lang="en">${esc(c.title)}</h3>
                  <div class="desk-authors">${esc(c.first_author)}${c.n_authors > 1 ? ` 等 ${c.n_authors} 人` : ""}</div>
                </div>
              </div>
              <div class="desk-card-foot">
                <span>${c.liked ? "♥ 喜欢 " : ""}${c.saved ? "★ 收藏" : ""}</span>
                <div class="btn-row">
                  <button class="btn xs subtle" data-open-url="${esc(c.app_reader_url)}">本地阅读</button>
                  ${b.bound ? `<button class="btn xs accent" data-send-aid="${esc(c.arxiv_id)}">送去精读 →</button>` : ""}
                </div>
              </div>
            </article>`).join("")}
        </div>` : "";

      deskEl.innerHTML = `
        <div class="desk-head">
          <div>
            <div class="kicker">Deep Read · 精读工作台</div>
            <h1>精读</h1>
          </div>
          <form class="desk-import" id="desk-import-form">
            <input id="desk-import-input" placeholder="输入 arXiv ID 或链接导入精读（如 2402.03300）">
            <button type="submit" class="btn small accent" id="desk-import-btn">导入打开</button>
          </form>
        </div>
        ${banner}
        <div class="desk-filters">
          <div class="seg" id="desk-filter-seg">
            <button data-f="all" class="${st.deskFilter === "all" ? "on" : ""}">全部 (${items.length})</button>
            <button data-f="ready" class="${st.deskFilter === "ready" ? "on" : ""}">已就绪</button>
            <button data-f="busy" class="${st.deskFilter === "busy" ? "on" : ""}">预热中</button>
            <button data-f="fav" class="${st.deskFilter === "fav" ? "on" : ""}">收藏 ★</button>
          </div>
          ${b.bound ? `<button class="btn xs subtle" id="desk-sync-btn">同步最新状态</button>` : ""}
        </div>
        ${cardsHTML}
        ${anchorsHTML}
        ${savedHTML}`;

      $("#desk-go-settings", deskEl)?.addEventListener("click", () => navigate("/settings"));
      $("#desk-filter-seg", deskEl)?.addEventListener("click", (e) => {
        const btn = e.target.closest("button"); if (!btn) return;
        st.deskFilter = btn.dataset.f;
        renderDesk();
      });
      $("#desk-sync-btn", deskEl)?.addEventListener("click", async () => {
        toast("正在与 AcadeMate 同步状态…", 2000);
        try { await api("/api/bridge/sync", { method: "POST" }); await openDesk(); refreshResumeStrip(); toast("同步完成"); }
        catch (e) { toast("同步失败：" + e.message); }
      });
      $("#desk-import-form", deskEl)?.addEventListener("submit", async (e) => {
        e.preventDefault();
        const val = $("#desk-import-input", deskEl).value.trim();
        if (!val) { toast("请输入 arXiv ID 或链接"); return; }
        await doQuickImport(val, false);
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
        const pid = btn.dataset.favPid;
        const nextFav = btn.dataset.favVal !== "1";
        try {
          await api(`/api/reader/papers/${encodeURIComponent(pid)}/preferences`, { method: "PATCH", body: { is_favorite: nextFav } });
          const row = items.find((x) => x.academate_paper_id === pid);
          if (row) row.is_favorite = nextFav;
          renderDesk();
          toast(nextFav ? "已加星标收藏" : "已取消星标");
        } catch (err) { toast("操作失败：" + err.message); }
      }));
    }

    async function doQuickImport(source, force) {
      toast("正在导入并准备精读页面…", 2600);
      try {
        const res = await api("/api/reader/import", { method: "POST", body: { source, force }, timeout: 35000 });
        refreshResumeStrip();
        navigate(res.app_reader_url || `/read/${encodeURIComponent(res.target_id)}`, { from: "desk" });
      } catch (e) {
        if (e.status === 409 && e.message === "BUDGET_EXCEEDED") {
          if (confirm("今日自动预热配额已达上限，仍要强制导入并预热这篇论文吗？")) {
            return doQuickImport(source, true);
          }
        } else {
          toast("导入失败：" + e.message);
        }
      }
    }

    // ---------------------------------------------------------------- Paper Studio (/read/:id)
    async function openPaper(targetId, opts = {}) {
      flushReadingState();
      clearTimers();
      hideSelPop();
      st.subview = "studio";
      st.target = targetId;
      st.from = opts.from || "desk";
      st.doc = null;
      st.blocks = [];
      st.nextCursor = null;
      st.annotations = [];
      st.visualMap = null;
      st.bib = null;
      st.activeBlockId = null;
      st.lastProgressSent = -1;
      setFocusMode(true);
      studioEl.innerHTML = `<div class="empty" style="margin-top:12vh">正在展开论文精读室…</div>`;

      try {
        const encTarget = String(targetId).split("/").map(encodeURIComponent).join("/");
        const doc = await api(`/api/reader/doc/${encTarget}`, { timeout: 25000 });
        st.doc = doc;
        st.progressRevision = Number(doc.reading_state?.revision ?? doc.link?.progress_revision ?? 0);
        const title = doc.paper?.title || doc.local_card?.title || targetId;
        document.title = `${title} · PaperLoom 精读`;

        if (doc.mode === "academate") {
          renderStudioShell();
          await Promise.all([loadBlocksPage(null), loadAnnotations(), loadVisualMap()]);
          if (doc.reading_state?.block_id) {
            schedule(() => scrollToBlock(doc.reading_state.block_id, false), 150);
          }
        } else if (doc.mode === "compiling") {
          renderCompilingStudio();
          schedule(() => pollCompiling(targetId), 4000);
        } else {
          renderLocalPreviewStudio();
        }
      } catch (e) {
        if (e.message !== "AUTH_REQUIRED") {
          studioEl.innerHTML = `
            <div style="padding:36px 20px;max-width:600px;margin:0 auto;text-align:center">
              <div class="kicker">PaperLoom Reader</div>
              <h2 style="font-family:var(--serif)">未能打开这篇论文</h2>
              <p style="color:var(--muted)">${esc(e.message)}</p>
              <div class="btn-row" style="justify-content:center;margin-top:16px">
                <button class="btn small" id="r-err-back">返回精读工作台</button>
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
        if (doc.mode === "academate") {
          toast("论文编译就绪，已切换至双语精读模式");
          renderStudioShell();
          await Promise.all([loadBlocksPage(null), loadAnnotations(), loadVisualMap()]);
          refreshResumeStrip();
          return;
        }
        renderCompilingStudio();
        if (doc.paper?.processing_stage !== "FAILED") {
          schedule(() => pollCompiling(targetId), 4500);
        }
      } catch {
        schedule(() => pollCompiling(targetId), 6000);
      }
    }

    function backFromStudio() {
      flushReadingState();
      clearTimers();
      hideSelPop();
      if (st.from === "feed") navigate("/");
      else if (st.from === "library") navigate("/library");
      else navigate("/read");
    }

    function renderLocalCardBody(c) {
      if (!c) return "";
      const g = c.glance || {};
      const rows = [["问题", g.problem, "p"], ["方法", g.method, "m"], ["结果", g.result, "r"]].filter(([, t]) => t);
      return `
        ${c.fig ? `<figure class="r-fig"><div class="r-fig-imgs"><img src="${esc(c.fig)}" alt="Key figure" data-zoom="${esc(c.fig)}"></div></figure>` : ""}
        ${rows.length ? `
          <div class="r-callout" style="margin:16px 0">
            <div class="r-callout-head">速览 · At a Glance</div>
            ${rows.map(([l, t]) => `<p style="margin:6px 0;font-family:var(--serif);line-height:1.55"><b style="color:var(--red);margin-right:8px">${l}</b>${esc(t)}</p>`).join("")}
          </div>` : ""}
        ${c.abstract ? `<div class="r-abstract"><div class="r-abstract-lbl">Abstract</div><div lang="en">${esc(c.abstract)}</div></div>` : ""}`;
    }

    function renderCompilingStudio() {
      const doc = st.doc;
      const p = doc.paper || {};
      const c = doc.local_card;
      const stage = String(p.processing_stage || "FETCHING").toUpperCase();
      const order = ["FETCHING", "PARSING", "READING_READY"];
      const idx = Math.max(0, order.indexOf(stage));
      const title = p.title && !p.title.startsWith("arXiv:") ? p.title : (c?.title || p.title || st.target);
      studioEl.innerHTML = `
        <div class="studio-bar">
          <div class="studio-bar-left">
            <button class="btn xs subtle" id="st-back">← 返回</button>
            <span class="studio-title" lang="en">${esc(title)}</span>
          </div>
          <div class="studio-bar-right">
            <span class="desk-badge busy">${esc(stage)}</span>
            <button class="btn xs subtle" id="st-recheck">刷新状态</button>
          </div>
        </div>
        <div class="r-canvas">
          <div class="r-doc single-col">
            <div class="compiling-card">
              <div class="kicker">Pre-warming &amp; Compiling · 后台预热中</div>
              <h2 style="margin:0;font-family:var(--serif);font-size:26px">正在解析 LaTeX 源码并准备双语精读包</h2>
              <p style="margin:0;color:var(--ink-2);font-size:14px;line-height:1.6">
                页面每 4 秒自动刷新，编译完成后将自动展开双语对照、公式图表、论文理解图与批注工作台。你可以先在下方浏览速览与摘要。
              </p>
              <div class="compiling-steps">
                <span class="c-step ${idx > 0 ? "done" : "now"}">1. 抓取源码 FETCHING</span>
                <span class="c-step ${idx > 1 ? "done" : idx === 1 ? "now" : ""}">2. 结构解析 PARSING</span>
                <span class="c-step ${idx >= 2 ? "done" : ""}">3. 精读就绪 READING_READY</span>
              </div>
              <div class="btn-row">
                ${c ? `<button class="btn xs subtle" data-u="${esc(c.pdf_url)}">先看 arXiv PDF ↗</button>` : ""}
                ${doc.external_reader_url ? `<button class="btn xs subtle" data-u="${esc(doc.external_reader_url)}">AcadeMate 原生页 ↗</button>` : ""}
              </div>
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
      $$("[data-u]", studioEl).forEach((b) => b.addEventListener("click", () => openUrl(b.dataset.u)));
      $$("[data-zoom]", studioEl).forEach((img) => img.addEventListener("click", () => openViewer(img.dataset.zoom)));
    }

    function renderLocalPreviewStudio() {
      const doc = st.doc;
      const c = doc.local_card;
      studioEl.innerHTML = `
        <div class="studio-bar">
          <div class="studio-bar-left">
            <button class="btn xs subtle" id="st-back">← 返回</button>
            <span class="studio-title" lang="en">${esc(c.title)}</span>
          </div>
          <div class="studio-bar-right">
            ${doc.bridge_bound
              ? `<button class="btn xs accent" id="lp-send-am">开启双语精读 + 理解图 →</button>`
              : `<button class="btn xs accent" id="lp-go-settings">绑定 AcadeMate 解锁双语精读</button>`}
            <button class="btn xs subtle" data-u="${esc(c.pdf_url)}">PDF ↗</button>
            <button class="btn xs subtle" data-u="${esc(c.html_url)}">HTML ↗</button>
          </div>
        </div>
        <div class="r-canvas">
          <div class="r-doc single-col">
            <header class="r-header">
              <div class="r-folio">
                <span>arXiv:${esc(c.id)}</span>
                <span>${esc(c.primary)}</span>
                <span>${esc(c.published)}</span>
                ${c.venue ? `<span>${esc(c.venue)}</span>` : ""}
              </div>
              <h1 lang="en">${esc(c.title)}</h1>
              <div class="r-authors">${c.authors.map(esc).join(", ")}</div>
            </header>
            ${renderLocalCardBody(c)}
            <section style="margin-top:24px;padding-top:18px;border-top:1.5px solid var(--ink)">
              <div class="kicker">Local Marginalia · 论文笔记</div>
              <h3 style="font-family:var(--serif);margin:4px 0 8px">我的阅读笔记（会同步校准发现品味）</h3>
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
      $("#lp-go-settings", studioEl)?.addEventListener("click", () => navigate("/settings"));
      $("#lp-send-am", studioEl)?.addEventListener("click", () => doQuickImport(c.id, false));
      $$("[data-u]", studioEl).forEach((b) => b.addEventListener("click", () => openUrl(b.dataset.u)));
      $$("[data-zoom]", studioEl).forEach((img) => img.addEventListener("click", () => openViewer(img.dataset.zoom)));
      $("#lp-save-note", studioEl)?.addEventListener("click", async () => {
        c.note = $("#lp-note", studioEl).value.trim();
        await sendEvent(c.id, "comment", { text: c.note });
        toast("笔记已保存");
      });
      $("#lp-like", studioEl)?.addEventListener("click", async (e) => {
        c.liked = !c.liked;
        await sendEvent(c.id, c.liked ? "like" : "unlike");
        e.currentTarget.textContent = c.liked ? "♥ 已喜欢" : "♡ 喜欢";
        toast(c.liked ? "已标记喜欢" : "已取消喜欢");
      });
      $("#lp-save", studioEl)?.addEventListener("click", async (e) => {
        c.saved = !c.saved;
        await sendEvent(c.id, c.saved ? "save" : "unsave");
        e.currentTarget.textContent = c.saved ? "★ 已收藏" : "☆ 收藏";
        toast(c.saved ? "已收进书房" : "已取消收藏");
      });
    }

    // ---------------------------------------------------------------- Full 3-Pane AcadeMate Studio
    function renderStudioShell() {
      const doc = st.doc;
      const p = doc.paper || {};
      const c = doc.local_card;
      const isFav = !!(p.is_favorite ?? doc.link?.is_favorite);
      const tp = doc.translation_progress;
      const transText = tp && tp.eligible > 0 ? `译文 ${Math.round((tp.succeeded / tp.eligible) * 100)}%` : "";

      studioEl.innerHTML = `
        <div class="studio-bar">
          <div class="studio-bar-left">
            <button class="btn xs subtle" id="st-back">← 返回</button>
            <span class="studio-title" lang="en" title="${esc(p.title || "")}">${esc(p.title || st.target)}</span>
            <span class="desk-badge ready" id="st-trans-pill">${esc(transText || "精读就绪")}</span>
          </div>
          <div class="studio-bar-right">
            <div class="mode-seg" id="st-mode-seg" role="group" aria-label="显示语言模式">
              <button data-m="bi" class="${st.mode === "bi" ? "on" : ""}">双语</button>
              <button data-m="en" class="${st.mode === "en" ? "on" : ""}">原文</button>
              <button data-m="zh" class="${st.mode === "zh" ? "on" : ""}">译文</button>
            </div>
            <button class="btn xs subtle" id="st-fav" title="收藏/取消收藏">${isFav ? "★" : "☆"}</button>
            <button class="btn xs subtle" id="st-trans-btn" title="补译未翻译段落">补译</button>
            <button class="btn xs subtle" id="st-toc-btn">目录</button>
            <button class="btn xs subtle" id="st-insp-btn">图谱/批注</button>
          </div>
        </div>
        <div class="studio-body ${st.showToc ? "" : "hide-toc"} ${st.showInsp ? "" : "hide-insp"}" id="st-body">
          <aside class="r-toc-pane" id="r-toc-pane">
            <div class="r-pane-head">
              <span class="kicker">Contents · 目录</span>
              <button class="r-pane-close" data-close-pane="toc">收起</button>
            </div>
            <div class="toc-list" id="r-toc-list"></div>
          </aside>

          <section class="r-canvas" id="r-canvas">
            <article class="r-doc ${st.mode === "bi" ? "" : "single-col"}" id="r-doc">
              <header class="r-header">
                <div class="r-folio">
                  <span>arXiv:${esc(p.arxiv_id || "")} ${esc(p.arxiv_version || "")}</span>
                  ${c?.venue ? `<span>${esc(c.venue)}</span>` : ""}
                  ${c?.published ? `<span>${esc(c.published)}</span>` : ""}
                  <span style="margin-left:auto;display:flex;gap:6px">
                    ${c ? `<button class="ev-pill" data-u="${esc(c.pdf_url)}">PDF ↗</button>` : ""}
                    ${doc.external_reader_url ? `<button class="ev-pill" data-u="${esc(doc.external_reader_url)}">AcadeMate ↗</button>` : ""}
                  </span>
                </div>
                <h1 lang="en">${esc(p.title || c?.title || "")}</h1>
                <div class="r-authors">${(p.authors || []).map((a) => esc(typeof a === "string" ? a : a.name)).join(", ") || (c ? c.authors.map(esc).join(", ") : "")}</div>
                ${p.abstract ? `<div class="r-abstract"><div class="r-abstract-lbl">Abstract</div><div lang="en">${esc(p.abstract)}</div></div>` : ""}
              </header>
              <div class="r-blocks" id="r-blocks"><div class="empty">正在载入论文正文…</div></div>
              <div id="r-more-wrap" style="text-align:center;margin-top:26px"></div>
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

    function bindStudioEvents() {
      const pid = st.doc.target_id;
      $("#st-back", studioEl)?.addEventListener("click", backFromStudio);
      $$("[data-u]", studioEl).forEach((b) => b.addEventListener("click", () => openUrl(b.dataset.u)));
      $("#st-mode-seg", studioEl)?.addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        st.mode = b.dataset.m;
        try { localStorage.setItem("pl.rmode", JSON.stringify(st.mode)); } catch {}
        $$("#st-mode-seg button", studioEl).forEach((x) => x.classList.toggle("on", x === b));
        $("#r-doc", studioEl)?.classList.toggle("single-col", st.mode !== "bi");
        renderBlocks();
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
          toast(q > 0 ? `已提交 ${q} 个段落进入翻译队列` : "全文译文已全部就绪");
          if (q > 0) schedule(() => pollTranslationProgress(pid), 4000);
        } catch (err) { toast("补译失败：" + err.message); }
      });

      const tocPane = $("#r-toc-pane", studioEl);
      const inspPane = $("#r-insp-pane", studioEl);
      const stBody = $("#st-body", studioEl);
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

      // Selection popover on canvas
      const canvas = $("#r-canvas", studioEl);
      canvas.addEventListener("mouseup", () => schedule(checkTextSelection, 20));
      canvas.addEventListener("touchend", () => schedule(checkTextSelection, 120));
      canvas.addEventListener("scroll", hideSelPop, { passive: true });
    }

    async function pollTranslationProgress(pid) {
      if (st.subview !== "studio" || st.doc?.target_id !== pid) return;
      try {
        const tp = await api(`/api/reader/papers/${encodeURIComponent(pid)}/progress`);
        st.doc.translation_progress = tp;
        const pill = $("#st-trans-pill", studioEl);
        if (pill && tp.eligible > 0) pill.textContent = `译文 ${Math.round((tp.succeeded / tp.eligible) * 100)}%`;
        if (tp.pending > 0 || tp.running > 0) {
          schedule(() => pollTranslationProgress(pid), 5000);
        } else {
          // Reload first page of blocks to pull completed translations cleanly
          st.blocks = [];
          await loadBlocksPage(null);
          toast("翻译已更新");
        }
      } catch { /* ignore */ }
    }

    function renderOutline() {
      const box = $("#r-toc-list", studioEl);
      if (!box) return;
      const items = st.doc?.outline || [];
      if (!items.length) {
        box.innerHTML = `<div style="font-size:12.5px;color:var(--muted);padding:10px 4px">暂无目录结构</div>`;
        return;
      }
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
        const q = cursor ? `?after=${encodeURIComponent(cursor)}&limit=100` : "?limit=100";
        const res = await api(`/api/reader/papers/${encodeURIComponent(pid)}/blocks${q}`, { timeout: 25000 });
        const incoming = res.items || [];
        const existingIds = new Set(st.blocks.map((x) => x.id));
        for (const b of incoming) {
          if (!existingIds.has(b.id)) st.blocks.push(b);
        }
        st.nextCursor = res.next_cursor || null;
        renderBlocks();
      } catch (e) {
        toast("加载正文失败：" + e.message);
      } finally {
        st.loadingBlocks = false;
      }
    }

    function blockAnnotationsFor(blockId) {
      return st.annotations.filter((a) => a.block_id === blockId && a.annotation_type !== "AI_RESPONSE");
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

      let inner = "";
      if (type === "SECTION") {
        const lvl = Math.min(4, Math.max(2, Number(b.heading_level || 1) + 1));
        const num = b.display_number ? `<span class="sec-num">${esc(b.display_number)}</span>` : "";
        const titleTxt = rp.title || srcText;
        inner = `
          <div class="r-sec">
            <h${lvl} lang="en">${num}${esc(titleTxt)}</h${lvl}>
            ${zhText && mode !== "en" ? `<div class="r-sec-zh">${esc(zhText)}</div>` : ""}
          </div>`;
      } else if (type === "EQUATION" || type === "LATEX_BLOCK") {
        const asset = rp.latex_render?.asset || rp.latex_block_render?.asset;
        const tex = rp.latex || srcText;
        inner = `
          <div class="r-eq">
            ${asset ? `<img src="${esc(renderAssetUrl(pid, b.id, asset.path || asset))}" alt="Equation" data-zoom="${esc(renderAssetUrl(pid, b.id, asset.path || asset))}">`
              : `<div class="r-math">${formatLatex(tex, esc)}</div>`}
            <div style="margin-top:6px;text-align:right"><button class="r-b-btn" data-toggle-tex="${esc(b.id)}">LaTeX 源码</button></div>
            <pre class="r-tex-raw hidden" id="tex-${esc(b.id)}">${esc(tex)}</pre>
          </div>`;
      } else if (type === "FIGURE") {
        const assets = [];
        if (rp.figure_render?.asset) {
          const nm = rp.figure_render.asset.path || rp.figure_render.asset;
          assets.push(renderAssetUrl(pid, b.id, nm));
        } else if (Array.isArray(rp.assets)) {
          for (const a of rp.assets) {
            if (a && a.path) assets.push(assetUrl(pid, a.path));
          }
        }
        const capEn = rp.caption || srcText;
        inner = `
          <figure class="r-fig">
            ${assets.length ? `<div class="r-fig-imgs">${assets.map((u) => `<img src="${esc(u)}" alt="Figure" loading="lazy" data-zoom="${esc(u)}">`).join("")}</div>` : ""}
            <figcaption>
              ${mode !== "zh" && capEn ? `<div class="r-en" data-target="SOURCE" style="font-size:14px">${applyHighlights(capEn, srcHls, esc)}</div>` : ""}
              ${mode !== "en" && zhText ? `<div class="r-zh" data-target="TRANSLATION" style="margin-top:6px;font-size:13.5px">${applyHighlights(zhText, zhHls, esc)}</div>` : ""}
            </figcaption>
          </figure>`;
      } else if (type === "TABLE") {
        const tAsset = rp.table_render?.asset;
        let tbl = "";
        if (tAsset) {
          const u = renderAssetUrl(pid, b.id, tAsset.path || tAsset);
          tbl = `<div class="r-fig-imgs"><img src="${esc(u)}" alt="Table" data-zoom="${esc(u)}"></div>`;
        } else if (Array.isArray(rp.rows) && rp.rows.length) {
          tbl = `<div class="r-table-wrap"><table class="r-table">${rp.rows.map((row, ri) =>
            `<tr>${(Array.isArray(row) ? row : []).map((cell) => ri === 0 ? `<th>${esc(cell)}</th>` : `<td>${esc(cell)}</td>`).join("")}</tr>`
          ).join("")}</table></div>`;
        } else {
          tbl = `<div class="r-en" data-target="SOURCE">${esc(srcText)}</div>`;
        }
        const cap = rp.caption || "";
        inner = `<div class="r-fig">${tbl}${cap ? `<figcaption>${esc(cap)}${zhText && mode !== "en" ? `<div class="r-zh" style="margin-top:6px">${esc(zhText)}</div>` : ""}</figcaption>` : ""}</div>`;
      } else if (type === "THEOREM" || type === "ALGORITHM") {
        const head = [rp.display_name, rp.title].filter(Boolean).join(" · ") || type;
        inner = `
          <div class="r-callout ${type === "THEOREM" ? "thm" : ""}">
            <div class="r-callout-head">${esc(head)}</div>
            <div class="r-bi ${mode === "bi" ? "side" : ""}">
              ${mode !== "zh" ? `<div class="r-en" data-target="SOURCE" lang="en">${applyHighlights(srcText, srcHls, esc)}</div>` : ""}
              ${mode !== "en" ? `<div class="r-zh ${zhText ? "" : "pending"}" data-target="TRANSLATION">${zhText ? applyHighlights(zhText, zhHls, esc) : "译文生成中或未配置…"}</div>` : ""}
            </div>
          </div>`;
      } else if (type === "LIST") {
        const tag = rp.environment === "enumerate" ? "ol" : "ul";
        const items = Array.isArray(rp.items) && rp.items.length ? rp.items : srcText.split(/\n+/).filter(Boolean);
        inner = `
          <div class="r-bi ${mode === "bi" ? "side" : ""}">
            ${mode !== "zh" ? `<${tag} class="r-list r-en" data-target="SOURCE" lang="en">${items.map((x) => `<li>${esc(typeof x === "string" ? x : x?.text || "")}</li>`).join("")}</${tag}>` : ""}
            ${mode !== "en" ? `<div class="r-zh ${zhText ? "" : "pending"}" data-target="TRANSLATION">${zhText ? applyHighlights(zhText, zhHls, esc).replace(/\n/g, "<br>") : "译文生成中或未配置…"}</div>` : ""}
          </div>`;
      } else if (type === "PDF_DOCUMENT") {
        const pdfPath = rp.asset?.path || rp.pdf_path;
        inner = `
          <div class="r-callout">
            <div class="r-callout-head">PDF 原文文档</div>
            <p style="margin:0 0 10px;font-size:13.5px;color:var(--ink-2)">该论文以 PDF 格式存档于精读引擎，可通过 PaperLoom 安全代理直接查阅。</p>
            ${pdfPath ? `<button class="btn xs accent" data-u="${esc(assetUrl(pid, pdfPath))}">打开代理 PDF ↗</button>` : ""}
          </div>`;
      } else if (type === "BIBLIOGRAPHY") {
        inner = `<div class="r-sec"><h3><span class="sec-num">Ref</span>References · 参考文献</h3><p style="font-size:13px;color:var(--muted);margin:6px 0 0">点击右侧「文献」标签可检索完整参考书目。</p></div>`;
      } else {
        // PARAGRAPH default
        inner = `
          <div class="r-bi ${mode === "bi" ? "side" : ""}">
            ${mode !== "zh" ? `<div class="r-en" data-target="SOURCE" lang="en">${applyHighlights(srcText, srcHls, esc)}</div>` : ""}
            ${mode !== "en" ? `<div class="r-zh ${zhText ? "" : "pending"}" data-target="TRANSLATION">${zhText ? applyHighlights(zhText, zhHls, esc) : "尚未翻译（可点顶部「补译」）"}</div>` : ""}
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

    function renderBlocks() {
      const host = $("#r-blocks", studioEl);
      if (!host || !st.doc) return;
      const pid = st.doc.target_id;
      if (!st.blocks.length) {
        host.innerHTML = `<div class="empty">暂未解析出正文段落</div>`;
        return;
      }
      host.innerHTML = st.blocks.map((b) => renderSingleBlock(b, pid)).join("");

      const more = $("#r-more-wrap", studioEl);
      if (more) {
        more.innerHTML = st.nextCursor
          ? `<button class="btn small subtle" id="r-load-more">继续加载后续段落</button>`
          : `<div class="colophon">— 全文终 · End of Paper —</div>`;
        $("#r-load-more", more)?.addEventListener("click", () => loadBlocksPage(st.nextCursor));
      }

      // Bind block interactions
      $$("[data-zoom]", host).forEach((img) => img.addEventListener("click", () => openViewer(img.dataset.zoom)));
      $$("[data-u]", host).forEach((b) => b.addEventListener("click", () => openUrl(b.dataset.u)));
      $$("[data-toggle-tex]", host).forEach((b) => b.addEventListener("click", () => {
        $(`#tex-${CSS.escape(b.dataset.toggleTex)}`, host)?.classList.toggle("hidden");
      }));
      $$("[data-b-act]", host).forEach((b) => b.addEventListener("click", () => {
        openBlockActionSheet(b.dataset.bid, b.dataset.bAct, null);
      }));
      $$("[data-show-banns]", host).forEach((b) => b.addEventListener("click", () => {
        switchInspectorTab("notes", true);
      }));
      $$("mark.r-hl", host).forEach((m) => m.addEventListener("click", () => {
        switchInspectorTab("notes", true);
      }));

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
          if (outlineIds.has(bid)) {
            $$("#r-toc-list .toc-item", studioEl).forEach((x) => x.classList.toggle("on", x.dataset.jumpBid === bid));
          }
          const idx = st.blocks.findIndex((b) => b.id === bid);
          if (idx >= 0) {
            const prog = Math.min(1, Math.max(0.02, (idx + 1) / Math.max(1, st.blocks.length)));
            scheduleReadingStateSync(bid, prog);
          }
          if (st.nextCursor && idx >= st.blocks.length - 12 && !st.loadingBlocks) {
            loadBlocksPage(st.nextCursor);
          }
        }
      }, { root: canvas, rootMargin: "-15% 0px -65% 0px", threshold: 0 });
      blocks.forEach((el) => st.blockIO.observe(el));
    }

    let pendingProg = null;
    function scheduleReadingStateSync(blockId, progress) {
      if (!st.doc || st.doc.mode !== "academate" || !st.doc.link) return;
      pendingProg = { paperId: st.doc.target_id, blockId, progress };
      if (st.progTimer) return;
      st.progTimer = setTimeout(() => { st.progTimer = null; flushReadingState(); }, 4000);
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
      } catch { /* non-fatal */ }
    }
    window.addEventListener("pagehide", () => { flushReadingState(); });

    function scrollToBlock(blockId, flash = true) {
      const el = $(`#blk-${CSS.escape(blockId)}`, studioEl);
      if (!el) {
        if (st.nextCursor) {
          loadBlocksPage(st.nextCursor).then(() => scrollToBlock(blockId, flash));
        }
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

    // ---------------------------------------------------------------- Text Selection & v1 Selector
    function checkTextSelection() {
      if (st.subview !== "studio" || st.doc?.mode !== "academate") { hideSelPop(); return; }
      const sel = window.getSelection();
      if (!sel || sel.isCollapsed || !sel.rangeCount) { hideSelPop(); return; }
      const rawQuote = sel.toString();
      if (!rawQuote || rawQuote.trim().length < 2) { hideSelPop(); return; }
      const range = sel.getRangeAt(0);
      const anc = range.commonAncestorContainer.nodeType === 1 ? range.commonAncestorContainer : range.commonAncestorContainer.parentElement;
      const targetEl = anc?.closest("[data-target]");
      const blockEl = targetEl?.closest(".r-block");
      if (!targetEl || !blockEl) { hideSelPop(); return; }

      const target = targetEl.dataset.target; // 'SOURCE' | 'TRANSLATION'
      const blockId = blockEl.dataset.bid;
      const block = st.blocks.find((b) => b.id === blockId);
      if (!block) { hideSelPop(); return; }

      // Compute exact offset inside targetEl text
      const pre = document.createRange();
      pre.selectNodeContents(targetEl);
      pre.setEnd(range.startContainer, range.startOffset);
      const startOff = pre.toString().normalize("NFC").length;
      const exactQuote = rawQuote.normalize("NFC");
      const endOff = startOff + exactQuote.length;
      const fullText = (target === "SOURCE" ? (block.render_payload?.caption || block.source_text || "") : blockTranslationText(block)).normalize("NFC");
      if (!fullText || fullText.slice(startOff, endOff) !== exactQuote) {
        // Fallback indexOf match if DOM whitespace slightly shifted
        const idx = fullText.indexOf(exactQuote);
        if (idx < 0) { hideSelPop(); return; }
        st.pendingSel = {
          blockId,
          target,
          targetTranslationId: target === "TRANSLATION" ? (block.translation?.id || null) : null,
          selector: {
            version: 1,
            block_id: blockId,
            start_offset: idx,
            end_offset: idx + exactQuote.length,
            exact_quote: exactQuote.slice(0, 2000),
            prefix: fullText.slice(Math.max(0, idx - 48), idx),
            suffix: fullText.slice(idx + exactQuote.length, idx + exactQuote.length + 48),
          },
        };
      } else {
        st.pendingSel = {
          blockId,
          target,
          targetTranslationId: target === "TRANSLATION" ? (block.translation?.id || null) : null,
          selector: {
            version: 1,
            block_id: blockId,
            start_offset: startOff,
            end_offset: endOff,
            exact_quote: exactQuote.slice(0, 2000),
            prefix: fullText.slice(Math.max(0, startOff - 48), startOff),
            suffix: fullText.slice(endOff, endOff + 48),
          },
        };
      }

      const rect = range.getBoundingClientRect();
      const left = Math.min(window.innerWidth - 110, Math.max(110, rect.left + rect.width / 2));
      const top = Math.max(66, rect.top - 10);
      selPop.style.left = left + "px";
      selPop.style.top = top + "px";
      selPop.classList.remove("hidden");
    }

    selPop.addEventListener("mousedown", (e) => e.preventDefault());
    document.addEventListener("mousedown", (e) => {
      if (!selPop.classList.contains("hidden") && !selPop.contains(e.target)) hideSelPop();
    });
    selPop.addEventListener("click", async (e) => {
      const b = e.target.closest("button"); if (!b || !st.pendingSel) return;
      const selInfo = st.pendingSel;
      hideSelPop();
      window.getSelection()?.removeAllRanges();
      if (b.dataset.sel === "highlight") {
        await submitAnnotation({
          block_id: selInfo.blockId,
          annotation_type: "HIGHLIGHT",
          target: selInfo.target,
          is_highlighted: true,
          selector: selInfo.selector,
          target_translation_id: selInfo.targetTranslationId,
        });
      } else {
        openBlockActionSheet(selInfo.blockId, b.dataset.sel, selInfo);
      }
    });

    function openBlockActionSheet(blockId, kind, selInfo) {
      const isQ = kind === "question";
      const quote = selInfo?.selector?.exact_quote || "";
      openSheet(`
        <div class="kicker">${isQ ? "Ask AI · 段落提问" : "Marginalia · 段落批注"}</div>
        <h3>${isQ ? "针对此段向 AI 提问" : "添加阅读批注"}</h3>
        ${quote ? `<div class="ann-quote" style="margin-bottom:10px">“${esc(quote)}”</div>` : ""}
        <textarea id="r-act-text" rows="4" placeholder="${isQ ? "输入你想问 AI 的问题，会自动同步校准品味…" : "写下你的想法与思考，会自动同步校准品味…"}"></textarea>
        <div class="btn-row" style="margin-top:12px">
          <button class="btn small accent" id="r-act-submit">${isQ ? "发送提问" : "保存批注"}</button>
          <button class="btn small subtle" id="r-act-cancel">取消</button>
        </div>`);
      $("#r-act-cancel").onclick = closeSheet;
      $("#r-act-submit").onclick = async () => {
        const text = $("#r-act-text").value.trim();
        if (!text) { toast("请输入内容"); return; }
        closeSheet();
        if (selInfo) {
          await submitAnnotation({
            block_id: selInfo.blockId,
            annotation_type: "ANNOTATION",
            target: selInfo.target,
            is_highlighted: true,
            selector: selInfo.selector,
            target_translation_id: selInfo.targetTranslationId,
            initial_comment: isQ ? undefined : text,
            initial_question: isQ ? text : undefined,
          });
        } else {
          await submitAnnotation({
            block_id: blockId,
            annotation_type: isQ ? "AI_QUESTION" : "USER_NOTE",
            target: "BLOCK",
            body: text,
            is_highlighted: false,
          });
        }
        switchInspectorTab("notes", false);
      };
    }

    async function submitAnnotation(payload) {
      if (!st.doc) return;
      const pid = st.doc.target_id;
      try {
        await api(`/api/reader/papers/${encodeURIComponent(pid)}/annotations`, { method: "POST", body: payload });
        toast(payload.annotation_type === "HIGHLIGHT" ? "已划线并同步至品味模型" : "已保存并同步至品味模型");
        await loadAnnotations();
        renderBlocks();
        refreshResumeStrip();
      } catch (e) {
        toast("提交失败：" + e.message);
      }
    }

    // ---------------------------------------------------------------- Inspector: Annotations, Map, Refs
    async function loadAnnotations() {
      if (!st.doc) return;
      const pid = st.doc.target_id;
      try {
        const r = await api(`/api/reader/papers/${encodeURIComponent(pid)}/annotations`);
        st.annotations = r.items || [];
        renderBlocks();
        if (st.inspTab === "notes") renderInspector();
        const hasPendingQA = st.annotations.some((a) =>
          a.annotation_type === "AI_QUESTION" && ["QUEUED", "PENDING", "RUNNING"].includes(String(a.qa_status || "").toUpperCase())
        );
        if (hasPendingQA) schedule(() => loadAnnotations(), 4000);
      } catch { /* ignore */ }
    }

    async function loadVisualMap() {
      if (!st.doc) return;
      const pid = st.doc.target_id;
      try {
        st.visualMap = await api(`/api/reader/papers/${encodeURIComponent(pid)}/visual-map`);
        if (st.inspTab === "map") renderInspector();
        const pm = st.visualMap?.paper_map;
        const mstat = String(pm?.status || "").toUpperCase();
        const qBusy = (pm?.questions || []).some((q) => ["QUEUED", "PENDING", "RUNNING"].includes(String(q.answer_status || q.status || "").toUpperCase()));
        if (["QUEUED", "PENDING", "RUNNING", "IN_PROGRESS"].includes(mstat) || qBusy) {
          schedule(() => loadVisualMap(), 4500);
        }
      } catch { /* ignore */ }
    }

    async function loadBibliography() {
      if (!st.doc) return;
      const body = $("#r-insp-body", studioEl);
      if (body) body.innerHTML = `<div class="empty">正在载入参考文献…</div>`;
      try {
        st.bib = await api(`/api/reader/papers/${encodeURIComponent(st.doc.target_id)}/bibliography`);
        renderInspector();
      } catch (e) {
        if (body) body.innerHTML = `<div class="empty">加载失败：${esc(e.message)}</div>`;
      }
    }

    function renderInspector() {
      const body = $("#r-insp-body", studioEl);
      if (!body || !st.doc) return;
      if (st.inspTab === "map") renderMapInspector(body);
      else if (st.inspTab === "notes") renderNotesInspector(body);
      else renderBibInspector(body);
    }

    function renderMapInspector(body) {
      const pid = st.doc.target_id;
      const env = st.visualMap;
      if (!env) { body.innerHTML = `<div class="empty">正在加载理解图…</div>`; return; }
      const pm = env.paper_map;
      if (!pm) {
        body.innerHTML = `
          <div class="status-box">${env.configured ? "该论文尚未生成理解图，点击下方按钮立即构建结构化导读与概念网络。" : "AcadeMate 尚未配置 LLM，无法生成理解图。"}</div>
          ${env.configured ? `<button class="btn small accent" id="map-gen-btn">生成论文理解图</button>` : ""}`;
        $("#map-gen-btn", body)?.addEventListener("click", async () => {
          try { await api(`/api/reader/papers/${encodeURIComponent(pid)}/visual-map`, { method: "POST" }); toast("理解图已提交生成"); loadVisualMap(); }
          catch (e) { toast("生成失败：" + e.message); }
        });
        return;
      }
      const mstat = String(pm.status || "").toUpperCase();
      const qs = pm.questions || [];
      const nodes = pm.nodes || [];
      const edges = pm.edges || [];
      const nodeById = Object.fromEntries(nodes.map((n) => [n.id, n]));

      body.innerHTML = `
        <div class="btn-row" style="justify-content:space-between">
          <span class="desk-badge ${mstat === "READY" || mstat === "SUCCEEDED" || mstat === "COMPLETED" ? "map" : "busy"}">${esc(pm.primary_type || "PAPER MAP")} · ${esc(mstat)}</span>
          <button class="btn xs subtle" id="map-regen-btn">重新生成</button>
        </div>
        ${qs.length ? `<div class="kicker" style="margin-top:4px">核心研读问题 (${qs.length})</div>` : ""}
        ${qs.map((q) => {
          const busy = ["QUEUED", "PENDING", "RUNNING"].includes(String(q.answer_status || "").toUpperCase());
          return `
            <div class="map-card">
              <div class="map-q">${esc(q.question_text)}</div>
              ${q.rationale ? `<div class="map-rat">${esc(q.rationale)}</div>` : ""}
              ${q.answer_text ? `<div class="map-ans">${esc(q.answer_text)}</div>` : `
                <div><button class="btn xs ${busy ? "subtle" : "accent"}" data-ans-qid="${esc(q.id)}" ${busy ? "disabled" : ""}>${busy ? "AI 回答生成中…" : "生成回答"}</button></div>`}
              ${(q.evidence_block_ids || []).length ? `
                <div class="ev-pills">${q.evidence_block_ids.slice(0, 5).map((bid, i) => `<button class="ev-pill" data-jump="${esc(bid)}">证据 #${i + 1}</button>`).join("")}</div>` : ""}
            </div>`;
        }).join("")}
        ${nodes.length ? `<div class="kicker" style="margin-top:6px">概念节点 (${nodes.length})</div>` : ""}
        ${nodes.map((n) => {
          const outs = edges.filter((e) => e.source_node_id === n.id).slice(0, 3);
          return `
            <div class="map-node">
              <div class="map-node-type">${esc(n.concept_type || n.node_type || "CONCEPT")}</div>
              <div class="map-node-lbl">${esc(n.label)}</div>
              ${n.body ? `<div class="map-node-body">${esc(n.body)}</div>` : ""}
              ${outs.length ? `<div class="ev-pills" style="margin-top:6px">${outs.map((e) => `<span class="ev-pill">→ ${esc(e.label || e.edge_type)} ${esc(nodeById[e.target_node_id]?.label || "")}</span>`).join("")}</div>` : ""}
              <form class="inline-form" data-follow-nid="${esc(n.id)}">
                <input placeholder="围绕此节点继续追问 AI…">
                <button type="submit" class="btn xs subtle">追问</button>
              </form>
            </div>`;
        }).join("")}`;

      $("#map-regen-btn", body)?.addEventListener("click", async () => {
        try { await api(`/api/reader/papers/${encodeURIComponent(pid)}/visual-map`, { method: "POST" }); toast("已提交重新生成理解图"); loadVisualMap(); }
        catch (e) { toast("失败：" + e.message); }
      });
      $$("[data-jump]", body).forEach((b) => b.addEventListener("click", () => {
        $("#r-insp-pane", studioEl)?.classList.remove("open");
        scrollToBlock(b.dataset.jump, true);
      }));
      $$("[data-ans-qid]", body).forEach((b) => b.addEventListener("click", async () => {
        b.disabled = true; b.textContent = "已排队…";
        try { await api(`/api/reader/paper-map-questions/${encodeURIComponent(b.dataset.ansQid)}/answer`, { method: "POST" }); loadVisualMap(); }
        catch (e) { toast("失败：" + e.message); b.disabled = false; }
      }));
      $$("[data-follow-nid]", body).forEach((f) => f.addEventListener("submit", async (e) => {
        e.preventDefault();
        const inp = $("input", f);
        const q = inp.value.trim();
        if (!q) return;
        try {
          await api(`/api/reader/paper-map-nodes/${encodeURIComponent(f.dataset.followNid)}/follow-ups`, { method: "POST", body: { question: q } });
          inp.value = "";
          toast("已提交追问，正在生成回答");
          loadVisualMap();
        } catch (err) { toast("追问失败：" + err.message); }
      }));
    }

    function renderNotesInspector(body) {
      const pid = st.doc.target_id;
      const all = st.annotations || [];
      const respByParent = {};
      for (const a of all) {
        if (a.annotation_type === "AI_RESPONSE" && a.parent_annotation_id) {
          respByParent[a.parent_annotation_id] = a;
        }
      }
      const userAnns = all.filter((a) => a.annotation_type !== "AI_RESPONSE");
      const shown = userAnns.filter((a) => {
        if (st.annFilter === "qa") return a.annotation_type === "AI_QUESTION";
        if (st.annFilter === "hl") return a.annotation_type !== "AI_QUESTION";
        return true;
      });

      body.innerHTML = `
        <div class="ann-composer">
          <div class="seg" id="ann-comp-kind">
            <button data-k="AI_QUESTION" class="on">向全文提问 AI</button>
            <button data-k="USER_NOTE">记全文笔记</button>
          </div>
          <textarea id="ann-comp-txt" rows="3" placeholder="输入你的问题或笔记（将自动同步回 PaperLoom 品味锚点）…"></textarea>
          <button class="btn xs accent" id="ann-comp-go">发送</button>
        </div>
        <div class="seg" id="ann-flt">
          <button data-f="all" class="${st.annFilter === "all" ? "on" : ""}">全部 (${userAnns.length})</button>
          <button data-f="hl" class="${st.annFilter === "hl" ? "on" : ""}">划线/笔记</button>
          <button data-f="qa" class="${st.annFilter === "qa" ? "on" : ""}">AI 问答</button>
        </div>
        ${shown.length ? shown.map((a) => {
          const quote = a.selector?.exact_quote || "";
          const aiResp = respByParent[a.id];
          const isQ = a.annotation_type === "AI_QUESTION";
          const qaPending = isQ && !aiResp && ["QUEUED", "PENDING", "RUNNING"].includes(String(a.qa_status || "").toUpperCase());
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
              ${a.body ? `<div class="ann-body">${esc(a.body)}</div>` : ""}
              ${(a.comments || []).map((c) => `<div class="ann-cmt">${esc(c.body)}</div>`).join("")}
              ${aiResp ? `<div class="ann-ai">${esc(aiResp.body)}</div>` : qaPending ? `<div class="ann-ai">AI 正在结合论文上下文作答…</div>` : ""}
              ${!isQ ? `
                <form class="inline-form" data-cmt-aid="${esc(a.id)}">
                  <input placeholder="补充批注…">
                  <button type="submit" class="btn xs subtle">添加</button>
                </form>` : ""}
            </div>`;
        }).join("") : `<div class="empty" style="padding:28px 0">选中正文文字即可划线、写批注或向 AI 提问</div>`}`;

      let compKind = "AI_QUESTION";
      $("#ann-comp-kind", body)?.addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        compKind = b.dataset.k;
        $$("#ann-comp-kind button", body).forEach((x) => x.classList.toggle("on", x === b));
      });
      $("#ann-comp-go", body)?.addEventListener("click", async () => {
        const txt = $("#ann-comp-txt", body).value.trim();
        if (!txt) { toast("请输入内容"); return; }
        $("#ann-comp-txt", body).value = "";
        await submitAnnotation({
          annotation_type: compKind,
          target: "PAPER",
          body: txt,
          is_highlighted: false,
        });
      });
      $("#ann-flt", body)?.addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        st.annFilter = b.dataset.f;
        renderInspector();
      });
      $$("[data-jump]", body).forEach((b) => b.addEventListener("click", () => {
        $("#r-insp-pane", studioEl)?.classList.remove("open");
        scrollToBlock(b.dataset.jump, true);
      }));
      $$("[data-del-aid]", body).forEach((b) => b.addEventListener("click", async () => {
        try {
          await api(`/api/reader/annotations/${encodeURIComponent(b.dataset.delAid)}?paper_id=${encodeURIComponent(pid)}`, { method: "DELETE" });
          toast("已删除并同步更新品味");
          await loadAnnotations();
          refreshResumeStrip();
        } catch (err) { toast("删除失败：" + err.message); }
      }));
      $$("[data-cmt-aid]", body).forEach((f) => f.addEventListener("submit", async (e) => {
        e.preventDefault();
        const inp = $("input", f);
        const val = inp.value.trim();
        if (!val) return;
        try {
          await api(`/api/reader/annotations/${encodeURIComponent(f.dataset.cmtAid)}/comments`, { method: "POST", body: { body: val, paper_id: pid } });
          inp.value = "";
          await loadAnnotations();
          toast("已添加批注");
        } catch (err) { toast("失败：" + err.message); }
      }));
    }

    function renderBibInspector(body) {
      const entries = st.bib?.entries || [];
      body.innerHTML = `
        <input id="bib-q" placeholder="搜索作者、标题或年份…">
        <div id="bib-items" style="display:flex;flex-direction:column;gap:8px"></div>`;
      const draw = (q) => {
        const term = (q || "").trim().toLowerCase();
        const list = term
          ? entries.filter((e) => JSON.stringify(e).toLowerCase().includes(term))
          : entries;
        $("#bib-items", body).innerHTML = list.length ? list.slice(0, 120).map((e, i) => {
          const people = (e.persons || []).map((p) => p.display_name || p.name || "").filter(Boolean).slice(0, 4).join(", ");
          const text = e.formatted_text || [people, e.title, e.container_title, e.publication_year].filter(Boolean).join(". ");
          return `
            <div class="ref-card">
              <div class="ann-meta"><span>[${i + 1}]${e.publication_year ? " · " + esc(e.publication_year) : ""}</span>${e.eprint ? `<button class="ev-pill" data-imp-eprint="${esc(e.eprint)}">导入精读</button>` : ""}</div>
              <div style="font-size:13px;line-height:1.5;color:var(--ink-2)">${esc(text)}</div>
            </div>`;
        }).join("") : `<div class="empty" style="padding:24px 0">无匹配参考文献</div>`;
        $$("[data-imp-eprint]", body).forEach((b) => b.addEventListener("click", () => doQuickImport(b.dataset.impEprint, false)));
      };
      draw("");
      $("#bib-q", body).addEventListener("input", (e) => draw(e.target.value));
    }

    return {
      openDesk,
      openPaper,
      leave() {
        flushReadingState();
        clearTimers();
        hideSelPop();
        setFocusMode(false);
      },
      isStudioOpen() {
        return st.subview === "studio";
      },
    };
  };
})();
