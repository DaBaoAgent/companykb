#!/usr/bin/env python
"""MCP 端到端冒烟 / 第二客户端验证。

用法：
  python tools/smoke_mcp.py                        # 默认读 data/.issued/admin.token，连 127.0.0.1:8788
  python tools/smoke_mcp.py --url http://<服务器IP>:8788/mcp --name other-client
  python tools/smoke_mcp.py --query "报销 流程"

做三件事：healthz 探活 → initialize + list_tools → 调 kb_* 工具，打印结果；
最后用无 token 的匿名连接做一次反例（应被拒）。
「第二客户端」判据：同一句 query 的命中 doc_id 与第一个客户端一致。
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


def _load_token(name: str) -> str:
    p = ROOT / "data" / ".issued" / f"{name}.token"
    if not p.exists():
        sys.exit(f"找不到 token 文件 {p}；先用 tools/admin.py issue 签发")
    return p.read_text(encoding="utf-8").strip()


def _text(result) -> str:
    out = []
    for block in getattr(result, "content", []) or []:
        out.append(getattr(block, "text", None) or str(block))
    return "\n".join(out)


async def run(args: argparse.Namespace) -> int:
    token = args.token or _load_token(args.name)
    base = args.url.rsplit("/mcp", 1)[0]
    headers = {"Authorization": f"Bearer {token}"}

    async with httpx2.AsyncClient(headers=headers, timeout=30.0, follow_redirects=True, trust_env=False) as client:
        r = await client.get(f"{base}/healthz")
        print(f"[healthz] {r.status_code} {r.text[:200]}")
        if r.status_code != 200:
            return 1

        async with streamable_http_client(args.url, http_client=client) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                info = getattr(init, "serverInfo", None)
                print(f"[initialize] {getattr(info, 'name', '?')} v{getattr(info, 'version', '?')}")
                tools = await session.list_tools()
                names = [t.name for t in tools.tools]
                print(f"[tools] {names}")

                res = await session.call_tool("kb_search", {"query": args.query, "top_k": 5})
                print(f"\n[kb_search] {args.query}")
                print(_text(res)[:1200])

                res = await session.call_tool("kb_stat", {})
                print(f"\n[kb_stat]\n{_text(res)[:800]}")

                res = await session.call_tool("kb_list", {"limit": 5})
                print(f"\n[kb_list]\n{_text(res)[:800]}")

                # 无 token 的反例（另起一个不带 header 的连接）
    async with httpx2.AsyncClient(timeout=15.0, trust_env=False) as anon:
        async with streamable_http_client(args.url, http_client=anon) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                res = await session.call_tool("kb_search", {"query": "test"})
                print(f"\n[匿名调用 kb_search] 期望被拒：\n{_text(res)[:300]}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="KB MCP 冒烟测试")
    ap.add_argument("--url", default="http://127.0.0.1:8788/mcp")
    ap.add_argument("--name", default="admin", help="data/.issued/<name>.token")
    ap.add_argument("--token", default=None, help="直接给 token（默认从文件读）")
    ap.add_argument("--query", default="知识库 使用说明")
    args = ap.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
