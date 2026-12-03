# PaperLoom

面向 **iOS（Safari PWA）+ macOS** 的一体化自托管科研工作台：**单容器、单数据库、零外部阅读引擎依赖**，集 **个性化论文发现（`/`）**、**每日精选与雷达推送中心（`/briefing`）**、**原生双语精读文库与三栏精读室（`/read` & `/read/{id}`）** 以及 **统一 AI 与设置控制中心（`/settings`）** 于单一域名与暖纸面/夜读印刷期刊视觉体系之中。

## 核心架构升级（PaperLoom 2.0）
1. **彻底去除外部 AcadeMate 边车依赖，重构为单容器统一架构**：
   - 不再需要多 GB 的 TeXLive / Next.js 外部精读容器、跨容器认证桥接与补丁镜像；发现、推送、精读、翻译、理解图、批注与品味闭环全部原生运行在同一进程与同一份 SQLite 数据库中。
   - 已有部署升级时自动无损迁移旧版 `paper_links` 与 `taste_anchors` 记录。
2. **原生双轨论文解析与零丢图插图管线**：
   - **主轨（2–5 秒）**：解析 arXiv 官方 HTML / ar5iv（LaTeXML），完整捕获 `<img>`、`<object type="image/svg+xml">`（如 DeepSeek-R1 等多面板 SVG 图）、内联 `<svg>` 与子图网格，并将全部插图安全清洗与标准化后本地缓存至 `/data/reader_assets/`（PDF/EPS 自动栅格化为高清 PNG，CMYK 自动转 RGB，SVG 去脚本并补全 `viewBox`，暗夜模式下固定使用纯白底板避免透明底黑字图表不可见）。
   - **自动 PDF 补图 + 全文 PDF 兜底**：若原 HTML 中某张插图缺失，自动调用内置 PyMuPDF 从官方 PDF 裁剪对应插图区域生成高清 PNG；无 HTML 版本论文自动切换至分栏感知 PDF 解析引擎，正文内还提供一键「PDF 补图」与「切 PDF 重解析」。
   - **本地化 KaTeX 0.19.1 数学排版**：零外部 CDN 依赖，中英双语段落、公式块、Booktabs 学术表格、理解图与 AI 问答均原生渲染出版级 LaTeX 数学公式。
3. **四大产品模块与实时品味闭环**：
   - **发现主页（`/`）**：基于官方 **arXiv OAI-PMH 2.0 (`arXivRaw`)** 逐类目增量水位抓取（按 `v1` 首次提交时间过滤，彻底规避旧查询接口 403 限流）与 Per-Anchor Z-score 多兴趣排序；支持 macOS 键盘流（`j/k`/`Enter`/`l`/`s`）与 iOS 下拉换一批。
   - **精选简报中心（`/briefing`）**：融合 S 级雷达直击、每日 A 级精选、LLM 精排评语、论文新版提醒、实时精读状态与多通道投递记录。
   - **精读文库与三栏精读室（`/read` & `/read/{id}`）**：支持双语「并排 / 上下」切换、顶部阅读进度条、图集缩放灯箱、**交互式 SVG 论文理解图（Paper Map）**、划词高亮/批注/上下文 AI 问答、参考文献一键导入与跨版本批注迁移；划线、批注、提问与阅读进度在同一事务中实时写入品味锚点。
   - **统一设置控制中心（`/settings`）**：一次配置统一 AI 网关（原生支持 `openai_compatible`、`openai`、`deepseek`、`glm` 及本地 Ollama/vLLM）与一键连通性测试，同时驱动精读翻译、理解图、AI 问答与发现精选精排。

## 单容器部署（推荐 Docker Compose）
```bash
cd deploy
cp .env.example .env
# 编辑 .env：填写 RADAR_PASSWORD_HASH、单域名 RADAR_PUBLIC_ORIGIN / ALLOWED_ORIGINS
docker compose up -d --build --remove-orphans

# 启用单域名 HTTPS（仅需暴露一个 paperloom.example.com）：
cp Caddyfile.example Caddyfile
docker compose --profile caddy up -d --build --remove-orphans
```
- 已有旧版部署升级只需执行 `git pull && cd deploy && docker compose up -d --build --remove-orphans`（`--remove-orphans` 会自动下线旧版 `paperloom-academate` 容器，同时完整保留 `radar-data` 数据卷）。
- 单机直接运行（Linux / macOS）：
```bash
cd radar
uv sync
uv run python run.py
```

## 冷启动、备份与校验
- **冷启动同步**：`cd radar && uv run python ../deploy/scripts/cold_start.py --api-url http://127.0.0.1:8765`
- **WAL 安全备份**：`PAPERLOOM_DATA=/path/to/data bash deploy/scripts/backup.sh /path/to/backups`
- **全量测试与静态检查**：
```bash
cd radar
uv sync --extra dev
uv run ruff check
uv run pytest -v
```

## 许可证与致谢
本项目基于 MIT 协议开源，发现与品味引擎早期演进自 [yanggoumao2/paperscroll](https://github.com/yanggoumao2/paperscroll)（MIT），数学排版使用本地化 [KaTeX](https://katex.org/)（MIT）。
