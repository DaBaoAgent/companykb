"""审计日志 —— 每次读写落一行 JSON（logs/audit.jsonl）。

字段：ts, token_name, role, action, kb, doc_id, bytes, latency_ms, status, extra

轮转：单文件超过 ROTATE_BYTES 就改名成 <name>-YYYYmmdd-HHMMSS.jsonl，新文件从空开始。
只轮转、不自动删 —— 删日志是破坏性操作，保留策略交给运维（建议留 12 个月）。
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import config

_LOCK = threading.Lock()

# 50 MB 约等于 20 万条记录。按当前写入频率（每个文件请求一行）大约半年到一年触发一次。
ROTATE_BYTES = 50 * 1024 * 1024


def append_jsonl(path: Path, rec: dict, max_bytes: int = ROTATE_BYTES) -> None:
    """追加一行 JSON；到阈值先轮转。file-access.jsonl 也走这里，两个服务口径一致。"""
    line = json.dumps(rec, ensure_ascii=False)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            try:
                if path.exists() and path.stat().st_size >= max_bytes:
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    path.replace(path.with_name(f"{path.stem}-{stamp}{path.suffix}"))
            except OSError:
                pass  # 轮转失败不该挡住写入，继续往原文件追加
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except OSError:
        # 审计写不进去不能拖垮检索：退化到 stderr
        print(f"[audit-fail] {line}", flush=True)


def log(
    action: str,
    *,
    token_name: str = "-",
    role: str = "-",
    kb: str = "",
    doc_id: str = "",
    bytes_: int = 0,
    latency_ms: int = 0,
    status: str = "ok",
    extra: dict | None = None,
) -> None:
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "token_name": token_name,
        "role": role,
        "action": action,
        "kb": kb,
        "doc_id": doc_id,
        "bytes": bytes_,
        "latency_ms": latency_ms,
        "status": status,
    }
    if extra:
        rec["extra"] = extra
    append_jsonl(config.AUDIT_LOG, rec)


@contextmanager
def timed(action: str, **fields):
    """with timed("kb_search", token_name=..., kb=...) as ctx: ...  ctx['bytes']=..."""
    ctx: dict = {"bytes": 0, "status": "ok"}
    t0 = time.perf_counter()
    try:
        yield ctx
    except Exception:
        ctx["status"] = "error"
        raise
    finally:
        log(
            action,
            bytes_=int(ctx.get("bytes", 0) or 0),
            latency_ms=int((time.perf_counter() - t0) * 1000),
            status=str(ctx.get("status", "ok")),
            **fields,
        )
