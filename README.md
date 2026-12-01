# PaperLoom（PaperScroll × AcadeMate）

面向 **iOS（Safari PWA）+ macOS** 的自托管科研闭环系统：
- **Radar（基于 [PaperScroll](https://github.com/yanggoumao2/paperscroll) 演进）**：arXiv 每日抓取、Per-Anchor Z-score 双通道多兴趣 Taste、分级主动推送（SSE 收件箱 / Safari PWA Web Push / Bark / Atom RSS / 可选 ntfy·Telegram·SMTP·飞书）与 AcadeMate 双向桥接。
- **AcadeMate（原版 [AcadeMate Paper Server](https://github.com/friskit-china/academate-paper-server)，上游零侵入）**：LaTeX 编译、双语精译、论文理解图与句级划线/提问精读工作台。

## 核心闭环
1. **品味初始化与种子导入**：支持多行独立课题槽、正负关键词，以及在「设置页」直接批量粘贴 **arXiv ID / arXiv 链接 / BibTeX** 一键导入种子论文（自动拉取元数据、算向量并豁免清理），并可可视化配置可选的 **LLM Taste Judge 审稿宣言**。
2. **正向自动预热**：卡片 `喜欢/收藏`（0 元）与显式 **「送去精读」** 分离；点击「送去精读」触发幂等导入并自动预热编译、全文双语翻译与论文理解图（带每日硬配额护栏）。
3. **反向真信号校准**：订阅 AcadeMate `GET /api/v2/events` SSE 变更流（含水印优先 `reset=true` 恢复与修订号防循环保护），把用户划线、评论、AI 提问（排除 `AI_RESPONSE`）、工作区收藏与参考文献回灌至双通道多兴趣 Taste 引擎。
4. **版本监控与推送**：独立监控精读论文的 arXiv 版本更新，全通道通知 Payload 默认仅外发公开元信息（`public_summary`），私人批注溯源与 Judge 理由仅在认证打开 Radar 后展示。

## 运行方式（部署硬件无关）

### 方式 A：直接运行 Radar（任意 Linux / macOS）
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

### 方式 B：Docker Compose 编排（Radar + AcadeMate，可选 Caddy / ntfy）
```bash
cd deploy
cp .env.example .env
# 编辑 .env，填写 RADAR_PASSWORD_HASH、域名与 AcadeMate 配置
docker compose up -d --build
# 若启用公网 Caddy 或自托管 ntfy：
# cp Caddyfile.example Caddyfile   # 修改域名并确认 .env 中 ACADEMATE_HTTPS_ANY_HOST=false
# docker compose --profile caddy --profile push up -d --build
```

## 冷启动与备份
- **冷启动导入 AcadeMate 历史库**：先在 Radar 设置页绑定 AcadeMate 账号；若 Radar 正在运行，请通过 HTTP API 触发（遵守单进程写锁）：
  ```bash
  cd radar && uv run python ../deploy/scripts/cold_start.py --api-url http://127.0.0.1:8765
  ```
  或在停止 Radar 后运行离线模式：`cd radar && uv run python ../deploy/scripts/cold_start.py`。
- **WAL 安全备份**：运行 `PAPERLOOM_DATA=/path/to/data bash deploy/scripts/backup.sh /path/to/backups`（若通过环境变量 `PAPERLOOM_MASTER_KEY` 注入主密钥，请同步独立备份该密钥）。

## 自动化测试
```bash
cd radar
uv sync --extra dev
uv run pytest
```

## 许可证与致谢
本项目基于 MIT 协议开源，Radar 模块演进自 [yanggoumao2/paperscroll](https://github.com/yanggoumao2/paperscroll)（MIT），并经由公开 v2 API 对接 [friskit-china/academate-paper-server](https://github.com/friskit-china/academate-paper-server)（MIT）。
