#!/usr/bin/env python
"""P3 审计看板 —— 任务看板 + 审计日志渲染成单文件 HTML（双击就能看）。

数据源只读，不写任何业务数据：
  data/tasks.sqlite    任务、依赖、流水
  logs/audit.jsonl     每次读写的审计记录

用法：
  python tools/audit_dashboard.py                     # 写 reports/audit-dashboard.html
  python tools/audit_dashboard.py --open              # 顺便用默认浏览器打开
  python tools/audit_dashboard.py --audit-tail 500    # 多带一些审计记录
"""

from __future__ import annotations

import argparse
import html
import json
import sqlite3
import sys
import webbrowser
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

from kb import config, tasks as taskboard  # noqa: E402

OUT = ROOT / "reports" / "audit-dashboard.html"

CSS = """
:root{--bg:#0f1216;--panel:#171b21;--line:#242a33;--fg:#dfe4ea;--dim:#8b95a3;--ok:#4ec9a5;--warn:#e0b341;--bad:#e06c75;--acc:#61afef}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 "Microsoft YaHei",-apple-system,Segoe UI,sans-serif}
header{padding:22px 28px 8px}
h1{margin:0 0 4px;font-size:20px}
.sub{color:var(--dim);font-size:12px}
main{padding:8px 28px 60px}
section{margin:22px 0;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px 18px}
h2{margin:0 0 12px;font-size:15px;color:var(--acc);font-weight:600}
.cards{display:flex;flex-wrap:wrap;gap:10px}
.card{background:#12161b;border:1px solid var(--line);border-radius:8px;padding:10px 16px;min-width:96px}
.card b{display:block;font-size:22px;line-height:1.3}
.card span{color:var(--dim);font-size:12px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--dim);font-weight:600;font-size:12px}
tr:last-child td{border-bottom:none}
code{background:#0c0f13;padding:1px 5px;border-radius:4px;color:#c8d0da;font-size:12px}
.st-open{color:var(--acc)}.st-claimed{color:var(--warn)}.st-done{color:var(--ok)}.st-cancelled{color:var(--dim)}.st-blocked{color:var(--bad)}
.dim{color:var(--dim)}
.pill{display:inline-block;padding:1px 7px;border-radius:10px;background:#0c0f13;border:1px solid var(--line);font-size:12px}
"""


def _esc(x) -> str:
    return html.escape(str(x if x is not None else ""))


def _status_class(t: dict) -> str:
    return "st-" + (t.get("printable_status") or t.get("status") or "open")


def _load_audit(tail: int) -> list[dict]:
    p = config.AUDIT_LOG
    if not p.exists():
        return []
    lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()[-tail:]
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def render(audit_tail: int = 300) -> str:
    st = taskboard.stats()
    all_tasks = taskboard.list_tasks(limit=200)["items"]
    events = taskboard.history(limit=60)
    audit = _load_audit(audit_tail)
    by_action = Counter(a.get("action", "?") for a in audit)
    by_actor = Counter(a.get("token_name", "-") for a in audit)
    denied = [a for a in audit if a.get("status") not in (None, "ok")]

    cards = [
        ("任务总数", st["total"]), ("待认领", st["ready"]), ("进行中", st["by_status"]["claimed"]),
        ("已完成", st["by_status"]["done"]), ("被依赖阻塞", st["blocked"]), ("已取消", st["by_status"]["cancelled"]),
        ("审计记录", len(audit)), ("被拒操作", len(denied)),
    ]
    card_html = "".join(f'<div class="card"><b>{_esc(v)}</b><span>{_esc(k)}</span></div>' for k, v in cards)

    rows = []
    for t in all_tasks:
        rows.append(
            "<tr>"
            f'<td><code>{_esc(t["task_id"])}</code></td>'
            f'<td>{_esc(t["title"])}</td>'
            f'<td class="{_status_class(t)}">{_esc(t.get("printable_status"))}</td>'
            f'<td>{_esc(t.get("claimed_by") or "-")}</td>'
            f'<td class="dim">{_esc(t.get("updated_at"))}</td>'
            f'<td>{"✓" if not (t.get("unmet_deps") or []) else "等 " + _esc(",".join(t["unmet_deps"]))}</td>'
            "</tr>"
        )
    task_table = ("<table><tr><th>task_id</th><th>标题</th><th>状态</th><th>认领人</th><th>更新时间</th><th>依赖</th></tr>"
                  + ("".join(rows) or '<tr><td colspan="6" class="dim">还没有任务</td></tr>') + "</table>")

    ev_rows = "".join(
        f'<tr><td class="dim">{_esc(e["ts"])}</td><td><code>{_esc(e["task_id"])}</code></td>'
        f'<td>{_esc(e["actor"])}</td><td class="pill">{_esc(e["action"])}</td>'
        f'<td class="dim">{_esc((e.get("detail") or "")[:120])}</td></tr>'
        for e in events
    )
    ev_table = ("<table><tr><th>时间</th><th>任务</th><th>谁</th><th>动作</th><th>说明</th></tr>"
                + (ev_rows or '<tr><td colspan="5" class="dim">还没有流水</td></tr>') + "</table>")

    action_pills = " ".join(f'<span class="pill">{_esc(k)} × {v}</span>' for k, v in by_action.most_common(14))
    actor_pills = " ".join(f'<span class="pill">{_esc(k)} × {v}</span>' for k, v in by_actor.most_common(14))

    au_rows = "".join(
        f'<tr><td class="dim">{_esc(a.get("ts"))}</td><td>{_esc(a.get("token_name"))}</td>'
        f'<td>{_esc(a.get("role"))}</td><td><code>{_esc(a.get("action"))}</code></td>'
        f'<td class="dim">{_esc(a.get("doc_id") or a.get("kb") or "")}</td>'
        f'<td class="{"dim" if a.get("status") in (None, "ok") else "st-blocked"}">{_esc(a.get("status"))}</td></tr>'
        for a in reversed(audit[-60:])
    )
    au_table = ("<table><tr><th>时间</th><th>身份</th><th>角色</th><th>动作</th><th>对象</th><th>结果</th></tr>"
                + (au_rows or '<tr><td colspan="6" class="dim">还没有审计记录</td></tr>') + "</table>")

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>知识库 · 协同看板</title><style>{CSS}</style></head>
<body>
<header>
  <h1>知识库 · 协同看板</h1>
  <div class="sub">生成时间 {_esc(taskboard.now_iso())}　·　任务库 <code>{_esc(config.TASKS_DB)}</code>　·　审计 <code>{_esc(config.AUDIT_LOG)}</code>　·　产物契约 <code>{_esc(config.AGENT_IO_ROOT)}</code></div>
</header>
<main>
  <section><h2>概览</h2><div class="cards">{card_html}</div></section>
  <section><h2>任务看板</h2>{task_table}</section>
  <section><h2>任务流水（最近 60 条）</h2>{ev_table}</section>
  <section><h2>审计：动作分布</h2><div>{action_pills or '<span class="dim">暂无</span>'}</div>
    <div style="margin-top:10px">{actor_pills or ''}</div></section>
  <section><h2>审计：最近记录（倒序 60 条 / 共读入 {len(audit)} 条）</h2>{au_table}</section>
</main>
</body></html>
"""


def main() -> int:
    ap = argparse.ArgumentParser(description="P3 审计看板（生成静态 HTML）")
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--audit-tail", type=int, default=300, help="读审计日志的尾部条数")
    ap.add_argument("--open", action="store_true", help="生成后用默认浏览器打开")
    args = ap.parse_args()

    dest = Path(args.out)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(render(args.audit_tail), encoding="utf-8")
    print(f"已生成：{dest}  （{dest.stat().st_size} 字节）")
    if args.open:
        webbrowser.open(dest.as_uri())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
