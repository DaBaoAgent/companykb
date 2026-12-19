"""公司知识库中台 —— 路径、库定义与常量。

所有路径都从本文件位置推导（项目根 = 本文件上两级），不依赖当前工作目录。
需要改路径/端口时用环境变量覆盖即可，不用改代码：
  KB_CONFIG  KB_DATA_DIR  KB_LOGS_DIR  KB_FILES_DIR  KB_INBOX_DIR  KB_TRASH_DIR
  KB_AGENT_IO_ROOT  KB_HOST  KB_PORT  KB_PROVIDER
知识库清单在 config/kbs.json（首次启动前可按公司情况改）。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

# ---------------------------------------------------------------- 路径
ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "config"
KB_CONFIG_FILE = Path(os.environ.get("KB_CONFIG", CONFIG_DIR / "kbs.json"))

DATA_DIR = Path(os.environ.get("KB_DATA_DIR", ROOT / "data"))
LOGS_DIR = Path(os.environ.get("KB_LOGS_DIR", ROOT / "logs"))
SOURCE_DIR = ROOT / "source"  # git 真源（SOP/参数表），同步进 KB 时标 readonly
DOCS_DIR = ROOT / "docs"
SCRIPTS_DIR = ROOT / "scripts"

# 原件树（file_server 的 files root，也是 archive.py 的默认归档目录）
FILES_DIR = Path(os.environ.get("KB_FILES_DIR", ROOT / "files"))
INBOX_DIR = Path(os.environ.get("KB_INBOX_DIR", ROOT / "inbox"))
TRASH_DIR = Path(os.environ.get("KB_TRASH_DIR", ROOT / "_trash"))

DB_PATH = DATA_DIR / "kb.sqlite"
VERSIONS_DIR = DATA_DIR / ".versions"  # 每次覆盖/删除前存旧版：<doc_id>/v<n>-<ts>.md
RAW_DIR = DATA_DIR / "raw"  # kb_write 的入库件正文副本
TASKS_DB = DATA_DIR / "tasks.sqlite"  # 任务看板（独立于 kb.sqlite）
# 产物交接契约目录：<io_root>\<task_id>\{task.md, result.json, report.md}
AGENT_IO_ROOT = Path(os.environ.get("KB_AGENT_IO_ROOT", ROOT / "agent_io"))
CLIENTS_JSON = ROOT / "clients.json"
AUDIT_LOG = LOGS_DIR / "audit.jsonl"
SERVER_LOG = LOGS_DIR / "server.log"
INGEST_LOG = LOGS_DIR / "ingest.log"

# ---------------------------------------------------------------- 服务
SERVER_VERSION = "1.0.0"
DEFAULT_HOST = os.environ.get("KB_HOST", "0.0.0.0")
DEFAULT_PORT = int(os.environ.get("KB_PORT", "8788"))
MCP_PATH = "/mcp"
HEALTH_PATH = "/healthz"

DEFAULT_TOP_K = 8
MAX_TOP_K = 30
MAX_READ_CHARS = 20000

# 检索后端：local_fts（默认，关键词 FTS5+jieba）
PROVIDER = os.environ.get("KB_PROVIDER", "local_fts")

# 检索分块
CHUNK_MAX_CHARS = 1200
CHUNK_OVERLAP = 120

# ---------------------------------------------------------------- 知识库
# 与 config/kbs.json 保持一致的内置兜底：配置文件缺失/损坏时仍能启动。
# name = 检索/权限里的 kb 标识；readonly = True 的库拒绝 kb_write / kb_delete。
DEFAULT_KBS: list[dict] = [
    {
        "name": "product",
        "label": "产品资料",
        "description": "产品参数表、说明书、卖点、详情页文案、规格书、画册",
        "routing": ["产品|参数|说明书|详情页|卖点|型号|规格|画册|规格书"],
    },
    {
        "name": "sop",
        "label": "流程与规范",
        "description": "SOP、作业规范、制度流程（真源在 source/ git 仓，本库只读）",
        "readonly": True,
        "routing": ["SOP|流程|规范|制度|作业指导"],
    },
    {
        "name": "aftersale",
        "label": "售后",
        "description": "故障库、维修记录、退换处理、投诉话术",
        "routing": ["售后|维修|故障|投诉|退换|返修|保修"],
    },
    {
        "name": "training",
        "label": "培训",
        "description": "新人手册、平台规则、岗位话术、培训课件",
        "routing": ["培训|课件|新人|话术|教程|教学|学习"],
    },
    {
        "name": "marketing",
        "label": "营销",
        "description": "营销素材索引、爆款文案、投放数据、活动方案",
        "routing": ["营销|文案|推广|投放|小红书|抖音|快手|直播|爆款|选题|公众号"],
    },
    {
        "name": "common",
        "label": "公司公共",
        "description": "行政、合同、会议纪要、其他兜底",
    },
]


def load_kbs_file(path: Path | None = None) -> list[dict]:
    """读 config/kbs.json 的 kbs 列表；读不到或格式不对时返回内置默认。"""
    p = path or KB_CONFIG_FILE
    try:
        data = json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return [dict(x) for x in DEFAULT_KBS]
    entries = data.get("kbs") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        return [dict(x) for x in DEFAULT_KBS]
    out: dict[str, dict] = {}
    for item in entries:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        spec = dict(item)
        spec["name"] = name
        spec.setdefault("label", name)
        spec.setdefault("description", "")
        out[name] = spec
    return list(out.values()) or [dict(x) for x in DEFAULT_KBS]


def _build_registry(entries: list[dict]) -> tuple[dict[str, dict], list[tuple[re.Pattern, str]]]:
    kbs: dict[str, dict] = {}
    routing: list[tuple[re.Pattern, str]] = []
    for spec in entries:
        name = spec["name"]
        kbs[name] = spec
        for pat in spec.get("routing") or []:
            # 坏正则直接在导入时抛错：总比入库时静默不匹配、全部落进 common 强
            routing.append((re.compile(str(pat), re.IGNORECASE), name))
    return kbs, routing


KBS, KB_ROUTING = _build_registry(load_kbs_file())

ROLES = ("reader", "writer", "admin")


def kb_names() -> list[str]:
    return list(KBS.keys())


def is_readonly(kb: str) -> bool:
    return bool(KBS.get(kb, {}).get("readonly"))


def ensure_dirs() -> None:
    for d in (DATA_DIR, LOGS_DIR, SOURCE_DIR, VERSIONS_DIR, RAW_DIR, FILES_DIR, INBOX_DIR):
        d.mkdir(parents=True, exist_ok=True)