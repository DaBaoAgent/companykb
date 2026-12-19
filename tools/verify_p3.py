#!/usr/bin/env python
"""P3 验收：两个客户端接力同一任务 + 产物交接契约 + 看板概览。

原文档的验收判据：**两个不同客户端能接力同一任务**。
这里用两枚不同 token 模拟两个客户端（A = data/.issued/admin.token 的常驻身份，B = 现场签发的临时 token）。

覆盖：
  1) A 建任务 → B 认领（接力开始）
  2) A 也去抢同一任务 → 必须冲突（不能双写）
  3) B 写产物契约目录（agent_io init）→ 填 result.json/report.md
  4) B 标记完成（带 artifacts）→ A 能查到 done + result（接力闭环）
  5) 依赖：child 依赖 parent（parent 已完成 → 可认领）；grandchild 依赖未完成的 child → blocked 且认领被拒
  6) 产物契约自检、看板概览、审计留痕

用法：python tools/verify_p3.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

import httpx2  # noqa: E402
from mcp.client.session import ClientSession  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

from kb import config, tasks as taskboard, tokens as tokenmod  # noqa: E402

PASS: list[str] = []
FAIL: list[str] = []
CREATED: list[str] = []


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


class Client:
    """一个带自己 token 的 MCP 客户端 = 一个身份。"""

    def __init__(self, label: str, url: str, token: str):
        self.label = label
        self.url = url
        self.token = token
        self._http: httpx2.AsyncClient | None = None
        self._ctx = None
        self.session: ClientSession | None = None

    async def __aenter__(self):
        self._http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {self.token}"}, timeout=30.0, trust_env=False)
        self._ctx = streamable_http_client(self.url, http_client=self._http)
        read, write = await self._ctx.__aenter__()
        self._session_ctx = ClientSession(read, write)
        self.session = await self._session_ctx.__aenter__()
        await self.session.initialize()
        return self

    async def __aexit__(self, *exc):
        await self._session_ctx.__aexit__(*exc)
        await self._ctx.__aexit__(*exc)
        await self._http.aclose()

    async def call(self, tool: str, args: dict) -> dict:
        return _json_of(await self.session.call_tool(tool, args))


async def run(url: str) -> int:
    suffix = uuid.uuid4().hex[:4]
    b_name = f"p3-verifier-{suffix}"
    issued = tokenmod.issue(b_name, role="writer", note="P3 验收临时 token（跑完自动吊销）")
    b_token = issued["token"]
    a_token = _load_token()
    a_rec = tokenmod.verify(a_token) or {}
    a_name = a_rec.get("name") or "admin"
    print(f"[identity] A = {a_name}（{a_rec.get('role', '?')}）；B = {b_name}（writer，临时）\n")

    try:
        async with Client("A", url, a_token) as A, Client("B", url, b_token) as B:
            tools = [t.name for t in (await A.session.list_tools()).tools]
            check("MCP 暴露 task_* 工具", all(t in tools for t in
                  ("task_create", "task_list", "task_claim", "task_note", "task_done", "task_stat")),
                  f"共 {len(tools)} 个工具")
            check("原有 kb_* 工具未丢", all(t in tools for t in
                  ("kb_search", "kb_read", "kb_write", "kb_list", "kb_stat")))

            # 1) A 建任务
            t1 = await A.call("task_create", {
                "title": f"[P3验收] 接力测试 {suffix}",
                "body": "验收标准：B 认领并完成；产物写进 agent_io 契约目录。",
                "priority": 1,
            })
            parent = t1.get("task", {}).get("task_id")
            if not parent:
                check("A 创建任务", False, str(t1)[:200])
                return _summary()
            CREATED.append(parent)
            check("A 创建任务", t1["task"]["status"] == "open", parent)
            check("创建时带出 io_dir", bool(t1.get("io_dir")), t1.get("io_dir", ""))

            # 2) B 认领
            hijack = await B.call("task_claim", {"task_id": parent})
            check("B 认领成功", hijack.get("task", {}).get("status") == "claimed",
                  f"claimed_by={hijack.get('task', {}).get('claimed_by')}")

            # 3) A 再抢 → 必须冲突
            steal = await A.call("task_claim", {"task_id": parent})
            check("A 抢已被认领的任务被拒（不双写）", bool(steal.get("error")), str(steal.get("error", ""))[:70])

            # 4) B 写进展
            note = await B.call("task_note", {"task_id": parent, "note": "已完成检索与整理，正在写报告"})
            check("B 追加进展", not note.get("error"))

            # 5) B 造产物契约目录
            rc = _init_io(parent)
            check("产物契约目录生成", rc == 0, f"agent_io.py init → rc={rc}")
            d = Path(config.AGENT_IO_ROOT) / parent
            (d / "report.md").write_text("# 执行报告\n\nB 客户端完成：整理完成并落盘。\n", encoding="utf-8")
            (d / "result.json").write_text(json.dumps({
                "task_id": parent,
                "status": "done",
                "actor": b_name,
                "summary": "接力测试：B 认领并完成，产物落在契约目录",
                "artifacts": ["report.md"],
                "evidence": ["task_events 里有 claim/note/done 三条流水"],
                "metrics": {"steps": 3},
            }, ensure_ascii=False, indent=2), encoding="utf-8")

            # 6) B 完成任务
            fin = await B.call("task_done", {
                "task_id": parent,
                "result": "接力完成：查询→整理→落盘",
                "artifacts": [str(d / "report.md")],
            })
            check("B 标记完成", fin.get("task", {}).get("status") == "done",
                  f"done_at={fin.get('task', {}).get('done_at')}")

            # 7) A 侧看到闭环
            seen = await A.call("task_list", {"status": "done", "limit": 50})
            hit = [t for t in seen.get("items", []) if t["task_id"] == parent]
            check("A 能看到 B 完成的任务与产物",
                  bool(hit) and hit[0]["result"].startswith("接力完成") and bool(hit[0]["artifacts"]),
                  f"artifacts={len(hit[0]['artifacts']) if hit else 0}")

            # 8) 依赖链
            t2 = await A.call("task_create", {"title": f"[P3验收] 下游任务 {suffix}", "depends_on": [parent]})
            child = t2.get("task", {}).get("task_id")
            CREATED.append(child)
            check("依赖已完成 → child 不 blocked", t2.get("task", {}).get("blocked") is False)

            t3 = await A.call("task_create", {"title": f"[P3验收] 再下游 {suffix}", "depends_on": [child]})
            grand = t3.get("task", {}).get("task_id")
            CREATED.append(grand)
            check("依赖未完成 → grandchild 标 blocked", t3.get("task", {}).get("printable_status") == "blocked",
                  f"unmet={t3.get('task', {}).get('unmet_deps')}")
            blocked_claim = await B.call("task_claim", {"task_id": grand})
            check("blocked 任务认领被拒", bool(blocked_claim.get("error")),
                  str(blocked_claim.get("error", ""))[:70])

            # 9) 产物契约自检
            ok_io, problems = _check_io(parent)
            check("产物契约自检通过（三件套齐）", ok_io, str(problems)[:120])

            # 10) 看板
            st = await A.call("task_stat", {})
            check("看板概览可读", st.get("total", 0) >= 3 and "recent" in st,
                  f"total={st.get('total')} done={st.get('by_status', {}).get('done')} blocked={st.get('blocked')}")
            check("看板记录了参与人", b_name in (st.get("actors") or []) or a_name in (st.get("actors") or []),
                  str(st.get("actors"))[:80])

        # 11) 审计留痕
        audit_path = config.AUDIT_LOG
        tail = audit_path.read_text(encoding="utf-8", errors="ignore").splitlines()[-200:]
        task_actions = [json.loads(x).get("action") for x in tail if '"task_' in x]
        check("审计里有 task_* 记录",
              all(a in task_actions for a in ("task_create", "task_claim", "task_note", "task_done")),
              str(sorted(set(task_actions))))

    finally:
        tokenmod.revoke(b_name)
        for tid in CREATED:
            _purge(tid)

    return _summary()


def _init_io(task_id: str) -> int:
    """走脚本方式调用（避免包路径问题）。"""
    import subprocess

    py = sys.executable
    return subprocess.run([py, str(ROOT / "tools" / "agent_io.py"), "init", task_id],
                          cwd=str(ROOT), capture_output=True).returncode


def _check_io(task_id: str):
    import subprocess

    py = sys.executable
    p = subprocess.run([py, str(ROOT / "tools" / "agent_io.py"), "check", task_id],
                       cwd=str(ROOT), capture_output=True, text=True)
    return p.returncode == 0, (p.stdout + p.stderr).strip()[:200]


def _purge(task_id: str) -> None:
    """清掉验收产生的任务（含依赖与事件），保持看板干净。"""
    import shutil
    import sqlite3

    try:
        conn = sqlite3.connect(config.TASKS_DB, timeout=10)
        with conn:
            conn.execute("DELETE FROM task_events WHERE task_id=?", (task_id,))
            conn.execute("DELETE FROM task_deps WHERE child_id=? OR parent_id=?", (task_id, task_id))
            conn.execute("DELETE FROM tasks WHERE task_id=?", (task_id,))
        conn.close()
    except sqlite3.Error:
        pass
    d = Path(config.AGENT_IO_ROOT) / task_id
    if d.is_dir():
        shutil.rmtree(d, ignore_errors=True)


def _summary() -> int:
    print(f"\n{len(PASS)}/{len(PASS) + len(FAIL)} 通过")
    if FAIL:
        print("失败项：" + "；".join(FAIL))
    return 0 if not FAIL else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="P3 验收")
    ap.add_argument("--url", default="http://127.0.0.1:8788/mcp")
    args = ap.parse_args()
    return asyncio.run(run(args.url))


if __name__ == "__main__":
    raise SystemExit(main())
