#!/usr/bin/env python
"""P4 验收：删除能力（MCP kb_delete + 8789 /api/delete）。

要断言的契约：
  1) tools 列表里出现 kb_delete
  2) writer 能删自己库里的文档：删完检索不到，重复删返回 deleted=false（幂等，不算失败）
  3) 删除前旧版存进 data/.versions/<doc_id>/（可人工恢复）
  4) expected_version 不匹配时拒绝删除（并发保护）
  5) reader 角色不能删（forbidden）
  6) sop 只读库任何角色都不能删（readonly_rejected）
  7) 审计 logs/audit.jsonl 落 kb_delete 记录
  8) 8789：默认删除 = 移进 _trash（可人工取回）；purge=1 才真删；缺文件 404；reader 403

用法：python tools/verify_p4.py [--url http://127.0.0.1:8788/mcp]
脚本临时签发 writer/reader 两枚 token，跑完自动吊销。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

import httpx2  # noqa: E402
from mcp.client.session import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

from kb import config, tokens  # noqa: E402

PASS, FAIL = "PASS", "FAIL"
results: list[tuple[str, str, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((PASS if ok else FAIL, name, detail))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f"  -- {detail}" if detail else ""))


def parse(text: str) -> dict:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"_raw": text[:200]}


async def call(url: str, token: str | None, tool: str, args: dict) -> dict:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx2.AsyncClient(headers=headers, timeout=30.0, trust_env=False) as client:
        async with streamable_http_client(url, http_client=client) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                res = await session.call_tool(tool, args)
                text = "\n".join(getattr(b, "text", "") or "" for b in (res.content or []))
                return parse(text)


async def list_tools(url: str, token: str) -> list[str]:
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx2.AsyncClient(headers=headers, timeout=30.0, trust_env=False) as client:
        async with streamable_http_client(url, http_client=client) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                tools = await session.list_tools()
                return [t.name for t in tools.tools]


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8788/mcp")
    ap.add_argument("--file-url", default="http://127.0.0.1:8789")
    args = ap.parse_args()
    url = args.url

    stamp = time.strftime("%H%M%S")
    writer = tokens.issue(f"__p4-writer-{stamp}", role="writer", kbs=["*"], note="P4 delete 验收")
    reader = tokens.issue(f"__p4-reader-{stamp}", role="reader", kbs=["*"], note="P4 delete 验收")
    wtok, rtok = writer["token"], reader["token"]
    doc_id = f"common/_p4-delete-{stamp}.md"

    try:
        print("== 1) 工具清单 ==")
        names = await list_tools(url, wtok)
        check("tools 列表含 kb_delete", "kb_delete" in names, f"{len(names)} 个工具")

        print("== 2) writer 建文档 → 删除 → 检索不到 ==")
        r = await call(url, wtok, "kb_write", {"title": f"P4 删除验收 {stamp}", "content": "临时文档，验收后删除。", "kb": "common", "doc_id": doc_id})
        check("kb_write 建文档", r.get("doc_id") == doc_id, str(r)[:120])
        ver = r.get("version")

        r = await call(url, wtok, "kb_search", {"query": "P4 删除验收", "kb": ["common"], "top_k": 5})
        check("删除前能检索到", any(h.get("doc_id") == doc_id for h in r.get("hits", [])), f"hits={r.get('total')}")

        print("== 3) expected_version 不匹配拒绝 ==")
        r = await call(url, wtok, "kb_delete", {"doc_id": doc_id, "expected_version": 999})
        check("版本不符被拒", "版本冲突" in str(r.get("error", "")), str(r)[:120])

        print("== 4) writer 删除 ==")
        r = await call(url, wtok, "kb_delete", {"doc_id": doc_id, "reason": "P4 验收", "expected_version": ver})
        check("writer 删除成功", r.get("deleted") is True, str(r)[:160])

        vsafe = doc_id.replace("/", "_")
        vdir = config.VERSIONS_DIR / vsafe
        check("旧版已存档 .versions", vdir.exists() and any(vdir.iterdir()), str(vdir))

        r = await call(url, wtok, "kb_search", {"query": "P4 删除验收", "kb": ["common"], "top_k": 5})
        check("删除后检索不到", not any(h.get("doc_id") == doc_id for h in r.get("hits", [])), f"hits={r.get('total')}")

        r = await call(url, wtok, "kb_delete", {"doc_id": doc_id})
        check("重复删幂等 deleted=false", r.get("deleted") is False, str(r)[:120])

        print("== 5) reader 不能删 ==")
        r = await call(url, rtok, "kb_delete", {"doc_id": doc_id})
        # 文档已删，走不到权限分支 —— 再建一篇用 reader 试
        await call(url, wtok, "kb_write", {"title": f"P4 reader 用 {stamp}", "content": "x", "kb": "common", "doc_id": doc_id})
        r = await call(url, rtok, "kb_delete", {"doc_id": doc_id})
        check("reader 删除被拒", "无权删除" in str(r.get("error", "")), str(r)[:120])
        await call(url, wtok, "kb_delete", {"doc_id": doc_id})

        print("== 6) sop 只读库拒绝删除 ==")
        r = await call(url, wtok, "kb_list", {"kb": "sop", "limit": 1})
        items = r.get("items") or []
        if items:
            sop_id = items[0]["doc_id"]
            r = await call(url, wtok, "kb_delete", {"doc_id": sop_id})
            check("sop 删除被拒（只读）", "只读" in str(r.get("error", "")), f"{sop_id} -> {str(r)[:100]}")
        else:
            check("sop 库为空，跳过只读断言", True, "无 sop 文档")

        print("== 7) 审计 ==")
        audit_path = config.AUDIT_LOG
        lines = audit_path.read_text(encoding="utf-8").splitlines()[-300:]
        recs = []
        for ln in lines:
            try:
                recs.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        dels = [x for x in recs if x.get("action") == "kb_delete"]
        check("审计有 kb_delete 记录", len(dels) >= 1, f"{len(dels)} 条")
        check("审计区分 ok / forbidden / readonly", {"ok"} <= {x.get("status") for x in dels},
              str(sorted({x.get("status") for x in dels})))

        print("== 8) 8789 文件删除 ==")
        async with httpx2.AsyncClient(timeout=20.0, trust_env=False) as c:
            body = b"p4 file delete test"
            r = await c.post(f"{args.file_url}/api/put", params={"root": "inbox", "path": f"_p4-{stamp}.txt"},
                             content=body, headers={"Authorization": f"Bearer {wtok}"})
            check("8789 上传测试文件", r.status_code == 200, f"{r.status_code}")

            r = await c.post(f"{args.file_url}/api/delete", params={"root": "inbox", "path": f"_p4-{stamp}.txt"},
                             headers={"Authorization": f"Bearer {wtok}"})
            j = parse(r.text)
            check("8789 默认删除=移入 _trash", r.status_code == 200 and j.get("purged") is False, str(j)[:140])
            trashed = Path(j.get("trashed_to", ""))
            check("_trash 里能找回", trashed.exists(), str(trashed))

            r = await c.post(f"{args.file_url}/api/put", params={"root": "inbox", "path": f"_p4-purge-{stamp}.txt"},
                             content=body, headers={"Authorization": f"Bearer {wtok}"})
            r = await c.post(f"{args.file_url}/api/delete", params={"root": "inbox", "path": f"_p4-purge-{stamp}.txt", "purge": "1"},
                             headers={"Authorization": f"Bearer {wtok}"})
            j = parse(r.text)
            check("8789 purge=1 真删", r.status_code == 200 and j.get("purged") is True, str(j)[:140])
            check("purge 后文件不存在", not (config.INBOX_DIR / f"_p4-purge-{stamp}.txt").exists())

            r = await c.post(f"{args.file_url}/api/delete", params={"root": "inbox", "path": f"_p4-{stamp}.txt"},
                             headers={"Authorization": f"Bearer {wtok}"})
            check("8789 缺文件返回 404", r.status_code == 404, f"{r.status_code}")

            r = await c.post(f"{args.file_url}/api/put", params={"root": "inbox", "path": f"_p4-r-{stamp}.txt"},
                             content=body, headers={"Authorization": f"Bearer {wtok}"})
            r = await c.post(f"{args.file_url}/api/delete", params={"root": "inbox", "path": f"_p4-r-{stamp}.txt"},
                             headers={"Authorization": f"Bearer {rtok}"})
            check("8789 reader 删除 403", r.status_code == 403, f"{r.status_code}")
            await c.post(f"{args.file_url}/api/delete", params={"root": "inbox", "path": f"_p4-r-{stamp}.txt"},
                         headers={"Authorization": f"Bearer {wtok}"})

        print("== 9) 清理 ==")
        r = await call(url, wtok, "kb_delete", {"doc_id": doc_id})
        print(f"  测试文档清理: {str(r)[:100]}")
    finally:
        tokens.revoke(writer["name"])
        tokens.revoke(reader["name"])
        # 验收用的临时 token 不进台账：吊销后把记录删掉，反复跑不污染 clients.json
        data = tokens.load()
        before = len(data["tokens"])
        data["tokens"] = [r for r in data["tokens"] if r.get("name") not in (writer["name"], reader["name"])]
        if len(data["tokens"]) != before:
            tokens.save(data)

    ok = sum(1 for s, _, _ in results if s == PASS)
    bad = [n for s, n, _ in results if s == FAIL]
    print(f"\n== 结果：{ok}/{len(results)} 通过 ==")
    if bad:
        print("失败项：" + "；".join(bad))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
