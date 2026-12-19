"""公司知识库中台 —— MCP Server。

入口：python -m kb.server --host 0.0.0.0 --port 8788   （工作目录 server/）
工具：kb_search / kb_read / kb_write / kb_delete / kb_list / kb_stat
      task_create / task_list / task_claim / task_note / task_done / task_stat
鉴权：Authorization: Bearer <token>，身份由 token 绑定（author 不由模型填写）
审计：logs/audit.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # server/ 上 path，避免遮蔽 mcp 包

from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.mcpserver.context import Context  # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402

from . import audit, config, tasks as taskboard, tokens  # noqa: E402
from .providers import available, get_provider  # noqa: E402
from .providers.base import ConflictError  # noqa: E402

PROVIDER_NAME = os.environ.get("KB_PROVIDER", "local_fts")

# 单次写入正文上限。没有上限时一个客户端写 50 MB 会产生约 4 万个 chunk，
# 一次就把索引撑大、后续检索变慢；正常知识库文档远小于 2 MB。
MAX_WRITE_CHARS = 2_000_000

logger = logging.getLogger("kb")
provider = get_provider(PROVIDER_NAME)
taskboard.ensure_schema()  # P3 任务看板（幂等）

server = MCPServer(
    name="company_kb",
    title="公司知识库",
    version=config.SERVER_VERSION,
    instructions=(
        "公司共用知识库。检索入口 kb_search，读全文 kb_read，写入/更新 kb_write，"
        "删除文档 kb_delete，列举 kb_list，规模与健康 kb_stat。库（kb）取值："
        + "、".join(config.kb_names())
    ),
)


# ------------------------------------------------------------------ 鉴权
def _headers(ctx: Any) -> dict[str, str]:
    h = getattr(ctx, "headers", None) if ctx is not None else None
    if not h:
        return {}
    try:
        return {str(k).lower(): str(v) for k, v in dict(h).items()}
    except (TypeError, ValueError):
        return {}


def _auth(ctx: Any) -> dict:
    h = _headers(ctx)
    token = h.get("authorization") or h.get("x-kb-token")
    rec = tokens.verify(token)
    if not rec:
        raise PermissionError(
            "未授权：请在请求头带 Authorization: Bearer <token>。"
            "token 由管理员用 tools/admin.py issue 签发。"
        )
    return rec


# ------------------------------------------------------------------ 参数与身份工具
_LABEL_TO_NAME = {spec.get("label", name): name for name, spec in config.KBS.items()}


def _resolve_kbs(raw: Any) -> list[str] | None:
    """把模型传来的库名（英文 name 或中文 label，字符串或数组）解析成 name 列表。"""
    if raw is None or raw == [] or raw == "":
        return None
    if isinstance(raw, str):
        raw = [p for p in re.split(r"[,，、\s]+", raw) if p]
    out: list[str] = []
    for item in raw:
        key = str(item).strip()
        name = key if key in config.KBS else _LABEL_TO_NAME.get(key)
        if name and name not in out:
            out.append(name)
    return out or None


def _visible_kbs(rec: dict, requested: list[str] | None) -> list[str]:
    allowed = [k for k in config.kb_names() if tokens.can_read(rec, k)]
    if requested:
        allowed = [k for k in requested if k in allowed]
    return allowed


def _slug(title: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\s]+', "-", (title or "").strip()).strip("-")
    return s[:80] or "untitled"


def _default_doc_id(kb: str, title: str) -> str:
    return f"{kb}/{_slug(title)}.md"


def _dumps(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


# ------------------------------------------------------------------ kb_search
@server.tool(
    description=(
        "在公司知识库里检索（当前 provider 为关键词 FTS5+jieba；请求 vector/hybrid 会明确降级并在 degraded 字段说明）。"
        "返回命中片段与 doc_id，用于进一步 kb_read。参数 kb 不填=检索全部有权限的库。"
    )
)
def kb_search(
    query: str,
    ctx: Context | None = None,
    kb: list[str] | None = None,
    top_k: int = config.DEFAULT_TOP_K,
    mode: str = "keyword",
) -> str:
    try:
        rec = _auth(ctx)
    except PermissionError as exc:
        audit.log("kb_search", status="unauthorized", extra={"query": query[:80]})
        return _dumps({"error": str(exc), "hits": [], "total": 0})

    requested = _resolve_kbs(kb)
    allowed = _visible_kbs(rec, requested)
    # mode 由后端能力决定：不支持的模式明确降级并回传 degraded，
    # 不让客户端误以为走了向量/混合检索
    supported = tuple(getattr(provider, "modes", ("keyword",)))
    mode_used = mode if mode in supported else getattr(provider, "default_mode", "keyword")
    t0 = time.perf_counter()
    hits = provider.search(query, kbs=allowed, top_k=top_k, mode=mode_used)
    payload = {
        "hits": [h.as_dict() for h in hits],
        "total": len(hits),
        "provider": provider.name,
        "kbs_searched": allowed,
        "mode": mode_used,
        "mode_requested": mode,
        "degraded": mode_used != mode,
        "provider_modes": list(supported),
    }
    audit.log(
        "kb_search",
        token_name=rec["name"],
        role=rec["role"],
        kb=",".join(allowed),
        doc_id=",".join(h.doc_id for h in hits[:5]),
        latency_ms=int((time.perf_counter() - t0) * 1000),
        extra={"query": query[:120], "total": len(hits)},
    )
    return _dumps(payload)


# ------------------------------------------------------------------ kb_read
@server.tool(description="按 doc_id 读取文档全文（带分页，防爆上下文）。offset 为字符偏移。")
def kb_read(
    doc_id: str,
    ctx: Context | None = None,
    offset: int = 0,
    max_chars: int = 6000,
) -> str:
    try:
        rec = _auth(ctx)
    except PermissionError as exc:
        return _dumps({"error": str(exc)})

    meta = provider.get_doc(doc_id)
    if meta is None:
        audit.log("kb_read", token_name=rec["name"], doc_id=doc_id, status="not_found")
        return _dumps({"error": f"文档不存在: {doc_id}", "hint": "先用 kb_search 或 kb_list 拿 doc_id"})
    if not tokens.can_read(rec, meta.kb):
        audit.log("kb_read", token_name=rec["name"], kb=meta.kb, doc_id=doc_id, status="forbidden")
        return _dumps({"error": f"无权读取库 {meta.kb}"})

    data = provider.read(doc_id, offset=offset, max_chars=max_chars)
    audit.log(
        "kb_read",
        token_name=rec["name"],
        role=rec["role"],
        kb=meta.kb,
        doc_id=doc_id,
        bytes_=len(data.get("content", "")),
        extra={"offset": data.get("offset"), "has_more": data.get("has_more")},
    )
    return _dumps(data)


# ------------------------------------------------------------------ kb_write
@server.tool(
    description=(
        "写入或更新一篇文档（需要 writer/admin 权限；readonly 库拒绝写入）。"
        "author 由服务端按 token 注入，不要自己填。更新已有文档请带 expected_version 防覆盖。"
        f"正文上限 {MAX_WRITE_CHARS} 字符；同标题的默认 doc_id 已存在时会拒绝覆盖，"
        "确需覆盖传 overwrite=true，或带 expected_version 做乐观锁更新。"
    )
)
def kb_write(
    title: str,
    content: str,
    kb: str,
    ctx: Context | None = None,
    tags: list[str] | None = None,
    doc_id: str | None = None,
    expected_version: int | None = None,
    overwrite: bool = False,
) -> str:
    try:
        rec = _auth(ctx)
    except PermissionError as exc:
        return _dumps({"error": str(exc)})

    kb_name = _resolve_kbs(kb)
    kb_name = kb_name[0] if kb_name else None
    if not kb_name:
        return _dumps({"error": f"kb 无效，可用：{config.kb_names()}"})
    if config.is_readonly(kb_name):
        audit.log("kb_write", token_name=rec["name"], kb=kb_name, status="readonly_rejected")
        return _dumps(
            {
                "error": f"库 {kb_name} 为只读（config/kbs.json 标了 readonly），请改真源后再同步",
                "kb": kb_name,
            }
        )
    if not tokens.can_write(rec, kb_name):
        audit.log("kb_write", token_name=rec["name"], kb=kb_name, status="forbidden")
        return _dumps({"error": f"无权写入库 {kb_name}（当前角色 {rec['role']}）"})

    target = doc_id or _default_doc_id(kb_name, title)

    content = content or ""
    if len(content) > MAX_WRITE_CHARS:
        # 不设上限时一次 50 MB 写入就是约 4 万个 chunk，索引会被单篇文档撑爆
        audit.log("kb_write", token_name=rec["name"], kb=kb_name, status="too_large",
                  bytes_=len(content), extra={"limit": MAX_WRITE_CHARS})
        return _dumps({
            "error": (f"正文过长：{len(content)} 字符，上限 {MAX_WRITE_CHARS}（约 2 MB）。"
                      "请拆成多篇，或改用文件上传后入库"),
            "chars": len(content),
            "limit": MAX_WRITE_CHARS,
        })

    # 同名标题保护：doc_id 缺省时是按标题生成的，第二次写同一个标题会静默覆盖旧版
    # （README 把乐观锁当卖点，但默认路径根本没用它）。只有显式 doc_id / expected_version
    # 或 overwrite=true 才允许覆盖。
    if doc_id is None and expected_version is None and not overwrite:
        existing = provider.get_doc(target)
        if existing is not None:
            audit.log("kb_write", token_name=rec["name"], kb=kb_name, doc_id=target,
                      status="title_conflict")
            return _dumps({
                "error": (f"同名文档已存在，拒绝静默覆盖：{existing.title}（{existing.doc_id} "
                          f"v{existing.version}，{existing.updated_at} by {existing.author}）。"
                          "要覆盖传 overwrite=true；要合并先 kb_read 再带 expected_version 写；"
                          "或换标题 / 显式 doc_id"),
                "conflict": "title_exists",
                "existing": {
                    "doc_id": existing.doc_id,
                    "version": existing.version,
                    "updated_at": existing.updated_at,
                    "author": existing.author,
                },
            })
    try:
        meta = provider.upsert_doc(
            doc_id=target,
            kb=kb_name,
            title=title,
            content=content,
            source="kb_write",
            author=rec["name"],
            tags=tags or [],
            expected_version=expected_version,
        )
    except ValueError as exc:
        return _dumps({"error": str(exc)})
    except ConflictError as exc:
        audit.log("kb_write", token_name=rec["name"], kb=kb_name, doc_id=target, status="conflict")
        return _dumps(
            {
                "error": "版本冲突：文档已被他人更新，请先 kb_read 合并后再写",
                "current_version": exc.current.version,
                "current_updated_at": exc.current.updated_at,
                "current_author": exc.current.author,
                "current_content": exc.content[:4000],
            }
        )

    audit.log(
        "kb_write",
        token_name=rec["name"],
        role=rec["role"],
        kb=kb_name,
        doc_id=target,
        bytes_=len(content or ""),
        extra={"version": meta.version, "title": title},
    )
    return _dumps(
        {
            "doc_id": meta.doc_id,
            "title": meta.title,
            "kb": meta.kb,
            "version": meta.version,
            "updated_at": meta.updated_at,
            "author": meta.author,
            "url": f"kb://{meta.doc_id}",
        }
    )


# ------------------------------------------------------------------ kb_delete
@server.tool(
    description=(
        "删除一篇文档（需要 writer/admin 权限；readonly 库拒绝删除）。"
        "删除前会把当前版本存进 data/.versions/<doc_id>/，可从那里人工恢复。"
        "并发保护：带 expected_version 时版本不一致会拒绝，避免误删别人刚改的内容。"
        "返回 deleted=false 表示文档本来就不存在（幂等，不算失败）。"
    )
)
def kb_delete(
    doc_id: str,
    ctx: Context | None = None,
    expected_version: int | None = None,
    reason: str = "",
) -> str:
    try:
        rec = _auth(ctx)
    except PermissionError as exc:
        return _dumps({"error": str(exc)})

    doc_id = (doc_id or "").strip()
    if not doc_id:
        return _dumps({"error": "doc_id 不能为空；先用 kb_search / kb_list 拿 doc_id"})

    meta = provider.get_doc(doc_id)
    if meta is None:
        audit.log(
            "kb_delete", token_name=rec["name"], role=rec["role"], doc_id=doc_id, status="not_found"
        )
        return _dumps({"deleted": False, "doc_id": doc_id, "hint": "文档不存在，无需删除"})

    if config.is_readonly(meta.kb):
        audit.log(
            "kb_delete", token_name=rec["name"], kb=meta.kb, doc_id=doc_id, status="readonly_rejected"
        )
        return _dumps(
            {
                "error": f"库 {meta.kb} 为只读（config/kbs.json 标了 readonly），拒绝删除；请改真源后再同步",
                "kb": meta.kb,
            }
        )
    if not tokens.can_delete(rec, meta.kb):
        audit.log(
            "kb_delete", token_name=rec["name"], kb=meta.kb, doc_id=doc_id, status="forbidden"
        )
        return _dumps({"error": f"无权删除库 {meta.kb} 的文档（当前角色 {rec['role']}）"})

    if expected_version is not None and int(expected_version) != int(meta.version):
        audit.log(
            "kb_delete", token_name=rec["name"], kb=meta.kb, doc_id=doc_id, status="conflict"
        )
        return _dumps(
            {
                "error": "版本冲突：文档已被他人更新，先 kb_read 确认再删",
                "current_version": meta.version,
                "current_updated_at": meta.updated_at,
                "current_author": meta.author,
            }
        )

    ok = provider.delete_doc(doc_id)
    audit.log(
        "kb_delete",
        token_name=rec["name"],
        role=rec["role"],
        kb=meta.kb,
        doc_id=doc_id,
        status="ok" if ok else "not_found",
        extra={"version": meta.version, "title": meta.title, "reason": (reason or "")[:200]},
    )
    return _dumps(
        {
            "deleted": ok,
            "doc_id": doc_id,
            "title": meta.title,
            "kb": meta.kb,
            "deleted_version": meta.version,
            "restore_from": f"data/.versions/{meta.doc_id}/",
            "author": rec["name"],
        }
    )


# ------------------------------------------------------------------ kb_list
@server.tool(description="列举文档（用于「最近改了什么」）。可按 kb / 前缀 / 更新时间过滤。")
def kb_list(
    ctx: Context | None = None,
    kb: str | None = None,
    prefix: str | None = None,
    updated_after: str | None = None,
    limit: int = 50,
) -> str:
    try:
        rec = _auth(ctx)
    except PermissionError as exc:
        return _dumps({"error": str(exc)})

    # 指定 kb 与不指定走同一条路径：_visible_kbs(rec, None) 就是「全部可读库」。
    # 原来两个分支 80% 重复，且指定库那条在凑够 limit 时提前 break，
    # 会漏掉其他库里更新的文档 —— 统一成「全部查完再排序截断」。
    allowed = _visible_kbs(rec, _resolve_kbs(kb))
    result: dict[str, Any] = {"items": [], "has_more": False, "count": 0}
    for name in allowed:
        part = provider.list_docs(kb=name, prefix=prefix, updated_after=updated_after, limit=limit)
        result["items"] += part["items"]
        result["has_more"] = result["has_more"] or part["has_more"]
    result["items"] = sorted(result["items"], key=lambda x: x["updated_at"], reverse=True)[:limit]
    result["count"] = len(result["items"])

    audit.log(
        "kb_list",
        token_name=rec["name"],
        role=rec["role"],
        kb=kb or "*",
        extra={"count": result["count"]},
    )
    return _dumps(result)


# ------------------------------------------------------------------ kb_stat
@server.tool(description="知识库规模与健康（文档数、各库最后入库时间、provider）。给看板/自检用。")
def kb_stat(ctx: Context | None = None) -> str:
    try:
        rec = _auth(ctx)
    except PermissionError as exc:
        return _dumps({"error": str(exc)})

    stat = provider.stat()
    stat["kbs"] = [k for k in stat["kbs"] if tokens.can_read(rec, k["name"])]
    stat["identity"] = {"name": rec["name"], "role": rec["role"], "kbs": rec.get("kbs")}
    audit.log("kb_stat", token_name=rec["name"], role=rec["role"])
    return _dumps(stat)


# ------------------------------------------------------------------ task_*（P3 共享任务）
def _io_dir_of(task_id: str) -> str:
    return str(config.AGENT_IO_ROOT / task_id)


@server.tool(
    description=(
        "创建共享任务并返回 task_id —— 多客户端/多人接力同一件事时用它，不要只在聊天里说。"
        "depends_on 填前置 task_id：依赖没完成的任务会显示为 blocked 且不能被认领。"
        "产物按契约放 <io_dir>\\{task.md,result.json,report.md}。"
    )
)
def task_create(
    title: str,
    ctx: Context | None = None,
    body: str = "",
    kb: str = "",
    assignee: str = "",
    priority: int = 3,
    depends_on: list[str] | None = None,
) -> str:
    try:
        rec = _auth(ctx)
    except PermissionError as exc:
        return _dumps({"error": str(exc)})
    try:
        task = taskboard.create(
            title,
            created_by=rec["name"],
            body=body,
            kb=kb,
            assignee=assignee,
            priority=priority,
            depends_on=depends_on,
        )
    except (taskboard.TaskError, ValueError) as exc:
        audit.log("task_create", token_name=rec["name"], status="rejected", extra={"err": str(exc)[:150]})
        return _dumps({"error": str(exc)})
    io_dir = _io_dir_of(task["task_id"])
    taskboard.set_io_dir(task["task_id"], io_dir)
    task["io_dir"] = io_dir
    audit.log("task_create", token_name=rec["name"], role=rec["role"], extra={"task_id": task["task_id"]})
    return _dumps({"task": task, "io_dir": io_dir})


@server.tool(
    description=(
        "列任务。status 可多值（open,claimed,done,cancelled，逗号分隔）；"
        "ready_only=true 只看「可认领」的（未完成依赖为空）。默认按 进行中→待办→已结束 排序。"
    )
)
def task_list(
    ctx: Context | None = None,
    status: str | None = None,
    assignee: str | None = None,
    kb: str | None = None,
    limit: int = 50,
    ready_only: bool = False,
) -> str:
    try:
        rec = _auth(ctx)
    except PermissionError as exc:
        return _dumps({"error": str(exc)})
    data = taskboard.list_tasks(
        status=status, assignee=assignee, kb=kb, limit=limit, ready_only=ready_only
    )
    audit.log("task_list", token_name=rec["name"], role=rec["role"], extra={"count": data["total"]})
    return _dumps(data)


@server.tool(
    description=(
        "认领任务（claim）。只有 open 且依赖已完成才能抢到；"
        "被别人抢先会返回冲突而不是静默写坏状态。记下返回的 version，后续更新可带上。"
    )
)
def task_claim(task_id: str, ctx: Context | None = None, expected_version: int | None = None) -> str:
    try:
        rec = _auth(ctx)
    except PermissionError as exc:
        return _dumps({"error": str(exc)})
    try:
        task = taskboard.claim(task_id, actor=rec["name"], expected_version=expected_version)
    except taskboard.TaskConflict as exc:
        audit.log("task_claim", token_name=rec["name"], status="conflict", extra={"task_id": task_id})
        return _dumps({"error": str(exc), "conflict": True, "task": taskboard.get(task_id)})
    except taskboard.TaskError as exc:
        audit.log("task_claim", token_name=rec["name"], status="rejected", extra={"task_id": task_id})
        return _dumps({"error": str(exc)})
    audit.log("task_claim", token_name=rec["name"], role=rec["role"], extra={"task_id": task_id})
    return _dumps({"task": task})


@server.tool(description="给任务追加一条进展/交接说明（不改状态；跨客户端接力时用来说清做到哪一步）。")
def task_note(task_id: str, note: str, ctx: Context | None = None) -> str:
    try:
        rec = _auth(ctx)
    except PermissionError as exc:
        return _dumps({"error": str(exc)})
    try:
        task = taskboard.comment(task_id, actor=rec["name"], note=note)
    except taskboard.TaskError as exc:
        return _dumps({"error": str(exc)})
    audit.log("task_note", token_name=rec["name"], extra={"task_id": task_id})
    return _dumps({"task": task})


@server.tool(
    description=(
        "把任务标记完成。只有认领人本人或 admin 能做，且必须给 result（做了什么 + 结论）。"
        "artifacts 填产物路径列表，建议与 _agent_io 契约目录里的 report.md/result.json 对应。"
    )
)
def task_done(
    task_id: str,
    result: str,
    ctx: Context | None = None,
    artifacts: list[str] | None = None,
) -> str:
    try:
        rec = _auth(ctx)
    except PermissionError as exc:
        return _dumps({"error": str(exc)})
    try:
        task = taskboard.done(
            task_id, actor=rec["name"], result=result, artifacts=artifacts,
            are_admin=rec.get("role") == "admin",
        )
    except taskboard.TaskError as exc:
        audit.log("task_done", token_name=rec["name"], status="rejected", extra={"task_id": task_id})
        return _dumps({"error": str(exc)})
    audit.log("task_done", token_name=rec["name"], role=rec["role"], extra={"task_id": task_id})
    return _dumps({"task": task})


@server.tool(description="任务看板概览：各状态计数、blocked/ready 数量、参与人、最近流水。")
def task_stat(ctx: Context | None = None, history_limit: int = 20) -> str:
    try:
        rec = _auth(ctx)
    except PermissionError as exc:
        return _dumps({"error": str(exc)})
    data = taskboard.stats()
    data["io_root"] = str(config.AGENT_IO_ROOT)
    data["recent"] = taskboard.history(limit=history_limit)
    audit.log("task_stat", token_name=rec["name"], role=rec["role"])
    return _dumps(data)


# ------------------------------------------------------------------ healthz
@server.custom_route(config.HEALTH_PATH, methods=["GET"])
async def healthz(request):  # noqa: ANN001
    from starlette.responses import JSONResponse

    try:
        stat = provider.stat()
        docs = stat["doc_total"]
    except Exception as exc:  # pragma: no cover - 健康检查不能因小问题 500
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)
    return JSONResponse(
        {
            "ok": True,
            "server": "company_kb",
            "server_version": config.SERVER_VERSION,
            "provider": provider.name,
            "provider_modes": list(getattr(provider, "modes", ("keyword",))),
            "docs": docs,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
    )


# ------------------------------------------------------------------ 启动
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="公司知识库 MCP Server")
    parser.add_argument("--host", default=config.DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=config.DEFAULT_PORT)
    parser.add_argument(
        "--provider",
        default=PROVIDER_NAME,
        help=f"检索后端，默认 {PROVIDER_NAME}；可用：{', '.join(available())}",
    )
    args = parser.parse_args(argv)

    config.ensure_dirs()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    # 模块级的 provider 是「导入时」按 KB_PROVIDER 定型的；命令行参数必须在这里
    # 显式重建一次，否则 --provider 会被静默忽略（日志还照常打印旧后端名，看不出没切）。
    global provider
    try:
        provider = get_provider(args.provider)
    except ValueError as exc:
        logger.error("%s", exc)
        return 2
    logger.info(
        "company_kb starting v%s provider=%s db=%s bind=%s:%s path=%s",
        config.SERVER_VERSION,
        provider.name,
        getattr(provider, "db_path", "-"),
        args.host,
        args.port,
        config.MCP_PATH,
    )
    # 内网多机访问：客户端会用局域网 IP / 主机名当 Host 头，关掉 DNS rebinding 白名单
    security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    asyncio.run(
        server.run_streamable_http_async(
            host=args.host,
            port=args.port,
            streamable_http_path=config.MCP_PATH,
            transport_security=security,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
