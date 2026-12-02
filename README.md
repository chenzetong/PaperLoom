# PaperLoom

面向 **iOS（Safari PWA）+ macOS** 的一体化自托管科研产品：集 **个性化论文发现（`/`）**、**每日精选与雷达推送中心（`/briefing`）**、**统一精读文库与三栏精读室（`/read` & `/read/{id}`）** 以及 **四标签统一设置控制中心（`/settings`）** 于单一域名、单一登录边界与同一套暖纸面/夜读印刷期刊视觉体系之中。

## 四大核心模块与无缝闭环
1. **发现主页（`/`）**：基于官方 **arXiv OAI-PMH 2.0 (`arXivRaw`)** 每日增量水位抓取（按 `v1` 首次提交时间过滤，规避旧 API 403 限流与历史改档噪音）与 Per-Anchor Z-score 双通道多兴趣排序；顶部「今日脉搏条」即时联动未读精选简报与正在精读的论文，macOS 支持键盘快捷键（`j/k` 翻篇、`Enter` 进精读、`l/s` 喜欢收藏），iOS 支持整屏滑动流与下拉换一批。
2. **精选简报与推送中心（`/briefing`）**：不再把推送藏在弹窗里，而是作为一级产品视图呈现每日 A 级精选、S 级雷达直击与精读论文新版提醒——每张简报卡片直接融合论文关键图、品味溯源、LLM 精排评语、实时精读就绪状态（理解图就绪/双语可精读/预热中/阅读进度）与投递状态，点击一键进入站内精读室或升级新版并迁移批注。
3. **精读文库与三栏精读室（`/read` & `/read/{id}`）**：
   - `/read` 整合「正在精读（按文集/关键词/状态筛选 + 新建文集 + 移除）」「发现收藏与 BibTeX/Markdown/CSV/JSON 导出」「品味批注墙」三大视图。
   - `/read/{id}` 为三栏印刷期刊精读室（目录 / 双语·原文·译文正文 / 理解图·批注AI·参考文献），内置实时「品味闭环贡献条」、arXiv 新版本检测与跨版本批注迁移向导；划词划线、批注、AI 提问与真实阅读进度自动写回并实时校准发现流与每日精选。
4. **统一设置与 AI/精读引擎控制中心（`/settings`）**：
   - **品味与发现源**：多行课题兴趣槽、正负关键词、批量粘贴 arXiv ID/链接/BibTeX 导入种子论文（OAI-PMH `GetRecord` 自动拉取）、arXiv 类目、OAI 增量水位诊断与留存策略。
   - **推送与每日简报**：刊发时间、勿扰时段、iOS/macOS Web Push、Bark / ntfy / Telegram / 飞书、私有 Atom RSS 与最近投递健康记录。
   - **AI 与精读引擎**：一站式配置统一 AI 模型（原生支持 **OpenAI 兼容网关**、`openai`、`deepseek`、`glm`，同步下发至精读翻译/理解图/AI问答与发现精排 Taste Judge）、一键连通性测试与引擎状态诊断、翻译提示词、理解图自定义问题库、预热配额、文集管理与首次激活引导——无需打开任何外部引擎前端。
   - **外观、令牌与安全**：暖纸面/夜读灯主题、字号、卡片密度、只读 API 令牌管理与会话退出。

## 单域名部署（推荐 Docker Compose）
```bash
cd deploy
cp .env.example .env
# 编辑 .env：填写 RADAR_PASSWORD_HASH、单域名 RADAR_PUBLIC_ORIGIN/ALLOWED_ORIGINS
# 可选填写 ACADEMATE_AUTO_PASSWORD 以实现启动自动连接内部精读引擎
docker compose up -d --build

# 启用单域名 HTTPS（仅需暴露一个 paperloom.example.com）：
cp Caddyfile.example Caddyfile
docker compose --profile caddy up -d --build
```
- 内部精读引擎通过 `deploy/academate.Dockerfile` 轻量叠加 OpenAI 兼容适配层（基于 `${ACADEMATE_IMAGE:-academatepaper/server:local}` 秒级构建，不修改上游镜像源码），仅在 Docker 内网 `paperloom-net` 运行，无需对外暴露 8443/9443 端口；首次初始化、AI 密钥配置与连通性测试均可直接在 PaperLoom `设置 → AI 与精读引擎` 中完成。
- 已有部署升级只需执行 `git pull && cd deploy && docker compose up -d --build`。
- 如需单机直接运行后端（Linux / macOS）：
```bash
cd radar
uv sync
uv run python run.py
```

## 冷启动、备份与测试
- **冷启动同步**：`cd radar && uv run python ../deploy/scripts/cold_start.py --api-url http://127.0.0.1:8765`
- **WAL 安全备份**：`PAPERLOOM_DATA=/path/to/data bash deploy/scripts/backup.sh /path/to/backups`
- **全量校验**：
```bash
cd radar
uv sync --extra dev
uv run ruff check
uv run pytest -v
```

## 许可证与致谢
本项目基于 MIT 协议开源，发现与品味引擎演进自 [yanggoumao2/paperscroll](https://github.com/yanggoumao2/paperscroll)（MIT），精读引擎经由公开 `/api/v2/*` API 零侵入对接 [friskit-china/academate-paper-server](https://github.com/friskit-china/academate-paper-server)（MIT）。
