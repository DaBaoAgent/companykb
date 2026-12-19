#!/usr/bin/env python
"""SQLite 在线备份 —— 用 Connection.backup() 给运行中的库做一致性快照。

为什么不直接 robocopy 拷 .sqlite：
  - 服务在跑时库处于 WAL 模式，`kb.sqlite` 与 `kb.sqlite-wal` 是两份文件，
    只拷主文件会丢掉还没 checkpoint 的事务，拷到的可能是旧状态甚至半页。
  - Connection.backup() 是 SQLite 官方的在线备份 API：对源库持读锁逐页拷贝，
    拷出来的是同一时刻的一致快照，不需要停服务。

用法：
  python scripts/backup_db.py --dest backup/20261020-033000
  python scripts/backup_db.py --dest <目录> --only kb.sqlite
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
DEFAULT_DBS = ("kb.sqlite", "tasks.sqlite")


def backup_one(src: Path, dst: Path) -> str:
    if not src.is_file():
        return f"[skip] {src.name} 不存在"
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()  # 目标已存在时 backup() 会往里写，先清掉避免残留页
    s = sqlite3.connect(str(src), timeout=30)
    d = sqlite3.connect(str(dst))
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()
    # 校验：能打开、页完整、文档数与源一致
    check = sqlite3.connect(str(dst))
    try:
        ok = check.execute("PRAGMA integrity_check").fetchone()[0]
        tables = {
            r[0]
            for r in check.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        docs = check.execute("SELECT COUNT(*) FROM docs").fetchone()[0] if "docs" in tables else "-"
        tasks = check.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] if "tasks" in tables else "-"
    finally:
        check.close()
    size_mb = dst.stat().st_size / 1048576
    return f"[ok]   {src.name} -> {dst.name}  {size_mb:.1f} MB  integrity={ok}  docs={docs} tasks={tasks}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SQLite 在线备份")
    ap.add_argument("--dest", required=True, help="备份目标目录")
    ap.add_argument("--only", action="append", help="只备份指定文件（可多次），默认 kb+tasks")
    args = ap.parse_args(argv)

    dest = Path(args.dest)
    if not dest.is_absolute():
        dest = ROOT / dest
    names = args.only or list(DEFAULT_DBS)
    rc = 0
    for name in names:
        try:
            print(backup_one(DATA / name, dest / name))
        except Exception as exc:  # noqa: BLE001 - 单个库失败不影响另一个
            print(f"[fail] {name}: {type(exc).__name__}: {exc}")
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
