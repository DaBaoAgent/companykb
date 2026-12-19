#!/usr/bin/env python
"""token 签发 / 吊销 / 查看 —— 身份 = 「人 + 客户端」。

用法（在项目根跑，或用 .venv 的 python）：
  python tools/admin.py issue --name "admin"        --role admin  --kbs "*" --save data/.issued/admin.token
  python tools/admin.py issue --name "kefu-hermes"  --role writer --kbs product,aftersale
  python tools/admin.py issue --name "zhangsan-web" --role reader --kbs "*"
  python tools/admin.py list
  python tools/admin.py revoke --name "zhangsan-web"
  python tools/admin.py verify --token "ckb_xxx"
  python tools/admin.py stats

角色：reader（只读）/ writer（可写非只读库）/ admin（全部 + 管理）
kbs：逗号分隔的库名，或 * 表示全部。同名重复签发 = 轮换（旧 token 立即失效）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

from kb import config, tokens  # noqa: E402


def _parse_kbs(raw: str | None) -> list[str]:
    if not raw:
        return ["*"]
    parts = [p.strip() for p in raw.replace("，", ",").split(",") if p.strip()]
    return parts or ["*"]


def cmd_issue(args: argparse.Namespace) -> int:
    try:
        rec = tokens.issue(
            args.name, role=args.role, kbs=_parse_kbs(args.kbs), note=args.note or "", days=args.days
        )
    except ValueError as exc:
        print(f"[错误] {exc}")
        return 2
    print("已签发：")
    print(f"  名称   : {rec['name']}")
    print(f"  角色   : {rec['role']}")
    print(f"  可见库 : {', '.join(rec['kbs'])}")
    print(f"  有效期 : {rec.get('expires_at') or '永不过期'}")
    if args.save:
        p = Path(args.save)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(rec["token"], encoding="ascii")
        print(f"  token  : 已写入 {p}（明文不入日志/聊天）")
    else:
        print(f"  token  : {rec['token']}")
    if args.role in ("writer", "admin"):
        env_name = f"COMPANY_KB_TOKEN_{rec['name'].upper().replace('-', '_')}"
        print(f"  建议环境变量名: {env_name}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    rows = tokens.list_tokens()
    if not rows:
        print("（还没有任何 token）")
        return 0
    print(f"{'名称':<24} {'角色':<8} {'库':<34} {'状态':<6} 签发时间 / 到期")
    for r in rows:
        state = "已吊销" if r.get("revoked_at") else "有效"
        if r.get("expires_at"):
            state = "已过期" if tokens._expired(r) else state
        tail = r.get("created_at", "")
        if r.get("expires_at"):
            tail += f"  到期 {r['expires_at']}"
        print(f"{r['name']:<24} {r['role']:<8} {','.join(r.get('kbs') or []):<34} {state:<6} {tail}")
    return 0


def cmd_revoke(args: argparse.Namespace) -> int:
    ok = tokens.revoke(args.name)
    print("已吊销" if ok else "未找到该 token 名")
    return 0 if ok else 1


def cmd_verify(args: argparse.Namespace) -> int:
    rec = tokens.verify(args.token)
    if not rec:
        print("无效或已吊销")
        return 1
    print(json.dumps(rec, ensure_ascii=False, indent=2))
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    from kb.providers import get_provider

    p = get_provider()
    stat = p.stat()
    print(f"server {stat['server_version']} / provider {stat['provider']} / 共 {stat['doc_total']} 篇")
    print(f"db: {stat['db_path']}")
    for k in stat["kbs"]:
        tag = " [只读]" if k["readonly"] else ""
        print(f"  {k['name']:<14} {k['label']:<10} {k['doc_count']:>5} 篇  最后入库: {k['last_ingest_at'] or '-'}{tag}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="公司知识库 token 管理")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("issue", help="签发/轮换 token")
    p.add_argument("--name", required=True, help="身份名，形如 姓名-客户端")
    p.add_argument("--role", default="reader", choices=list(config.ROLES))
    p.add_argument("--kbs", default="*", help="逗号分隔的库名，或 *")
    p.add_argument("--note", default="")
    p.add_argument("--save", default=None, help="把明文 token 写入该文件（不打印）")
    p.add_argument(
        "--days",
        type=int,
        default=None,
        help="有效期天数；不填=永不过期。长期驻留的自动化凭据建议 90",
    )
    p.set_defaults(func=cmd_issue)

    p = sub.add_parser("list", help="列出所有 token（不含明文）")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("revoke", help="吊销 token")
    p.add_argument("--name", required=True)
    p.set_defaults(func=cmd_revoke)

    p = sub.add_parser("verify", help="校验一枚 token")
    p.add_argument("--token", required=True)
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("stats", help="知识库规模")
    p.set_defaults(func=cmd_stats)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
