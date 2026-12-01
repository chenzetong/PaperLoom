# PaperLoom

面向 **iOS（Safari PWA）+ macOS** 的一体化自托管科研发现与精读闭环应用：主页为 **发现页（`/`）**，内置统一编排风格的 **精读工作台（`/read`）与三栏论文精读室（`/read/{id}`）**、**书房（`/library`）** 与 **设置（`/settings`）**，全站共享同一套温润纸面/夜读印刷期刊视觉语言与单一登录鉴权边界。

- **发现与品味引擎（演进自 [PaperScroll](https://github.com/yanggoumao2/paperscroll)，MIT）**：arXiv 每日抓取、Per-Anchor Z-score 双通道多兴趣 Taste、种子论文批量导入、可选 LLM Taste Judge 精排，以及分级主动推送（SSE 收件箱 / Safari PWA Web Push / Bark / Atom RSS / 可选 ntfy·Telegram·SMTP·飞书）。
- **内嵌精读工作台（零侵入对接 [AcadeMate Paper Server](https://github.com/friskit-china/academate-paper-server) `/api/v2/*`，MIT）**：PaperLoom 后端内置同源精读 BFF（`paperscroll/reader.py`），在统一纸面/夜读界面中直接提供 **双语对照 / 原文 / 译文切换、目录大纲、公式与图件安全沙箱代理、论文理解图（Paper Map）、划词划线、批注与 AI 问答、参考文献检索**；未绑定引擎或后台预热编译期间也会自动呈现同风格本地速览与编译进度视图。

## 统一界面与核心闭环
1. **主页即发现（`/`）**：macOS 桌面端呈现居中期刊纵栏 + 键盘快捷键（`j/k` 翻篇、`Enter` 进精读、`l/s` 喜欢收藏），iOS 端保留整屏滑动流与下拉换一批；顶部提供「继续精读」快捷入口，每张卡片一键直达站内精读室，无需跳出到割裂的第三方前端。
2. **站内精读工作台（`/read` & `/read/{id}`）**：
   - `/read` 汇总已精读/预热论文进度、近期批注溯源、arXiv ID/链接一键导入，以及来自发现页的待精读清单。
   - `/read/{id}` 为三栏印刷期刊精读室（桌面端：左侧目录 / 中间双语正文 / 右侧理解图·批注AI·文献；移动端：全屏沉浸正文 + 抽屉式目录与研读面板）。
   - 在精读室内的划线、批注、AI 提问与真实滚动阅读进度会**实时写回 AcadeMate 并同步更新本地 Taste 锚点与 `progress_observed`**。
3. **品味初始化与正向预热**：设置页支持多行独立课题槽、正负关键词、批量粘贴 **arXiv ID / 链接 / BibTeX** 导入种子论文，以及可选的 LLM Taste Judge 审稿宣言；显式送精读触发幂等导入并自动预热编译、全文双语翻译与理解图（带每日硬配额护栏）。
4. **安全与隐私边界**：全站同源鉴权（`AUTH_MODE=authenticated` / `trusted_loopback`）、SVG/PDF 资产代理强制 `X-Content-Type-Options: nosniff` + 严格 `sandbox` CSP 隔离；全通道外部推送默认仅发公开摘要（`public_summary`）。

## 运行方式（部署硬件无关）

### 方式 A：直接运行 PaperLoom（任意 Linux / macOS）
```bash
cd radar
uv sync
# 本机回环模式（默认 AUTH_MODE=trusted_loopback，配合私有网/反代请切 authenticated）
uv run python run.py
```

如需启用认证模式（非回环监听或经反向代理暴露时强制要求）：
```bash
export AUTH_MODE=authenticated
export RADAR_PASSWORD_HASH="$(uv run python -c "from paperscroll.security import hash_password; print(hash_password('replace-with-strong-password'))")"
export RADAR_PUBLIC_ORIGIN="https://feed.example.com"
export ALLOWED_ORIGINS="https://feed.example.com"
export TRUST_PROXY=true
uv run python run.py
```

### 方式 B：Docker Compose 编排（PaperLoom + AcadeMate，可选 Caddy / ntfy）
```bash
cd deploy
cp .env.example .env
# 编辑 .env，填写 RADAR_PASSWORD_HASH、域名与 AcadeMate 配置
docker compose up -d --build
# 若启用公网 Caddy 或自托管 ntfy：
# cp Caddyfile.example Caddyfile   # 修改域名并确认 .env 中 ACADEMATE_HTTPS_ANY_HOST=false
# docker compose --profile caddy --profile push up -d --build
```
> 提示：由于精读界面已完整内置在 PaperLoom 中，部署时通常只需对外暴露 PaperLoom 单个入口，AcadeMate 仅在内部网络作为精读计算与存储引擎运行即可。

## 冷启动与备份
- **冷启动导入 AcadeMate 历史库**：先在 PaperLoom 设置页绑定 AcadeMate 引擎；若服务正在运行，请通过 HTTP API 触发（遵守单进程写锁）：
  ```bash
  cd radar && uv run python ../deploy/scripts/cold_start.py --api-url http://127.0.0.1:8765
  ```
  或在停止服务后运行离线模式：`cd radar && uv run python ../deploy/scripts/cold_start.py`。
- **WAL 安全备份**：运行 `PAPERLOOM_DATA=/path/to/data bash deploy/scripts/backup.sh /path/to/backups`（若通过环境变量 `PAPERLOOM_MASTER_KEY` 注入主密钥，请同步独立备份该密钥）。

## 自动化测试
```bash
cd radar
uv sync --extra dev
uv run ruff check
uv run pytest -v
```

## 许可证与致谢
本项目基于 MIT 协议开源，发现与品味引擎演进自 [yanggoumao2/paperscroll](https://github.com/yanggoumao2/paperscroll)（MIT），精读引擎经由公开 `/api/v2/*` API 零侵入对接 [friskit-china/academate-paper-server](https://github.com/friskit-china/academate-paper-server)（MIT）。
