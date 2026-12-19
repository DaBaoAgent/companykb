#!/usr/bin/env python
"""P0 验收脚本 —— 权限 / 只读库 / 版本冲突 / 匿名拒绝 / 审计，一次跑完。

用法：python tools/verify_p0.py [--url http://127.0.0.1:8788/mcp]
它会临时签发 2 枚测试 token（reader/writer），跑完自动吊销。
按默认 config/kbs.json 断言：common 可写、marketing 越权、sop 只读。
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


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8788/mcp")
    args = ap.parse_args()
    url = args.url

    print("签发临时测试 token ...")
    reader = tokens.issue("__test-reader", role="reader", kbs=["*"])
    writer = tokens.issue("__test-writer", role="writer", kbs=["product", "common"])
    try:
        print("\n== 1. 匿名访问必须被拒 ==")
        r = await call(url, None, "kb_search", {"query": "验收"})
        check("匿名 kb_search 被拒", "error" in r, str(r)[:80])

        print("\n== 2. reader：能检索、不能写 ==")
        r = await call(url, reader["token"], "kb_search", {"query": "产品 参数", "top_k": 3})
        check("reader 能检索", "hits" in r and "error" not in r, f"命中 {r.get('total')} 条")
        r = await call(url, reader["token"], "kb_write", {"title": "reader 不该写进去", "content": "x", "kb": "common"})
        check("reader 写入被拒", "error" in r, str(r.get("error", ""))[:60])

        print("\n== 3. writer：能写有权限的库，不能写无权限的库 ==")
        r = await call(url, writer["token"], "kb_write", {
            "title": "__verify_writer_probe", "content": "# 验收探针\n\n这是一条 P0 验收写入的测试文档，验完即删。", "kb": "common"})
        ok = "doc_id" in r
        check("writer 写 common 成功", ok, f"v{r.get('version')} {r.get('doc_id', r.get('error'))}")
        probe_id = r.get("doc_id")
        r = await call(url, writer["token"], "kb_write", {"title": "越权", "content": "x", "kb": "marketing"})
        check("writer 越权写 marketing 被拒", "error" in r, str(r.get("error", ""))[:60])

        print("\n== 4. 只读库（默认 sop）拒绝写入 ==")
        r = await call(url, writer["token"], "kb_write", {"title": "SOP 直写", "content": "x", "kb": "sop"})
        check("写 sop 被拒（只读）", "error" in r, str(r.get("error", ""))[:60])

        print("\n== 5. 版本冲突（乐观锁）==")
        r1 = await call(url, writer["token"], "kb_write", {
            "title": "__verify_conflict", "content": "# v1\n\n第一版。", "kb": "common"})
        cid = r1.get("doc_id")
        r2 = await call(url, writer["token"], "kb_write", {
            "title": "__verify_conflict", "content": "# v2\n\n第二版。", "kb": "common", "doc_id": cid,
            "expected_version": r1.get("version")})
        check("带正确 expected_version 更新成功", "doc_id" in r2, f"v{r2.get('version')}")
        r3 = await call(url, writer["token"], "kb_write", {
            "title": "__verify_conflict", "content": "# v3 抢写", "kb": "common", "doc_id": cid,
            "expected_version": 1})
        check("过期 expected_version 返回冲突", "current_version" in r3 or "冲突" in str(r3.get("error", "")),
              str(r3.get("error", ""))[:60])

        print("\n== 5b. 同名标题不再静默覆盖 / 正文上限 ==")
        r = await call(url, writer["token"], "kb_write", {
            "title": "__verify_conflict", "content": "# 同名再写一次", "kb": "common"})
        check("同标题再写被拒（conflict=title_exists）", r.get("conflict") == "title_exists",
              str(r)[:120])
        r = await call(url, writer["token"], "kb_write", {
            "title": "__verify_conflict", "content": "# 显式覆盖", "kb": "common", "overwrite": True})
        check("overwrite=true 允许覆盖", "doc_id" in r, f"v{r.get('version')}")
        r = await call(url, writer["token"], "kb_write", {
            "title": "__verify_big", "content": "x" * 2_000_001, "kb": "common"})
        check("超 2M 字符正文被拒", "limit" in r, str(r)[:100])

        print("\n== 6. kb_read 分页 ==")
        r = await call(url, writer["token"], "kb_read", {"doc_id": cid, "max_chars": 3})
        check("kb_read 返回分页信息", "has_more" in r, f"has_more={r.get('has_more')} total={r.get('total_chars')}")

        print("\n== 7. 清理探针文档 ==")
        from kb.providers import get_provider

        p = get_provider()
        for did in (probe_id, cid):
            if did:
                p.delete_doc(did)
        check("探针已删除", all(p.get_doc(d) is None for d in (probe_id, cid) if d))

        print("\n== 8. 审计日志 ==")
        audit_path = config.AUDIT_LOG
        lines = audit_path.read_text(encoding="utf-8").splitlines() if audit_path.exists() else []
        recent = [json.loads(x) for x in lines[-40:] if x.strip()]
        actions = {r.get("action") for r in recent}
        check("audit.jsonl 有记录", len(lines) > 0, f"共 {len(lines)} 行")
        check("审计覆盖 search/write", {"kb_search", "kb_write"} <= actions, f"近期动作 {sorted(actions)}")
        bad = [r for r in recent if r.get("action") == "kb_write" and r.get("status") != "ok"]
        check("审计记录了被拒的写入", len(bad) > 0, f"{len(bad)} 条 status!=ok")
    finally:
        tokens.revoke("__test-reader")
        tokens.revoke("__test-writer")

    print("\n==== 汇总 ====")
    fails = [r for r in results if r[0] == FAIL]
    print(f"  通过 {len(results) - len(fails)} / {len(results)}")
    for st, name, detail in results:
        if st == FAIL:
            print(f"  {FAIL}: {name}  {detail}")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
