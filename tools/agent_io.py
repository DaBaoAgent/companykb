#!/usr/bin/env python
"""P3 产物交接契约 —— _agent_io\\<task_id>\\{task.md, result.json, report.md}

三件套各自的分工（少一件，接力的人就得靠猜）：

  task.md       任务卡：要什么、验收标准、依赖、谁建的 —— 由看板任务生成骨架
  result.json   机器读的结果：status / summary / artifacts / evidence / metrics
  report.md     人读的报告：做了什么、结论、下一步、坑

用法：
  python tools/agent_io.py init  T-20261014-123456-abcd    # 建目录 + task.md + result.json 骨架
  python tools/agent_io.py check T-20261014-123456-abcd    # 校验三件套与产物路径
  python tools/agent_io.py list                            # 列出所有任务目录与完成度
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

from kb import config, tasks  # noqa: E402

REQUIRED_RESULT_KEYS = ("task_id", "status", "summary")


def io_dir(task_id: str) -> Path:
    return Path(config.AGENT_IO_ROOT) / task_id


def _task_md(task: dict) -> str:
    deps = task.get("depends_on") or []
    return f"""# {task['title']}

- **task_id**: `{task['task_id']}`
- **状态**: {task.get('printable_status', task['status'])}
- **优先级**: {task.get('priority')}　**关联库**: {task.get('kb') or '（无）'}
- **创建人**: {task.get('created_by') or '-'}　**指派**: {task.get('assignee') or '（公开）'}
- **依赖**: {', '.join(f'`{d}`' for d in deps) if deps else '无'}
- **认领人**: {task.get('claimed_by') or '（尚未认领）'}

## 要做什么

{task.get('body') or '（创建时未填 body，认领人需自行补全这一段）'}

## 产物放哪

本目录下三件套：`task.md`（本文件）、`result.json`（机器读）、`report.md`（人读）。
其他中间产物放本目录的 `files/` 子目录，并在 `result.json` 的 `artifacts` 里列出。
"""


def _result_skeleton(task: dict) -> dict:
    return {
        "task_id": task["task_id"],
        "status": "pending",  # pending | partial | done | failed
        "actor": task.get("claimed_by") or "",
        "summary": "",
        "artifacts": [],
        "evidence": [],
        "metrics": {},
        "notes": "完成后把 status 改成 done 并补 summary/artifacts，再跑 agent_io.py check 自检",
    }


def cmd_init(task_id: str) -> int:
    try:
        task = tasks.get(task_id)
    except tasks.TaskError as exc:
        print(f"✗ {exc}")
        return 1
    d = io_dir(task_id)
    d.mkdir(parents=True, exist_ok=True)
    (d / "files").mkdir(exist_ok=True)

    tmd = d / "task.md"
    if tmd.exists():
        print(f"· task.md 已存在，未覆盖：{tmd}")
    else:
        tmd.write_text(_task_md(task), encoding="utf-8")
        print(f"✓ 写 {tmd}")

    rj = d / "result.json"
    if rj.exists():
        print(f"· result.json 已存在，未覆盖：{rj}")
    else:
        rj.write_text(json.dumps(_result_skeleton(task), ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"✓ 写 {rj}")

    rmd = d / "report.md"
    if not rmd.exists():
        rmd.write_text(f"# 执行报告：{task['title']}\n\n（认领人完成后在这里写：做了什么、结论、证据、下一步）\n", encoding="utf-8")
        print(f"✓ 写 {rmd}")

    tasks.set_io_dir(task_id, str(d))
    print(f"\n目录：{d}")
    return 0


def _check_one(task_id: str, quiet: bool = False) -> tuple[bool, list[str]]:
    problems: list[str] = []
    d = io_dir(task_id)
    if not d.is_dir():
        return False, [f"目录不存在：{d}"]

    tmd, rj, rmd = d / "task.md", d / "result.json", d / "report.md"
    for f in (tmd, rj, rmd):
        if not f.exists():
            problems.append(f"缺 {f.name}")
        elif f.stat().st_size == 0:
            problems.append(f"{f.name} 是空文件")

    if rj.exists() and rj.stat().st_size:
        try:
            data = json.loads(rj.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            problems.append(f"result.json 不是合法 JSON：{exc}")
        else:
            if not isinstance(data, dict):
                problems.append("result.json 顶层不是对象")
            else:
                for k in REQUIRED_RESULT_KEYS:
                    if not data.get(k):
                        problems.append(f"result.json 缺 {k}")
                if data.get("status") == "pending":
                    problems.append("result.json 的 status 还是 pending")
                for a in data.get("artifacts") or []:
                    p = Path(a)
                    if not p.is_absolute():
                        p = d / a
                    if not p.exists():
                        problems.append(f"artifacts 里的路径不存在：{a}")

    ok = not problems
    if not quiet:
        print(("✓ " if ok else "✗ ") + f"{task_id}  {d}")
        for p in problems:
            print(f"    - {p}")
    return ok, problems


def cmd_check(task_id: str) -> int:
    ok, _ = _check_one(task_id)
    return 0 if ok else 1


def cmd_list() -> int:
    root = Path(config.AGENT_IO_ROOT)
    if not root.is_dir():
        print(f"（还没有任务目录：{root}）")
        return 0
    rows = []
    for d in sorted(root.iterdir()):
        if d.is_dir():
            ok, problems = _check_one(d.name, quiet=True)
            rows.append((d.name, "✓ 齐" if ok else f"✗ {len(problems)} 项待补", problems[0] if problems else ""))
    if not rows:
        print(f"（{root} 下没有任务目录）")
        return 0
    print(f"{config.AGENT_IO_ROOT}")
    for name, state, first in rows:
        print(f"  {state:<12} {name}" + (f"   {first}" if first else ""))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="P3 产物交接契约")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_init = sub.add_parser("init", help="建任务目录与三件套骨架")
    p_init.add_argument("task_id")
    p_chk = sub.add_parser("check", help="校验三件套与产物路径")
    p_chk.add_argument("task_id")
    sub.add_parser("list", help="列出所有任务目录与完成度")
    args = ap.parse_args()

    if args.cmd == "init":
        return cmd_init(args.task_id)
    if args.cmd == "check":
        return cmd_check(args.task_id)
    return cmd_list()


if __name__ == "__main__":
    raise SystemExit(main())
