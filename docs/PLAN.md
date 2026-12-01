# PaperLoom（PaperScroll × AcadeMate）闭环系统架构与实施计划（Rev 4 · 硬件无关·可执行工程蓝图）

> **定位**：面向 **iOS（iPhone / iPad）+ macOS** 使用体验，以 **PaperScroll**（[yanggoumao2/paperscroll](https://github.com/yanggoumao2/paperscroll)，commit `f2f6bd75`）为轻量化「发现 / 品味 / 推送雷达（Radar）」，以 **AcadeMate Paper Server**（[friskit-china/academate-paper-server](https://github.com/friskit-china/academate-paper-server)，commit `104f3ffe`）为重型「LaTeX 编译 / 双语精读 / 批注理解图工作台」，构建一套**部署硬件无关、AcadeMate 上游零侵入、正向自动预热、反向真信号校准、隐私边界清晰**的自托管科研阅读闭环系统。

---

## 1. 核心架构原则与约束

1. **部署与硬件完全解耦**：应用层不对宿主机形态、网络拓扑或代理软件做任何硬编码假设。无论是单机直装、容器编排还是 Radar 与 AcadeMate 跨机分署，也不论前端经 Tailscale / WireGuard / Caddy / Nginx / Cloudflare Tunnel 接入，均通过标准环境变量与配置切换，提供对等的部署模板（Docker Compose / systemd / launchd / Caddyfile）。
2. **AcadeMate 上游零侵入**：不改动 `academate-paper-server` 源码与数据库，仅通过其稳定的 `/api/v2/*` HTTP/SSE 契约交互，保留完整上游升级与后续官方 macOS/iOS 原生端兼容能力。
3. **单进程 Radar + iOS/macOS Web/PWA**：基于 PaperScroll（~1,500 行 Python + 无构建原生前端）扩展，通过 OS 建议文件锁（`fcntl.flock` / `msvcrt`）与 `--workers 1` 强制单进程运行（崩溃自动释放锁，无陈旧 PID 锁问题）；前端针对 **iOS Safari PWA（添加到主屏幕）与 macOS 浏览器 / 程序坞 Web App** 优化，**不构建、不维护 Android APK**。
4. **正向自动预热与语义隔离**：
   - `喜欢` / `收藏` 保持为 0 元轻量交互；
   - 点击显式 **「送去精读」** 按钮（或推送回调动作）触发 AcadeMate 幂等导入 + **后台自动预热（LaTeX 编译 + 全文双语翻译 + 论文理解图）**，并受原子持久化的每日预热配额护栏保护。
5. **基于真实可用信号的反向闭环**：消费 AcadeMate 当前版本真实产生的用户划线（`selector.exact_quote`）、评论（`comments[]`）、用户 AI 提问（`AI_QUESTION.body`）、工作区收藏（`is_favorite`）及参考文献（`bibliography`）；对当前 Web 端尚未写入的 `reading_state.progress` 兼容接入但默认标为 `NULL`（未观测），默认关闭弃读负罚。
6. **诚实隐私分级**：按实际网络传输路径与暴露面分级，**所有推送渠道的通知 Payload 默认仅包含公开元信息（`public_summary`）**，私人批注溯源（`private_context`）仅在认证打开 Radar 界面后展示；远程 LLM Judge 默认不外发私人批注原文。

---

## 2. 逻辑拓扑、部署中立模型与安全边界

```mermaid
flowchart LR
    subgraph Entry["接入层 (与具体硬件/代理无关: Tailscale / Caddy / Nginx / WireGuard 任选)"]
        O1["Radar 独立 Origin<br/>根路径 / (禁止子路径剥离)"]
        O2["AcadeMate Web Origin<br/>(例如 :8443)"]
        O3["AcadeMate Native API Origin<br/>(例如 :9443)"]
    end

    subgraph Radar["Radar 单进程服务 (paperloom/radar)"]
        R_SEC["security.py<br/>鉴权 / Origin-CSRF / 密钥加密 / 脱敏日志"]
        R_ING["jobs.py / arxiv.py / openalex.py<br/>定时同步 + 独立版本监控"]
        R_TASTE["taste.py / rank.py / embed.py<br/>Per-Anchor Z-score 双通道多兴趣评分"]
        R_BR["bridge.py<br/>AcadeMate 双向桥接 + 预热状态机"]
        R_NOT["notify.py<br/>分级收件箱 + 多端点推送队列"]
        R_DB[("paperscroll.db<br/>(WAL + 闭环表)")]
        R_SEC --> R_TASTE & R_BR & R_NOT
        R_ING --> R_DB
        R_DB <--> R_TASTE
        R_BR <--> R_DB
        R_TASTE --> R_NOT
    end

    subgraph AcadeMate["AcadeMate Paper Server (原版, 零侵入)"]
        AM_API["v2 OpenAPI + SSE /api/v2/events"]
        AM_WRK["TeX Live 2025 + LLM Worker"]
        AM_DB[("workspace.sqlite3 + /data")]
        AM_API <--> AM_DB
        AM_WRK <--> AM_DB
    end

    subgraph AppleClients["iOS / macOS 消费终端"]
        C1["iOS Safari PWA / macOS 浏览器<br/>(SSE 收件箱 + Safari Web Push VAPID)"]
        C2["Apple 推送与阅读生态<br/>Bark / NetNewsWire·Reeder (Atom RSS) / ntfy"]
        C3["可选外部通道<br/>SMTP / Telegram Long-Polling / 飞书"]
        C4["AcadeMate Web / 未来官方 macOS·iOS 客户端"]
    end

    O1 --> R_SEC
    O2 & O3 --> AM_API
    R_BR -- "可配置 Origin + 可选 CA Bundle 校验" --> AM_API
    AM_API -- "SSE /api/v2/events + v2 API" --> R_BR
    R_NOT --> C1 & C2 & C3
    C1 & C2 -. "认证后跳转 /papers/{paper_id}" .-> C4
```

### 2.1 部署中立的连接契约（适用任意单机/容器/跨机拓扑）
- **独立 Origin 约束**：PaperScroll 前后端依赖根相对路径（`/api/...`、`/p/{id} → /?p=...`），因此 Radar 必须挂载在独立 Origin 根路径 `/`（独立域名或独立端口），不做 `/radar/*` 子路径剥离。
- **AcadeMate 连接配置**：由运行配置显式提供三项：
  - `ACADEMATE_API_ORIGIN`（如本机 `https://127.0.0.1:9443`、容器内网 `https://academate:9443`、或远端 `https://api.example.com:9443`）；
  - `ACADEMATE_WEB_ORIGIN`（用于生成卡片直达精读链接 `.../papers/{paper_id}`）；
  - `ACADEMATE_CA_BUNDLE`（可选自定义根证书路径；容器内网连通 AcadeMate 自签 CA 时，需确保 AcadeMate 的 `SERVER_HTTPS_API_ALIASES` 或 `SERVER_HTTPS_ANY_HOST=true` 覆盖该主机名以通过完整 SAN 校验，绝不默认禁用 TLS 校验）。
  - *注*：HTTPS 模式下 AcadeMate 会将内部裸端口锁定在回环（`server.py:62`），因此任何跨容器/跨机调用均走其 HTTPS API Origin（默认 `9443`）。
- **HTTPS 与 iOS Safari PWA**：iOS 16.4+ Safari 仅在 **系统受信任 HTTPS + 添加到主屏幕（standalone 模式）** 下开放 Service Worker 与 Web Push；无论部署在何种主机上，均可由 ACME 公网证书、私有可信 VPN 托管证书或导入设备信任库的私有 CA 提供。

### 2.2 Radar 完整鉴权与安全模型（`security.py`）
- **取消通配符 CORS**（替换原 `main.py:34` `allow_origins=["*"]`）：改为显式 `ALLOWED_ORIGINS`。
- **双安全模式**：
  - `AUTH_MODE=trusted_loopback`：强制要求 `RADAR_HOST=127.0.0.1` 且 `TRUST_PROXY=false`，若绑定非回环地址或开启反代转发则拒绝启动；
  - `AUTH_MODE=authenticated`：未配置密码哈希拒绝启动，覆盖所有非回环或反代暴露场景：
    1. **浏览器 / PWA 会话**：轻量登录页 + `POST /api/auth/login`、`POST /api/auth/logout`、`GET /api/auth/status`，使用 `scrypt` 校验密码，颁发 `HttpOnly; SameSite=Lax`（HTTPS 下附加 `Secure`）HMAC 签名会话 Cookie，无缝支持页面、`/api/img/{id}` 与同源 SSE；所有写请求强制校验 `Origin` / `Sec-Fetch-Site` 防 CSRF。
    2. **分域只读 Token**（支持在设置页生成与随时吊销）：
       - `feed:read`：仅允许 `GET /api/digest/feed.atom`；
       - `digest:read`：仅允许 `GET /api/digest/inbox`、`GET /api/digest/events`。
    3. **单次消费签名动作能力（Action Capability）**：供远程推送按钮触发「送去精读」，必须 **POST-only**，HMAC-SHA256 绑定 `(bound_identity, op, arxiv_id, version, exp, nonce)`，并在 `action_nonces` 原子插入防重放；日志中间件自动脱敏 `Authorization`、`Cookie` 与查询参数 `token`/`sig`。
- **本地密钥加密**：AcadeMate 会话 Token、推送端点凭据（Webhook / VAPID 私钥 / SMTP 密码）与可选 LLM Key 统一用 AES-256-GCM 加密落库，主密钥存放在 `DATA/.master.key`（`0600` 权限，支持通过 `PAPERLOOM_MASTER_KEY` 环境变量注入）。

---

## 3. 新项目仓库结构与模块边界

在工作区新建独立项目目录 `paperloom/`（保留 `paperscroll` 与 `academate-paper-server` 上游引用与 MIT 署名）：

```text
paperloom/
├── README.md
├── LICENSE / THIRD_PARTY_NOTICES.md
├── deploy/                              # 部署无关模板集合（按需选用，不耦合业务代码）
│   ├── docker-compose.yml               # 编排 academate + radar；可选 --profile caddy / --profile push (ntfy)
│   ├── radar.Dockerfile                 # Python 3.12 + uv 轻量镜像
│   ├── Caddyfile.example                # 公网/内网 HTTPS 反代示例
│   ├── .env.example                     # 全量环境变量与默认安全配置
│   ├── systemd/paperloom-radar.service  # Linux systemd user unit
│   ├── launchd/org.paperloom.radar.plist# macOS launchd agent
│   └── scripts/
│       ├── backup.sh                    # SQLite .backup + 密钥/配置 + AcadeMate /data 备份指引
│       └── cold_start.py                # 一次性将 AcadeMate 历史文库水合至 Radar
└── radar/                               # 核心服务（基于 paperscroll 演进，移除 Android app/）
    ├── pyproject.toml                   # fastapi, uvicorn, httpx, numpy, fastembed, pillow, cryptography, pywebpush
    ├── run.py                           # 单进程文件锁 + 日志脱敏 + uvicorn 启动
    ├── paperscroll/
    │   ├── config.py                    # 配置加载（含 env 覆盖、auth/bridge/taste/notify 配置块）
    │   ├── db.py                        # WAL SQLite + 自动幂等 Schema 迁移 + legacy emb 回填
    │   ├── security.py                  # [新增] 鉴权、CSRF、分域 Token、HMAC Nonce、AES-GCM 密钥库
    │   ├── arxiv.py                     # arXiv 增量同步 + 单 ID 批量查询（供反向水合）
    │   ├── embed.py                     # 多代向量存储与原子切代、动态维度内存索引 INDEX
    │   ├── enrich.py / openalex.py / figures.py / glance.py / tiers.py / venue_tiers.json
    │   ├── bridge.py                    # [新增] AcadeMate v2 Auth/预热状态机/SSE 消费/Reset/版本监控
    │   ├── taste.py                     # [新增] TasteSnapshot、Per-Anchor Z-score、双通道融合、作者亲和、LLM Judge
    │   ├── rank.py                      # 纯只读确定性 score_candidates() + 交互式多样化 feed()
    │   ├── notify.py                    # [新增] 事务收件箱、多端点回执、DND、SSE/Atom/WebPush/Bark/ntfy/IM
    │   ├── jobs.py                      # 统一 lifespan 生命周期 + 持久化 scheduled_runs + 清理豁免
    │   └── main.py                      # 全部 HTTP/SSE 路由、鉴权挂载、优雅停机 SSE 退出
    ├── web/                             # 无构建原生前端（iOS Safari PWA + macOS Web 优化）
    │   ├── index.html                   # 新增 Apple PWA meta、登录浮层、铃铛收件箱、精读设置面板
    │   ├── app.js                       # 会话态、送精读按钮/状态徽章、SSE 红点、Web Push 订阅引导、多行方向
    │   ├── sw.js                        # [新增] Service Worker（Push 接收 + notificationclick 深链跳转）
    │   ├── manifest.webmanifest         # standalone PWA 配置
    │   ├── style.css / icon*.png / fonts/ / vendor/
    └── tests/                           # 完整自动化测试套件（pytest + Mock AcadeMate v2 Server）
        ├── mock_academate.py            # 完整模拟 v2 auth/libraries/events/changes/annotations/maps/migrations
        ├── test_security.py             # 鉴权、CORS/CSRF、分域 Token、Nonce 单次防重放
        ├── test_bridge_forward.py       # refresh_pending 崩溃安全、导入幂等、自动预热与硬配额
        ├── test_bridge_reverse.py       # reset 水印顺序、防 GET->UPDATE 循环、删除清理、版本监控
        ├── test_taste_rank.py           # Per-Anchor Z-score、双通道融合、多样性配额、纯只读、切代
        └── test_notify.py               # 零 seen 写入、多端点回执、DND、脱敏、TG/ntfy/Atom/WebPush
```

---

## 4. 跨系统接口契约（严格对齐源码）

### 4.1 AcadeMate 认证与崩溃安全续期（`bridge.py`）
核实 `v2_auth.py:147-170,383,401`、`client_sessions.py:44-46,499` 与 `client.py:404`：
- **坚持使用 Native Client Session**：`IntegrationToken` 白名单不含 `/events`、`/changes`、`/reading-state`、`/annotations`、`/visual-map` 及写接口。
- **单绑定身份边界**：持久化 `bound_identity = "{server_id}:{user_id}:{workspace_id}"`；重绑到不同身份需显式确认并清空旧身份的全部衍生数据（`paper_links`、`paper_link_libraries`、`bridge_operations`、`annotation_index`、AcadeMate 来源 `taste_anchors`、`paper_author_edges`、`digest_items.private_context`）。
- **请求头与字段契约**：
  - `POST /api/v2/auth/sessions` 与 `POST /api/v2/auth/refresh` 使用独立的无鉴权 HTTP 客户端（**严禁携带 `Authorization` 或 Cookie**，`v2_auth.py:383` 会拒收），头为默认 `X-AcadeMate-Client-Transport: native`。
  - 持久化 `access_token`、`refresh_token`、`expires_at`、`refresh_expires_at`、`server_id`、`user_id`、`active_workspace_id`、`session_id`（不存明文密码），并查 `GET /api/v2/me/sessions` 获取 `current=true` 的 `expires_at` 作为 30 天 `family_expires_at`。
- **崩溃安全 `refresh_pending` 协议**：
  - 定时单飞刷新（普通 SSE 不续期 7 天 `IDLE_TTL`）；发刷新请求前原子落盘 `refresh_pending=true`，返回后校验 `server_id / user_id / session_id` 与新 `refresh_token` 非复用，再原子更新并置 `false`。
  - 若重启检测到 `refresh_pending==true`，**绝不重放旧 `refresh_token`**（避免触发全家吊销），直接切入 `reauth_required` 并推送 `SYSTEM` 通知；距 `family_expires_at` 提前 3 天同样发 `SYSTEM` 通知。

### 4.2 正向自动预热状态机
1. **配额原子预扣（`daily_budgets`）**：按配置 `TZ` 日期计数，默认 `max_prewarm_per_day = 5`。点击「送去精读」时先查缓存的上游 `automatic_translation_enabled`（来自 `GET /api/v2/settings/status`）：
   - 当 Radar 任一预热开关开启**或**上游开启自动翻译时，在导入前先原子预扣 1 份每日预热配额（仅在远程明确返回非变更错误如 400/401/422 时退还）；超额返回 `409 BUDGET_EXCEEDED`，UI 弹窗提示用户确认后传 `force=true` 放行。
2. **操作意图持久化（`bridge_operations`）与幂等键**：
   - 发请求前落盘 `pending` 意图记录；网络重试复用原 `Idempotency-Key`；显式重新添加曾从 AcadeMate 移除的论文时递增 `attempt_seq` 生成新 key（因 `libraries.py:370-373` 重放原 key 不会恢复已移除条目）。
3. **导入后立即对账 + 多事件推进**：
   - 在导入返回后、启动恢复时、以及收到 `job` / `paper` 变更事件时，执行幂等 `reconcile_paper_link(academate_paper_id)`，兼容历史回执（`created=false`）、已就绪阶段（`READING_READY / SEMANTIC_READY / KNOWLEDGE_READY`）与 PDF-only fallback。
   - 到达 `READING_READY+` 后自动预热（先查已存在状态防重复触发）：
     - 若上游未开启自动翻译且 Radar `auto_prewarm_translation=true`，且无已成功的 `translate_remaining` 记录 → `POST /api/v2/papers/{paper_id}/translations/remaining`；
     - 若 `auto_prewarm_visual_map=true`，且 `GET /api/v2/papers/{paper_id}/visual-map` 返回 `configured=true` 且无 `READY/IN_PROGRESS` 理解图 → `POST /api/v2/papers/{paper_id}/visual-map`。

### 4.3 反向 SSE 消费、防循环与无漏 Reset 恢复
1. **事件分派**：
   - `job` → `GET /api/v2/jobs/{resource_id}` → `reconcile_paper_link(paper_id)`；
   - `paper` → 若已映射则 `reconcile_paper_link(resource_id)`；
   - `library_item` → `GET /api/v2/library-items/{resource_id}`：
     - 若返回 `404/403`（被删除或撤权）：清理对应 `paper_links`、`paper_link_libraries`、`annotation_index`、衍生 `taste_anchors`、`paper_author_edges` 并清空 `digest_items.private_context`；
     - 否则更新 `is_favorite`（workspace 级）、`reading_status` 与文库归属；若是 AcadeMate 手动导入的新论文，反向水合至 `papers` + `paper_embeddings`（触发 FTS5 与 `INDEX.reload()`）；
   - `reading_state` → `GET /api/v2/me/library-items/{resource_id}/reading-state`，**仅当 `revision > 0` 且 `updated_at IS NOT NULL`** 写入 `progress_observed=1`；
   - `annotation`（**强制修订号过滤防 GET→UPDATE 死循环**）：
     - 对比 `annotation_index(annotation_id, last_revision, content_hash)`：已知 ID 且事件 `revision <= last_revision` **必须跳过**；`revision > last_revision` 仅拉对应单篇；未知 ID 防抖 5 秒后优先查近期活跃论文并辅以 30 分钟低频差量对账；
     - 提取锚点（**排除 `AI_RESPONSE`**）：`is_highlighted=true` + `selector.exact_quote` → `hl:{ann_id}`；`comments[]` → `cmt:{cmt_id}`；`annotation_type=="AI_QUESTION"` 且 `creator_type=="USER"` → `qa:{ann_id}`；同步清理被删除的批注锚点；
   - `bibliography`：首次 `READING_READY+` 后拉取 `GET /api/v2/papers/{paper_id}/bibliography` 缓存至 `paper_author_edges`（按角色过滤 `author`、单篇去重，且**仅在论文有正向用户互动时才激活打分贡献**）。
2. **原子 Reset 恢复**（覆盖初始 HTTP `410` 与流内 SSE `event: reset`）：
   - **先调 `GET /api/v2/changes?reset=true` 取水印 `W0`** → 遍历全部选定文库全部分页 → 水合 `reading-state` / `annotations` 并清理已删/失权数据 → 从 `W0` 循环调 `GET /api/v2/changes?cursor=W0` 追平并发变更（若期间 `W0` 失效则重启，最多 3 次）→ 同事务原子落盘状态与游标。
3. **独立版本监控**：每日 1 次（并发 ≤ 2）对有批注/收藏的论文调 `GET /api/v2/libraries/{library_id}/items/{item_id}/arxiv-versions?check=true`（`v2_libraries.py:412`），按 `(arxiv_id, target_version)` 去重生成 S 级版本提醒。

---

## 5. 数据库扩展 Schema（基于 `paperscroll.db`）

```sql
-- 1. 跨系统映射（paper_links 存多版本；原表 papers 始终维护最新版本供刷卡展示）
CREATE TABLE IF NOT EXISTS paper_links (
  bound_identity TEXT NOT NULL,
  arxiv_id TEXT NOT NULL,
  arxiv_version TEXT NOT NULL,
  academate_paper_id TEXT NOT NULL,
  library_item_id TEXT NOT NULL,
  source_origin TEXT NOT NULL,           -- 'radar' | 'academate_manual'
  processing_stage TEXT DEFAULT '',
  reading_status TEXT DEFAULT 'UNREAD',
  is_favorite INTEGER DEFAULT 0,         -- workspace 级收藏
  progress REAL,                         -- NULL = 未观测
  progress_revision INTEGER DEFAULT 0,
  progress_observed INTEGER DEFAULT 0,
  progress_updated_at TEXT,
  user_ann_count INTEGER DEFAULT 0,      -- 不含 AI_RESPONSE
  user_qa_count INTEGER DEFAULT 0,
  map_ready INTEGER DEFAULT 0,
  bib_synced INTEGER DEFAULT 0,
  last_version_checked_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (bound_identity, academate_paper_id),
  UNIQUE (bound_identity, library_item_id)
);
CREATE INDEX IF NOT EXISTS idx_paper_links_arxiv ON paper_links(arxiv_id);

-- 2. 多文库归属
CREATE TABLE IF NOT EXISTS paper_link_libraries (
  bound_identity TEXT NOT NULL,
  library_item_id TEXT NOT NULL,
  library_id TEXT NOT NULL,
  PRIMARY KEY (bound_identity, library_item_id, library_id)
);

-- 3. 崩溃安全的写操作日志
CREATE TABLE IF NOT EXISTS bridge_operations (
  op_id TEXT PRIMARY KEY,
  bound_identity TEXT NOT NULL,
  arxiv_id TEXT NOT NULL,
  arxiv_version TEXT,
  academate_paper_id TEXT,
  op_type TEXT NOT NULL,                 -- 'import' | 'visual_map' | 'translate_remaining'
  idempotency_key TEXT UNIQUE NOT NULL,
  remote_job_id TEXT,
  status TEXT NOT NULL,                  -- 'pending' | 'submitted' | 'succeeded' | 'failed'
  attempts INTEGER DEFAULT 0,
  last_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- 4. 批注修订索引（阻断 GET->UPDATE 死循环）
CREATE TABLE IF NOT EXISTS annotation_index (
  bound_identity TEXT NOT NULL,
  annotation_id TEXT NOT NULL,
  academate_paper_id TEXT NOT NULL,
  last_revision INTEGER NOT NULL,
  content_hash TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (bound_identity, annotation_id)
);

-- 5. 细粒度 Taste 锚点
CREATE TABLE IF NOT EXISTS taste_anchors (
  id TEXT PRIMARY KEY,                   -- 'topic:{slug}' | 'hl:{ann_id}' | 'cmt:{cmt_id}' | 'qa:{ann_id}'
  bound_identity TEXT,
  kind TEXT NOT NULL,                    -- 'topic' | 'highlight' | 'comment' | 'ai_question'
  arxiv_id TEXT,
  academate_paper_id TEXT,
  paper_title TEXT,
  text TEXT NOT NULL,
  weight REAL NOT NULL DEFAULT 1.0,
  active INTEGER DEFAULT 1,
  updated_at TEXT NOT NULL
);

-- 6. 多代向量与按代次隔离的 Per-Anchor 校准统计（首次启动自动从 legacy papers.emb 回填默认代次）
CREATE TABLE IF NOT EXISTS embedding_generations (
  gen_id TEXT PRIMARY KEY,               -- 如 'minilm-l12-v2:384:v1'
  model_id TEXT NOT NULL,
  dim INTEGER NOT NULL,
  text_schema TEXT NOT NULL,
  status TEXT NOT NULL,                  -- 'building' | 'active' | 'retired'
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paper_embeddings (
  gen_id TEXT NOT NULL,
  arxiv_id TEXT NOT NULL,
  emb BLOB NOT NULL,
  PRIMARY KEY (gen_id, arxiv_id)
);
CREATE TABLE IF NOT EXISTS anchor_embeddings (
  gen_id TEXT NOT NULL,
  anchor_id TEXT NOT NULL,
  emb BLOB NOT NULL,
  ref_mean REAL,                         -- 该代次全窗口参考池均值 μ_k
  ref_std REAL,                          -- 该代次全窗口参考池标准差 σ_k
  ref_count INTEGER DEFAULT 0,
  stats_updated_at TEXT,
  PRIMARY KEY (gen_id, anchor_id)
);

-- 7. 带溯源的作者亲和度（正向互动解锁，删除可逆）
CREATE TABLE IF NOT EXISTS paper_author_edges (
  bound_identity TEXT NOT NULL,
  academate_paper_id TEXT NOT NULL,
  author_norm TEXT NOT NULL,
  display_name TEXT NOT NULL,
  edge_kind TEXT NOT NULL,               -- 'paper_author' | 'cited_author'
  PRIMARY KEY (bound_identity, academate_paper_id, author_norm, edge_kind)
);

-- 8. LLM Taste Judge 缓存
CREATE TABLE IF NOT EXISTS llm_judgments (
  arxiv_id TEXT NOT NULL,
  paper_version INTEGER NOT NULL,
  provider TEXT NOT NULL,
  model TEXT NOT NULL,
  rubric_hash TEXT NOT NULL,
  taste_gen_hash TEXT NOT NULL,
  score REAL NOT NULL,
  reason_zh TEXT NOT NULL,
  tags_json TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY (arxiv_id, paper_version, provider, model, rubric_hash, taste_gen_hash)
);

-- 9. 推送收件箱、多端点配置与按端点送达回执
CREATE TABLE IF NOT EXISTS digest_items (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  dedup_key TEXT UNIQUE NOT NULL,
  tier TEXT NOT NULL,                    -- 'S' | 'A' | 'SYSTEM'
  reason_kind TEXT NOT NULL,
  arxiv_id TEXT,
  title TEXT NOT NULL,
  public_summary TEXT NOT NULL,          -- 仅公开元信息，可外发
  private_context TEXT,                  -- 仅认证后 Radar UI 展示
  action_url TEXT,
  read_at TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notification_endpoints (
  endpoint_id TEXT PRIMARY KEY,          -- 'webpush:{hash}' | 'bark:iphone' | 'ntfy:main' | 'tg:12345'
  channel TEXT NOT NULL,
  label TEXT NOT NULL,
  config_enc TEXT NOT NULL,
  tiers_json TEXT NOT NULL,
  enabled INTEGER DEFAULT 1,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS delivery_receipts (
  digest_seq INTEGER NOT NULL,
  endpoint_id TEXT NOT NULL,
  status TEXT NOT NULL,                  -- 'pending' | 'accepted_by_provider' | 'failed' | 'suppressed_dnd'
  attempts INTEGER DEFAULT 0,
  next_attempt_at TEXT,
  last_error TEXT,
  sent_at TEXT,
  PRIMARY KEY (digest_seq, endpoint_id)
);

-- 10. 运维、配额与安全状态
CREATE TABLE IF NOT EXISTS daily_budgets (
  budget_date TEXT NOT NULL,             -- 按配置 TZ 的 YYYY-MM-DD
  category TEXT NOT NULL,                -- 'prewarm' | 'llm_judge'
  used INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (budget_date, category)
);
CREATE TABLE IF NOT EXISTS api_tokens (
  token_id TEXT PRIMARY KEY,
  label TEXT NOT NULL,
  scope TEXT NOT NULL,                   -- 'feed:read' | 'digest:read'
  token_hash TEXT UNIQUE NOT NULL,
  revoked_at TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS action_nonces (
  nonce TEXT PRIMARY KEY,
  expires_at TEXT NOT NULL,
  consumed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scheduled_runs (
  job_name TEXT NOT NULL,
  run_bucket TEXT NOT NULL,
  ran_at TEXT NOT NULL,
  PRIMARY KEY (job_name, run_bucket)
);
CREATE TABLE IF NOT EXISTS bridge_state (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
```

- **清理豁免**（`jobs.py:57-58`）：保留所有 `interactions` 互动论文、`id IN (SELECT arxiv_id FROM paper_links)`、以及近 30 天仍在 `digest_items` 中的论文。

---

## 6. Taste 引擎数学模型（`taste.py` + `rank.py`）

### 6.1 信号分层权重（时间衰减 $\lambda(\Delta t) = \exp(-\Delta t / 30)$）
| 信号来源 | 触发条件 | 权重 $w$ |
|---|---|---|
| AcadeMate 用户深度批注 | `user_ann_count ≥ 3` 或 `user_qa_count ≥ 2` | `+2.2 ~ +2.8` |
| AcadeMate 轻度批注 / 工作区收藏 | `1 ≤ user_ann_count ≤ 2` 或 `is_favorite = 1` | `+1.3` |
| AcadeMate 已观测完读 | `progress_observed = 1` 且 `progress ≥ 0.7` | `+2.0` |
| PaperScroll 显式互动 | `comment` / `save` / `like` | `+1.3 / +1.0 / +0.7` |
| PaperScroll 隐式停留 | `events` 中 `dwell ≥ 15s` 且无 `hide` | `+0.2` |
| PaperScroll 负反馈 | 连续 `skip`（`< 1.5s`） / `hide` | `-0.08 / -0.5` |
| 导入弃读惩罚（默认关闭） | `enable_abandoned_import_penalty=true` 且 `progress_observed=1` 且 `progress < 0.1` 满 7 天 | `-0.25` |

### 6.2 Per-Anchor Z-score + 宏观/句级双通道软饱和融合 + 展示层多样性
1. **Per-Anchor Z-score 标准化**：每个锚点 $q_k$ 在当前 `active_gen_id` 的全窗口参考池上预计算 $\mu_k, \sigma_k$（存于 `anchor_embeddings`），计算 $z_{i,k} = \frac{\cos(m_i, q_k) - \mu_k}{\sigma_k + \epsilon}$——泛泛背景句自动归平，精准提问命中直冲高显著度。
2. **宏观 / 句级双通道软饱和融合**：
   - **宏观通道 $Z_{\text{macro}}(i)$**：多行 Topic + 加权正向论文聚类簇（≤ 6 簇）的标准化 MaxSim；
   - **句级通道 $B_{\text{micro}}(i)$**：对去重合并后（`cos > 0.92` 合并）的活跃句级锚点（取时间衰减与类型加权 Top 40：`AI_QUESTION` > `comment` > `highlight`）计算显著增益并做对数软饱和：
     $$B_{\text{micro}}(i) = \gamma_k \cdot \ln\!\big(1 + \max(0,\, z_{i,k^*} - \tau)\big),\quad \tau = 2.0$$
   - 对 `AI_QUESTION` 锚点单独保留 `raw_qa_cos` 与 `qa_z`，达到极高显著度（如 `qa_z ≥ 3.5` 且 `raw_qa_cos ≥ 0.72`）时允许单通道强提权并进入 S 级推送评估；
   - **总分**：$S_{\text{sem}}(i) = Z_{\text{macro}}(i) + B_{\text{micro}}(i) - \beta \cdot \max(0, Z_{\text{neg}}(i))$，再叠加 BM25、新鲜度、会议成色、开源代码加分、负向屏蔽词罚分与经正向互动解锁的作者亲和度。
3. **展示层多样性配额与纯只读评分器**：
   - `TasteSnapshot` 在评分前构建；`score_candidates(snapshot, ...)` **零数据库写入、零随机噪声（确定性）**，供推送与测试复用；
   - 交互式 `feed()` 施加每批 6 张卡中同一锚点簇 ≤ 2 篇、纯句级拉起槽位 ≤ 2 篇的多样性控制，再混入 Gumbel 探索与邻近探索卡，并写入 `seen`；`why.top` 基于稳定参考池计算。
4. **可选二阶段 LLM Judge**：每日仅对确定性粗排 Top N（默认 ≤ 25）执行，受 `daily_budgets('llm_judge')`、并发/Token/超时硬限制与纯 CPU 自动降级保护，默认不外发私人批注。

---

## 7. 推送渠道与 iOS / macOS 前端交互

### 7.1 三类分层推送渠道（全渠道默认仅外发 `public_summary`）
- **类型 A（纯私有直连，零第三方中继）**：
  1. **Digest SSE 实时流 + 站内收件箱**：`GET /api/digest/events`（响应停机信号优雅退出）、`GET /api/digest/inbox`、`POST /api/digest/{seq}/read`；
  2. **私有认证 Atom RSS Feed**：`GET /api/digest/feed.atom`（需可吊销 `feed:read` Token，无缝对接 iOS/macOS 上的 NetNewsWire / Reeder / Follow；默认省略受鉴权内网图片）。
- **类型 B（Apple 生态原生系统弹窗，经浏览器/APNs 中继）**：
  1. **iOS 16.4+ / macOS Safari PWA Web Push（VAPID）**：`web/sw.js` 接收加密推送，点击 `notificationclick` 打开或聚焦 `/p/{arxiv_id}`；前端检测非 standalone 模式时在设置页展示「Safari 分享 → 添加到主屏幕」引导；按 `notification_endpoints` 独立追踪多台 Apple 设备；
  2. **Bark（支持自建 Bark Server 或官方端）**：原生 APNs 即时唤醒，支持 `group=PaperLoom`、`level=timeSensitive`（S 级）、点击直达 `/p/{arxiv_id}` 或 AcadeMate 精读页；
  3. **自托管 `ntfy`（可选 `--profile push`）**：支持客户端侧 POST 签名动作按钮一键触发「送去精读」（注明 iOS 即时唤醒经上游 APNs 中继）。
- **类型 C（可选外部 IM / 邮件，默认关闭、默认脱敏）**：
  - **SMTP 邮件日报**；
  - **Telegram Bot**（出站 Long Polling `getUpdates`，无需公网入站 Webhook，校验 `allowed_chat_ids`，支持 Inline Button 一键送精读）；
  - **飞书**（自定义群 Webhook 仅支持 URL 跳转按钮；交互回调仅支持应用机器人长连接模式）。

### 7.2 Radar 新增 HTTP API 清单（兼容原有 `/api/*`）
| 方法与路径 | 鉴权要求 | CSRF 校验 | 用途 |
|---|---|---|---|
| `POST /api/auth/login` · `POST /api/auth/logout` · `GET /api/auth/status` | 公开 / 会话 | 写接口验 Origin | 认证模式登录态管理 |
| `GET / POST / DELETE /api/auth/tokens` | 会话 | 写接口验 Origin | 生成/吊销 `feed:read` / `digest:read` 分域 Token |
| `GET /api/bridge/status` · `POST /api/bridge/bind` · `POST /api/bridge/unbind` | 会话 | 写接口验 Origin | 绑定/解绑 AcadeMate 账号（不存明文密码） |
| `GET /api/bridge/libraries` · `PUT /api/bridge/config` | 会话 | 写接口验 Origin | 选择目标文库、预热开关与每日配额 |
| `POST /api/bridge/send/{arxiv_id}` | 会话 | 验 Origin | 显式「送去精读」（导入 + 自动预热，`force` 覆盖配额） |
| `POST /api/bridge/sync` | 会话 | 验 Origin | 手动触发一次反向对账 / 版本检查 |
| `POST /api/actions/import` | HMAC + 单次 Nonce | 豁免（非 Cookie） | ntfy 等远程签名 POST 按钮回调「送去精读」 |
| `GET /api/digest/inbox` · `POST /api/digest/{seq}/read` | 会话 或 `digest:read`（仅读） | 写接口验 Origin | 站内收件箱读取与标已读 |
| `GET /api/digest/events` | 会话 或 `digest:read` | — | SSE 实时推送流（支持 `Last-Event-ID` / `cursor`） |
| `GET /api/digest/feed.atom` | 会话 或 `feed:read` | — | 私有认证 Atom 订阅流 |
| `GET / POST / DELETE /api/notify/endpoints` · `GET /api/notify/vapid` | 会话 | 写接口验 Origin | 管理 Web Push / Bark / ntfy / TG / SMTP 端点与测试推送 |
| `POST /api/taste/rebuild-embeddings` | 会话 | 验 Origin | 后台构建新 Embedding 代次并原子切换 |

---

## 8. 分阶段实施路线与自动化验收矩阵

| 阶段 | 核心交付 | 自动化测试与验收标准 |
|---|---|---|
| **Phase 0：脚手架、安全与生命周期** | 创建 `paperloom/` 目录结构（移除 Android `app/`）、`deploy/` 硬件无关模板、`security.py`、`run.py` 文件锁、`db.py` 增量表与 legacy 迁移、FastAPI `lifespan` 优雅启停 | `test_security.py` 全绿：非回环无认证拒启、CORS/Origin CSRF 拦截、分域 Token 越权 `403`、HMAC Nonce 单次消费、密钥 AES-GCM 加解密、日志脱敏 |
| **Phase 1：正向自动预热与崩溃安全认证** | `bridge.py` 认证/续期（`refresh_pending` + `family_expires_at`）、`bridge_operations`、`daily_budgets` 预热配额护栏、导入后立即对账 + 自动触发全文翻译与理解图；前端 iOS Safari PWA meta、登录页、「送去精读」按钮与状态徽章 | `test_bridge_forward.py` 全绿：`Authorization` 头隔离、`refresh_pending` 崩溃不重放旧 token、历史回执收敛、上游自动翻译计入硬预算、配额超限 `409` 与 `force=true` |
| **Phase 2：反向 SSE 闭环与双通道 Taste** | `bridge.py` SSE 消费 + 水印优先 `reset=true` 恢复 + `annotation_index` 防循环 + 批注抽取（排除 `AI_RESPONSE`）+ 删权清理 + 反向水合与清理豁免；`taste.py` / `rank.py` / `embed.py` 实现 Per-Anchor Z-score 双通道融合、多样性配额、纯只读确定性评分、多代原子向量切换 | `test_bridge_reverse.py` & `test_taste_rank.py` 全绿：GET→UPDATE 不死循环、reset 并发零漏事件、泛泛背景句归平 + 精准 `AI_QUESTION` 强召回、批注槽位多样性、纯只读零写校验、切代原子回滚 |
| **Phase 3：iOS/macOS 推送与版本监控** | `notify.py` 事务入队 + 多端点回执 + DND 补发 + `scheduled_runs`；SSE/收件箱、iOS/macOS Safari Web Push（`sw.js` + VAPID）、Bark、Atom Feed、ntfy、可选 TG Long Polling / SMTP / 飞书；独立 `arxiv-versions?check=true` 版本监控 | `test_notify.py` 全绿：零写入 `seen`、多设备独立回执、DND 抑制与到期补发、全通道零泄露 `private_context`、版本更新 S 级去重、SSE 停机优雅退出 |
| **Phase 4：LLM Judge、冷启动与备份工具** | 受限预算二阶段 LLM Judge（完整缓存键 + 降级回退）；`deploy/scripts/cold_start.py`；可选 Radar 侧 `SOURCE` 批注迁移预览/复制弹窗；WAL 安全 `backup.sh` 与完整 `README.md` | 端到端 Mock 联调全绿；LLM 超时/超额自动回退 CPU 排序；冷启动脚本幂等可重复运行；备份恢复演练通过 |

---

## 9. 执行门禁（Execution Gate）

本计划已完成架构收敛、代码契约核实与部署硬件解耦。确认本计划后，将按 **Phase 0 → Phase 1 → Phase 2 → Phase 3 → Phase 4** 顺序在 `paperloom/` 下逐阶段编码、编写自动化 `pytest` 测试套件并逐项验证通过。
