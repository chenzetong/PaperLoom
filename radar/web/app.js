/* PaperLoom front end: iOS Safari PWA + macOS browser. No build step. */
(() => {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)").matches;

  const ls = {
    get(k, d) { try { const v = localStorage.getItem("pl." + k); return v == null ? d : JSON.parse(v); } catch { return d; } },
    set(k, v) { try { localStorage.setItem("pl." + k, JSON.stringify(v)); } catch { /* ignore */ } },
  };

  async function api(path, opts = {}) {
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), opts.timeout || 25000);
    try {
      const r = await fetch(path, {
        method: opts.method || "GET",
        credentials: "same-origin",
        headers: opts.body ? { "Content-Type": "application/json" } : {},
        body: opts.body ? JSON.stringify(opts.body) : undefined,
        signal: ctl.signal,
      });
      if (r.status === 401 && path !== "/api/auth/login") {
        $("#login-overlay").classList.remove("hidden");
        throw new Error("AUTH_REQUIRED");
      }
      if (!r.ok) {
        let detail = `HTTP ${r.status}`;
        try { const j = await r.json(); detail = j.detail?.code || j.detail || j.error || detail; } catch {}
        const err = new Error(detail);
        err.status = r.status;
        throw err;
      }
      if (r.status === 204) return null;
      return opts.raw ? r : r.json();
    } finally { clearTimeout(t); }
  }

  function toast(msg, ms = 2200) {
    const el = $("#toast");
    el.textContent = msg; el.classList.remove("hidden");
    el.style.animation = "none"; void el.offsetWidth; el.style.animation = "";
    clearTimeout(toast._t); toast._t = setTimeout(() => el.classList.add("hidden"), ms);
  }
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  // ---------------------------------------------------------------- theme + reading settings
  const reading = { density: ls.get("density", "std"), font: ls.get("font", 16), theme: ls.get("theme", "auto") };
  function applyReading() {
    const root = document.documentElement;
    root.style.setProperty("--fs", reading.font + "px");
    root.dataset.density = reading.density;
    if (reading.theme === "auto") root.removeAttribute("data-theme"); else root.dataset.theme = reading.theme;
    $$("#s-density button").forEach((b) => b.classList.toggle("on", b.dataset.v === reading.density));
    $$("#s-theme button").forEach((b) => b.classList.toggle("on", b.dataset.v === reading.theme));
    $("#s-font").value = reading.font;
  }

  // ---------------------------------------------------------------- prefs UI
  const PREFS = [
    ["recency", "时间 · RECENCY", [["newest", "只看最新"], ["fresh", "偏新"], ["any", "不在乎新旧"]]],
    ["fit", "主题贴合 · FIT", [["strict", "严格"], ["balanced", "适中"], ["broad", "发散"]]],
    ["quality", "论文成色 · QUALITY", [["all", "都看"], ["accepted", "优先中稿"], ["cited", "优先高引"], ["classic", "经典回顾"]]],
    ["novelty", "新鲜感 · NOVELTY", [["stable", "稳定"], ["balanced", "适中"], ["surprise", "多点惊喜"]]],
  ];
  function renderPrefs(host, prefs) {
    host.innerHTML = PREFS.map(([k, name, opts]) => `
      <div class="pref"><span class="name">${name}</span>
        <div class="seg" data-pref="${k}">${opts.map(([v, l]) => `<button data-v="${v}" class="${prefs[k] === v ? "on" : ""}">${l}</button>`).join("")}</div>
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
    heart: '<svg viewBox="0 0 24 24"><path d="M12 21s-8.2-5-10.1-10.1C.6 7.3 2.9 3.8 6.6 3.8c2.3 0 3.9 1.3 5.4 3.2 1.5-1.9 3.1-3.2 5.4-3.2 3.7 0 6 3.5 4.7 7.1C20.2 16 12 21 12 21z"/></svg>',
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

  // ---------------------------------------------------------------- feed & cards
  const feedEl = $("#feed");
  const state = { cards: [], loading: false, offline: false, current: null, enterTs: 0, pin: null, serial: ls.get("serial", 0), authMode: "trusted_loopback" };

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
    if (a.reader_url) {
      return `<button class="am-pill ${ready ? "ready" : ""}" data-u="${esc(a.reader_url)}">AcadeMate: ${label}${extra} ↗</button>`;
    }
    return `<span class="am-pill ${ready ? "ready" : ""}">AcadeMate: ${label}${extra}</span>`;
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
    const d = reading.density;
    const g = c.glance || {};
    const authors = c.n_authors > 2
      ? `${esc(c.first_author)} <i>…</i> ${esc(c.last_author)} <i>· ${c.n_authors} 人</i>`
      : c.authors.map(esc).join(" <i>&amp;</i> ");
    const venue = c.venue || (c.accepted ? "Accepted" : "");
    const tier = tierText(c);
    const seal = venue ? `<div class="seal${c.fig ? "" : " inline"}">${esc(venue)}${tier ? `<small>${tier}</small>` : ""}</div>` : "";
    let i = 0;
    const r = () => `data-r style="--i:${i++}"`;
    const plate = c.fig ? `
      <figure class="plate loading" ${r()}>
        ${seal}
        <div class="plate-frame" data-act="zoom"><img alt="Key figure" decoding="async" src="${esc(c.fig)}"
          onload="this.classList.add('ok');this.closest('.plate').classList.remove('loading');window.psFit(this.closest('.card'))"
          onerror="const k=this.closest('.card'),p=this.closest('.plate'),s=p.querySelector('.seal');if(s){s.classList.add('inline');p.after(s)}p.remove();window.psFit(k)"></div>
      </figure>` : (seal ? `<div ${r()}>${seal}</div>` : "");
    const rows = [["问题", g.problem, "p"], ["方法", g.method, "m"], ["结果", g.result, "r"]]
      .filter(([, t, k]) => t && (d !== "min" || k === "m"));
    const glance = rows.length
      ? `<div class="glance" data-act="detail" ${r()}>${rows.map(([l, t, k]) => `<p class="g-row g-${k}" lang="en"><span class="rh">${l}</span>${hi(t)}</p>`).join("")}</div>`
      : `<p class="tldr" lang="en" data-act="detail" ${r()}>${hi(c.tldr)}</p>`;
    const used = new Set(Object.values(c.roles || {}));
    const rest = rows.length && d !== "min" ? (c.sents || []).filter((_, k) => !used.has(k)).join(" ") : "";
    const kinds = (g.kinds || []).map((k) => `<span class="kind">${esc(k)}</span>`).join("");
    const why = whyHTML(c);
    const facts = factsHTML(c);
    return `
      <div class="card-body">
        <div class="folio" ${r()}><span class="no">No.${String(idx).padStart(4, "0")}</span><span>${esc(c.primary)}</span>
          <span class="grow"></span><span>${esc(c.published)}</span></div>
        ${g.name || kinds ? `<div class="kick" ${r()}>${g.name ? `<span class="name">${esc(g.name)}</span>` : ""}${kinds}</div>` : ""}
        <h2 lang="en" ${r()}>${esc(c.title)}</h2>
        ${why ? `<div class="why" ${r()}>${why}</div>` : ""}
        ${plate}
        ${glance}
        ${rest ? `<p class="rest" lang="en" data-act="detail"><span class="lbl">摘要其余</span>${hi(rest)}</p>` : ""}
        <div class="meta" ${r()}>
          ${d !== "min" ? `<div class="byline">${authors}${c.affiliations.length ? `<span class="affs"> · ${c.affiliations.slice(0, 2).map(esc).join(" · ")}</span>` : ""}</div>` : ""}
          ${facts ? `<div class="facts">${facts}</div>` : ""}
        </div>
      </div>
      <div class="actions">
        <button data-act="like" class="like ${c.liked ? "on" : ""}" aria-label="喜欢">${IC.like}<span>喜欢</span></button>
        <button data-act="save" class="save ${c.saved ? "on" : ""}" aria-label="收藏">${IC.save}<span>收藏</span></button>
        <button data-act="deep" class="deep ${c.academate ? "on" : ""}" aria-label="送去精读">${IC.deep}<span>${c.academate ? "去精读" : "送精读"}</span></button>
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

  // ---------------------------------------------------------------- fitCard layout
  const CLAMPS = [2, 3, 4, 5, 6, 8, 12, 40];
  let scrolling = false, scrollT = 0;
  const fitQueue = new Set();
  feedEl.addEventListener("scroll", () => {
    scrolling = true; clearTimeout(scrollT);
    scrollT = setTimeout(() => { scrolling = false; const q = [...fitQueue]; fitQueue.clear(); q.forEach(fitCard); }, 220);
  }, { passive: true });
  function fits(body) {
    const last = body.lastElementChild;
    return !last || last.offsetTop + last.offsetHeight <= body.offsetTop + body.clientHeight + 1;
  }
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
    const H = body.clientHeight;
    const plate = $(".plate", el), img = plate && $("img", plate);
    let fig = 0, figMin = 0;
    if (plate) {
      const W = plate.clientWidth;
      const natural = img && img.naturalWidth ? (W - 14) * img.naturalHeight / img.naturalWidth + 14 : H * 0.34;
      fig = Math.min(natural, H * 0.4);
      figMin = Math.min(natural, H * 0.24);
      plate.style.height = fig + "px";
      plate.classList.toggle("crop", natural > fig + 2);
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
      rest.style.display = "-webkit-box";
      let lines = 30; rest.style.webkitLineClamp = "30";
      while (lines >= 2 && !fits(body)) { lines -= 1; rest.style.webkitLineClamp = String(lines); }
      if (lines < 2) rest.style.display = "none";
    }
  }
  window.psFit = fitCard;
  const refitAll = () => $$(".card:not(.skeleton)", feedEl).forEach(fitCard);
  window.addEventListener("resize", () => { clearTimeout(refitAll._t); refitAll._t = setTimeout(refitAll, 120); });

  function appendCards(cards) {
    $$(".card.skeleton", feedEl).forEach((x) => x.remove());
    const frag = document.createDocumentFragment();
    for (const c of cards) {
      if (state.cards.some((x) => x.id === c.id)) continue;
      state.cards.push(c);
      c._no = ++state.serial;
      const el = document.createElement("article");
      el.className = "card"; el.dataset.id = c.id;
      el.innerHTML = cardHTML(c, c._no);
      frag.appendChild(el);
      io.observe(el);
    }
    ls.set("serial", state.serial);
    feedEl.appendChild(frag);
    requestAnimationFrame(refitAll);
    if (!state.offline) ls.set("cache", state.cards.slice(-40));
    const first = $(".card", feedEl);
    if (first && state.cards.length <= cards.length) first.classList.add("in");
  }

  function rerenderCards() {
    $$(".card:not(.skeleton)", feedEl).forEach((el) => {
      const c = state.cards.find((x) => x.id === el.dataset.id);
      if (c) el.innerHTML = cardHTML(c, c._no);
    });
    requestAnimationFrame(refitAll);
  }

  function showMsg(html) {
    const m = $("#feed-msg");
    if (!html) { m.classList.add("hidden"); return; }
    m.innerHTML = html; m.classList.remove("hidden");
  }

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
          : `<div class="big">这一期读完了</div><div class="small">在设置里放宽筛选或重置已看记录</div><button class="btn ghost" id="retry">再试一次</button>`);
        $("#retry")?.addEventListener("click", () => { showMsg(""); loadMore(); });
      } else {
        showMsg("");
        appendCards(r.cards);
      }
    } catch (e) {
      $$(".card.skeleton", feedEl).forEach((x) => x.remove());
      if (e.message !== "AUTH_REQUIRED") toast("加载失败：" + e.message);
    } finally { state.loading = false; }
  }

  const io = new IntersectionObserver((entries) => {
    for (const en of entries) {
      const id = en.target.dataset.id;
      if (en.isIntersecting && en.intersectionRatio > 0.6) {
        leaveCurrent();
        state.current = id; state.enterTs = Date.now();
        en.target.classList.add("in");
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
        try {
          await api("/api/event", { method: "POST", body: ev, timeout: 8000 });
          pending.shift();
          ls.set("pending", pending);
        } catch (e) {
          if (e && e.status === 401) break;
          break;
        }
      }
    } finally {
      flushingPending = false;
    }
  }
  window.addEventListener("online", () => { flushPending(); });

  // ---------------------------------------------------------------- Send to AcadeMate (explicit pre-warming)
  async function sendDeepRead(c, btn, cardEl, force = false, readd = false) {
    if (c.academate && c.academate.reader_url && !force && !readd) {
      openUrl(c.academate.reader_url);
      return;
    }
    toast(readd ? "正在重新同步 / 补入库至 AcadeMate…" : "正在送往 AcadeMate 并预热…", 2600);
    try {
      const r = await api(`/api/bridge/send/${encodeURIComponent(c.id)}`, {
        method: "POST",
        body: { version: c.version, force, readd },
        timeout: 30000,
      });
      c.academate = {
        academate_paper_id: r.paper_id,
        library_item_id: r.library_item_id,
        arxiv_version: r.arxiv_version,
        processing_stage: (r.reconcile && r.reconcile.stage) || "FETCHING",
        reader_url: r.reader_url,
        user_ann_count: 0,
        map_ready: false,
      };
      if (cardEl) { cardEl.innerHTML = cardHTML(c, c._no); requestAnimationFrame(() => fitCard(cardEl)); }
      toast(r.already_linked ? "已在 AcadeMate 中，已触发状态对账" : "已入库 AcadeMate，后台预热编译与翻译中");
    } catch (e) {
      if (e.status === 409 && e.message === "BUDGET_EXCEEDED") {
        if (confirm("今日自动预热配额已达上限，仍要强制导入并预热这篇论文吗？")) {
          return sendDeepRead(c, btn, cardEl, true, readd);
        }
      } else {
        toast("送精读失败：" + e.message);
      }
    }
  }

  // ---------------------------------------------------------------- card clicks & gestures
  let lastTap = { t: 0, x: 0, y: 0 };
  feedEl.addEventListener("click", (e) => {
    const el = e.target.closest(".card"); if (!el || el.classList.contains("skeleton")) return;
    const c = state.cards.find((x) => x.id === el.dataset.id);
    const link = e.target.closest("[data-u]");
    if (link) { openUrl(link.dataset.u); return; }
    const b = e.target.closest("[data-act]");
    const now = Date.now();
    const dbl = now - lastTap.t < 320 && Math.hypot(e.clientX - lastTap.x, e.clientY - lastTap.y) < 40;
    lastTap = { t: now, x: e.clientX, y: e.clientY };
    if (dbl && !(b && b.closest(".actions"))) {
      clearTimeout(feedEl._zoomT);
      if (!c.liked) act("like", c, $(".actions .like", el), el);
      return;
    }
    if (!b) return;
    if (b.dataset.act === "zoom" || (b.dataset.act === "detail" && !b.closest(".actions"))) {
      clearTimeout(feedEl._zoomT);
      const k = b.dataset.act;
      feedEl._zoomT = setTimeout(() => (k === "zoom" ? openViewer(c.fig) : openDetail(c)), 320);
      return;
    }
    act(b.dataset.act, c, b, el);
  });

  function act(kind, c, btn, cardEl) {
    if (kind === "like" || kind === "save") {
      const key = kind === "like" ? "liked" : "saved";
      c[key] = !c[key];
      btn?.classList.toggle("on", c[key]);
      sendEvent(c.id, c[key] ? kind : "un" + kind);
      toast(c[key] ? (kind === "like" ? "喜欢 · 会推荐更多类似的" : "已收进书房") : "已取消");
    } else if (kind === "deep") {
      sendDeepRead(c, btn, cardEl);
    } else if (kind === "hide") {
      c.hidden = true;
      sendEvent(c.id, "hide");
      toast("少推这类");
      const next = cardEl?.nextElementSibling;
      if (next) next.scrollIntoView({ behavior: reduceMotion ? "auto" : "smooth" });
    } else if (kind === "note") {
      openNote(c, btn);
    } else if (kind === "share") {
      share(c);
    } else if (kind === "detail") {
      openDetail(c);
    }
  }

  async function refreshFeed() {
    const btn = $("#btn-refresh"); btn.classList.add("spin");
    leaveCurrent();
    state.cards = []; io.disconnect(); feedEl.scrollTop = 0; feedEl.innerHTML = "";
    await loadMore();
    btn.classList.remove("spin");
  }
  $("#btn-refresh").addEventListener("click", refreshFeed);

  // ---------------------------------------------------------------- Inbox (SSE + Digest Drawer)
  function setInboxBadge(n) {
    const b = $("#inbox-badge");
    if (!n || n <= 0) { b.classList.add("hidden"); return; }
    b.textContent = n > 99 ? "99+" : String(n);
    b.classList.remove("hidden");
  }

  async function openInbox() {
    const data = await api("/api/digest/inbox?limit=40");
    setInboxBadge(data.unread);
    const rows = data.items.length
      ? data.items.map((it) => `
          <div class="inbox-item ${it.read_at ? "" : "unread"}" data-seq="${it.seq}">
            <div class="in-head"><span class="in-tier">[${esc(it.tier)}] ${esc(it.reason_kind)}</span><span>${esc((it.created_at || "").slice(0, 16).replace("T", " "))}</span></div>
            <div class="in-title">${esc(it.title)}</div>
            <div class="in-sum">${esc(it.public_summary)}</div>
            ${it.private_context ? `<div class="in-priv">${esc(it.private_context)}</div>` : ""}
            <div class="btn-row">
              ${it.action_url ? `<button class="btn small ghost" data-open="${esc(it.action_url)}" data-seq="${it.seq}">打开</button>` : ""}
              ${it.arxiv_id ? `<button class="btn small" data-send-aid="${esc(it.arxiv_id)}" data-seq="${it.seq}">送去精读</button>` : ""}
            </div>
          </div>`).join("")
      : `<div class="empty">收件箱暂无推送</div>`;
    openSheet(`
      <div class="kicker">Digest Inbox · 推送收件箱</div>
      <div class="btn-row" style="justify-content:space-between;align-items:center;margin-bottom:8px">
        <h3 style="margin:0">精选与提醒</h3>
        <button class="btn small ghost" id="in-read-all">全部已读</button>
      </div>
      <div>${rows}</div>`);
    $("#in-read-all")?.addEventListener("click", async () => {
      await api("/api/digest/read-all", { method: "POST" });
      setInboxBadge(0); closeSheet(); toast("已全部标为已读");
    });
    $$("#sheet-content [data-open]").forEach((b) => b.addEventListener("click", async () => {
      await api(`/api/digest/${b.dataset.seq}/read`, { method: "POST" }).catch(() => {});
      const u = b.dataset.open;
      closeSheet();
      if (u.startsWith("/p/")) { state.pin = u.slice(3); refreshFeed(); showView("feed"); }
      else openUrl(u);
    }));
    $$("#sheet-content [data-send-aid]").forEach((b) => b.addEventListener("click", async () => {
      await api(`/api/digest/${b.dataset.seq}/read`, { method: "POST" }).catch(() => {});
      try {
        await api(`/api/bridge/send/${encodeURIComponent(b.dataset.sendAid)}`, { method: "POST", body: {} });
        toast("已送往 AcadeMate 预热");
      } catch (e) { toast("失败：" + e.message); }
    }));
  }
  $("#btn-inbox").addEventListener("click", () => openInbox().catch((e) => toast(e.message)));

  let inboxES = null;
  let digestCursor = Number(ls.get("digest_cursor", 0)) || 0;
  function updateDigestCursor(seq) {
    const n = Number(seq) || 0;
    if (n > digestCursor) {
      digestCursor = n;
      ls.set("digest_cursor", digestCursor);
    }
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
          if (typeof d.unread === "number") setInboxBadge(d.unread);
        } catch {}
      });
      inboxES.onerror = () => {
        inboxES?.close(); inboxES = null;
        setTimeout(connectDigestSSE, 15000);
      };
    } catch {}
  }

  // ---------------------------------------------------------------- sheets & viewer
  function openSheet(html) { $("#sheet-content").innerHTML = html; $("#sheet").classList.remove("hidden"); }
  const closeSheet = () => $("#sheet").classList.add("hidden");
  $(".sheet-backdrop").addEventListener("click", closeSheet);

  function openDetail(c) {
    const roles = c.roles || {}, tag = {};
    for (const [k, v] of Object.entries(roles)) tag[v] = k[0];
    const sents = c.sents && c.sents.length ? c.sents : [c.abstract];
    const g = c.glance || {};
    openSheet(`
      <div class="kicker">${esc(c.primary)} · ${esc(c.published)}${c.venue ? " · " + esc(c.venue) : ""}${tierText(c) ? " · " + tierText(c) : ""}</div>
      <h3 lang="en">${esc(c.title)}</h3>
      ${c.fig ? `<figure class="sheet-fig" data-zoom="${esc(c.fig)}"><img alt="Key figure" src="${esc(c.fig)}" onerror="this.parentNode.remove()"></figure>` : ""}
      ${c.why && c.why.anchor_quote ? `<div class="status-box" style="margin-bottom:10px">精读溯源（《${esc(c.why.anchor_paper)}》）：${esc(c.why.anchor_quote)}</div>` : ""}
      ${Object.keys(roles).length ? `<div class="legend"><span class="lg-p">问题</span><span class="lg-m">方法</span><span class="lg-r">结果</span><em>原文摘要</em></div>` : ""}
      <p class="abs" lang="en">${sents.map((t, i) => `<span class="${tag[i] ? "s-" + tag[i] : ""}">${hi(t)}</span>`).join(" ")}</p>
      <p class="authors-all">${c.authors.map(esc).join(", ")}</p>
      <p class="meta-line">arXiv:${esc(c.id)} · ${esc(c.categories.join(" "))}</p>
      <div class="links">
        ${c.academate && c.academate.reader_url ? `<button class="primary" data-u="${esc(c.academate.reader_url)}">在 AcadeMate 打开</button><button id="sh-readd-deep">重新补入库</button>` : `<button class="primary" id="sh-send-deep">送去 AcadeMate 精读</button>`}
        <button data-u="${esc(c.pdf_url)}">PDF</button>
        <button data-u="${esc(c.html_url)}">HTML 全文</button>
        <button data-u="${esc(c.arxiv_url)}">arXiv</button>
      </div>`);
    $$("#sheet-content [data-u]").forEach((b) => b.addEventListener("click", () => openUrl(b.dataset.u)));
    $("#sheet-content .sheet-fig")?.addEventListener("click", (e) => openViewer(e.currentTarget.dataset.zoom));
    $("#sh-send-deep")?.addEventListener("click", () => { closeSheet(); sendDeepRead(c, null, null, false, false); });
    $("#sh-readd-deep")?.addEventListener("click", () => { closeSheet(); sendDeepRead(c, null, null, false, true); });
  }

  function openNote(c, btn) {
    openSheet(`<div class="kicker">Marginalia · 笔记</div><h3>${esc(c.title)}</h3>
      <textarea id="note-text" rows="5" placeholder="写点想法，会同步影响品味模型">${esc(c.note)}</textarea>
      <div class="btn-row" style="margin-top:12px"><button class="btn" id="note-save">保存</button><button class="btn ghost" id="note-cancel">取消</button></div>`);
    $("#note-cancel").onclick = closeSheet;
    $("#note-save").onclick = () => {
      c.note = $("#note-text").value.trim();
      sendEvent(c.id, "comment", { text: c.note });
      btn?.classList.toggle("on", !!c.note);
      closeSheet(); toast("笔记已保存");
    };
  }

  const viewer = $("#viewer");
  function openViewer(src) { if (!src) return; $("img", viewer).src = src; viewer.classList.remove("hidden", "zoom"); }
  viewer.addEventListener("click", (e) => { if (e.target.tagName === "IMG") viewer.classList.toggle("zoom"); else viewer.classList.add("hidden"); });

  async function share(c) {
    try {
      if (navigator.share) return await navigator.share({ title: c.title, url: c.arxiv_url });
      await navigator.clipboard.writeText(`${c.title}\n${c.arxiv_url}`); toast("链接已复制");
    } catch {}
  }
  const openUrl = (u) => window.open(u, "_blank", "noopener");

  // ---------------------------------------------------------------- library
  let libKind = "like";
  async function loadLibrary() {
    const list = $("#lib-list"); list.innerHTML = '<div class="empty">翻书中…</div>';
    try {
      const r = await api(`/api/library?kind=${libKind}`);
      if (!r.cards.length) { list.innerHTML = `<div class="empty">暂无记录</div>`; return; }
      list.innerHTML = r.cards.map((c, i) => `
        <div class="lib-item" data-i="${i}">
          <div class="t"><span class="marks">${c.liked ? "♥" : ""}${c.saved ? "❘" : ""}</span>${esc(c.title)}</div>
          <div class="s">${esc(c.first_author)}${c.n_authors > 1 ? " et al." : ""} · ${esc(c.published)} · ${esc(c.id)} ${c.academate ? `· AcadeMate:${esc(c.academate.processing_stage || "已入库")}` : ""}</div>
          ${c.note ? `<div class="n">${esc(c.note)}</div>` : ""}
        </div>`).join("");
      $$(".lib-item", list).forEach((el) => el.addEventListener("click", () => openDetail(r.cards[+el.dataset.i])));
    } catch (e) { list.innerHTML = `<div class="empty">加载失败：${esc(e.message)}</div>`; }
  }
  $("#lib-tabs").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    libKind = b.dataset.k;
    $$("#lib-tabs button").forEach((x) => x.classList.toggle("on", x === b));
    loadLibrary();
  });
  $("#exp-go").addEventListener("click", async () => {
    const kind = $("#exp-kind").value, fmt = $("#exp-fmt").value;
    const r = await api(`/api/export?kind=${kind}&fmt=${fmt}`, { raw: true });
    const text = await r.text();
    const ext = { bibtex: "bib", md: "md", csv: "csv", json: "json" }[fmt];
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([text], { type: "text/plain;charset=utf-8" }));
    a.download = `paperloom-${kind}-${today()}.${ext}`; a.click();
  });

  // ---------------------------------------------------------------- settings (Bridge, Push, Profile, Library)
  let cats = [];
  function renderBridgeStatus(b) {
    const el = $("#s-bridge-status");
    const st = b.reauth_required ? "需重新绑定" : b.bound ? "已绑定" : "未绑定";
    const bud = b.prewarm_budget || { used: 0, limit: 5 };
    el.innerHTML = `状态：<b>${st}</b> · 已关联精读 ${b.linked_papers || 0} 篇 · 批注锚点 ${b.synced_anchors || 0} 条<br>`
      + `今日预热配额：${bud.used} / ${bud.limit}`
      + (b.family_expires_at ? ` · 会话到期 ${esc(b.family_expires_at.slice(0, 10))}` : "");
    $("#b-api").value = b.api_origin || "";
    $("#b-web").value = b.web_origin || "";
    $("#b-pre-trans").checked = b.auto_prewarm_translation !== false;
    $("#b-pre-map").checked = b.auto_prewarm_visual_map !== false;
    $("#b-cap").value = b.max_prewarm_per_day ?? 5;
  }

  function renderPwaHint() {
    const isIOS = /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
    const standalone = window.matchMedia("(display-mode: standalone)").matches || window.navigator.standalone === true;
    const secure = window.isSecureContext;
    const el = $("#n-pwa-hint");
    if (!secure) {
      el.textContent = "当前非可信 HTTPS 环境：Web Push 需通过受信任 HTTPS（如 Tailscale HTTPS / ACME）启用，但站内收件箱与 Bark 可直接使用。";
    } else if (isIOS && !standalone) {
      el.textContent = "iOS 提示：请先在 Safari 点击底部「分享 → 添加到主屏幕」，从桌面图标打开后即可开启原生 Web Push 弹窗。";
    } else {
      el.textContent = "当前浏览器支持 Web Push（载荷端到端加密，默认仅含公开摘要）。";
    }
  }

  async function loadEndpoints() {
    const data = await api("/api/notify/endpoints");
    const box = $("#n-endpoints");
    box.innerHTML = data.items.length
      ? data.items.map((ep) => `
          <div class="ep-row">
            <div><b>${esc(ep.label)}</b> <small>${esc(ep.channel)} · ${esc(ep.tiers.join(","))}</small></div>
            <button class="btn small ghost" data-del-ep="${esc(ep.endpoint_id)}">删除</button>
          </div>`).join("")
      : `<div class="meta-line">尚未配置外部推送端点（站内 SSE 收件箱默认已启用）。</div>`;
    $$("[data-del-ep]", box).forEach((b) => b.addEventListener("click", async () => {
      await api(`/api/notify/endpoints/${encodeURIComponent(b.dataset.delEp)}`, { method: "DELETE" });
      toast("已删除端点"); loadEndpoints();
    }));
  }

  function renderJudgeConfig(j) {
    if (!j) return;
    $("#j-enabled").checked = !!j.enabled;
    $("#j-base").value = j.api_base || "";
    $("#j-model").value = j.model || "";
    $("#j-key").value = "";
    $("#j-key").placeholder = j.has_api_key ? "已配置 Key（留空不修改）" : "API Key（本地可留空）";
    $("#j-cap").value = j.max_daily_calls ?? 30;
    $("#j-cands").value = j.max_candidates ?? 25;
    $("#j-local-hosts").value = (j.trusted_local_hosts || []).join(", ");
    $("#j-allow-priv").checked = !!j.allow_private_notes_to_remote_llm;
    $("#j-manifesto").value = j.manifesto || "";
  }

  async function loadSettings() {
    renderPwaHint();
    try {
      const [p, s, jcfg] = await Promise.all([api("/api/profile"), api("/api/status"), api("/api/taste/judge")]);
      $("#s-topic").value = p.topic || "";
      $("#s-keywords").value = p.keywords || "";
      $("#s-neg-keywords").value = p.negative_keywords || "";
      renderPrefs($("#prefs"), p.prefs);
      renderJudgeConfig(jcfg);
      cats = s.categories.slice(); renderCats();
      $("#s-window").value = String(s.window_days);
      const j = s.job || {};
      $("#s-status").innerHTML = `论文 ${s.papers.toLocaleString()} 篇 · 索引 ${s.indexed.toLocaleString()}（${esc(s.embed_generation?.gen_id || "")}）<br>`
        + `最新 ${esc((s.newest || "—").slice(0, 10))} · 上次同步 ${esc(j.last_sync || "—")} · 每日精选 ${esc(s.digest_time)}`;
      if (s.bridge) renderBridgeStatus(s.bridge);
      $("#s-logout").classList.toggle("hidden", state.authMode !== "authenticated");
      await loadEndpoints();
    } catch (e) { if (e.message !== "AUTH_REQUIRED") $("#s-status").textContent = "加载失败：" + e.message; }
  }

  function renderCats() { $("#s-cats").innerHTML = cats.map((c, i) => `<span class="chip">${esc(c)}<button data-i="${i}">×</button></span>`).join(""); }
  $("#s-cats").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) { cats.splice(+b.dataset.i, 1); renderCats(); } });
  $("#s-cat-add").addEventListener("keydown", (e) => { if (e.key !== "Enter") return; const v = e.target.value.trim(); if (v && !cats.includes(v)) cats.push(v); e.target.value = ""; renderCats(); });

  $("#s-save-profile").addEventListener("click", async () => {
    await api("/api/profile", { method: "PUT", body: { topic: $("#s-topic").value, keywords: $("#s-keywords").value, negative_keywords: $("#s-neg-keywords").value, prefs: readPrefs($("#prefs")) } });
    toast("已更新品味画像"); refreshFeed(); showView("feed");
  });

  $("#seed-go").addEventListener("click", async () => {
    const text = $("#seed-text").value.trim();
    if (!text) { toast("请先粘贴至少一个 arXiv ID、链接或 BibTeX"); return; }
    const btn = $("#seed-go");
    const out = $("#seed-out");
    btn.disabled = true;
    toast("正在从 arXiv 拉取并计算向量…", 3000);
    try {
      const r = await api("/api/taste/seed-papers", {
        method: "POST",
        body: { text, mark: $("#seed-mark").value },
        timeout: 120000,
      });
      out.innerHTML = `识别 <b>${r.requested}</b> 篇 · 成功入库/命中 <b>${r.found_ids.length}</b> 篇（新拉取 ${r.newly_fetched}，新编码 ${r.embedded}）`
        + (r.missing_ids.length ? `<br>未在 arXiv 找到：${esc(r.missing_ids.join(", "))}` : "");
      out.classList.remove("hidden");
      if (r.found_ids.length) {
        $("#seed-text").value = "";
        toast(`已导入 ${r.found_ids.length} 篇种子论文并更新品味`);
        loadSettings();
      } else {
        toast("未能从 arXiv 获取对应论文");
      }
    } catch (e) {
      toast("导入失败：" + e.message);
    } finally {
      btn.disabled = false;
    }
  });

  $("#j-save").addEventListener("click", async () => {
    const hosts = $("#j-local-hosts").value.split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean);
    const body = {
      enabled: $("#j-enabled").checked,
      api_base: $("#j-base").value.trim(),
      model: $("#j-model").value.trim(),
      max_daily_calls: +$("#j-cap").value,
      max_candidates: +$("#j-cands").value,
      trusted_local_hosts: hosts,
      allow_private_notes_to_remote_llm: $("#j-allow-priv").checked,
      manifesto: $("#j-manifesto").value,
    };
    const key = $("#j-key").value.trim();
    if (key) body.api_key = key;
    try {
      const res = await api("/api/taste/judge", { method: "PUT", body });
      renderJudgeConfig(res);
      toast("LLM Judge 配置已保存");
    } catch (e) {
      toast("保存失败：" + e.message);
    }
  });

  $("#b-bind").addEventListener("click", async () => {
    const password = $("#b-pass").value;
    if (!password) { toast("请输入 AcadeMate 密码"); return; }
    try {
      const b = await api("/api/bridge/bind", { method: "POST", body: { username: $("#b-user").value.trim() || null, password, api_origin: $("#b-api").value.trim(), web_origin: $("#b-web").value.trim() } });
      $("#b-pass").value = ""; renderBridgeStatus(b); toast("已绑定 AcadeMate");
    } catch (e) {
      if (e.status === 409 && e.message === "REBIND_CONFIRMATION_REQUIRED") {
        if (confirm("切换到不同 AcadeMate 账号会清空旧账号的同步批注与映射，确认继续吗？")) {
          const b = await api("/api/bridge/bind", { method: "POST", body: { username: $("#b-user").value.trim() || null, password, api_origin: $("#b-api").value.trim(), web_origin: $("#b-web").value.trim(), force_rebind: true } });
          $("#b-pass").value = ""; renderBridgeStatus(b); toast("已重新绑定");
        }
      } else toast("绑定失败：" + e.message);
    }
  });
  $("#b-unbind").addEventListener("click", async () => {
    const clear = confirm("是否同时清空本地缓存的 AcadeMate 批注锚点与映射？");
    renderBridgeStatus(await api(`/api/bridge/unbind?clear_data=${clear}`, { method: "POST" }));
    toast("已解绑");
  });
  $("#b-sync").addEventListener("click", async () => {
    try { await api("/api/bridge/sync?check_versions=true", { method: "POST" }); toast("已完成反向同步与版本检查"); loadSettings(); }
    catch (e) { toast("同步失败：" + e.message); }
  });
  $("#b-save-cfg").addEventListener("click", async () => {
    const b = await api("/api/bridge/config", { method: "PUT", body: {
      api_origin: $("#b-api").value.trim(), web_origin: $("#b-web").value.trim(),
      auto_prewarm_translation: $("#b-pre-trans").checked, auto_prewarm_visual_map: $("#b-pre-map").checked,
      max_prewarm_per_day: +$("#b-cap").value,
    } });
    renderBridgeStatus(b); toast("预热策略已保存");
  });

  function urlBase64ToUint8Array(base64String) {
    const pad = "=".repeat((4 - (base64String.length % 4)) % 4);
    const raw = atob((base64String + pad).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from([...raw].map((ch) => ch.charCodeAt(0)));
  }

  $("#n-webpush").addEventListener("click", async () => {
    if (!("serviceWorker" in navigator) || !("PushManager" in window)) { toast("当前浏览器不支持 Web Push（iOS 请先添加到主屏幕）"); return; }
    try {
      const perm = await Notification.requestPermission();
      if (perm !== "granted") { toast("未授予通知权限"); return; }
      const reg = await navigator.serviceWorker.register("/sw.js");
      await navigator.serviceWorker.ready;
      const { public_key } = await api("/api/notify/vapid");
      const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: urlBase64ToUint8Array(public_key) });
      await api("/api/notify/endpoints", { method: "POST", body: { channel: "webpush", label: navigator.platform || "Safari PWA", config: { subscription: sub.toJSON() }, tiers: ["S", "A", "SYSTEM"] } });
      toast("当前设备 Web Push 已开启"); loadEndpoints();
    } catch (e) { toast("开启失败：" + e.message); }
  });

  $("#n-add-bark").addEventListener("click", async () => {
    const server_url = $("#n-bark-url").value.trim(), device_key = $("#n-bark-key").value.trim();
    if (!server_url || !device_key) { toast("请填写 Bark 地址与 Device Key"); return; }
    await api("/api/notify/endpoints", { method: "POST", body: { channel: "bark", label: "Bark", config: { server_url, device_key }, tiers: ["S", "A", "SYSTEM"] } });
    $("#n-bark-key").value = ""; toast("Bark 端点已添加"); loadEndpoints();
  });
  $("#n-test").addEventListener("click", async () => { await api("/api/notify/test", { method: "POST" }); toast("已派发测试通知"); });
  $("#n-run-digest").addEventListener("click", async () => { const r = await api("/api/digest/run-now", { method: "POST" }); toast(`已入队 S:${r.s_enqueued.length} / A:${r.a_enqueued.length}`); });
  $("#n-gen-rss").addEventListener("click", async () => {
    const t = await api("/api/auth/tokens", { method: "POST", body: { label: "Atom RSS", scope: "feed:read" } });
    const out = $("#n-rss-out");
    out.textContent = `${location.origin}/api/digest/feed.atom?token=${t.token}`;
    out.classList.remove("hidden");
    toast("已生成只读 RSS 链接（仅显示一次）");
  });

  $("#s-save-lib").addEventListener("click", async () => {
    const body = { categories: cats, window_days: +$("#s-window").value };
    const key = $("#s-s2key").value.trim(); if (key) body.s2_api_key = key;
    const oak = $("#s-oakey").value.trim(); if (oak) body.openalex_api_key = oak;
    await api("/api/config", { method: "PUT", body }); $("#s-s2key").value = ""; $("#s-oakey").value = "";
    toast("已保存，后台开始同步"); loadSettings();
  });
  $("#s-sync").addEventListener("click", async () => { const r = await api("/api/sync", { method: "POST" }); toast(r.started ? "已开始同步" : "已经在同步了"); });
  $("#s-reset-seen").addEventListener("click", async () => { await api("/api/reset_seen", { method: "POST" }); toast("已重置"); refreshFeed(); });
  $("#s-logout").addEventListener("click", async () => {
    await api("/api/auth/logout", { method: "POST" });
    pending.length = 0; ls.set("pending", []); ls.set("digest_cursor", 0);
    location.reload();
  });
  $("#s-density").addEventListener("click", (e) => { const b = e.target.closest("button"); if (!b) return; reading.density = b.dataset.v; ls.set("density", reading.density); applyReading(); rerenderCards(); });
  $("#s-theme").addEventListener("click", (e) => { const b = e.target.closest("button"); if (!b) return; reading.theme = b.dataset.v; ls.set("theme", reading.theme); applyReading(); });
  $("#s-font").addEventListener("input", (e) => { reading.font = +e.target.value; ls.set("font", reading.font); applyReading(); requestAnimationFrame(refitAll); });

  function showView(v) {
    $$(".view").forEach((x) => x.classList.toggle("active", x.id === "view-" + v));
    $$(".tabbar button").forEach((b) => b.classList.toggle("on", b.dataset.view === v));
    if (v !== "feed") leaveCurrent(); else requestAnimationFrame(refitAll);
    if (v === "library") loadLibrary();
    if (v === "settings") loadSettings();
  }
  $(".tabbar").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) showView(b.dataset.view); });

  // ---------------------------------------------------------------- login + boot
  $("#l-go").addEventListener("click", async () => {
    try {
      await api("/api/auth/login", { method: "POST", body: { password: $("#l-pass").value } });
      $("#l-pass").value = "";
      $("#login-overlay").classList.add("hidden");
      await startAuthed();
    } catch { toast("密码错误"); }
  });

  const EXAMPLES = ["bimanual manipulation, diffusion policy", "vision-language-action models", "LLM reasoning with reinforcement learning", "long-context KV cache efficiency"];
  async function startAuthed() {
    await flushPending();
    const profile = await api("/api/profile", { timeout: 10000 });
    api("/api/digest/inbox?limit=1").then((d) => {
      setInboxBadge(d.unread);
      if (d.latest_seq) updateDigestCursor(d.latest_seq);
    }).catch(() => {});
    connectDigestSSE();
    if (profile && !profile.topic) {
      renderPrefs($("#o-prefs"), profile.prefs);
      $("#ob-examples").innerHTML = EXAMPLES.map((x) => `<button>${esc(x)}</button>`).join("");
      $("#ob-examples").onclick = (e) => {
        const b = e.target.closest("button"); if (!b) return;
        const t = $("#o-topic"); t.value = t.value.trim() ? t.value.trim() + "\n" + b.textContent : b.textContent;
      };
      $("#onboard").classList.remove("hidden");
      $("#o-go").onclick = async () => {
        const topic = $("#o-topic").value.trim();
        if (!topic) { toast("先写至少一个研究方向"); return; }
        await api("/api/profile", { method: "PUT", body: { topic, keywords: $("#o-keywords").value, prefs: readPrefs($("#o-prefs")) } });
        $("#onboard").classList.add("hidden");
        loadMore();
      };
      return;
    }
    loadMore();
  }

  async function boot() {
    applyReading();
    renderCount(false);
    state.pin = new URLSearchParams(location.search).get("p");
    try {
      const auth = await api("/api/auth/status", { timeout: 10000 });
      state.authMode = auth.mode;
      if (!auth.authenticated) { $("#login-overlay").classList.remove("hidden"); return; }
      await startAuthed();
    } catch (e) {
      toast("初始化失败：" + e.message);
    }
  }
  boot();
})();
