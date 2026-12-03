/* PaperLoom Unified Application Shell, Router & Discover Home (/).
 * Coordinates 4 cohesive product pillars: Discover (/), Briefing (/briefing),
 * Deep Read & Library (/read & /read/:id), and Unified Settings (/settings). */
(() => {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)").matches;

  const ls = {
    get(k, d) { try { const v = localStorage.getItem("pl." + k); return v == null ? d : JSON.parse(v); } catch { return d; } },
    set(k, v) { try { localStorage.setItem("pl." + k, JSON.stringify(v)); } catch {} },
  };

  async function api(path, opts = {}) {
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), opts.timeout || 25000);
    try {
      const r = await fetch(path, {
        method: opts.method || "GET",
        credentials: "same-origin",
        headers: opts.body !== undefined ? { "Content-Type": "application/json" } : {},
        body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
        signal: ctl.signal,
      });
      if (r.status === 401 && path !== "/api/auth/login") {
        $("#login-overlay").classList.remove("hidden");
        throw new Error("AUTH_REQUIRED");
      }
      if (!r.ok) {
        let detail = `HTTP ${r.status}`;
        let code = null;
        try {
          const j = await r.json();
          if (Array.isArray(j.detail)) detail = j.detail.map((x) => x.msg || x.type).join("; ");
          else {
            code = j.detail?.code || null;
            detail = j.detail?.message || j.detail?.code || j.detail || j.error || detail;
          }
        } catch {}
        const err = new Error(detail);
        err.status = r.status;
        if (code) err.code = code;
        throw err;
      }
      if (r.status === 204) return null;
      return opts.raw ? r : r.json();
    } finally { clearTimeout(t); }
  }

  function toast(msg, ms = 2300) {
    const el = $("#toast");
    el.textContent = msg; el.classList.remove("hidden");
    el.style.animation = "none"; void el.offsetWidth; el.style.animation = "";
    clearTimeout(toast._t); toast._t = setTimeout(() => el.classList.add("hidden"), ms);
  }
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const openUrl = (u) => { if (u) window.open(u, "_blank", "noopener"); };

  // ---------------------------------------------------------------- theme + reading preferences
  const reading = { density: ls.get("density", "std"), font: ls.get("font", 16), theme: ls.get("theme", "auto") };
  function effectiveDark() {
    if (reading.theme === "night") return true;
    if (reading.theme === "paper") return false;
    return matchMedia("(prefers-color-scheme: dark)").matches;
  }
  function applyReading() {
    const root = document.documentElement;
    root.style.setProperty("--fs", reading.font + "px");
    root.dataset.density = reading.density;
    if (reading.theme === "auto") root.removeAttribute("data-theme"); else root.dataset.theme = reading.theme;
    const tb = $("#btn-theme-quick");
    if (tb) {
      tb.innerHTML = effectiveDark()
        ? '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>'
        : '<svg viewBox="0 0 24 24"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';
    }
  }
  $("#btn-theme-quick").addEventListener("click", () => {
    reading.theme = effectiveDark() ? "paper" : "night";
    ls.set("theme", reading.theme);
    applyReading();
    toast(reading.theme === "night" ? "已切换至夜读灯" : "已切换至暖纸面", 1500);
  });

  // ---------------------------------------------------------------- onboarding prefs helper
  const PREFS = [
    ["recency", "时间 · RECENCY", [["newest", "只看最新"], ["fresh", "偏新"], ["any", "不在乎新旧"]]],
    ["fit", "主题贴合 · FIT", [["strict", "严格"], ["balanced", "适中"], ["broad", "发散"]]],
    ["quality", "论文成色 · QUALITY", [["all", "都看"], ["accepted", "优先中稿"], ["cited", "优先高引"], ["classic", "经典回顾"]]],
    ["novelty", "新鲜感 · NOVELTY", [["stable", "稳定"], ["balanced", "适中"], ["surprise", "多点惊喜"]]],
  ];
  function renderPrefs(host, prefs) {
    host.innerHTML = PREFS.map(([k, name, opts]) => `
      <div class="pref"><span class="name">${name}</span>
        <div class="seg" data-pref="${k}">${opts.map(([v, l]) => `<button data-v="${v}" class="${(prefs || {})[k] === v ? "on" : ""}">${l}</button>`).join("")}</div>
      </div>`).join("");
    $$(".seg", host).forEach((seg) => seg.addEventListener("click", (e) => {
      const b = e.target.closest("button"); if (!b) return;
      $$("button", seg).forEach((x) => x.classList.toggle("on", x === b));
    }));
  }
  const readPrefs = (host) => Object.fromEntries($$(".seg[data-pref]", host).map((s) => [s.dataset.pref, ($("button.on", s) || {}).dataset?.v]));

  const IC = {
    like: '<svg viewBox="0 0 24 24"><path d="M12 20.3s-7.6-4.6-9.4-9.3C1.4 7.7 3.5 4.5 6.9 4.5c2.1 0 3.6 1.2 5.1 3 1.5-1.8 3-3 5.1-3 3.4 0 5.5 3.2 4.3 6.5-1.8 4.7-9.4 9.3-9.4 9.3z"/></svg>',
    save: '<svg viewBox="0 0 24 24"><path d="M6.5 3.5h11v17l-5.5-4-5.5 4z"/></svg>',
    deep: '<svg viewBox="0 0 24 24"><path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/><path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/><path d="M9 8h7M9 12h5"/></svg>',
    note: '<svg viewBox="0 0 24 24"><path d="M15.5 4.5l4 4L9 19H5v-4z"/><path d="M13 7l4 4"/></svg>',
    hide: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="8.5"/><path d="M6 18L18 6"/></svg>',
    share: '<svg viewBox="0 0 24 24"><path d="M12 15V3.5M7.5 8L12 3.5 16.5 8"/><path d="M5 12.5V20h14v-7.5"/></svg>',
    read: '<svg viewBox="0 0 24 24"><path d="M3 5.5c3-1 6-.8 9 1 3-1.8 6-2 9-1V19c-3-1-6-.8-9 1-3-1.8-6-2-9-1z"/><path d="M12 6.5V20"/></svg>',
  };

  // ---------------------------------------------------------------- today's reading counter
  const today = () => new Date().toISOString().slice(0, 10);
  const counter = ls.get("readcount", { d: today(), ids: [] });
  function renderCount(bump) {
    if (counter.d !== today()) { counter.d = today(); counter.ids = []; }
    const el = $("#read-count");
    $("b", el).textContent = counter.ids.length;
    if (bump && !reduceMotion) { el.classList.remove("bump"); void el.offsetWidth; el.classList.add("bump"); }
  }
  function countRead(id) {
    if (counter.d !== today()) { counter.d = today(); counter.ids = []; }
    if (counter.ids.includes(id)) return;
    counter.ids.push(id); ls.set("readcount", counter); renderCount(true);
  }

  // ---------------------------------------------------------------- app state & shared overlays
  const feedEl = $("#feed");
  const state = {
    view: "feed",
    cards: [],
    loading: false,
    current: null,
    enterTs: 0,
    pin: null,
    serial: ls.get("serial", 0),
    authMode: "trusted_loopback",
    bridgeBound: true,
    authed: false,
  };

  function openSheet(html) { $("#sheet-content").innerHTML = html; $("#sheet").classList.remove("hidden"); }
  const closeSheet = () => $("#sheet").classList.add("hidden");
  $(".sheet-backdrop").addEventListener("click", closeSheet);

  const viewer = $("#viewer");
  const viewerState = { items: [], idx: 0 };
  function renderViewerSlide() {
    const cur = viewerState.items[viewerState.idx];
    if (!cur) return;
    const img = $("img", viewer);
    img.src = cur.src;
    img.alt = cur.caption || "Figure";
    viewer.classList.remove("zoom");
    const rawLink = $("#viewer-open-raw");
    if (rawLink) rawLink.href = cur.src;
    const ctr = $("#viewer-counter");
    if (ctr) ctr.textContent = viewerState.items.length > 1 ? `${viewerState.idx + 1} / ${viewerState.items.length}` : "高清原图";
    const cap = $("#viewer-cap");
    if (cap) {
      if (cur.caption) { cap.textContent = cur.caption; cap.classList.remove("hidden"); }
      else cap.classList.add("hidden");
    }
    $("#viewer-prev")?.classList.toggle("hidden", viewerState.items.length <= 1);
    $("#viewer-next")?.classList.toggle("hidden", viewerState.items.length <= 1);
  }
  function openViewer(src, opts = {}) {
    if (!src) return;
    if (Array.isArray(opts.gallery) && opts.gallery.length) {
      viewerState.items = opts.gallery;
      const found = opts.gallery.findIndex((x) => x.src === src);
      viewerState.idx = found >= 0 ? found : 0;
    } else {
      viewerState.items = [{ src, caption: opts.caption || "" }];
      viewerState.idx = 0;
    }
    renderViewerSlide();
    viewer.classList.remove("hidden", "zoom");
  }
  const closeViewer = () => viewer.classList.add("hidden");
  $("#viewer-close-btn")?.addEventListener("click", closeViewer);
  $("#viewer-zoom-btn")?.addEventListener("click", (e) => { e.stopPropagation(); viewer.classList.toggle("zoom"); });
  $("#viewer-prev")?.addEventListener("click", (e) => {
    e.stopPropagation();
    viewerState.idx = (viewerState.idx - 1 + viewerState.items.length) % viewerState.items.length;
    renderViewerSlide();
  });
  $("#viewer-next")?.addEventListener("click", (e) => {
    e.stopPropagation();
    viewerState.idx = (viewerState.idx + 1) % viewerState.items.length;
    renderViewerSlide();
  });
  viewer.addEventListener("click", (e) => {
    if (e.target.closest(".viewer-bar, .viewer-nav, .viewer-cap")) return;
    if (e.target.tagName === "IMG") viewer.classList.toggle("zoom");
    else closeViewer();
  });
  document.addEventListener("keydown", (e) => {
    if (viewer.classList.contains("hidden")) return;
    if (e.key === "Escape") closeViewer();
    else if (e.key === "ArrowLeft" && viewerState.items.length > 1) {
      viewerState.idx = (viewerState.idx - 1 + viewerState.items.length) % viewerState.items.length;
      renderViewerSlide();
    } else if (e.key === "ArrowRight" && viewerState.items.length > 1) {
      viewerState.idx = (viewerState.idx + 1) % viewerState.items.length;
      renderViewerSlide();
    }
  });

  function setUnreadBadge(n) {
    const val = n > 99 ? "99+" : String(n || 0);
    for (const id of ["#nav-briefing-badge", "#tab-briefing-badge"]) {
      const el = $(id);
      if (!el) continue;
      el.textContent = val;
      el.classList.toggle("hidden", !n || n <= 0);
    }
  }

  // ---------------------------------------------------------------- offline event queue
  const pending = ls.get("pending", []);
  let flushingPending = false;
  async function sendEvent(id, kind, extra = {}) {
    const ev = { id, kind, ...extra };
    try { await api("/api/event", { method: "POST", body: ev, timeout: 8000 }); }
    catch { pending.push(ev); ls.set("pending", pending.slice(-200)); }
  }
  async function flushPending() {
    if (flushingPending || !pending.length) return;
    flushingPending = true;
    try {
      while (pending.length) {
        const ev = pending[0];
        try { await api("/api/event", { method: "POST", body: ev, timeout: 8000 }); pending.shift(); ls.set("pending", pending); }
        catch { break; }
      }
    } finally { flushingPending = false; }
  }
  window.addEventListener("online", () => { flushPending(); });

  // ---------------------------------------------------------------- Home Pulse Strip (Unified Briefing + Deep Read bridge)
  async function refreshHomePulse() {
    try {
      const [desk, brief] = await Promise.all([
        api("/api/reader/desk?limit=4", { timeout: 12000 }),
        api("/api/briefing?limit=3", { timeout: 12000 }).catch(() => null),
      ]);
      state.bridgeBound = !!(desk.bridge && desk.bridge.bound);
      const linkedCount = desk.taste_summary?.linked_papers ?? (desk.items || []).length;
      const rc = $("#nav-reader-count");
      if (rc) { rc.textContent = String(linkedCount); rc.classList.toggle("hidden", linkedCount === 0); }
      if (brief) setUnreadBadge(brief.unread || 0);

      const pulse = $("#home-pulse");
      if (!pulse) return;
      const unreadItem = brief?.items?.find((x) => !x.read_at);
      const topRead = (desk.items || [])[0];

      if (unreadItem) {
        pulse.innerHTML = `
          <button class="pulse-item" data-go="/briefing">
            <span class="pulse-tag">今日精选 · ${brief.unread} 未读</span>
            <span class="pulse-title">${esc(unreadItem.title)}</span>
          </button>
          <div class="pulse-acts">
            ${topRead ? `<button class="btn xs subtle" data-go="/read/${encodeURIComponent(topRead.academate_paper_id)}">继续精读</button>` : ""}
            <button class="btn xs accent" data-go="/briefing">查看简报 →</button>
          </div>`;
      } else if (topRead) {
        const pct = topRead.progress_observed && topRead.progress != null ? `${Math.round(topRead.progress * 100)}%` : (topRead.ready ? "可精读" : "预热中");
        pulse.innerHTML = `
          <button class="pulse-item" data-go="/read/${encodeURIComponent(topRead.academate_paper_id)}">
            <span class="pulse-tag sage">继续精读</span>
            <span class="pulse-title" lang="en">${esc(topRead.title)}</span>
            <span class="pulse-meta">${esc(pct)}</span>
          </button>
          <div class="pulse-acts">
            <button class="btn xs subtle" data-go="/briefing">精选简报</button>
            <button class="btn xs subtle" data-go="/read">精读文库 (${linkedCount}) →</button>
          </div>`;
      } else {
        pulse.innerHTML = `
          <button class="pulse-item" data-go="/read">
            <span class="pulse-tag sage">PaperLoom 闭环</span>
            <span class="pulse-title">发现雷达 × 每日精选推送 × 双语精读与理解图</span>
          </button>
          <div class="pulse-acts">
            <button class="btn xs subtle" data-go="/briefing">精选简报</button>
            <button class="btn xs subtle" data-go="/read">精读文库 →</button>
          </div>`;
      }
      pulse.classList.remove("hidden");
      $$("[data-go]", pulse).forEach((b) => b.addEventListener("click", () => navigate(b.dataset.go, { from: "feed" })));
      if (state.view === "feed") requestAnimationFrame(refitAll);
    } catch {}
  }

  // ---------------------------------------------------------------- Unified Deep Read opener (used by Feed, Briefing, Library)
  async function openDeepReadById(arxivId, version = null, from = state.view, force = false, readd = false) {
    toast(readd ? "正在重新解析论文…" : "正在准备原生双语精读室…", 2200);
    try {
      const r = await api(`/api/bridge/send/${encodeURIComponent(arxivId)}`, {
        method: "POST",
        body: { version, force, readd },
        timeout: 30000,
      });
      refreshHomePulse();
      navigate("/read/" + encodeURIComponent(r.paper_id), { from });
      return r;
    } catch (e) {
      if (e.status === 409 && (e.code === "BUDGET_EXCEEDED" || e.message === "BUDGET_EXCEEDED")) {
        if (confirm("今日自动预热配额已达上限，仍要强制导入并预热这篇论文吗？")) {
          return openDeepReadById(arxivId, version, from, true, readd);
        }
      } else toast("进入精读失败：" + e.message);
      return null;
    }
  }

  async function openDeepRead(c, cardEl = null, force = false, readd = false) {
    if (c.academate?.academate_paper_id && !force && !readd) {
      navigate("/read/" + encodeURIComponent(c.academate.academate_paper_id), { from: state.view });
      return;
    }
    const r = await openDeepReadById(c.id, c.version, state.view, force, readd);
    if (r) {
      c.academate = {
        academate_paper_id: r.paper_id,
        library_item_id: r.library_item_id,
        arxiv_version: r.arxiv_version,
        processing_stage: r.reconcile?.stage || "FETCHING",
        app_reader_url: r.app_reader_url || `/read/${r.paper_id}`,
        user_ann_count: 0,
        map_ready: false,
      };
      if (cardEl) { cardEl.innerHTML = cardHTML(c, c._no); requestAnimationFrame(() => fitCard(cardEl)); }
    }
  }

  // Instantiate unified feature modules
  const briefingUI = window.createPaperLoomBriefing({
    api, toast, esc, navigate, openViewer, setUnreadBadge, openDeepReadById, refreshHomePulse,
  });
  const readerUI = window.createPaperLoomReader({
    api, toast, esc, openViewer, openSheet, closeSheet, navigate, sendEvent, refreshHomePulse, openUrl, openDetail, openDeepReadById,
  });
  const settingsUI = window.createPaperLoomSettings({
    api, toast, esc, reading, applyReading, rerenderCards, refitAll, refreshFeed, navigate, refreshHomePulse,
    getAuthMode: () => state.authMode,
  });

  // ---------------------------------------------------------------- History SPA Router
  function parseRoute(pathname, search, hash) {
    const p = (pathname || "/").replace(/\/+$/, "") || "/";
    const sp = new URLSearchParams(search || "");
    const h = (hash || "").replace(/^#/, "");
    if (p === "/settings" || h === "settings") {
      return { view: "settings", tab: ["taste", "push", "engine", "system"].includes(h) ? h : null };
    }
    if (p === "/briefing") return { view: "briefing" };
    if (p === "/library") return { view: "reader", target: null, deskTab: "saved" };
    if (p === "/read") return { view: "reader", target: null, deskTab: sp.get("tab") || "deep" };
    if (p.startsWith("/read/")) {
      return { view: "reader", target: decodeURIComponent(p.slice(6)), checkVersions: sp.get("check_versions") === "1" };
    }
    return { view: "feed", pin: sp.get("p") };
  }

  function applyRoute(route, opts = {}) {
    const prevView = state.view;
    if (prevView === "feed" && route.view !== "feed") leaveCurrent();
    if (prevView === "reader" && route.view !== "reader") readerUI.leave();

    state.view = route.view;
    $$(".view").forEach((x) => x.classList.toggle("active", x.id === "view-" + route.view));
    $$("[data-nav]").forEach((b) => b.classList.toggle("on", b.dataset.nav === route.view));
    $("#btn-refresh").classList.toggle("hidden", route.view !== "feed");
    closeSheet();

    if (route.view === "feed") {
      document.title = "PaperLoom · 发现 · 精选 · 精读";
      if (route.pin) { state.pin = route.pin; if (state.authed) refreshFeed(); }
      else if (state.authed && !state.cards.length) loadMore();
      else requestAnimationFrame(refitAll);
    } else if (route.view === "briefing") {
      document.title = "PaperLoom · 精选简报";
      briefingUI.load();
    } else if (route.view === "reader") {
      if (route.target) {
        readerUI.openPaper(route.target, {
          from: opts.from || (prevView === "feed" ? "feed" : prevView === "briefing" ? "briefing" : "desk"),
          checkVersions: !!route.checkVersions,
        });
      } else {
        document.title = "PaperLoom · 精读文库";
        readerUI.openDesk({ tab: route.deskTab || "deep" });
      }
    } else if (route.view === "settings") {
      document.title = "PaperLoom · 设置";
      settingsUI.load(route.tab);
    }
  }

  function navigate(path, opts = {}) {
    const url = new URL(path, location.origin);
    const full = url.pathname + url.search + url.hash;
    if (full !== location.pathname + location.search + location.hash) {
      if (opts.replace) history.replaceState({ from: opts.from || null }, "", full);
      else history.pushState({ from: opts.from || null }, "", full);
    }
    applyRoute(parseRoute(url.pathname, url.search, url.hash), opts);
  }

  window.addEventListener("popstate", (e) => {
    if (!state.authed) return;
    applyRoute(parseRoute(location.pathname, location.search, location.hash), { from: e.state?.from || null });
  });

  $("#brand-home").addEventListener("click", (e) => { e.preventDefault(); navigate("/"); });
  $$("[data-nav]").forEach((b) => b.addEventListener("click", () => {
    const map = { feed: "/", briefing: "/briefing", reader: "/read", settings: "/settings" };
    navigate(map[b.dataset.nav] || "/");
  }));

  // ---------------------------------------------------------------- Live Digest SSE
  let inboxES = null;
  let digestCursor = Number(ls.get("digest_cursor", 0)) || 0;
  function updateDigestCursor(seq) {
    const n = Number(seq) || 0;
    if (n > digestCursor) { digestCursor = n; ls.set("digest_cursor", digestCursor); }
  }
  function connectDigestSSE() {
    if (inboxES) { inboxES.close(); inboxES = null; }
    try {
      inboxES = new EventSource(`/api/digest/events?cursor=${encodeURIComponent(digestCursor)}`);
      inboxES.addEventListener("digest", (ev) => {
        if (ev.lastEventId) updateDigestCursor(ev.lastEventId);
        try {
          const d = JSON.parse(ev.data);
          if (Array.isArray(d.items)) d.items.forEach((it) => updateDigestCursor(it.seq));
          if (typeof d.unread === "number") setUnreadBadge(d.unread);
          refreshHomePulse();
          if (state.view === "briefing") briefingUI.load();
        } catch {}
      });
      inboxES.onerror = () => { inboxES?.close(); inboxES = null; setTimeout(connectDigestSSE, 15000); };
    } catch {}
  }

  // ---------------------------------------------------------------- Discover Feed Rendering & Gestures
  let hyph = (s) => s;
  try { if (window.createHyphenator && window.hyphenationPatternsEnUs) hyph = window.createHyphenator(window.hyphenationPatternsEnUs, { hyphenChar: "\u00AD", minWordLength: 6 }); } catch {}
  const hi = (s) => esc(hyph(s || "")).replace(/(?:(?:&gt;|[+~≈])?\d+(?:\.\d+)?\s?(?:%|×|x\b|-fold|\s?pp\b|\s?(?:percentage )?points\b))|\bstate-of-the-art\b|\bSOTA\b/gi, (m) => `<b class="num">${m}</b>`);
  const pct = (t) => (t < 1 ? "&lt;1%" : Math.round(t) + "%");

  function whyHTML(c) {
    if (c.explore) return `<span class="w-ex">邻近领域</span>换换口味，离你的课题不远`;
    const w = c.why || {}, bits = [];
    if (w.top != null) bits.push(`相关度 前 ${pct(w.top)}`);
    if (w.anchor_paper) {
      const kmap = { ai_question: "提问", comment: "批注", highlight: "划线" };
      bits.push(`呼应《${esc(w.anchor_paper).slice(0, 28)}》${kmap[w.anchor_kind] || "笔记"}`);
    }
    if (w.hits && w.hits.length) bits.push(`提到 ${w.hits.map((h) => `<i>${esc(h)}</i>`).join("、")}`);
    if (w.author_match) bits.push("关注作者");
    return bits.length ? `<span class="w-lb">为何推荐</span>${bits.join(" · ")}` : "";
  }
  function tierText(c) {
    const t = c.tier || {}, b = [];
    if (t.ccf) b.push("CCF-" + esc(t.ccf));
    if (t.core) b.push("CORE " + esc(t.core));
    return b.join(" · ");
  }
  function amBadgeHTML(c) {
    const a = c.academate;
    if (!a) return "";
    const ready = ["READING_READY", "SEMANTIC_READY", "KNOWLEDGE_READY"].includes(a.processing_stage);
    const label = a.map_ready ? "精读+理解图就绪" : ready ? "可精读" : "编译预热中";
    const extra = a.user_ann_count ? ` · ${a.user_ann_count}批注` : "";
    return `<button class="am-pill ${ready ? "ready" : ""}" data-act="deep">精读：${label}${extra} →</button>`;
  }
  function factsHTML(c) {
    const g = c.glance || {}, f = [];
    const am = amBadgeHTML(c);
    if (am) f.push(am);
    for (const u of g.code || []) f.push(`<button class="fact link" data-u="${esc(u)}">代码 ↗</button>`);
    for (const u of g.project || []) f.push(`<button class="fact link" data-u="${esc(u)}">项目页 ↗</button>`);
    if (g.code_soon) f.push(`<span class="fact">代码待公开</span>`);
    if (g.pages) f.push(`<span class="fact">${g.pages} 页${g.figures ? ` · ${g.figures} 图` : ""}</span>`);
    if (c.citations) f.push(`<span class="fact">${c.citations} 引用</span>`);
    return f.join("");
  }

  function cardHTML(c, idx) {
    const d = reading.density, g = c.glance || {};
    const authors = c.n_authors > 2 ? `${esc(c.first_author)} <i>…</i> ${esc(c.last_author)} <i>· ${c.n_authors} 人</i>` : c.authors.map(esc).join(" <i>&amp;</i> ");
    const venue = c.venue || (c.accepted ? "Accepted" : ""), tier = tierText(c);
    const seal = venue ? `<div class="seal${c.fig ? "" : " inline"}">${esc(venue)}${tier ? `<small>${tier}</small>` : ""}</div>` : "";
    let i = 0; const r = () => `data-r style="--i:${i++}"`;
    const plate = c.fig ? `
      <figure class="plate loading" ${r()}>${seal}
        <div class="plate-frame" data-act="zoom"><img alt="Key figure" decoding="async" src="${esc(c.fig)}"
          onload="this.classList.add('ok');this.closest('.plate').classList.remove('loading');window.psFit(this.closest('.card'))"
          onerror="const k=this.closest('.card'),p=this.closest('.plate'),s=p.querySelector('.seal');if(s){s.classList.add('inline');p.after(s)}p.remove();window.psFit(k)"></div>
      </figure>` : (seal ? `<div ${r()}>${seal}</div>` : "");
    const rows = [["问题", g.problem, "p"], ["方法", g.method, "m"], ["结果", g.result, "r"]].filter(([, t, k]) => t && (d !== "min" || k === "m"));
    const glance = rows.length
      ? `<div class="glance" data-act="detail" ${r()}>${rows.map(([l, t, k]) => `<p class="g-row g-${k}" lang="en"><span class="rh">${l}</span>${hi(t)}</p>`).join("")}</div>`
      : `<p class="tldr" lang="en" data-act="detail" ${r()}>${hi(c.tldr)}</p>`;
    const used = new Set(Object.values(c.roles || {}));
    const rest = rows.length && d !== "min" ? (c.sents || []).filter((_, k) => !used.has(k)).join(" ") : "";
    const kinds = (g.kinds || []).map((k) => `<span class="kind">${esc(k)}</span>`).join("");
    const why = whyHTML(c), facts = factsHTML(c);
    return `
      <div class="card-body">
        <div class="folio" ${r()}><span class="no">No.${String(idx).padStart(4, "0")}</span><span>${esc(c.primary)}</span><span class="grow"></span><span>${esc(c.published)}</span></div>
        ${g.name || kinds ? `<div class="kick" ${r()}>${g.name ? `<span class="name">${esc(g.name)}</span>` : ""}${kinds}</div>` : ""}
        <h2 lang="en" ${r()}>${esc(c.title)}</h2>
        ${why ? `<div class="why" ${r()}>${why}</div>` : ""}
        ${plate}${glance}
        ${rest ? `<p class="rest" lang="en" data-act="detail"><span class="lbl">摘要其余</span>${hi(rest)}</p>` : ""}
        <div class="meta" ${r()}>
          ${d !== "min" ? `<div class="byline">${authors}${c.affiliations.length ? `<span class="affs"> · ${c.affiliations.slice(0, 2).map(esc).join(" · ")}</span>` : ""}</div>` : ""}
          ${facts ? `<div class="facts">${facts}</div>` : ""}
        </div>
      </div>
      <div class="actions">
        <button data-act="like" class="like ${c.liked ? "on" : ""}" aria-label="喜欢">${IC.like}<span>喜欢</span></button>
        <button data-act="save" class="save ${c.saved ? "on" : ""}" aria-label="收藏">${IC.save}<span>收藏</span></button>
        <button data-act="deep" class="deep ${c.academate ? "on" : ""}" aria-label="进入精读">${IC.deep}<span>${c.academate ? "进精读" : "精读"}</span></button>
        <button data-act="note" class="note ${c.note ? "on" : ""}" aria-label="笔记">${IC.note}<span>笔记</span></button>
        <button data-act="detail" aria-label="摘要">${IC.read}<span>摘要</span></button>
        <button data-act="share" aria-label="分享">${IC.share}<span>分享</span></button>
        <button data-act="hide" aria-label="不感兴趣">${IC.hide}<span>不想看</span></button>
      </div>`;
  }

  function skeletonHTML() {
    return `<article class="card skeleton"><div class="folio"><span class="no">No.····</span><span class="grow"></span></div>
      <div class="sk" style="height:34%;margin-top:4px"></div>
      <div class="sk" style="height:30px;width:92%"></div><div class="sk" style="height:30px;width:70%"></div>
      <div class="sk" style="height:15px;width:96%;margin-top:6px"></div></article>`;
  }

  const CLAMPS = [2, 3, 4, 5, 6, 8, 12, 40];
  let scrolling = false, scrollT = 0;
  const fitQueue = new Set();
  feedEl.addEventListener("scroll", () => {
    scrolling = true; clearTimeout(scrollT);
    scrollT = setTimeout(() => { scrolling = false; const q = [...fitQueue]; fitQueue.clear(); q.forEach(fitCard); }, 200);
  }, { passive: true });
  function fits(body) { const last = body.lastElementChild; return !last || last.offsetTop + last.offsetHeight <= body.offsetTop + body.clientHeight + 1; }
  function fitCard(el) {
    if (!el || !el.isConnected) return;
    if (scrolling) { fitQueue.add(el); return; }
    const body = $(".card-body", el); if (!body || !body.clientHeight) return;
    const paras = $$(".g-row, .tldr", el);
    const set = (n) => paras.forEach((d) => { d.style.webkitLineClamp = String(d.classList.contains("g-m") ? n + 1 : d.classList.contains("tldr") ? n * 2 : n); });
    const rest = $(".rest", el); if (rest) rest.style.display = "none";
    const facts = $(".facts", el), why = $(".why", el), h2 = $("h2", el);
    if (facts) facts.style.display = ""; if (why) why.style.display = ""; if (h2) h2.style.webkitLineClamp = "";
    if ($(".plate", el)) $(".plate", el).style.display = "";
    const H = body.clientHeight, plate = $(".plate", el), img = plate && $("img", plate);
    let fig = 0, figMin = 0;
    if (plate) {
      const W = plate.clientWidth;
      const natural = img && img.naturalWidth ? (W - 14) * img.naturalHeight / img.naturalWidth + 14 : H * 0.34;
      fig = Math.min(natural, H * 0.4); figMin = Math.min(natural, H * 0.24);
      plate.style.height = fig + "px"; plate.classList.toggle("crop", natural > fig + 2);
    }
    let n = CLAMPS.length - 1;
    for (; n > 0; n--) { set(CLAMPS[n]); if (fits(body)) break; }
    set(CLAMPS[n]);
    while (plate && !fits(body) && fig > figMin) { fig = Math.max(figMin, fig - 12); plate.style.height = fig + "px"; plate.classList.add("crop"); }
    for (const step of [() => facts && (facts.style.display = "none"), () => why && (why.style.display = "none"), () => h2 && (h2.style.webkitLineClamp = "2")]) {
      if (fits(body)) break; step();
    }
    while (plate && !fits(body) && fig > H * 0.14) { fig -= 12; plate.style.height = fig + "px"; plate.classList.add("crop"); }
    if (plate && !fits(body)) plate.style.display = "none";
    const order = [".g-m", ".g-r", ".g-p", ".tldr"].map((k) => $(k, el)).filter(Boolean);
    const cur = new Map(order.map((d) => [d, parseInt(d.style.webkitLineClamp, 10) || 3]));
    for (let grew = true; grew;) {
      grew = false;
      for (const d of order) {
        const v = cur.get(d); if (v >= 40) continue;
        d.style.webkitLineClamp = String(v + 1);
        if (fits(body) && d.scrollHeight > d.clientHeight + 1) { cur.set(d, v + 1); grew = true; }
        else if (fits(body)) { cur.set(d, 40); d.style.webkitLineClamp = "40"; }
        else d.style.webkitLineClamp = String(v);
      }
    }
    if (rest && fits(body)) {
      rest.style.display = "-webkit-box"; let lines = 30; rest.style.webkitLineClamp = "30";
      while (lines >= 2 && !fits(body)) { lines -= 1; rest.style.webkitLineClamp = String(lines); }
      if (lines < 2) rest.style.display = "none";
    }
  }
  window.psFit = fitCard;
  function refitAll() { $$(".card:not(.skeleton)", feedEl).forEach(fitCard); }
  window.addEventListener("resize", () => { clearTimeout(refitAll._t); refitAll._t = setTimeout(refitAll, 120); });

  function appendCards(cards) {
    $$(".card.skeleton", feedEl).forEach((x) => x.remove());
    const frag = document.createDocumentFragment();
    for (const c of cards) {
      if (state.cards.some((x) => x.id === c.id)) continue;
      state.cards.push(c); c._no = ++state.serial;
      const el = document.createElement("article");
      el.className = "card"; el.dataset.id = c.id; el.innerHTML = cardHTML(c, c._no);
      frag.appendChild(el); io.observe(el);
    }
    ls.set("serial", state.serial); feedEl.appendChild(frag); requestAnimationFrame(refitAll);
    const first = $(".card", feedEl); if (first && state.cards.length <= cards.length) first.classList.add("in");
  }
  function rerenderCards() {
    $$(".card:not(.skeleton)", feedEl).forEach((el) => {
      const c = state.cards.find((x) => x.id === el.dataset.id);
      if (c) el.innerHTML = cardHTML(c, c._no);
    });
    requestAnimationFrame(refitAll);
  }
  function showMsg(html) { const m = $("#feed-msg"); if (!html) { m.classList.add("hidden"); return; } m.innerHTML = html; m.classList.remove("hidden"); }

  async function loadMore() {
    if (state.loading) return;
    state.loading = true;
    if (!state.cards.length) feedEl.innerHTML = skeletonHTML();
    else if (!$(".card.skeleton", feedEl)) feedEl.insertAdjacentHTML("beforeend", skeletonHTML());
    try {
      const r = await api("/api/feed", { method: "POST", body: { n: 6, pin: state.pin }, timeout: 40000 });
      state.pin = null;
      if (!r.cards.length && !state.cards.length) {
        feedEl.innerHTML = "";
        const j = r.job || {};
        showMsg(r.indexed === 0
          ? `<div class="big">正在建库…</div><div class="small">${esc(j.step || "")} ${esc(j.ingest || "")} ${esc(j.embed || "")}</div><button class="btn ghost" id="retry">再试一次</button>`
          : `<div class="big">这一期读完了</div><div class="small">可在「设置」放宽筛选、导入种子论文或重置已看记录</div><button class="btn ghost" id="retry">再试一次</button>`);
        $("#retry")?.addEventListener("click", () => { showMsg(""); loadMore(); });
      } else { showMsg(""); appendCards(r.cards); }
    } catch (e) {
      $$(".card.skeleton", feedEl).forEach((x) => x.remove());
      if (e.message !== "AUTH_REQUIRED") toast("加载失败：" + e.message);
    } finally { state.loading = false; }
  }

  const io = new IntersectionObserver((entries) => {
    for (const en of entries) {
      const id = en.target.dataset.id;
      if (en.isIntersecting && en.intersectionRatio > 0.6) {
        leaveCurrent(); state.current = id; state.enterTs = Date.now(); en.target.classList.add("in");
        const idx = state.cards.findIndex((c) => c.id === id);
        if (idx >= state.cards.length - 3) loadMore();
      } else if (!en.isIntersecting) en.target.classList.remove("in");
    }
  }, { root: feedEl, threshold: [0, 0.6] });

  function leaveCurrent() {
    if (!state.current) return;
    const dwell = (Date.now() - state.enterTs) / 1000;
    if (dwell >= 1.5) countRead(state.current);
    sendEvent(state.current, dwell < 1.5 ? "skip" : "view", { dwell });
    state.current = null;
  }
  document.addEventListener("visibilitychange", () => { if (document.hidden) leaveCurrent(); else if (state.current == null) state.enterTs = Date.now(); });

  let ptrStartY = 0, ptrPull = 0; const ptrEl = $("#ptr");
  feedEl.addEventListener("touchstart", (e) => { ptrStartY = feedEl.scrollTop <= 0 && e.touches.length === 1 ? e.touches[0].clientY : 0; }, { passive: true });
  feedEl.addEventListener("touchmove", (e) => {
    if (!ptrStartY) return;
    const dy = e.touches[0].clientY - ptrStartY;
    if (dy > 12 && feedEl.scrollTop <= 0) {
      ptrPull = Math.min(84, dy * 0.5);
      ptrEl.style.opacity = String(Math.min(1, ptrPull / 54));
      ptrEl.style.transform = `translate(-50%, ${ptrPull - 52}px)`;
      ptrEl.classList.toggle("ready", ptrPull >= 54);
    }
  }, { passive: true });
  feedEl.addEventListener("touchend", () => {
    if (!ptrStartY) return;
    const trigger = ptrPull >= 54; ptrStartY = 0; ptrPull = 0;
    ptrEl.style.opacity = "0"; ptrEl.style.transform = "translate(-50%, -60px)"; ptrEl.classList.remove("ready");
    if (trigger) refreshFeed();
  });

  let lastTap = { t: 0, x: 0, y: 0 };
  feedEl.addEventListener("click", (e) => {
    const el = e.target.closest(".card"); if (!el || el.classList.contains("skeleton")) return;
    const c = state.cards.find((x) => x.id === el.dataset.id);
    const link = e.target.closest("[data-u]"); if (link) { openUrl(link.dataset.u); return; }
    const b = e.target.closest("[data-act]");
    const now = Date.now(), dbl = now - lastTap.t < 320 && Math.hypot(e.clientX - lastTap.x, e.clientY - lastTap.y) < 40;
    lastTap = { t: now, x: e.clientX, y: e.clientY };
    if (dbl && !(b && b.closest(".actions"))) { clearTimeout(feedEl._zoomT); if (!c.liked) act("like", c, $(".actions .like", el), el); return; }
    if (!b) return;
    if (b.dataset.act === "zoom" || (b.dataset.act === "detail" && !b.closest(".actions"))) {
      clearTimeout(feedEl._zoomT); const k = b.dataset.act;
      feedEl._zoomT = setTimeout(() => (k === "zoom" ? openViewer(c.fig) : openDetail(c)), 260);
      return;
    }
    act(b.dataset.act, c, b, el);
  });

  function act(kind, c, btn, cardEl) {
    if (kind === "like" || kind === "save") {
      const key = kind === "like" ? "liked" : "saved";
      c[key] = !c[key]; btn?.classList.toggle("on", c[key]);
      sendEvent(c.id, c[key] ? kind : "un" + kind);
      toast(c[key] ? (kind === "like" ? "喜欢 · 会推荐更多类似的" : "已收进精读文库") : "已取消");
    } else if (kind === "deep") openDeepRead(c, cardEl);
    else if (kind === "hide") {
      c.hidden = true; sendEvent(c.id, "hide"); toast("少推这类");
      const next = cardEl?.nextElementSibling; if (next) next.scrollIntoView({ behavior: reduceMotion ? "auto" : "smooth" });
    } else if (kind === "note") openNote(c, btn);
    else if (kind === "share") share(c);
    else if (kind === "detail") openDetail(c);
  }

  document.addEventListener("keydown", (e) => {
    if (state.view !== "feed" || e.metaKey || e.ctrlKey || e.altKey) return;
    if (["INPUT", "TEXTAREA", "SELECT"].includes((e.target && e.target.tagName) || "")) return;
    if (!$("#sheet").classList.contains("hidden") || !$("#viewer").classList.contains("hidden") || !$("#login-overlay").classList.contains("hidden")) return;
    const cards = $$(".card:not(.skeleton)", feedEl); if (!cards.length) return;
    const curIdx = Math.max(0, cards.findIndex((x) => x.dataset.id === state.current));
    const curEl = cards[curIdx], c = state.cards.find((x) => x.id === curEl?.dataset.id);
    if (e.key === "j" || e.key === "ArrowDown") { e.preventDefault(); cards[Math.min(cards.length - 1, curIdx + 1)]?.scrollIntoView({ behavior: reduceMotion ? "auto" : "smooth" }); }
    else if (e.key === "k" || e.key === "ArrowUp") { e.preventDefault(); cards[Math.max(0, curIdx - 1)]?.scrollIntoView({ behavior: reduceMotion ? "auto" : "smooth" }); }
    else if (e.key === "Enter" && c) { e.preventDefault(); openDeepRead(c, curEl); }
    else if (e.key === "l" && c) act("like", c, $(".actions .like", curEl), curEl);
    else if (e.key === "s" && c) act("save", c, $(".actions .save", curEl), curEl);
  });

  async function refreshFeed() {
    const btn = $("#btn-refresh"); btn.classList.add("spin");
    leaveCurrent(); state.cards = []; io.disconnect(); feedEl.scrollTop = 0; feedEl.innerHTML = "";
    await loadMore(); btn.classList.remove("spin");
  }
  $("#btn-refresh").addEventListener("click", refreshFeed);

  function openDetail(c) {
    const roles = c.roles || {}, tag = {};
    for (const [k, v] of Object.entries(roles)) tag[v] = k[0];
    const sents = c.sents && c.sents.length ? c.sents : [c.abstract];
    openSheet(`
      <div class="kicker">${esc(c.primary)} · ${esc(c.published)}${c.venue ? " · " + esc(c.venue) : ""}${tierText(c) ? " · " + tierText(c) : ""}</div>
      <h3 lang="en">${esc(c.title)}</h3>
      ${c.fig ? `<figure class="sheet-fig" data-zoom="${esc(c.fig)}"><img alt="Key figure" src="${esc(c.fig)}" onerror="this.parentNode.remove()"></figure>` : ""}
      ${c.why && c.why.anchor_quote ? `<div class="status-box warm" style="margin-bottom:10px">精读溯源（《${esc(c.why.anchor_paper)}》）：${esc(c.why.anchor_quote)}</div>` : ""}
      ${Object.keys(roles).length ? `<div class="legend"><span class="lg-p">问题</span><span class="lg-m">方法</span><span class="lg-r">结果</span><em>原文摘要</em></div>` : ""}
      <p class="abs" lang="en">${sents.map((t, i) => `<span class="${tag[i] ? "s-" + tag[i] : ""}">${hi(t)}</span>`).join(" ")}</p>
      <p class="authors-all">${c.authors.map(esc).join(", ")}</p>
      <p class="meta-line">arXiv:${esc(c.id)} · ${esc(c.categories.join(" "))}</p>
      <div class="links">
        <button class="primary" id="sh-open-deep">${c.academate ? "进入精读工作台 →" : "开启双语精读 →"}</button>
        ${c.academate ? `<button id="sh-readd-deep">重新解析全文</button>` : ""}
        <button data-u="${esc(c.pdf_url)}">PDF</button>
        <button data-u="${esc(c.html_url)}">arXiv HTML</button>
        <button data-u="${esc(c.arxiv_url)}">arXiv</button>
      </div>`);
    $$("#sheet-content [data-u]").forEach((b) => b.addEventListener("click", () => openUrl(b.dataset.u)));
    $("#sheet-content .sheet-fig")?.addEventListener("click", (e) => openViewer(e.currentTarget.dataset.zoom));
    $("#sh-open-deep")?.addEventListener("click", () => { closeSheet(); openDeepRead(c); });
    $("#sh-readd-deep")?.addEventListener("click", () => { closeSheet(); openDeepRead(c, null, false, true); });
  }

  function openNote(c, btn) {
    openSheet(`<div class="kicker">Marginalia · 笔记</div><h3>${esc(c.title)}</h3>
      <textarea id="note-text" rows="5" placeholder="写点想法，会同步影响发现流与每日推送">${esc(c.note)}</textarea>
      <div class="btn-row" style="margin-top:12px"><button class="btn small accent" id="note-save">保存</button><button class="btn small subtle" id="note-cancel">取消</button></div>`);
    $("#note-cancel").onclick = closeSheet;
    $("#note-save").onclick = () => {
      c.note = $("#note-text").value.trim(); sendEvent(c.id, "comment", { text: c.note });
      btn?.classList.toggle("on", !!c.note); closeSheet(); toast("笔记已保存");
    };
  }

  async function share(c) {
    const u = `${location.origin}/p/${encodeURIComponent(c.id)}`;
    try {
      if (navigator.share) return await navigator.share({ title: c.title, url: c.arxiv_url });
      await navigator.clipboard.writeText(`${c.title}\n${c.arxiv_url}\n${u}`); toast("链接已复制");
    } catch {}
  }

  // ---------------------------------------------------------------- Login & Boot
  async function doLogin() {
    try {
      await api("/api/auth/login", { method: "POST", body: { password: $("#l-pass").value } });
      $("#l-pass").value = ""; $("#login-overlay").classList.add("hidden");
      await startAuthed();
    } catch { toast("密码错误"); }
  }
  $("#l-go").addEventListener("click", doLogin);
  $("#l-pass").addEventListener("keydown", (e) => { if (e.key === "Enter") doLogin(); });

  const EXAMPLES = ["bimanual manipulation, diffusion policy", "vision-language-action models", "LLM reasoning with reinforcement learning", "long-context KV cache efficiency"];
  async function startAuthed() {
    state.authed = true;
    await flushPending();
    const profile = await api("/api/profile", { timeout: 10000 });
    api("/api/briefing?limit=1").then((d) => {
      setUnreadBadge(d.unread || 0);
      if (d.latest_seq) updateDigestCursor(d.latest_seq);
    }).catch(() => {});
    connectDigestSSE();
    refreshHomePulse();

    const initialRoute = parseRoute(location.pathname, location.search, location.hash);
    if (profile && !profile.topic && initialRoute.view === "feed") {
      renderPrefs($("#o-prefs"), profile.prefs);
      $("#ob-examples").innerHTML = EXAMPLES.map((x) => `<button>${esc(x)}</button>`).join("");
      $("#ob-examples").onclick = (e) => {
        const b = e.target.closest("button"); if (!b) return;
        const t = $("#o-topic"); t.value = t.value.trim() ? t.value.trim() + "\n" + b.textContent : b.textContent;
      };
      $("#onboard").classList.remove("hidden");
      $("#o-go").onclick = async () => {
        const topic = $("#o-topic").value.trim();
        if (!topic) return toast("先写至少一个研究方向");
        await api("/api/profile", { method: "PUT", body: { topic, keywords: $("#o-keywords").value, prefs: readPrefs($("#o-prefs")) } });
        $("#onboard").classList.add("hidden");
        applyRoute(initialRoute);
      };
      return;
    }
    applyRoute(initialRoute);
  }

  async function boot() {
    applyReading();
    renderCount(false);
    try {
      const auth = await api("/api/auth/status", { timeout: 10000 });
      state.authMode = auth.mode;
      if (!auth.authenticated) { $("#login-overlay").classList.remove("hidden"); return; }
      await startAuthed();
    } catch (e) { toast("初始化失败：" + e.message); }
  }
  boot();
})();
