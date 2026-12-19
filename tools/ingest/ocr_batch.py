#!/usr/bin/env python
"""批量 OCR —— 需要已安装 dabao_ocr 引擎的 Python 环境（引擎本体不在本仓库）。

用法：
  <ocr-python> tools/ingest/ocr_batch.py \
      --list data/ocr-queue.txt --out data/ocr-cache.jsonl [--max-side 1024]

输入：--list 每行一个图片路径（UTF-8 文本）；或 --dir 递归扫描图片目录
输出：JSONL，每行 {"path","text","chars","ok","ms"}
引擎在同一进程内复用，冷启动只付一次；单张失败不中断整批。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".jfif"}


def collect(args) -> list[str]:
    if args.list:
        lines = Path(args.list).read_text(encoding="utf-8").splitlines()
        return [ln.strip() for ln in lines if ln.strip()]
    root = Path(args.dir)
    out: list[str] = []
    for p in root.rglob("*"):
        if p.is_file() and p.suffix.lower() in IMAGE_SUFFIXES:
            out.append(str(p))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", default=None)
    ap.add_argument("--dir", default=None)
    ap.add_argument("--out", default="data/ocr-cache.jsonl")
    ap.add_argument("--language", default="简体中文")
    ap.add_argument("--max-side", type=int, default=1024)
    ap.add_argument("--parser", default=None)
    ap.add_argument("--resume", action="store_true", help="跳过输出里已有的路径")
    args = ap.parse_args()

    if not args.list and not args.dir:
        print("需要 --list 或 --dir")
        return 2

    paths = collect(args)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    done: set[str] = set()
    if args.resume and out_path.exists():
        for line in out_path.read_text(encoding="utf-8").splitlines():
            try:
                done.add(json.loads(line)["path"])
            except (json.JSONDecodeError, KeyError):
                continue
    todo = [p for p in paths if p not in done]
    print(f"待识别 {len(todo)} 张（清单共 {len(paths)}，已完成 {len(done)}）", flush=True)

    try:
        from dabao_ocr import recognize
    except ImportError:
        print("导入 dabao_ocr 失败：请用装好 dabao_ocr 引擎的 Python 运行本脚本（见 README「图片 OCR」）")
        return 3

    ok = fail = 0
    total_chars = 0
    t0 = time.time()
    with open(out_path, "a", encoding="utf-8") as fh:
        for i, path in enumerate(todo, 1):
            t1 = time.time()
            try:
                kwargs = {"language": args.language, "max_side_len": args.max_side}
                if args.parser:
                    kwargs["parser"] = args.parser
                res = recognize(path, **kwargs)
                text = (res.text or "").strip()
                ok += 1
                total_chars += len(text)
                rec = {"path": path, "text": text, "chars": len(text), "ok": True,
                       "ms": int((time.time() - t1) * 1000)}
            except Exception as exc:  # noqa: BLE001
                fail += 1
                rec = {"path": path, "text": "", "chars": 0, "ok": False,
                       "error": f"{type(exc).__name__}: {exc}", "ms": int((time.time() - t1) * 1000)}
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if i % 50 == 0:
                fh.flush()
                rate = i / max(time.time() - t0, 1)
                print(f"  ... {i}/{len(todo)}  ({rate:.1f} 张/秒, 已出 {total_chars} 字)", flush=True)

    print(f"\n完成 {ok} ｜ 失败 {fail} ｜ 共出文字 {total_chars} 字 ｜ 耗时 {(time.time() - t0) / 60:.1f} 分钟")
    print(f"缓存：{out_path}")
    return 1 if fail and not ok else 0


if __name__ == "__main__":
    raise SystemExit(main())
