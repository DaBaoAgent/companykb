#!/usr/bin/env python
"""扫描件 PDF 的 OCR —— 需要 pymupdf + dabao_ocr 引擎（引擎本体不在本仓库）。

用途：没有文本层的 PDF（扫描件、图册、拍照版目录）用 openpyxl/pymupdf 提不出字，
只能把每页渲染成图片再 OCR。渲染 150 DPI 足够识别正文，又不至于太慢。

用法：
  <ocr-python> tools/ingest/ocr_pdf.py \
      --list data/pdf-ocr-queue.txt --out data/ocr-cache.jsonl [--dpi 150] [--max-pages 80]

输出：JSONL（每行 {"path","text","pages","chars","ok"}），可直接被 kb_ingest.py 的
      --ocr-cache 复用（同一份缓存文件，按路径匹配）。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

PDF_SUFFIX = ".pdf"


def collect(args) -> list[str]:
    if args.list:
        return [ln.strip() for ln in Path(args.list).read_text(encoding="utf-8").splitlines() if ln.strip()]
    out: list[str] = []
    for p in Path(args.dir).rglob("*"):
        if p.is_file() and p.suffix.lower() == PDF_SUFFIX:
            out.append(str(p))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list", default=None)
    ap.add_argument("--dir", default=None)
    ap.add_argument("--out", default="data/ocr-cache.jsonl")
    ap.add_argument("--language", default="简体中文")
    ap.add_argument("--dpi", type=int, default=150)
    ap.add_argument("--max-pages", type=int, default=80, help="单个 PDF 最多 OCR 的页数")
    ap.add_argument("--max-side", type=int, default=1600)
    ap.add_argument("--resume", action="store_true")
    args = ap.parse_args()

    if not args.list and not args.dir:
        print("需要 --list 或 --dir")
        return 2

    try:
        import fitz  # pymupdf
        from dabao_ocr import recognize
    except ImportError as exc:
        print(f"导入失败（{exc}）：请用装好 pymupdf + dabao_ocr 引擎的 Python 运行本脚本")
        return 3

    paths = [p for p in collect(args) if p.lower().endswith(PDF_SUFFIX)]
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
    print(f"待 OCR 的 PDF {len(todo)} 个（清单 {len(paths)}，已完成 {len(done)}）", flush=True)

    ok = fail = 0
    total_chars = 0
    t0 = time.time()
    tmpdir = Path(tempfile.mkdtemp(prefix="pdfocr-"))
    with open(out_path, "a", encoding="utf-8") as fh:
        for i, path in enumerate(todo, 1):
            t1 = time.time()
            try:
                doc = fitz.open(path)
                pages = []
                for pno in range(min(doc.page_count, args.max_pages)):
                    page = doc.load_page(pno)
                    pix = page.get_pixmap(dpi=args.dpi)
                    img = tmpdir / f"p{pno:04d}.png"
                    pix.save(str(img))
                    res = recognize(str(img), language=args.language, max_side_len=args.max_side)
                    text = (res.text or "").strip()
                    if text:
                        pages.append(f"## 第 {pno + 1} 页\n{text}")
                    img.unlink(missing_ok=True)
                doc.close()
                text = "\n\n".join(pages)
                total_chars += len(text)
                ok += 1
                rec = {"path": path, "text": text, "pages": len(pages), "chars": len(text),
                       "ok": True, "ms": int((time.time() - t1) * 1000)}
            except Exception as exc:  # noqa: BLE001
                fail += 1
                rec = {"path": path, "text": "", "pages": 0, "chars": 0, "ok": False,
                       "error": f"{type(exc).__name__}: {exc}", "ms": int((time.time() - t1) * 1000)}
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            print(f"  [{i}/{len(todo)}] {rec.get('pages', 0)} 页 / {rec.get('chars', 0)} 字  "
                  f"{Path(path).name[:60]}", flush=True)

    print(f"\n完成 {ok} ｜ 失败 {fail} ｜ 共出文字 {total_chars} 字 ｜ 耗时 {(time.time() - t0) / 60:.1f} 分钟")
    print(f"缓存：{out_path}")
    return 1 if fail and not ok else 0


if __name__ == "__main__":
    sys.exit(main())
