/* PaperLoom Daily Briefing & Radar Alerts Center (/briefing).
 * Unifies S-tier Radar hits, Daily A-tier Digests, Version Updates, LLM Judge rationale,
 * push delivery health, and 1-click entry into PaperLoom's Deep Read Studio. */
(() => {
  "use strict";
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];

  const REASON_LABEL = {
    daily_digest: "每日精选",
    s_tier_match: "S 级雷达直击",
    high_match: "S 级高匹配",
    author_match: "关注作者新作",
    version_update: "精读论文新版",
    reauth_required: "引擎重连提醒",
    auth_expiring: "会话续期提醒",
    test: "通道测试",
  };

  function tierMeta(item) {
    const t = String(item.tier || "").toUpperCase();
    if (item.reason_kind === "version_update") return { label: "精读新版", cls: "tier-s" };
    if (t === "S") return { label: "S 级直击", cls: "tier-s" };
    if (t === "A") return { label: "每日精选", cls: "tier-a" };
    return { label: "系统提醒", cls: "" };
  }

  function readingBadge(rd) {
    if (!rd) return "";
    if (!rd.linked) return `<span class="pill-badge">尚未精读</span>`;
    const pct = rd.progress_observed && rd.progress != null ? ` · 已读 ${Math.round(rd.progress * 100)}%` : "";
    const anns = rd.user_ann_count ? ` · ${rd.user_ann_count} 批注` : "";
    if (rd.map_ready) return `<span class="pill-badge map">理解图就绪${pct}${anns}</span>`;
    if (rd.ready) return `<span class="pill-badge ready">双语可精读${pct}${anns}</span>`;
    return `<span class="pill-badge busy">编译预热中 (${rd.processing_stage || "FETCHING"})</span>`;
  }

  function deliverySummary(d) {
    if (!d) return "";
    const bits = [];
    if (d.accepted > 0) bits.push(`已送达 ${d.accepted} 通道`);
    if (d.suppressed_dnd > 0) bits.push(`勿扰暂缓 ${d.suppressed_dnd}`);
    if (d.pending > 0) bits.push(`投递中 ${d.pending}`);
    if (d.failed > 0) bits.push(`失败 ${d.failed}`);
    return bits.length ? bits.join(" · ") : "仅站内简报";
  }

  window.createPaperLoomBriefing = function createPaperLoomBriefing(ctx) {
    const { api, toast, esc, navigate, openViewer, setUnreadBadge, openDeepReadById, refreshHomePulse } = ctx;
    const root = $("#briefing-root");
    const st = { filter: "all", data: null };

    async function load() {
      if (!st.data) root.innerHTML = `<div class="empty">正在整理今日科研简报…</div>`;
      try {
        const data = await api("/api/briefing?limit=60", { timeout: 15000 });
        st.data = data;
        setUnreadBadge(data.unread || 0);
        render();
      } catch (e) {
        if (e.message !== "AUTH_REQUIRED") root.innerHTML = `<div class="empty">加载简报失败：${esc(e.message)}</div>`;
      }
    }

    function render() {
      const data = st.data || { unread: 0, counts_by_tier: {}, schedule: {}, channels_summary: {}, items: [] };
      const counts = data.counts_by_tier || {};
      const sched = data.schedule || {};
      const ch = data.channels_summary || { total: 0, enabled: 0, channels: [] };
      const activeNames = [...new Set((ch.channels || []).filter((x) => x.enabled).map((x) => x.channel))];
      const allItems = data.items || [];

      const items = allItems.filter((it) => {
        if (st.filter === "unread") return !it.read_at;
        if (st.filter === "S") return it.tier === "S";
        if (st.filter === "A") return it.tier === "A";
        if (st.filter === "SYSTEM") return it.tier === "SYSTEM" || it.reason_kind === "version_update";
        return true;
      });

      const listHTML = items.length ? `
        <div class="brief-list">
          ${items.map((it) => {
            const tm = tierMeta(it);
            const p = it.paper;
            const rd = it.reading;
            const j = it.judge;
            const isVer = it.reason_kind === "version_update";
            const reasonText = REASON_LABEL[it.reason_kind] || it.reason_kind;
            const dt = (it.created_at || "").slice(0, 16).replace("T", " ");
            const readTarget = rd && rd.linked ? rd.academate_paper_id : it.arxiv_id;
            const primaryLabel = isVer
              ? "查看新版并迁移批注 →"
              : rd && rd.linked
                ? (rd.ready ? "进入精读 →" : "查看预热进度 →")
                : "一键精读 →";
            return `
              <article class="brief-card ${it.read_at ? "" : "unread"} ${it.tier === "S" ? "tier-s" : ""}" data-seq="${it.seq}">
                <div class="brief-top">
                  <div class="btn-row" style="gap:6px">
                    <span class="pill-badge ${tm.cls}">${esc(tm.label)}</span>
                    <span>${esc(reasonText)}</span>
                    ${it.arxiv_id ? `<span>arXiv:${esc(it.arxiv_id)}</span>` : ""}
                    ${readingBadge(rd)}
                  </div>
                  <span>${it.read_at ? "" : "<b style='color:var(--red);margin-right:6px'>● 未读</b>"}${esc(dt)}</span>
                </div>
                <div class="brief-main">
                  ${p && p.fig ? `<img class="brief-thumb" src="${esc(p.fig)}" alt="" loading="lazy" data-zoom="${esc(p.fig)}" onerror="this.remove()">` : ""}
                  <div class="brief-body">
                    <h3 class="brief-title" ${readTarget ? `data-read-seq="${it.seq}"` : ""}>${esc(it.title)}</h3>
                    ${p ? `<div class="brief-meta">${esc(p.first_author)}${p.n_authors > 1 ? ` 等 ${p.n_authors} 人` : ""}${p.published ? " · " + esc(p.published) : ""}${p.venue ? " · " + esc(p.venue) : ""}${p.citations ? ` · ${p.citations} 引用` : ""}</div>` : ""}
                    <p class="brief-sum">${esc(it.public_summary)}</p>
                    ${it.private_context ? `<div class="brief-trace">品味溯源：${esc(it.private_context)}</div>` : ""}
                    ${j ? `<div class="brief-judge"><b>AI 精排 ${Number(j.score).toFixed(1)}/10</b>${esc(j.reason_zh || "")}${(j.tags || []).length ? ` <span style="color:var(--muted)">· ${j.tags.map(esc).join(" / ")}</span>` : ""}</div>` : ""}
                  </div>
                </div>
                <div class="brief-foot">
                  <div class="btn-row">
                    ${readTarget ? `<button class="btn xs accent" data-read-seq="${it.seq}">${esc(primaryLabel)}</button>` : ""}
                    ${it.arxiv_id ? `<button class="btn xs subtle" data-feed-aid="${esc(it.arxiv_id)}" data-seq="${it.seq}">发现流查看</button>` : ""}
                    ${!readTarget && it.action_url ? `<button class="btn xs subtle" data-act-url="${esc(it.action_url)}" data-seq="${it.seq}">前往处理</button>` : ""}
                    ${!it.read_at ? `<button class="btn xs subtle" data-mark-read="${it.seq}">标为已读</button>` : ""}
                  </div>
                  <button class="brief-deliv" data-go-push="1" title="查看推送通道与投递状态">
                    <span>${esc(deliverySummary(it.deliveries))}</span>
                  </button>
                </div>
              </article>`;
          }).join("")}
        </div>` : `<div class="empty">${allItems.length ? "当前筛选下暂无简报" : "暂无精选简报 — 点击右上角「立即生成精选」体验每日雷达推送与精读联动。"}</div>`;

      root.innerHTML = `
        <header class="edition-head">
          <div>
            <div class="kicker">Daily Briefing · 每日精选与雷达推送</div>
            <h1>精选简报</h1>
            <div class="edition-sub">
              <span>每日 ${esc(sched.digest_time || "12:45")} 刊发</span>
              <span>勿扰 ${esc(sched.dnd_start || "23:00")}–${esc(sched.dnd_end || "07:30")}</span>
              <span>推送通道：${ch.enabled ? `${ch.enabled} 个活跃 (${esc(activeNames.join(" / "))})` : "仅站内简报"}</span>
            </div>
          </div>
          <div class="btn-row">
            <button class="btn small accent" id="br-run-now">立即生成精选</button>
            <button class="btn small subtle" id="br-read-all" ${data.unread ? "" : "disabled"}>全部已读 (${data.unread || 0})</button>
            <button class="btn small subtle" id="br-push-cfg">推送设置</button>
          </div>
        </header>
        <div class="brief-toolbar">
          <div class="seg" id="br-filter">
            <button data-f="all" class="${st.filter === "all" ? "on" : ""}">全部 (${allItems.length})</button>
            <button data-f="unread" class="${st.filter === "unread" ? "on" : ""}">未读 (${data.unread || 0})</button>
            <button data-f="S" class="${st.filter === "S" ? "on" : ""}">S 级直击 (${counts.S || 0})</button>
            <button data-f="A" class="${st.filter === "A" ? "on" : ""}">每日精选 (${counts.A || 0})</button>
            <button data-f="SYSTEM" class="${st.filter === "SYSTEM" ? "on" : ""}">新版与提醒 (${counts.SYSTEM || 0})</button>
          </div>
        </div>
        ${listHTML}`;

      $("#br-filter", root)?.addEventListener("click", (e) => {
        const b = e.target.closest("button"); if (!b) return;
        st.filter = b.dataset.f;
        render();
      });
      $("#br-push-cfg", root)?.addEventListener("click", () => navigate("/settings#push"));
      $$("[data-go-push]", root).forEach((b) => b.addEventListener("click", () => navigate("/settings#push")));
      $("#br-read-all", root)?.addEventListener("click", async () => {
        await api("/api/digest/read-all", { method: "POST" });
        toast("已全部标为已读");
        await load();
        refreshHomePulse();
      });
      $("#br-run-now", root)?.addEventListener("click", async (e) => {
        const btn = e.currentTarget;
        btn.disabled = true;
        toast("正在计算雷达命中与每日精选…", 2500);
        try {
          const r = await api("/api/digest/run-now", { method: "POST", timeout: 45000 });
          toast(`已入队 S 级 ${r.s_enqueued.length} 篇 · 每日精选 ${r.a_enqueued.length} 篇`);
          await load();
          refreshHomePulse();
        } catch (err) { toast("生成失败：" + err.message); }
        finally { btn.disabled = false; }
      });
      $$("[data-zoom]", root).forEach((img) => img.addEventListener("click", () => openViewer(img.dataset.zoom)));
      $$("[data-mark-read]", root).forEach((b) => b.addEventListener("click", async () => {
        await api(`/api/digest/${b.dataset.markRead}/read`, { method: "POST" });
        await load();
        refreshHomePulse();
      }));
      $$("[data-feed-aid]", root).forEach((b) => b.addEventListener("click", async () => {
        api(`/api/digest/${b.dataset.seq}/read`, { method: "POST" }).catch(() => {});
        navigate(`/?p=${encodeURIComponent(b.dataset.feedAid)}`);
      }));
      $$("[data-act-url]", root).forEach((b) => b.addEventListener("click", async () => {
        api(`/api/digest/${b.dataset.seq}/read`, { method: "POST" }).catch(() => {});
        const u = b.dataset.actUrl;
        if (u.startsWith("/")) navigate(u);
        else window.open(u, "_blank", "noopener");
      }));
      $$("[data-read-seq]", root).forEach((b) => b.addEventListener("click", async () => {
        const seq = Number(b.dataset.readSeq);
        const it = allItems.find((x) => x.seq === seq);
        if (!it) return;
        if (!it.read_at) api(`/api/digest/${seq}/read`, { method: "POST" }).catch(() => {});
        if (it.reading && it.reading.linked && it.reading.academate_paper_id) {
          const qs = it.reason_kind === "version_update" ? "?check_versions=1" : "";
          navigate(`/read/${encodeURIComponent(it.reading.academate_paper_id)}${qs}`, { from: "briefing" });
        } else if (it.arxiv_id) {
          await openDeepReadById(it.arxiv_id, it.paper?.version || null, "briefing");
        }
      }));
    }

    return { load };
  };
})();
