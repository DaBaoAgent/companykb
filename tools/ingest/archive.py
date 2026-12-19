#!/usr/bin/env python
"""原件归档 —— 把源目录的原文件搬进本机存档区（保留相对路径），并写可校验的 manifest。

为什么需要：索引（kb.sqlite）只存可检索文本，不是备份；源目录清理/下线前，
知识库必须自己持有原件，否则图片/视频/PPT/扫描件会随源一起消失。

三个子命令：
  plan  <源目录>   只统计（文件数/大小/与目标的差异），不搬
  copy  <源目录>   搬运（断点续传：目标已存在且大小一致则跳过）
  verify <源目录>  校验（逐文件比对大小，抽样 sha256；给出缺失/不一致清单）

manifest：<项目根>/data/archive-manifest.jsonl，每行一个文件的搬运记录。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "server"))

from kb import config  # noqa: E402

from kb_ingest import hit_blacklist  # noqa: E402  与灌库用同一套黑名单规则，避免两处口径漂移

DEFAULT_DEST = config.FILES_DIR
MANIFEST = config.DATA_DIR / "archive-manifest.jsonl"
SENSITIVE_SKIPPED = config.DATA_DIR / "sensitive-skipped.txt"
SKIP_NAMES = {"Thumbs.db", "desktop.ini", ".DS_Store"}


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024.0
    return f"{n:.1f} TB"


def walk_files(root: Path, skip_sensitive: bool = True):
    """遍历源目录。skip_sensitive=True 时跳过命中黑名单的文件（凭据/财务/证书类不搬）。"""
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in ("$RECYCLE.BIN", "System Volume Information")]
        for fn in fns:
            if fn in SKIP_NAMES:
                continue
            p = Path(dp) / fn
            if skip_sensitive:
                try:
                    rel = p.relative_to(root).as_posix()
                except ValueError:
                    rel = p.name
                if hit_blacklist(rel):
                    continue
            yield p


def write_sensitive_report(root: Path) -> int:
    """把将被跳过的敏感文件写成留档清单（源盘删除后这就是唯一记录）。"""
    rows: list[str] = []
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in ("$RECYCLE.BIN", "System Volume Information")]
        for fn in fns:
            if fn in SKIP_NAMES:
                continue
            p = Path(dp) / fn
            try:
                rel = p.relative_to(root).as_posix()
            except ValueError:
                continue
            kw = hit_blacklist(rel)
            if kw:
                try:
                    sz = p.stat().st_size
                except OSError:
                    sz = 0
                rows.append(f"{rel}\t{sz}\t{kw}")
    SENSITIVE_SKIPPED.parent.mkdir(parents=True, exist_ok=True)
    SENSITIVE_SKIPPED.write_text("\n".join(rows) + "\n", encoding="utf-8")
    return len(rows)


def sha256_of(p: Path, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        while True:
            b = fh.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def cmd_plan(args: argparse.Namespace) -> int:
    src, dest = Path(args.path), Path(args.dest)
    files = 0
    total = 0
    present = 0
    present_bytes = 0
    todo = 0
    todo_bytes = 0
    t0 = time.time()
    for p in walk_files(src, not args.include_sensitive):
        try:
            sz = p.stat().st_size
        except OSError:
            continue
        files += 1
        total += sz
        rel = p.relative_to(src)
        tgt = dest / rel
        if tgt.exists() and tgt.stat().st_size == sz:
            present += 1
            present_bytes += sz
        else:
            todo += 1
            todo_bytes += sz
    print(f"源：{src}")
    print(f"目标：{dest}")
    print(f"\n源文件总数 {files} ｜ 总大小 {human(total)}")
    print(f"目标已有（大小一致，将跳过）{present} 个 / {human(present_bytes)}")
    print(f"待搬运 {todo} 个 / {human(todo_bytes)}")
    print(f"\n耗时 {time.time() - t0:.1f}s")
    return 0


def cmd_copy(args: argparse.Namespace) -> int:
    src, dest = Path(args.path), Path(args.dest)
    dest.mkdir(parents=True, exist_ok=True)
    files = copied = skipped = failed = 0
    copied_bytes = 0
    t0 = time.time()
    manifest = open(MANIFEST, "a", encoding="utf-8")
    failures: list[str] = []
    if not args.include_sensitive:
        n = write_sensitive_report(src)
        print(f"（按你的决定跳过敏感文件 {n} 个，清单已留档：{SENSITIVE_SKIPPED}）")
    try:
        for p in walk_files(src, not args.include_sensitive):
            files += 1
            try:
                st = p.stat()
                sz = st.st_size
            except OSError as exc:
                failures.append(f"{p} :: {exc}")
                failed += 1
                continue
            rel = p.relative_to(src)
            tgt = dest / rel
            if tgt.exists():
                try:
                    if tgt.stat().st_size == sz and not args.force:
                        skipped += 1
                        continue
                except OSError:
                    pass
            try:
                tgt.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, tgt, follow_symlinks=False)
                copied += 1
                copied_bytes += sz
                manifest.write(
                    json.dumps(
                        {"rel": rel.as_posix(), "size": sz, "mtime": int(st.st_mtime),
                         "copied_at": now_iso(), "src": str(src)},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            except Exception as exc:  # noqa: BLE001 - 单文件失败不中断整批
                failed += 1
                failures.append(f"{rel} :: {type(exc).__name__}: {exc}")
            if copied and copied % 200 == 0:
                manifest.flush()
                rate = copied_bytes / max(time.time() - t0, 1) / 1024**2
                print(f"  ... 已搬 {copied} 个 / {human(copied_bytes)}  ({rate:.1f} MB/s)", flush=True)
    finally:
        manifest.close()

    print(f"\n扫描 {files} 个 ｜ 新搬 {copied} 个 / {human(copied_bytes)} ｜ 跳过 {skipped} ｜ 失败 {failed}")
    print(f"耗时 {(time.time() - t0) / 60:.1f} 分钟")
    if failures:
        fp = config.LOGS_DIR / "archive-failures.txt"
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text("\n".join(failures), encoding="utf-8")
        print(f"失败清单：{fp}")
    print(f"manifest：{MANIFEST}")
    return 1 if failed else 0


def cmd_verify(args: argparse.Namespace) -> int:
    src, dest = Path(args.path), Path(args.dest)
    missing: list[str] = []
    size_bad: list[str] = []
    checked = 0
    bytes_ok = 0
    hashed = 0
    hash_bad: list[str] = []
    sample_every = max(1, args.hash_sample)

    for p in walk_files(src, not args.include_sensitive):
        rel = p.relative_to(src)
        tgt = dest / rel
        try:
            sz = p.stat().st_size
        except OSError:
            continue
        checked += 1
        if not tgt.exists():
            missing.append(rel.as_posix())
            continue
        tsz = tgt.stat().st_size
        if tsz != sz:
            size_bad.append(f"{rel} 源={sz} 目标={tsz}")
            continue
        bytes_ok += sz
        if args.hash_all or checked % sample_every == 0:
            if sha256_of(p) != sha256_of(tgt):
                hash_bad.append(rel.as_posix())
            hashed += 1

    print(f"校验文件 {checked} 个 ｜ 大小一致 {human(bytes_ok)}")
    print(f"缺失 {len(missing)} ｜ 大小不符 {len(size_bad)} ｜ 抽样哈希不符 {len(hash_bad)}（抽了 {hashed} 个）")
    for label, rows in (("缺失", missing), ("大小不符", size_bad), ("哈希不符", hash_bad)):
        for r in rows[:20]:
            print(f"  [{label}] {r}")
    report = config.LOGS_DIR / "archive-verify.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(
        json.dumps(
            {"src": str(src), "dest": str(dest), "checked": checked, "missing": missing,
             "size_mismatch": size_bad, "hash_mismatch": hash_bad, "hashed": hashed,
             "verified_at": now_iso()},
            ensure_ascii=False, indent=1),
        encoding="utf-8")
    print(f"报告：{report}")
    return 1 if (missing or size_bad or hash_bad) else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="原件归档")
    sub = ap.add_subparsers(dest="cmd", required=True)

    for name, fn in (("plan", cmd_plan), ("copy", cmd_copy), ("verify", cmd_verify)):
        p = sub.add_parser(name)
        p.add_argument("path", help="源目录")
        p.add_argument("--dest", default=str(DEFAULT_DEST))
        p.add_argument("--include-sensitive", action="store_true",
                       help="连黑名单文件一起搬（默认跳过：凭据/财务/证书类）")
        if name == "copy":
            p.add_argument("--force", action="store_true", help="已存在也重搬")
        if name == "verify":
            p.add_argument("--hash-sample", type=int, default=20, help="每 N 个文件抽 1 个做 sha256")
            p.add_argument("--hash-all", action="store_true", help="全部做 sha256（慢）")
        p.set_defaults(func=fn)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
