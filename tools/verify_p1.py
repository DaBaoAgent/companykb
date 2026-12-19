#!/usr/bin/env python
"""P1 验收：检索后端可切换 + 模式降级语义。

当前后端 = local_fts（只有关键词）。要断言的契约：
  1) healthz 暴露 provider 与它支持的 modes
  2) mode="keyword" 不降级
  3) mode="hybrid" / "vector" 明确降级（degraded=true 且 mode 回落 keyword）
     —— 绝不能被静默忽略，否则客户端会以为走了向量检索
  4) 未知 provider 名报错，且信息里带出当前可用列表
  5) 注册表：默认解析为 local_fts（KB_PROVIDER 未设时）

脚本会先写一篇临时探针文档再检索（空库也能跑），跑完删除。
需要 data/.issued/admin.token（admin 角色）。

用法：python tools/verify_p1.py [--url http://127.0.0.1:8788/mcp]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

import httpx2  # noqa: E402
from mcp.client.session import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

PASS: list[str] = []
FAIL: list[str] = []
PROBE_ID = "common/__verify_p1_probe.md"
PROBE_TITLE = "__verify_p1_probe"


def check(name: str, ok: bool, detail: str = "") -> None:
    (PASS if ok else FAIL).append(name)
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail else ""))


def _load_token(name: str = "admin") -> str:
    p = ROOT / "data" / ".issued" / f"{name}.token"
    if not p.exists():
        sys.exit(f"找不到 token 文件 {p}；先用 tools/admin.py issue 签发")
    return p.read_text(encoding="utf-8").strip()


def _json_of(result) -> dict:
    for block in getattr(result, "content", []) or []:
        txt = getattr(block, "text", None)
        if txt:
            try:
                return json.loads(txt)
            except json.JSONDecodeError:
                return {"_raw": txt[:400]}
    return {}


async def run(url: str) -> int:
    token = _load_token()
    base = url.rsplit("/mcp", 1)[0]
    headers = {"Authorization": f"Bearer {token}"}

    # healthz 必须用独立的 client：实测在同一个 httpx client 上先 GET /healthz，
    # 后续 streamable_http_client 复用该 client 时 initialize 会拿到 404（Not Found）。
    # 这不是服务端问题，是 mcp 2.0.0 的 client 复用限制。
    async with httpx2.AsyncClient(timeout=30.0, trust_env=False) as probe:
        r = await probe.get(f"{base}/healthz")
        hz = r.json() if r.status_code == 200 else {}
    print(f"[healthz] {r.status_code} provider={hz.get('provider')} modes={hz.get('provider_modes')}")
    check("healthz 暴露 provider_modes", isinstance(hz.get("provider_modes"), list) and bool(hz.get("provider_modes")))
    check("healthz 的 provider 是 local_fts", hz.get("provider") == "local_fts", str(hz.get("provider")))

    async with httpx2.AsyncClient(headers=headers, timeout=30.0, trust_env=False) as client:
        async with streamable_http_client(url, http_client=client) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                w = _json_of(await session.call_tool("kb_write", {
                    "title": PROBE_TITLE,
                    "content": "验收探针：检索后端与模式降级验证文档，关键词 检索 验收 探针。",
                    "kb": "common",
                    "doc_id": PROBE_ID,
                    "overwrite": True,
                }))
                check("写入探针文档", w.get("doc_id") == PROBE_ID, str(w)[:120])
                try:
                    q = "验收探针 检索 后端"
                    kw = _json_of(await session.call_tool("kb_search", {"query": q, "top_k": 3, "mode": "keyword"}))
                    check("keyword 模式不降级", kw.get("degraded") is False and kw.get("mode") == "keyword",
                          f"mode={kw.get('mode')} degraded={kw.get('degraded')}")
                    check("keyword 检索有命中", (kw.get("total") or 0) > 0, f"total={kw.get('total')}")

                    hy = _json_of(await session.call_tool("kb_search", {"query": q, "top_k": 3, "mode": "hybrid"}))
                    check("hybrid 明确降级（不静默忽略）",
                          hy.get("degraded") is True and hy.get("mode") == "keyword"
                          and hy.get("mode_requested") == "hybrid",
                          f"mode={hy.get('mode')} requested={hy.get('mode_requested')} degraded={hy.get('degraded')}")
                    check("降级后仍返回结果（可用性不塌）", (hy.get("total") or 0) > 0, f"total={hy.get('total')}")
                    check("降级时回传 provider_modes", hy.get("provider_modes") == ["keyword"],
                          str(hy.get("provider_modes")))

                    ve = _json_of(await session.call_tool("kb_search", {"query": q, "top_k": 3, "mode": "vector"}))
                    check("vector 模式同样降级", ve.get("degraded") is True and ve.get("mode") == "keyword",
                          f"mode={ve.get('mode')} degraded={ve.get('degraded')}")
                finally:
                    await session.call_tool("kb_delete", {"doc_id": PROBE_ID, "reason": "verify_p1 清理"})

    # 注册表（进程内）
    from kb.providers import available, get_provider  # noqa: E402

    check("注册表含 local_fts", "local_fts" in available(), str(available()))
    check("默认解析为 local_fts", get_provider().name == "local_fts")
    try:
        get_provider("bogus_engine")
        check("未知 provider 报错", False, "没有抛异常")
    except ValueError as exc:
        ok = "bogus_engine" in str(exc) and "local_fts" in str(exc)
        check("未知 provider 报错且带可用列表", ok, str(exc)[:90])

    print(f"\n{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="P1 验收")
    ap.add_argument("--url", default="http://127.0.0.1:8788/mcp")
    args = ap.parse_args()
    return asyncio.run(run(args.url))


if __name__ == "__main__":
    raise SystemExit(main())