# CompanyKB · 公司知识库中台

一个给小团队用的**自托管知识库**：团队里所有 AI 客户端（Claude Code、Codex、Hermes、OpenClaw、WorkBuddy / CodeBuddy……）通过 MCP 共用同一个可检索、可写入、带权限与审计的知识库；图片与原件走一个轻量 HTTP 文件通道。

零外部服务：一个 SQLite 文件就是全部存储（FTS5 + jieba 中文分词），不用向量库、不用数据库服务器、不用 Docker。

```
┌──────────────┐   MCP (Streamable HTTP) :8788/mcp   ┌─────────────────────────────┐
│  AI 客户端    │ ──────────────────────────────────▶ │ kb.server                    │
│  Claude/Codex│ ◀────────────────────────────────── │  kb_search/read/write/…      │
│  Hermes/…    │                                     │  task_* 多人任务看板          │
└──────────────┘                                     │  SQLite(kb.sqlite/tasks)     │
┌──────────────┐   HTTP 文件通道 :8789               │  data/.versions 旧版留档      │
│  脚本 / curl  │ ──────────────────────────────────▶ │  logs/audit.jsonl 审计        │
└──────────────┘                                     └─────────────────────────────┘
```

## 特性

- **一套 token 管到底**：token 绑定「人 + 客户端」，角色 `reader / writer / admin`，可按库粒度授权；配置里标了 `readonly` 的库（默认 `sop`）拒绝写/删。
- **可恢复**：覆盖/删除前自动把旧版存到 `data/.versions/`；文件通道删除先进 `_trash/`，可用 HTTP 取回。
- **可审计**：所有 MCP 调用写 `logs/audit.jsonl`，文件通道写操作写 `logs/file-access.jsonl`。
- **多人协作任务看板**：`task_create / task_list / task_claim / task_note / task_done / task_stat`，支持依赖、认领、版本冲突检测；任务产物在 `agent_io/<task_id>/` 按约定目录交接。
- **灌库管线**：`扫描 → 清单确认 → 入库`；支持 docx / xlsx / xls / pptx / pdf / txt / md 解析，图片可接 OCR 缓存；凭据/财务类文件名自动不进索引。
- **Windows 一键运维**：`start_kb.ps1`（开机自启 + 15 分钟看门狗同一入口）、计划任务安装、每日备份、客户端一键接入、防火墙规则。

## 目录结构

| 路径 | 说明 |
|---|---|
| `config/kbs.json` | **知识库清单**（库名、中文名、用途说明、是否只读、自动归库正则）。首次部署按公司情况改这里即可 |
| `server/kb/` | MCP 服务：`server.py`（工具与鉴权）、`config.py`（路径与库配置）、`tokens.py`、`audit.py`、`tasks.py`、`providers/`（检索后端，默认 `local_fts`） |
| `server/file_server.py` | HTTP 文件通道（8789）：列目录/下载/上传/删除/回收站/取回 |
| `tools/admin.py` | 签发 / 列表 / 吊销 / 校验 token，查看知识库规模 |
| `tools/ingest/` | `kb_ingest.py` 灌库、`archive.py` 原件归档、`ocr_batch.py` / `ocr_pdf.py` 可选 OCR |
| `tools/smoke_mcp.py`、`tools/verify_p0..p5.py` | MCP 端到端冒烟与分阶段验收脚本 |
| `tools/audit_dashboard.py` | 生成单文件 HTML 协同看板（任务 + 审计日志） |
| `tools/agent_io.py` | 任务交接契约目录（`agent_io/`）的初始化与校验 |
| `scripts/` | 启停/看门狗/计划任务/备份/客户端接入/防火墙脚本 + `services.json` 服务清单 |
| `tests/` | 纯逻辑单测（分词、切块、路径安全、权限解析、任务依赖环、日志轮转、库配置） |
| `docs/` | [从零部署](docs/01-从零部署.md) · [客户端接入](docs/02-客户端接入.md) |

运行时目录（默认都在仓库根内，已在 `.gitignore` 中）：`data/`、`logs/`、`files/`、`inbox/`、`_trash/`、`agent_io/`、`backup/`、`.venv/`。

## 快速开始（Windows / PowerShell）

```powershell
# 1) 建虚拟环境，装依赖（Python 3.11+）
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2) 按公司情况改知识库清单（库名/中文名/说明/只读/自动归库正则）
notepad config\kbs.json

# 3) 签发第一枚管理员 token（明文只写进文件，不打印）
.\.venv\Scripts\python.exe tools\admin.py issue --name admin --role admin --kbs "*" --save data\.issued\admin.token

# 4) 起服务（8788 MCP + 8789 文件通道）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start_kb.ps1 -Force

# 5) 冒烟：healthz → 握手 → 调工具 → 匿名反例
.\.venv\Scripts\python.exe tools\smoke_mcp.py
```

看到 `tools/smoke_mcp.py` 全部 PASS 即部署成功。接下来：

- 让同事的电脑接入：`scripts\setup-kb-client.ps1 -Token <token> -Url http://<服务器IP>:8788/mcp`（详见 [docs/02-客户端接入.md](docs/02-客户端接入.md)）
- 开开机自启 + 看门狗：双击 `安装自启与看门狗.bat`（或 `scripts\install_tasks_elevated.ps1`）
- 放行局域网入站：管理员 PowerShell 跑 `scripts\add_firewall_rule.ps1`
- 备份到网盘/共享：`scripts\install_tasks.ps1 -BackupDest "\\server\share\kb-backup"`

## 知识库清单：`config/kbs.json`

```json
{
  "kbs": [
    { "name": "product", "label": "产品资料", "description": "……", "routing": ["产品|参数|说明书"] },
    { "name": "sop", "label": "流程与规范", "description": "……", "readonly": true, "routing": ["SOP|流程|规范"] }
  ]
}
```

| 字段 | 含义 |
|---|---|
| `name` | 英文标识，权限 `--kbs`、`kb_search(kb=…)`、`kb_write(kb=…)` 用它 |
| `label` | 中文名，接口的 `kb` 参数也接受中文名 |
| `description` | 给 AI 客户端看的用途说明（出现在工具描述与 `kb_list` 里） |
| `readonly` | `true` 时拒绝 `kb_write` / `kb_delete`；一般用于「真源在 git，只做检索镜像」的库 |
| `routing` | 灌库 `scan` 时按相对路径自动归库的正则列表，按顺序先匹配先用；不填则全部落 `common` |

内置默认 6 个库：`product` 产品资料、`sop` 流程与规范（只读）、`aftersale` 售后、`training` 培训、`marketing` 营销、`common` 公司公共。改完重启服务生效（`scripts\restart_kb.ps1`）。配置文件损坏时服务回退到内置默认，不会起不来。

## MCP 工具（8788，`/mcp`）

所有调用都要 `Authorization: Bearer <token>`。身份由 token 决定，`author` 不由模型填写。

| 工具 | 作用 | 主要参数 |
|---|---|---|
| `kb_search` | 关键词检索，返回命中片段与 `doc_id` | `query`、`kb`（可多个，不填=全部有权限的库）、`top_k`、`mode` |
| `kb_read` | 读全文（分页） | `doc_id`、`offset`、`max_chars` |
| `kb_write` | 新建或更新文档（writer/admin） | `title`、`content`、`kb`、`tags`、`doc_id`、`expected_version`、`overwrite` |
| `kb_delete` | 删除文档（writer/admin；删前留档） | `doc_id`、`expected_version`、`reason` |
| `kb_list` | 列文档 | `kb`、`prefix`、`updated_after`、`limit` |
| `kb_stat` | 规模与健康（各库文档数、provider、支持的检索模式） | — |
| `task_create` | 建任务（可带依赖 `depends_on`） | `title`、`body`、`kb`、`assignee`、`priority`、`depends_on` |
| `task_list` | 列任务（`ready_only` 只看可认领的） | `status`、`assignee`、`kb`、`ready_only` |
| `task_claim` | 认领任务（有依赖未完成会被拒） | `task_id`、`expected_version` |
| `task_note` | 给任务加进展备注 | `task_id`、`note` |
| `task_done` | 交付任务 | `task_id`、`result`、`artifacts` |
| `task_stat` | 看板概览（参与人、状态计数、流水） | `history_limit` |

`kb_search` 的返回值里始终带 `mode` / `mode_requested` / `degraded` / `provider_modes`：当前后端只支持 `keyword`，请求 `hybrid` / `vector` 会明确回 `degraded: true`，不会静默忽略。

## 命令行工具

| 用途 | 命令 |
|---|---|
| 签发 / 轮换 token | `python tools/admin.py issue --name "张三-claude" --role writer --kbs product,aftersale` |
| 查看 / 吊销 / 校验 | `python tools/admin.py list` · `revoke --name …` · `verify --token …` · `stats` |
| 灌库（推荐，先清单后入库） | `python tools/ingest/kb_ingest.py scan <目录> --out data/ingest-plan.json` → 人工看清单 → `apply data/ingest-plan.json` |
| 直接灌一个目录 | `python tools/ingest/kb_ingest.py dir <目录> --kb product` |
| 原件归档（索引≠备份） | `python tools/ingest/archive.py plan\|copy\|verify <源目录>`（默认归档到 `files/`） |
| 图片 OCR（可选） | `python tools/ingest/ocr_batch.py --list data/ocr-queue.txt --out data/ocr-cache.jsonl`（需装 `dabao_ocr` 引擎的 Python），再 `apply` 时带 `--ocr-cache` |
| MCP 冒烟 | `python tools/smoke_mcp.py [--url http://<ip>:8788/mcp] [--name admin]` |
| 分阶段验收（需先起服务） | `python tools/verify_p0.py` … `verify_p5.py` |
| 协同看板 | `python tools/audit_dashboard.py --open` |
| 任务交接目录 | `python tools/agent_io.py init\|check\|list <task_id>` |
| 数据库一致性快照 | `python scripts/backup_db.py --dest <目录>` |

灌库的自动归库、黑名单、排除名单都在 `kb_ingest.py` 头部有注释；不想让某些文件进知识库（比如个人资料），在 `data/exclude-list.json` 里加 `names` / `path_contains`，已删文档的 `doc_id` 加到 `doc_ids` 做墓碑防止重扫写回。

## 运维脚本（`scripts/`）

| 脚本 | 说明 |
|---|---|
| `start_kb.ps1` | 服务总管：按 `scripts/services.json` 拉起 8788 / 8789 并做健康检查；`-Force` 跳过 15 分钟节流（开机用）；`-CheckOnly` 只检查不拉起 |
| `restart_kb.ps1` | 重启全部（或 `-Port 8788` 只重启一个） |
| `services.json` | 服务清单：端口、启动参数、工作目录、日志、健康路径、进程匹配串 |
| `install_tasks.ps1` / `install_tasks_elevated.ps1` / `安装自启与看门狗.bat` | 注册计划任务 `CompanyKB-Start`（开机）/ `CompanyKB-Watchdog`（每 15 分钟）/ `CompanyKB-Backup`（每天 22:00）；支持 `-DryRun`、`-VerifyOnly`、`-Uninstall`、`-IntervalMinutes`、`-BackupDest`、`-BackupAt` |
| `backup_kb.ps1` | 每日备份 `data/`（数据库用 SQLite 在线备份，其余 robocopy；跳过 `.issued` 明文 token）到 `<root>\backup\snapshots` 或 `-Dest <UNC>`，保留 7 份 |
| `setup-kb-client.ps1` | 给一台客户端电脑一键注册 `company_kb` MCP（Hermes / OpenClaw / WorkBuddy·CodeBuddy / Codex / Claude Code），写 NO_PROXY / COMPANY_KB_TOKEN，并自动验证 |
| `add_firewall_rule.ps1` | 放行入站 TCP 8788 / 8789（默认 Profile Any） |
| `runhidden.vbs` | 计划任务用的无窗口启动器（路径按自身位置推导） |

## 环境变量（可选）

| 变量 | 默认 | 说明 |
|---|---|---|
| `KB_CONFIG` | `config/kbs.json` | 知识库清单文件 |
| `KB_DATA_DIR` | `<root>/data` | SQLite、旧版、原始副本 |
| `KB_FILES_DIR` / `KB_INBOX_DIR` / `KB_TRASH_DIR` | `<root>/files` `inbox` `_trash` | 文件通道的三个 root（前两个可写，trash 只读） |
| `KB_AGENT_IO_ROOT` | `<root>/agent_io` | 任务产物交接目录 |
| `KB_HOST` / `KB_PORT` | `0.0.0.0` / `8788` | MCP 服务监听 |
| `KB_PROVIDER` | `local_fts` | 检索后端（当前内置仅此一个） |

## 安全须知

- 服务设计为**内网**使用：只给局域网放行端口，不要把 8788 / 8789 暴露到公网；出外网请走 VPN / Tailscale 之类的内网通道。
- 明文 token 只在签发时通过 `--save` 落盘（默认 `data/.issued/<name>.token`，不进 git），服务端 `clients.json` 只存哈希；备份脚本会跳过 `.issued`。
- 有人离职或客户端停用：`python tools/admin.py revoke --name "<name>"`，再给该电脑清理客户端配置。
- 目录穿越、root 白名单、`trash` 只读、restore 三段校验都在 `file_server.py` 里有单测与验收脚本（`verify_p4.py` / `verify_p5.py`）。

## 开发与测试

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m ruff check server tools scripts tests
.\.venv\Scripts\python.exe -m pytest
```

CI（GitHub Actions）只跑静态检查 + 纯逻辑单测；端到端契约用 `tools/verify_p0.py` … `verify_p5.py` 在起好服务的机器上跑。

## 部署到一家新公司

按 [docs/01-从零部署.md](docs/01-从零部署.md) 的步骤清单走一遍即可：改 `config/kbs.json` → 起服务 → 签 token → 客户端接入 → 灌第一批资料 → 开机自启 + 防火墙 + 备份 → 跑验收脚本。