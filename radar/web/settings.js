/* PaperLoom Unified 4-Tab Settings Control Center (/settings#taste|#push|#engine|#system).
 * Consolidates Taste & arXiv sources, Push & Briefing schedule + delivery health,
 * Unified AI & Reading Engine (bootstrap, LLM credentials, translation, paper-map questions, libraries),
 * and Appearance & Security into one cohesive settings console. */
(() => {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];

  const PREFS = [
    ["recency", "时间 · RECENCY", [["newest", "只看最新"], ["fresh", "偏新"], ["any", "不在乎新旧"]]],
    ["fit", "主题贴合 · FIT", [["strict", "严格"], ["balanced", "适中"], ["broad", "发散"]]],
    ["quality", "论文成色 · QUALITY", [["all", "都看"], ["accepted", "优先中稿"], ["cited", "优先高引"], ["classic", "经典回顾"]]],
    ["novelty", "新鲜感 · NOVELTY", [["stable", "稳定"], ["balanced", "适中"], ["surprise", "多点惊喜"]]],
  ];

  const DELIV_LABEL = {
    accepted_by_provider: { text: "已送达", cls: "ready" },
    suppressed_dnd: { text: "勿扰暂缓", cls: "busy" },
    pending: { text: "待投递", cls: "" },
    sending: { text: "发送中", cls: "busy" },
    failed: { text: "失败", cls: "tier-s" },
  };

  const PROVIDER_LABELS = {
    openai_compatible: "OpenAI 兼容网关（推荐，支持中转 / 本地网关）",
    openai: "OpenAI 官方 / 兼容接口",
    deepseek: "DeepSeek",
    glm: "智谱 GLM",
  };

  function normalizeProvider(provider, supported) {
    const raw = String(provider || "").trim().toLowerCase();
    const mapped = (raw === "custom" || raw === "openrouter") ? "openai_compatible" : raw;
    if (supported.includes(mapped)) return mapped;
    return supported[0] || "openai_compatible";
  }

  function urlBase64ToUint8Array(base64String) {
    const pad = "=".repeat((4 - (base64String.length % 4)) % 4);
    const raw = atob((base64String + pad).replace(/-/g, "+").replace(/_/g, "/"));
    return Uint8Array.from([...raw].map((ch) => ch.charCodeAt(0)));
  }

  window.createPaperLoomSettings = function createPaperLoomSettings(ctx) {
    const { api, toast, esc, reading, applyReading, rerenderCards, refitAll, refreshFeed, navigate, refreshHomePulse, getAuthMode } = ctx;
    const root = $("#settings-root");

    const st = {
      tab: "taste", // taste | push | engine | system
      profile: null,
      status: null,
      endpoints: [],
      deliveries: [],
      overview: null,
      tokens: [],
      cats: [],
    };

    function renderPrefsHTML(prefs) {
      return PREFS.map(([k, name, opts]) => `
        <div class="pref"><span class="name">${name}</span>
          <div class="seg" data-pref="${k}">${opts.map(([v, l]) => `<button data-v="${v}" class="${(prefs || {})[k] === v ? "on" : ""}">${l}</button>`).join("")}</div>
        </div>`).join("");
    }
    function bindPrefs(host) {
      $$(".seg[data-pref]", host).forEach((seg) => seg.addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        $$("button", seg).forEach((x) => x.classList.toggle("on", x === b));
      }));
    }
    function readPrefs(host) {
      return Object.fromEntries($$(".seg[data-pref]", host).map((s) => [s.dataset.pref, ($("button.on", s) || {}).dataset?.v]));
    }

    async function load(initialTab) {
      if (initialTab && ["taste", "push", "engine", "system"].includes(initialTab)) st.tab = initialTab;
      root.innerHTML = `<div class="empty">正在载入设置中心…</div>`;
      try {
        const [profile, status, epRes, delivRes, overview, tokRes] = await Promise.all([
          api("/api/profile"),
          api("/api/status"),
          api("/api/notify/endpoints"),
          api("/api/notify/deliveries?limit=20").catch(() => ({ items: [] })),
          api("/api/engine/overview").catch(() => null),
          api("/api/auth/tokens").catch(() => ({ items: [] })),
        ]);
        st.profile = profile;
        st.status = status;
        st.cats = (status.categories || []).slice();
        st.endpoints = epRes.items || [];
        st.deliveries = delivRes.items || [];
        st.overview = overview;
        st.tokens = tokRes.items || [];
        render();
      } catch (e) {
        if (e.message !== "AUTH_REQUIRED") root.innerHTML = `<div class="empty">加载设置失败：${esc(e.message)}</div>`;
      }
    }

    function switchTab(tab) {
      st.tab = tab;
      if (location.pathname === "/settings") {
        history.replaceState(null, "", `/settings#${tab}`);
      }
      render();
    }

    function render() {
      root.innerHTML = `
        <header class="settings-head">
          <div class="kicker">Settings · 统一控制中心</div>
          <h1>设置</h1>
        </header>
        <div class="settings-layout">
          <nav class="settings-nav" id="s-nav" aria-label="设置分类">
            <button data-stab="taste" class="${st.tab === "taste" ? "on" : ""}">品味与发现源</button>
            <button data-stab="push" class="${st.tab === "push" ? "on" : ""}">推送与每日简报</button>
            <button data-stab="engine" class="${st.tab === "engine" ? "on" : ""}">AI 与精读引擎</button>
            <button data-stab="system" class="${st.tab === "system" ? "on" : ""}">外观、令牌与安全</button>
          </nav>
          <div class="settings-pane" id="s-pane"></div>
        </div>`;

      $("#s-nav", root).addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        switchTab(b.dataset.stab);
      });

      const pane = $("#s-pane", root);
      if (st.tab === "taste") renderTasteTab(pane);
      else if (st.tab === "push") renderPushTab(pane);
      else if (st.tab === "engine") renderEngineTab(pane);
      else renderSystemTab(pane);
    }

    // ---------------------------------------------------------------- TAB 1: TASTE & SOURCES
    function renderTasteTab(pane) {
      const p = st.profile || {};
      const s = st.status || {};
      const j = s.job || {};
      const wmEntries = Object.entries(s.oai_watermarks || {}).sort(([a], [b]) => a.localeCompare(b));
      const backendLabel = s.arxiv_backend === "oai-pmh" ? "arXiv OAI-PMH 2.0 增量同步" : (s.arxiv_backend || "arXiv");
      const syncRunNote = j.running ? ` · 正在同步（${esc(j.stage || "进行中")}）` : "";
      const wmLine = wmEntries.length
        ? `<br>类目水位：${wmEntries.map(([cat, dt]) => `${esc(cat)} ${esc(dt)}`).join(" · ")}`
        : "";
      const syncErrBox = j.last_error
        ? `<div class="status-box warm"><b>上次同步异常：</b>${esc(j.last_error)}</div>`
        : "";
      pane.innerHTML = `
        <section class="s-card">
          <h2>我的研究课题与品味</h2>
          <label for="s-topic">支持按行填写多个独立研究子方向（每行一个宏观兴趣槽，英文最佳）</label>
          <textarea id="s-topic" rows="4" placeholder="bimanual robot manipulation with diffusion policies&#10;LLM reasoning and test-time compute scaling">${esc(p.topic || "")}</textarea>
          <div class="s-grid-2">
            <div><label for="s-keywords">正向关键词（逗号分隔）</label><input id="s-keywords" value="${esc(p.keywords || "")}" placeholder="diffusion policy, VLA, KV cache"></div>
            <div><label for="s-neg-keywords">负向屏蔽词（命中将降权）</label><input id="s-neg-keywords" value="${esc(p.negative_keywords || "")}" placeholder="survey, medical imaging"></div>
          </div>
          <div id="s-prefs" class="prefs">${renderPrefsHTML(p.prefs)}</div>
          <div class="btn-row"><button id="s-save-profile" class="btn small accent">保存品味并刷新发现流</button></div>
        </section>

        <section class="s-card">
          <h2>批量导入种子论文（初始化品味）</h2>
          <label for="seed-text">粘贴 arXiv ID、arXiv 链接或 BibTeX（单次最多 100 篇），将自动拉取元数据、算向量并豁免清理。</label>
          <textarea id="seed-text" rows="3" placeholder="2303.04137&#10;https://arxiv.org/abs/2402.03300&#10;@misc{..., eprint={2405.12345}}"></textarea>
          <div class="row">
            <span>标记方式</span>
            <select id="seed-mark">
              <option value="both">喜欢 + 收藏（强正向种子）</option>
              <option value="save">仅收藏</option>
              <option value="like">仅喜欢</option>
              <option value="none">仅入库不标记</option>
            </select>
            <button id="seed-go" class="btn small">一键导入并校准</button>
          </div>
          <div id="seed-out" class="status-box hidden"></div>
        </section>

        <section class="s-card">
          <h2>arXiv 论文库与抓取源</h2>
          <div class="status-box">论文 ${(s.papers || 0).toLocaleString()} 篇 · 向量索引 ${(s.indexed || 0).toLocaleString()}（${esc(s.embed_generation?.gen_id || "")}）<br>数据源：${esc(backendLabel)} · 最新 ${esc((s.newest || "—").slice(0, 10))} · 上次同步 ${esc(j.last_sync || "—")}${syncRunNote}${wmLine}</div>
          ${syncErrBox}
          <label for="s-cat-add">arXiv 类目（点 × 删除，回车添加，如 cs.RO / cs.CL）</label>
          <div id="s-cats" class="chips"></div>
          <input id="s-cat-add" placeholder="添加类目后回车" enterkeyhint="done">
          <div class="row">
            <span>保留窗口</span>
            <select id="s-window">${[30, 60, 90, 180, 365].map((d) => `<option value="${d}" ${Number(s.window_days) === d ? "selected" : ""}>${d}</option>`).join("")}</select>
            <span>天</span>
          </div>
          <div class="s-grid-2">
            <div><label for="s-oakey">OpenAlex API Key（留空不改）</label><input id="s-oakey" type="password" placeholder="${s.has_openalex_key ? "已配置（留空保留）" : "免费申请以提升元数据速度"}"></div>
            <div><label for="s-s2key">Semantic Scholar Key（留空不改）</label><input id="s-s2key" type="password" placeholder="${s.has_s2_key ? "已配置（留空保留）" : "配置后可获取 TL;DR"}"></div>
          </div>
          <div class="btn-row">
            <button id="s-save-lib" class="btn small">保存源配置</button>
            <button id="s-sync" class="btn small subtle">立即抓取同步</button>
            <button id="s-reset-seen" class="btn small subtle">重置已看记录</button>
          </div>
        </section>`;

      bindPrefs($("#s-prefs", pane));
      const drawCats = () => {
        $("#s-cats", pane).innerHTML = st.cats.map((c, i) => `<span class="chip">${esc(c)}<button data-ci="${i}">×</button></span>`).join("");
      };
      drawCats();
      $("#s-cats", pane).addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        st.cats.splice(+b.dataset.ci, 1); drawCats();
      });
      $("#s-cat-add", pane).addEventListener("keydown", (e) => {
        if (e.key !== "Enter") return;
        const v = e.target.value.trim(); if (v && !st.cats.includes(v)) st.cats.push(v);
        e.target.value = ""; drawCats();
      });
      $("#s-save-profile", pane).addEventListener("click", async () => {
        await api("/api/profile", {
          method: "PUT",
          body: { topic: $("#s-topic", pane).value, keywords: $("#s-keywords", pane).value, negative_keywords: $("#s-neg-keywords", pane).value, prefs: readPrefs($("#s-prefs", pane)) },
        });
        toast("已更新品味画像"); refreshFeed(); navigate("/");
      });
      $("#seed-go", pane).addEventListener("click", async (e) => {
        const text = $("#seed-text", pane).value.trim();
        if (!text) { toast("请先粘贴 arXiv ID、链接或 BibTeX"); return; }
        const btn = e.currentTarget, out = $("#seed-out", pane);
        btn.disabled = true; toast("正在拉取论文并计算向量…", 3000);
        try {
          const r = await api("/api/taste/seed-papers", { method: "POST", body: { text, mark: $("#seed-mark", pane).value }, timeout: 120000 });
          out.innerHTML = `识别 <b>${r.requested}</b> 篇 · 成功入库 <b>${r.found_ids.length}</b> 篇（新拉取 ${r.newly_fetched}，新编码 ${r.embedded}）`
            + (r.missing_ids.length ? `<br>未找到：${esc(r.missing_ids.join(", "))}` : "");
          out.classList.remove("hidden");
          if (r.found_ids.length) { $("#seed-text", pane).value = ""; toast(`已导入 ${r.found_ids.length} 篇种子论文`); }
        } catch (err) { toast("导入失败：" + err.message); }
        finally { btn.disabled = false; }
      });
      $("#s-save-lib", pane).addEventListener("click", async () => {
        const body = { categories: st.cats, window_days: +$("#s-window", pane).value };
        const oak = $("#s-oakey", pane).value.trim(); if (oak) body.openalex_api_key = oak;
        const s2 = $("#s-s2key", pane).value.trim(); if (s2) body.s2_api_key = s2;
        await api("/api/config", { method: "PUT", body });
        toast("论文库配置已保存"); load("taste");
      });
      $("#s-sync", pane).addEventListener("click", async () => {
        const r = await api("/api/sync", { method: "POST" });
        toast(r.started ? "已启动后台同步（OAI-PMH 2.0）" : "同步任务已在运行中");
        setTimeout(() => { if (st.tab === "taste") load("taste"); }, 1200);
      });
      $("#s-reset-seen", pane).addEventListener("click", async () => {
        await api("/api/reset_seen", { method: "POST" });
        toast("已重置已看记录"); refreshFeed();
      });
    }

    // ---------------------------------------------------------------- TAB 2: PUSH & DAILY BRIEFING
    function renderPushTab(pane) {
      const s = st.status || {};
      const isIOS = /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
      const standalone = window.matchMedia("(display-mode: standalone)").matches || window.navigator.standalone === true;
      const pwaHint = !window.isSecureContext
        ? "当前非 HTTPS 环境：Web Push 需通过受信任 HTTPS（如 Caddy/Tailscale）启用，但站内精选简报、Bark 与 RSS 可立即可用。"
        : (isIOS && !standalone)
          ? "iOS 提示：请先在 Safari 点击「分享 → 添加到主屏幕」，从主屏幕图标打开后即可开启原生 Web Push。"
          : "当前环境已支持端到端加密 Web Push（全通道外发仅含公开摘要，私人批注绝不外泄）。";

      pane.innerHTML = `
        <section class="s-card">
          <h2>简报排期与勿扰时段</h2>
          <div class="s-grid-2">
            <div><label for="p-digest-time">每日精选刊发时间 (HH:MM)</label><input id="p-digest-time" value="${esc(s.digest_time || "12:45")}" placeholder="12:45"></div>
            <div><label>勿扰静默窗口（仅站内保留，免打扰推送）</label>
              <div class="btn-row"><input id="p-dnd-start" value="23:00" style="flex:1" placeholder="23:00"><span>至</span><input id="p-dnd-end" value="07:30" style="flex:1" placeholder="07:30"></div>
            </div>
          </div>
          <div class="btn-row">
            <button id="p-save-sched" class="btn small">保存排期</button>
            <button id="p-run-digest" class="btn small accent">立即生成精选</button>
            <button id="p-test" class="btn small subtle">发送测试通知</button>
            <button id="p-go-brief" class="btn small subtle">打开精选简报 →</button>
          </div>
        </section>

        <section class="s-card">
          <h2>iOS / macOS 与多通道推送</h2>
          <div class="status-box">${esc(pwaHint)}</div>
          <div class="btn-row">
            <button id="n-webpush" class="btn small accent">开启当前设备 Web Push</button>
            <button id="n-gen-rss" class="btn small subtle">生成私有 Atom RSS 链接</button>
          </div>
          <div id="n-rss-out" class="status-box hidden"></div>

          <h3>添加推送通道</h3>
          <div class="row">
            <span>通道类型</span>
            <select id="n-ch-type">
              <option value="bark">Bark（iOS / macOS 原生 APNs）</option>
              <option value="ntfy">ntfy（自托管 / ntfy.sh）</option>
              <option value="telegram">Telegram Bot</option>
              <option value="feishu">飞书机器人 Webhook</option>
            </select>
            <input id="n-ch-label" placeholder="备注名（可选）" style="flex:1">
          </div>
          <div id="n-ch-fields" class="s-grid-2"></div>
          <div class="btn-row"><button id="n-ch-add" class="btn small">添加通道</button></div>

          <h3>已启用通道 (${st.endpoints.length})</h3>
          <div class="ep-list" id="n-endpoints">
            ${st.endpoints.length ? st.endpoints.map((ep) => `
              <div class="ep-row">
                <div><b>${esc(ep.label)}</b> <small>${esc(ep.channel)} · ${esc((ep.tiers || []).join(","))}</small></div>
                <button class="btn xs subtle" data-del-ep="${esc(ep.endpoint_id)}">删除</button>
              </div>`).join("") : `<div style="font-size:13px;color:var(--muted)">尚未配置外部推送通道（站内「精选」中心始终实时可用）。</div>`}
          </div>
        </section>

        <section class="s-card">
          <h2>最近推送投递记录</h2>
          ${st.deliveries.length ? `<div>${st.deliveries.map((d) => {
            const meta = DELIV_LABEL[d.status] || { text: d.status, cls: "" };
            return `
              <div class="deliv-row">
                <div style="min-width:0;flex:1">
                  <div style="font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(d.title || `简报 #${d.digest_seq}`)}</div>
                  <div style="font-family:var(--mono);font-size:11px;color:var(--muted)">${esc(d.label || d.channel)} (${esc(d.channel)}) · 尝试 ${d.attempts} 次${d.sent_at ? " · " + esc(d.sent_at.slice(0, 16).replace("T", " ")) : ""}</div>
                </div>
                <span class="pill-badge ${meta.cls}">${esc(meta.text)}</span>
              </div>`;
          }).join("")}</div>` : `<div style="font-size:13px;color:var(--muted)">暂无外部投递记录。</div>`}
        </section>`;

      // Load actual DND times from briefing schedule if available
      api("/api/briefing?limit=1").then((b) => {
        if (b?.schedule) {
          if ($("#p-digest-time", pane)) $("#p-digest-time", pane).value = b.schedule.digest_time || "12:45";
          if ($("#p-dnd-start", pane)) $("#p-dnd-start", pane).value = b.schedule.dnd_start || "23:00";
          if ($("#p-dnd-end", pane)) $("#p-dnd-end", pane).value = b.schedule.dnd_end || "07:30";
        }
      }).catch(() => {});

      const drawChFields = () => {
        const ch = $("#n-ch-type", pane).value;
        const box = $("#n-ch-fields", pane);
        if (ch === "bark") {
          box.innerHTML = `<input id="nf-1" placeholder="Bark 服务器（如 https://api.day.app）" value="https://api.day.app"><input id="nf-2" placeholder="Device Key">`;
        } else if (ch === "ntfy") {
          box.innerHTML = `<input id="nf-1" placeholder="ntfy Base URL（如 https://ntfy.sh）"><input id="nf-2" placeholder="Topic 主题名">`;
        } else if (ch === "telegram") {
          box.innerHTML = `<input id="nf-1" type="password" placeholder="Bot Token"><input id="nf-2" placeholder="Chat ID">`;
        } else {
          box.innerHTML = `<input id="nf-1" placeholder="飞书 Webhook URL" style="grid-column:1/-1">`;
        }
      };
      drawChFields();
      $("#n-ch-type", pane).addEventListener("change", drawChFields);

      $("#p-save-sched", pane).addEventListener("click", async () => {
        try {
          await api("/api/config", { method: "PUT", body: {
            digest_time: $("#p-digest-time", pane).value.trim(),
            dnd_start: $("#p-dnd-start", pane).value.trim(),
            dnd_end: $("#p-dnd-end", pane).value.trim(),
          } });
          toast("排期与勿扰设置已保存");
        } catch (err) { toast("保存失败：" + err.message); }
      });
      $("#p-run-digest", pane).addEventListener("click", async () => {
        const r = await api("/api/digest/run-now", { method: "POST" });
        toast(`已入队 S:${r.s_enqueued.length} · A:${r.a_enqueued.length}`);
        refreshHomePulse(); load("push");
      });
      $("#p-test", pane).addEventListener("click", async () => {
        await api("/api/notify/test", { method: "POST" });
        toast("已派发测试通知"); load("push");
      });
      $("#p-go-brief", pane).addEventListener("click", () => navigate("/briefing"));

      $("#n-webpush", pane).addEventListener("click", async () => {
        if (!("serviceWorker" in navigator) || !("PushManager" in window)) { toast("当前浏览器不支持 Web Push（iOS 请先添加到主屏幕）"); return; }
        try {
          const perm = await Notification.requestPermission();
          if (perm !== "granted") { toast("未授予通知权限"); return; }
          const reg = await navigator.serviceWorker.register("/sw.js");
          await navigator.serviceWorker.ready;
          const { public_key } = await api("/api/notify/vapid");
          const sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: urlBase64ToUint8Array(public_key) });
          await api("/api/notify/endpoints", { method: "POST", body: { channel: "webpush", label: navigator.platform || "Safari PWA", config: { subscription: sub.toJSON() }, tiers: ["S", "A", "SYSTEM"] } });
          toast("Web Push 已开启"); load("push");
        } catch (err) { toast("开启失败：" + err.message); }
      });

      $("#n-gen-rss", pane).addEventListener("click", async () => {
        const t = await api("/api/auth/tokens", { method: "POST", body: { label: "Atom RSS", scope: "feed:read" } });
        const out = $("#n-rss-out", pane);
        out.textContent = `${location.origin}/api/digest/feed.atom?token=${t.token}`;
        out.classList.remove("hidden");
        toast("已生成只读 RSS 链接（仅显示一次）");
      });

      $("#n-ch-add", pane).addEventListener("click", async () => {
        const ch = $("#n-ch-type", pane).value;
        const label = $("#n-ch-label", pane).value.trim() || ch.toUpperCase();
        const v1 = ($("#nf-1", pane)?.value || "").trim();
        const v2 = ($("#nf-2", pane)?.value || "").trim();
        let cfg = null;
        if (ch === "bark") { if (!v1 || !v2) return toast("请填写 Bark 地址与 Device Key"); cfg = { server_url: v1, device_key: v2 }; }
        else if (ch === "ntfy") { if (!v1 || !v2) return toast("请填写 ntfy 地址与 Topic"); cfg = { server_url: v1, topic: v2 }; }
        else if (ch === "telegram") { if (!v1 || !v2) return toast("请填写 Bot Token 与 Chat ID"); cfg = { bot_token: v1, chat_id: v2 }; }
        else { if (!v1) return toast("请填写飞书 Webhook URL"); cfg = { webhook_url: v1 }; }
        try {
          await api("/api/notify/endpoints", { method: "POST", body: { channel: ch, label, config: cfg, tiers: ["S", "A", "SYSTEM"] } });
          toast("推送通道已添加"); load("push");
        } catch (err) { toast("添加失败：" + err.message); }
      });

      $$("[data-del-ep]", pane).forEach((b) => b.addEventListener("click", async () => {
        await api(`/api/notify/endpoints/${encodeURIComponent(b.dataset.delEp)}`, { method: "DELETE" });
        toast("已删除通道"); load("push");
      }));
    }

    // ---------------------------------------------------------------- TAB 3: UNIFIED AI & READING ENGINE
    function renderEngineTab(pane) {
      const ov = st.overview || { connection: {}, ai: { judge: {} }, libraries: [], paper_map_questions: [] };
      const conn = ov.connection || {};
      const ai = ov.ai || {};
      const judge = ai.judge || {};
      const es = ai.engine_settings;
      const ec = ai.engine_credential?.credential;
      const libs = ov.libraries || [];
      const qs = ov.paper_map_questions || [];
      const bud = conn.prewarm_budget || { used: 0, limit: 5 };
      const needsBootstrap = !conn.bound && conn.setup && conn.setup.owner_required;

      const engineAiBadge = (conn.bound && es)
        ? (es.llm_configured
          ? `<span class="pill-badge ready">精读 AI 已激活 · ${esc(es.llm_provider || ec?.provider || "")}</span>`
          : `<span class="pill-badge tier-s">精读 AI 未就绪</span>`)
        : "";

      const statusBanner = conn.bound
        ? `<div class="status-box sage" style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap">
            <span><b>精读引擎已就绪</b> · ${conn.reachable ? "在线" : "离线重连中"} · 已精读 ${conn.linked_papers || 0} 篇 · 品味锚点 ${conn.synced_anchors || 0} 条 · 今日预热 ${bud.used}/${bud.limit}</span>
            <div class="btn-row" style="align-items:center">${engineAiBadge}<button class="btn xs subtle" id="eng-sync">立即同步</button></div>
          </div>`
        : needsBootstrap
          ? `<div class="status-box warm"><b>检测到全新内置精读引擎</b> · 只需在下方完成一次激活，即可自动启用双语编译、理解图与 AI 问答，无需打开任何外部管理页。</div>`
          : `<div class="status-box warm"><b>精读引擎尚未连接</b> · 请在下方「引擎连接详情」中绑定已有实例，或在 Docker 部署时设置 <code>ACADEMATE_AUTO_PASSWORD</code> 实现自动托管连接。</div>`;

      const engineWarnBanner = ai.engine_status_warning
        ? `<div class="status-box warm" id="ai-engine-warn"><b>精读 AI 诊断告警：</b>${esc(ai.engine_status_warning)}</div>`
        : "";

      const bootstrapCard = needsBootstrap ? `
        <section class="s-card" style="border-top:3px solid var(--red)">
          <h2>一步激活内置精读引擎</h2>
          <label>从引擎容器日志或启动输出中粘贴一次性 Bootstrap Token，并设置内部管理员密码（仅用于首次初始化与自动绑定，不落盘）。</label>
          <div class="s-grid-2">
            <div><label for="bs-tok">Bootstrap Token</label><input id="bs-tok" type="password" placeholder="粘贴启动引导令牌"></div>
            <div><label for="bs-pass">设置引擎密码</label><input id="bs-pass" type="password" placeholder="至少 10 位强密码"></div>
            <div><label for="bs-user">用户名</label><input id="bs-user" value="admin"></div>
            <div><label for="bs-ws">工作区名称</label><input id="bs-ws" value="PaperLoom"></div>
          </div>
          <div class="btn-row"><button class="btn small accent" id="bs-go">激活并自动连接</button></div>
        </section>` : "";

      const supportedProviders = (ai.supported_providers && ai.supported_providers.length)
        ? ai.supported_providers
        : ["openai_compatible", "openai", "deepseek", "glm"];
      const sharedProvider = normalizeProvider(ec?.provider || judge.provider || "openai_compatible", supportedProviders);
      const sharedBase = ec?.api_base || judge.api_base || "";
      const sharedModel = ec?.model || judge.model || "";
      const keyPlaceholder = ec?.configured
        ? `精读引擎已配置 (…${ec.masked_suffix || "****"}) · 留空保持不变；更换网关/供应商请重填以同步`
        : judge.has_api_key
          ? "精排已配置 Key · 填新 Key 可同步至精读引擎"
          : "输入 API Key";

      pane.innerHTML = `
        <section class="s-card">
          <h2>统一 AI 模型与精读引擎</h2>
          ${statusBanner}
          ${engineWarnBanner}
          <div class="s-grid-2">
            <div>
              <label for="ai-prov">AI 提供商（精读引擎与 AI 精排共同支持）</label>
              <select id="ai-prov">
                ${supportedProviders.map((v) =>
                  `<option value="${esc(v)}" ${sharedProvider === v ? "selected" : ""}>${esc(PROVIDER_LABELS[v] || v)}</option>`
                ).join("")}
              </select>
            </div>
            <div><label for="ai-model">模型名称</label><input id="ai-model" value="${esc(sharedModel)}" placeholder="如 gpt-4.1-mini / deepseek-chat / qwen2.5:14b"></div>
            <div><label for="ai-base">API Base URL</label><input id="ai-base" value="${esc(sharedBase)}" placeholder="https://api.openai.com/v1 或 http://127.0.0.1:11434/v1"></div>
            <div><label for="ai-key">API Key（留空保留已加密密钥）</label><input id="ai-key" type="password" placeholder="${esc(keyPlaceholder)}"></div>
          </div>
          <div class="btn-row" style="gap:16px">
            <label class="chk"><input type="checkbox" id="ai-sync-eng" ${conn.bound ? "checked" : ""}> 同步用于精读（双语翻译 / 理解图 / AI 问答）</label>
            <label class="chk"><input type="checkbox" id="ai-sync-judge" checked> 同步用于发现每日精选 AI 精排</label>
          </div>
          <label class="chk"><input type="checkbox" id="j-enabled" ${judge.enabled ? "checked" : ""}> 启用每日 A 级精选二阶段 AI 精排（Taste Judge）</label>
          <label for="j-manifesto">我的科研品味宣言（指导 AI 精选偏爱与过滤规则）</label>
          <textarea id="j-manifesto" rows="3" placeholder="偏爱有开源代码、系统实验扎实、提出新算法洞察的论文；过滤纯综述与无消融实验的刷榜论文。">${esc(judge.manifesto || "")}</textarea>
          <details class="s-details">
            <summary>精排高级参数（调用上限、局域网信任主机、私人批注边界）</summary>
            <div style="display:flex;flex-direction:column;gap:10px">
              <div class="row">
                <span>每日上限</span><input id="j-cap" type="number" min="0" max="200" value="${judge.max_daily_calls ?? 30}" style="width:82px"><span>次</span>
                <span>候选数</span><input id="j-cands" type="number" min="1" max="50" value="${judge.max_candidates ?? 25}" style="width:76px">
              </div>
              <label for="j-hosts">信任的局域网 LLM 主机（逗号分隔，可选）</label>
              <input id="j-hosts" value="${esc((judge.trusted_local_hosts || []).join(", "))}" placeholder="host.docker.internal">
              <label class="chk"><input type="checkbox" id="j-priv" ${judge.allow_private_notes_to_remote_llm ? "checked" : ""}> 允许向远程 LLM 发送私人批注摘要（默认关闭；推荐理由仅站内可见）</label>
            </div>
          </details>
          <div class="btn-row">
            <button class="btn small accent" id="ai-save-all">保存统一 AI 配置</button>
            <button class="btn small subtle" id="ai-test-btn">测试 AI 连通性</button>
          </div>
          <div id="ai-test-out" class="status-box hidden"></div>
        </section>

        ${bootstrapCard}

        ${conn.bound ? `
          <section class="s-card">
            <h2>翻译、理解图与预热策略</h2>
            <div class="btn-row" style="gap:18px">
              <label class="chk"><input type="checkbox" id="eng-auto-trans" ${es?.automatic_translation_enabled ? "checked" : ""}> 引擎入库后自动翻译</label>
              <label class="chk"><input type="checkbox" id="eng-auto-repair" ${es?.automatic_ai_repair_enabled ? "checked" : ""}> 自动 AI 修复 LaTeX 排版</label>
            </div>
            <label for="eng-prompt">自定义翻译系统提示词（80–8000 字）</label>
            <textarea id="eng-prompt" rows="4" placeholder="加载自精读引擎…">${esc(es?.translation_system_prompt || "")}</textarea>
            <div class="btn-row">
              <button class="btn small" id="eng-save-prompt">保存翻译与修复偏好</button>
              <button class="btn small subtle" id="eng-reset-prompt">恢复默认提示词</button>
            </div>
            <hr style="border:0;border-top:1px dashed var(--rule);margin:4px 0">
            <div class="btn-row" style="gap:18px">
              <label class="chk"><input type="checkbox" id="b-pre-trans" ${conn.auto_prewarm_translation !== false ? "checked" : ""}> 送精读时自动预热全文翻译</label>
              <label class="chk"><input type="checkbox" id="b-pre-map" ${conn.auto_prewarm_visual_map !== false ? "checked" : ""}> 送精读时自动预热理解图</label>
            </div>
            <div class="row">
              <span>每日预热上限</span>
              <input id="b-cap" type="number" min="0" max="100" value="${conn.max_prewarm_per_day ?? 5}" style="width:82px">
              <span>篇/天（今日已用 ${bud.used}/${bud.limit}）</span>
              <button class="btn small subtle" id="b-save-prewarm">保存预热配额</button>
            </div>
          </section>

          <section class="s-card">
            <h2>论文理解图自定义问题库 (${qs.length})</h2>
            <div class="inline-form">
              <input id="pmq-new" placeholder="新增你每次精读必问的问题（至少 8 字），如：该方法在真机部署中的延迟瓶颈是什么？">
              <button class="btn small" id="pmq-add">添加</button>
            </div>
            <div class="ep-list">
              ${qs.map((q) => `
                <div class="ep-row">
                  <div><span>${esc(q.text)}</span> <small>${esc(q.dimension || "")}${q.user_defined ? " · 自定义" : " · 内置"}</small></div>
                  ${q.user_defined ? `<button class="btn xs subtle" data-del-q="${esc(q.key)}">删除</button>` : ""}
                </div>`).join("") || `<div style="font-size:13px;color:var(--muted)">暂无问题定义</div>`}
            </div>
          </section>

          <section class="s-card">
            <h2>精读文集（文件夹管理）</h2>
            <div class="inline-form">
              <input id="lib-new-name" placeholder="新建文集名称（如 VLA / 具身推理）">
              <button class="btn small" id="lib-create">新建文集</button>
            </div>
            <div class="ep-list">
              ${libs.map((l) => `
                <div class="ep-row">
                  <div><b>${esc(l.name)}</b> <small>${l.is_default ? "默认文集" : ""} ${l.id === ov.default_library_id ? "· 当前导入目标" : ""}</small></div>
                  <div class="btn-row">
                    ${l.id !== ov.default_library_id ? `<button class="btn xs subtle" data-set-def="${esc(l.id)}">设为默认</button>` : ""}
                    <button class="btn xs subtle" data-ren-lib="${esc(l.id)}" data-ren-rev="${l.revision}" data-ren-name="${esc(l.name)}">重命名</button>
                  </div>
                </div>`).join("") || `<div style="font-size:13px;color:var(--muted)">暂无文集</div>`}
            </div>
          </section>` : ""}

        <details class="s-details" ${conn.bound ? "" : "open"}>
          <summary>高级：精读引擎手动连接详情（常规部署已自动托管）</summary>
          <div style="display:flex;flex-direction:column;gap:10px">
            <label for="b-api">引擎内部 API 地址</label>
            <input id="b-api" value="${esc(conn.api_origin || "")}" placeholder="https://academate:9443 或 https://127.0.0.1:9443">
            <div class="s-grid-2">
              <input id="b-user" placeholder="账号（默认 admin）">
              <input id="b-pass" type="password" placeholder="引擎密码（一次性换取加密会话）">
            </div>
            <div class="btn-row">
              <button class="btn small" id="b-bind">连接 / 重新绑定</button>
              ${conn.bound ? `<button class="btn small danger" id="b-unbind">断开连接</button>` : ""}
            </div>
          </div>
        </details>`;

      $("#eng-sync", pane)?.addEventListener("click", async () => {
        try { await api("/api/bridge/sync?check_versions=true", { method: "POST" }); toast("同步与版本检查完成"); load("engine"); refreshHomePulse(); }
        catch (err) { toast("同步失败：" + err.message); }
      });

      $("#bs-go", pane)?.addEventListener("click", async () => {
        const tok = $("#bs-tok", pane).value.trim(), pwd = $("#bs-pass", pane).value;
        if (!tok || !pwd) return toast("请填写 Bootstrap Token 和密码");
        try {
          st.overview = await api("/api/engine/bootstrap", {
            method: "POST",
            body: {
              bootstrap_token: tok,
              username: $("#bs-user", pane).value.trim() || "admin",
              display_name: "PaperLoom",
              password: pwd,
              workspace_name: $("#bs-ws", pane).value.trim() || "PaperLoom",
            },
            timeout: 30000,
          });
          toast("内置精读引擎已激活并自动连接！");
          refreshHomePulse();
          render();
        } catch (err) { toast("激活失败：" + err.message); }
      });

      $("#ai-save-all", pane)?.addEventListener("click", async () => {
        const keyVal = $("#ai-key", pane).value.trim();
        const hosts = ($("#j-hosts", pane)?.value || "").split(/[,，\s]+/).map((x) => x.trim()).filter(Boolean);
        const body = {
          provider: $("#ai-prov", pane).value,
          api_base: $("#ai-base", pane).value.trim(),
          model: $("#ai-model", pane).value.trim(),
          sync_to_engine: $("#ai-sync-eng", pane).checked,
          sync_to_judge: $("#ai-sync-judge", pane).checked,
          judge_enabled: $("#j-enabled", pane).checked,
          judge_manifesto: $("#j-manifesto", pane).value,
          judge_max_daily_calls: +($("#j-cap", pane)?.value || 30),
          judge_max_candidates: +($("#j-cands", pane)?.value || 25),
          judge_trusted_local_hosts: hosts,
          judge_allow_private_notes: !!$("#j-priv", pane)?.checked,
        };
        if (keyVal) body.api_key = keyVal;
        try {
          st.overview = await api("/api/engine/ai", { method: "PUT", body, timeout: 25000 });
          if (st.overview?.ai?.engine_status_warning) {
            toast("配置已保存，但精读引擎存在告警，请查看上方诊断提示", 4200);
          } else {
            toast("统一 AI 配置已保存");
          }
          render();
        } catch (err) { toast("保存失败：" + err.message, 4200); }
      });

      $("#ai-test-btn", pane)?.addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        const out = $("#ai-test-out", pane);
        const body = {
          provider: $("#ai-prov", pane).value,
          api_base: $("#ai-base", pane).value.trim(),
          model: $("#ai-model", pane).value.trim(),
        };
        const keyVal = $("#ai-key", pane).value.trim();
        if (keyVal) body.api_key = keyVal;
        btn.disabled = true;
        out.className = "status-box";
        out.textContent = "正在测试 AI 网关连通性…";
        try {
          const r = await api("/api/engine/ai/test", { method: "POST", body, timeout: 25000 });
          const engOk = !conn.bound || r.engine_llm_configured;
          out.className = (r.ok && engOk) ? "status-box sage" : "status-box warm";
          const lat = r.latency_ms ? `（${r.latency_ms} ms）` : "";
          const engLine = conn.bound
            ? `<br>精读引擎状态：${r.engine_llm_configured ? `已激活（${esc(r.engine_provider || "—")}）` : "尚未激活（如刚修改配置请先点击「保存统一 AI 配置」，或确认引擎已重建）"}`
            : "";
          out.innerHTML = `<b>${r.ok ? "网关连通正常" : "网关连通失败"}</b> · ${esc(r.detail || "")}${lat}<br>模型：${esc(r.model || "—")} · 地址：${esc(r.api_base || "—")}${engLine}`;
          toast(r.ok ? "AI 网关连通测试通过" : ("连通测试未通过：" + (r.detail || "")), 3200);
        } catch (err) {
          out.className = "status-box warm";
          out.innerHTML = `<b>连通性测试失败：</b>${esc(err.message)}`;
          toast("测试失败：" + err.message, 4000);
        } finally {
          btn.disabled = false;
        }
      });

      $("#eng-save-prompt", pane)?.addEventListener("click", async () => {
        const promptVal = $("#eng-prompt", pane).value.trim();
        if (promptVal && promptVal.length < 80) return toast("翻译系统提示词至少需要 80 个字符");
        const body = {
          sync_to_engine: true,
          sync_to_judge: false,
          automatic_translation_enabled: $("#eng-auto-trans", pane).checked,
          automatic_ai_repair_enabled: $("#eng-auto-repair", pane).checked,
        };
        if (promptVal.length >= 80) body.translation_system_prompt = promptVal;
        try {
          st.overview = await api("/api/engine/ai", { method: "PUT", body });
          toast("翻译与排版修复设置已保存");
          render();
        } catch (err) { toast("保存失败：" + err.message); }
      });
      $("#eng-reset-prompt", pane)?.addEventListener("click", async () => {
        try {
          const r = await api("/api/engine/translation-prompt/reset", { method: "POST" });
          if ($("#eng-prompt", pane)) $("#eng-prompt", pane).value = r.system_prompt || "";
          toast("已恢复默认翻译提示词");
        } catch (err) { toast("重置失败：" + err.message); }
      });
      $("#b-save-prewarm", pane)?.addEventListener("click", async () => {
        try {
          await api("/api/bridge/config", { method: "PUT", body: {
            auto_prewarm_translation: $("#b-pre-trans", pane).checked,
            auto_prewarm_visual_map: $("#b-pre-map", pane).checked,
            max_prewarm_per_day: +$("#b-cap", pane).value,
          } });
          toast("预热配额已保存"); load("engine");
        } catch (err) { toast("保存失败：" + err.message); }
      });

      $("#pmq-add", pane)?.addEventListener("click", async () => {
        const text = $("#pmq-new", pane).value.trim();
        if (text.length < 8) return toast("问题至少需要 8 个字符");
        try {
          await api("/api/engine/paper-map-questions", { method: "POST", body: { text } });
          toast("已添加到理解图问题库"); load("engine");
        } catch (err) { toast("添加失败：" + err.message); }
      });
      $$("[data-del-q]", pane).forEach((b) => b.addEventListener("click", async () => {
        try { await api(`/api/engine/paper-map-questions/${encodeURIComponent(b.dataset.delQ)}`, { method: "DELETE" }); toast("已删除问题"); load("engine"); }
        catch (err) { toast("删除失败：" + err.message); }
      }));

      $("#lib-create", pane)?.addEventListener("click", async () => {
        const name = $("#lib-new-name", pane).value.trim();
        if (!name) return toast("请输入文集名称");
        try { await api("/api/engine/libraries", { method: "POST", body: { name } }); toast("文集已创建"); load("engine"); }
        catch (err) { toast("创建失败：" + err.message); }
      });
      $$("[data-set-def]", pane).forEach((b) => b.addEventListener("click", async () => {
        const lid = b.dataset.setDef;
        const sel = [...new Set([...(ov.selected_library_ids || []), lid])];
        await api("/api/bridge/config", { method: "PUT", body: { library_id: lid, selected_library_ids: sel } });
        toast("已切换默认精读文集"); load("engine");
      }));
      $$("[data-ren-lib]", pane).forEach((b) => b.addEventListener("click", async () => {
        const nextName = prompt("重命名文集：", b.dataset.renName);
        if (!nextName || !nextName.trim()) return;
        try {
          await api(`/api/engine/libraries/${encodeURIComponent(b.dataset.renLib)}`, { method: "PATCH", body: { name: nextName.trim(), revision: +b.dataset.renRev } });
          toast("已重命名"); load("engine");
        } catch (err) { toast("重命名失败：" + err.message); }
      }));

      $("#b-bind", pane)?.addEventListener("click", async () => {
        const password = $("#b-pass", pane).value;
        if (!password) return toast("请输入引擎密码");
        const body = { username: $("#b-user", pane).value.trim() || null, password, api_origin: $("#b-api", pane).value.trim() };
        try {
          await api("/api/bridge/bind", { method: "POST", body });
          toast("精读引擎已连接"); refreshHomePulse(); load("engine");
        } catch (err) {
          if (err.status === 409 && err.message === "REBIND_CONFIRMATION_REQUIRED") {
            if (confirm("切换到不同引擎账号会清空旧账号的本地批注缓存，确认继续吗？")) {
              await api("/api/bridge/bind", { method: "POST", body: { ...body, force_rebind: true } });
              toast("已重新连接精读引擎"); refreshHomePulse(); load("engine");
            }
          } else toast("连接失败：" + err.message);
        }
      });
      $("#b-unbind", pane)?.addEventListener("click", async () => {
        const clear = confirm("是否同时清空本地缓存的批注锚点与精读映射？");
        await api(`/api/bridge/unbind?clear_data=${clear}`, { method: "POST" });
        toast("已断开精读引擎连接"); refreshHomePulse(); load("engine");
      });
    }

    // ---------------------------------------------------------------- TAB 4: APPEARANCE & SECURITY
    function renderSystemTab(pane) {
      const authMode = getAuthMode();
      pane.innerHTML = `
        <section class="s-card">
          <h2>期刊版式与外观</h2>
          <div class="row"><span>版面主题</span>
            <div class="seg" id="sys-theme">
              <button data-v="auto" class="${reading.theme === "auto" ? "on" : ""}">跟随系统</button>
              <button data-v="paper" class="${reading.theme === "paper" ? "on" : ""}">暖纸面</button>
              <button data-v="night" class="${reading.theme === "night" ? "on" : ""}">夜读灯</button>
            </div>
          </div>
          <div class="row"><span>发现卡片</span>
            <div class="seg" id="sys-density">
              <button data-v="min" class="${reading.density === "min" ? "on" : ""}">精简</button>
              <button data-v="std" class="${reading.density === "std" ? "on" : ""}">标准</button>
              <button data-v="full" class="${reading.density === "full" ? "on" : ""}">详读</button>
            </div>
          </div>
          <div class="row"><span>正文字号</span><input type="range" id="sys-font" min="14" max="21" step="1" value="${reading.font}"><span id="sys-font-v" style="font-family:var(--mono);font-size:12px">${reading.font}px</span></div>
        </section>

        <section class="s-card">
          <h2>只读订阅令牌 (${st.tokens.filter((t) => !t.revoked_at).length})</h2>
          <div class="ep-list">
            ${st.tokens.filter((t) => !t.revoked_at).map((t) => `
              <div class="ep-row">
                <div><b>${esc(t.label)}</b> <small>${esc(t.scope)} · ${esc((t.created_at || "").slice(0, 10))}</small></div>
                <button class="btn xs subtle" data-rev-tok="${esc(t.token_id)}">吊销</button>
              </div>`).join("") || `<div style="font-size:13px;color:var(--muted)">暂无有效只读令牌（可在「推送与每日简报」生成 RSS 链接）。</div>`}
          </div>
        </section>

        <section class="s-card">
          <h2>账号与会话</h2>
          <div class="status-box">当前鉴权模式：<b>${esc(authMode === "authenticated" ? "密码会话鉴权（安全公网/反代模式）" : "本机回环直连")}</b></div>
          ${authMode === "authenticated" ? `<div class="btn-row"><button class="btn small danger" id="sys-logout">退出当前登录</button></div>` : ""}
        </section>
        <p class="colophon">PaperLoom · 一体化科研发现、简报推送与双语精读产品<br>iOS Safari PWA / macOS 桌面浏览器原生体验</p>`;

      $("#sys-theme", pane).addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        reading.theme = b.dataset.v; localStorage.setItem("pl.theme", JSON.stringify(reading.theme));
        applyReading(); renderSystemTab(pane);
      });
      $("#sys-density", pane).addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        reading.density = b.dataset.v; localStorage.setItem("pl.density", JSON.stringify(reading.density));
        applyReading(); rerenderCards(); renderSystemTab(pane);
      });
      $("#sys-font", pane).addEventListener("input", (e) => {
        reading.font = +e.target.value; localStorage.setItem("pl.font", JSON.stringify(reading.font));
        $("#sys-font-v", pane).textContent = reading.font + "px";
        applyReading(); requestAnimationFrame(refitAll);
      });
      $$("[data-rev-tok]", pane).forEach((b) => b.addEventListener("click", async () => {
        await api(`/api/auth/tokens/${encodeURIComponent(b.dataset.revTok)}`, { method: "DELETE" });
        toast("令牌已吊销"); load("system");
      }));
      $("#sys-logout", pane)?.addEventListener("click", async () => {
        await api("/api/auth/logout", { method: "POST" });
        localStorage.removeItem("pl.pending");
        localStorage.removeItem("pl.digest_cursor");
        location.reload();
      });
    }

    return { load, switchTab };
  };
})();
