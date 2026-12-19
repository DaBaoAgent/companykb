#!/usr/bin/env python
"""灌库管线 —— 扫描 → 出清单（人工确认）→ 入库。

子命令：
  scan      <目录>              扫描、分类、出待灌清单（不写库）
  ocrqueue  <计划文件.json>      导出所有待 OCR 的图片清单（喂给 ocr_batch.py）
  apply     <计划文件.json>      按清单入库（可人工编辑：删条目=不灌，改 kb=换库，skip=true=跳过）
  dir       <目录> --kb <库名>   直接把一个目录灌进指定库

文件分类（kind）与处理：
  text    md/txt/srt/docx/xlsx/pptx/pdf  → 解析正文入库
  image   png/jpg/webp/...               → OCR 文本（读 ocr-cache）+ 元数据入库
  video   mp4/mov/mkv/...                → 元数据入库（同名 .srt 字幕一并带上）
  archive zip/rar/7z/exe/db/...          → 不入索引（原件由 archive.py 搬运）

设计要点：
- 原件由 archive.py 搬到本机 files/（索引 != 备份，源盘要清理时先把原件收到本地）
- 黑名单（凭据/财务/证书/隐私）扫描阶段标出、不入索引；原件仍会被 archive.py 搬走，不丢数据
- doc_id 稳定：<kb>/<文件名 slug>-<相对路径 sha1 前 6 位><原扩展名>
- 大文件保护：正文超过 --max-text-mb 的只索引元数据，不解析（避免 100MB+ 图册卡死）
- 自动归库规则来自 config/kbs.json 各库的 routing 正则（按顺序先匹配先用），不匹配落 common
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "server"))

from kb import config  # noqa: E402
from kb.providers import get_provider  # noqa: E402

TEXT_EXTS = {".md", ".txt", ".srt", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt", ".pdf", ".csv", ".xmind"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".jfif", ".heic", ".heif"}
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".wmv", ".flv", ".m4v", ".rmvb", ".webm"}
AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".aac", ".flac", ".ogg", ".wma"}
ARCHIVE_EXTS = {".zip", ".rar", ".7z", ".tar", ".gz", ".exe", ".msi", ".apk", ".db", ".lnk", ".ini", ".bak"}
MAX_TEXT_CHARS = 400_000  # 单篇正文上限，防止超大文档撑爆索引
SKIP_NAMES = {"Thumbs.db", "desktop.ini", ".DS_Store"}
# 整棵子树跳过的目录名（小写比较）：回收站、版本控制、依赖、软件安装目录。
# 来源目录里常夹带软件安装目录与软件回收站，和公司资料无关；不挡掉会被整棵灌进索引。
SKIP_DIR_NAMES = {
    "#recycle", "$recycle.bin", "__macosx", ".git", ".svn", ".hg",
    "node_modules", ".venv", "venv", "site-packages", "__pycache__",
    "program files", "program files (x86)", "programdata", "windows",
}

# 凭据/财务/证书/隐私 —— 文件名/路径命中即不进索引（可按公司口径在代码里增删关键词）
BLACKLIST_KEYWORDS = [
    "密码", "api key", "apikey", "api_key", "secret", "密钥", "token", "凭据",
    "收款", "银行卡", "账号密码", "支付宝", "微信支付", "付款", "发票", "报税",
    "工资", "薪资", "身份证", "证书", "营业执照", "公章", "法人", "财务", "对账", "流水",
    "个人数据", "私密", "行程", "病历", "体检", "提成", "刷单",
]


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _sha6(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8", "ignore")).hexdigest()[:6]


def _slug(text: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\s]+', "-", (text or "").strip()).strip("-")
    return s[:70] or "doc"


def _human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} GB"


def kind_of(ext: str) -> str:
    if ext in TEXT_EXTS:
        return "text"
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    if ext in AUDIO_EXTS:
        return "audio"
    if ext in ARCHIVE_EXTS:
        return "archive"
    return "other"


EXCLUDE_LIST_FILE = config.DATA_DIR / "exclude-list.json"
# 排除名单的进程内缓存：按 mtime 失效，所以往名单里加词不需要重启任何服务。
_exclude_cache: dict = {"mtime": None, "names": [], "paths": [], "doc_ids": set()}


def exclude_list() -> dict:
    """排除名单（某些文件不管正文是什么都不进知识库，也不该被重新灌回来）。

    名单文件 `data/exclude-list.json`：
      names          —— 路径或文件名含这个词即排除（只看路径，不看正文，避免误伤提到该词的公司文档）
      path_contains  —— 额外的路径片段（正斜杠比较），用于只按目录排除的场合
      doc_ids        —— 已删除文档的墓碑，apply 时跳过，防止来源目录重扫又把它们写回索引
    """
    try:
        mtime = EXCLUDE_LIST_FILE.stat().st_mtime
    except OSError:
        return _exclude_cache
    if _exclude_cache["mtime"] != mtime:
        try:
            data = json.loads(EXCLUDE_LIST_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - 名单坏了不该挡住整批入库
            data = {}
        _exclude_cache.update(
            mtime=mtime,
            names=[str(x) for x in (data.get("names") or [])],
            paths=[str(x) for x in (data.get("path_contains") or [])],
            doc_ids={str(x) for x in (data.get("doc_ids") or [])},
        )
    return _exclude_cache


def hit_exclude(rel: str) -> str | None:
    """只看排除名单（不含凭据/财务黑名单）。"""
    low = rel.replace("\\", "/").lower()
    ex = exclude_list()
    for name in ex["names"]:
        if name.lower() in low:
            return f"排除名单:{name}"
    for pat in ex["paths"]:
        if pat.replace("\\", "/").lower() in low:
            return f"排除名单:{pat}"
    return None


def hit_blacklist(rel: str) -> str | None:
    low = rel.lower()
    for kw in BLACKLIST_KEYWORDS:
        if kw.lower() in low:
            return kw
    return hit_exclude(rel)


def guess_kb(rel: str) -> str:
    """按 config/kbs.json 的 routing 正则猜库；都不匹配时落 common（不存在则第一个库）。"""
    for pattern, kb in config.KB_ROUTING:
        if pattern.search(rel):
            return kb
    names = config.kb_names()
    return "common" if "common" in names else names[0]


# ------------------------------------------------------------------ 解析
def read_text_file(p: Path) -> str:
    raw = p.read_bytes()
    for enc in ("utf-8", "utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    try:
        from charset_normalizer import from_bytes

        best = from_bytes(raw).best()
        return str(best) if best else raw.decode("utf-8", "ignore")
    except Exception:
        return raw.decode("utf-8", "ignore")


def load_ocr_cache(path: Path) -> dict[str, str]:
    """读 ocr_batch.py 产出的缓存：{完整路径: 文本}，另按文件名兜底。"""
    cache: dict[str, str] = {}
    if not path or not Path(path).exists():
        return cache
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = (rec.get("text") or "").strip()
        if not t:
            continue
        cache[rec["path"]] = t
        cache.setdefault(Path(rec["path"]).name, t)
    return cache


def extract(path: Path, ocr_cache: dict[str, str] | None = None, max_text_mb: float = 20.0) -> tuple[str, str]:
    """返回 (正文, 状态)：ok / empty / needs_ocr / no_ocr_text / too_large / archived_only / error:<msg>"""
    ext = path.suffix.lower()
    kind = kind_of(ext)
    ocr_cache = ocr_cache or {}
    try:
        size = path.stat().st_size

        if kind in ("archive", "other"):
            return "", "archived_only"

        if kind == "image":
            text = ocr_cache.get(str(path)) or ocr_cache.get(path.name) or ""
            meta = f"（图片文件，{_human(size)}）"
            return (f"{text}\n\n{meta}" if text else meta), ("ok" if text else "no_ocr_text")

        if kind in ("video", "audio"):
            srt = path.with_suffix(".srt")
            label = "视频文件" if kind == "video" else "音频文件"
            text = f"（{label}，{_human(size)}）"
            if srt.exists():
                text += "\n\n同名字幕：\n" + read_text_file(srt)[:20000]
            return text, "ok"

        # ---- text 类
        if size / 1024 / 1024 > max_text_mb:
            return f"（文件 {_human(size)}，超过解析上限，只索引元数据；原件已归档）", "too_large"

        if ext in (".md", ".txt", ".srt"):
            text = read_text_file(path)
            return text, ("ok" if text.strip() else "empty")

        if ext == ".docx":
            from docx import Document

            doc = Document(str(path))
            parts = [para.text for para in doc.paragraphs if para.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    cells = [c.text.strip() for c in row.cells if c.text.strip()]
                    if cells:
                        parts.append(" | ".join(cells))
            text = "\n".join(parts)
            return text, ("ok" if text.strip() else "empty")

        if ext == ".doc":
            # 老 .doc 是 OLE 复合文档，python-docx 只认 .docx。antiword（Git for Windows
            # 自带）能抽中文；-m UTF-8.txt 是必须的，否则中文按 latin-1 出来全是乱码。
            import subprocess

            antiword = Path(r"C:\Program Files\Git\mingw64\bin\antiword.exe")
            if not antiword.exists():
                return "", "no_doc_support"
            try:
                r = subprocess.run([str(antiword), "-m", "UTF-8.txt", str(path)],
                                   capture_output=True, timeout=120)
            except Exception as exc:  # noqa: BLE001
                return "", "doc_error:" + type(exc).__name__
            text = ""
            for enc in ("utf-8", "gbk", "latin-1"):
                try:
                    text = r.stdout.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            # antiword 会在行尾留下转码残渣（U+FFFD / NUL），清掉再入库
            text = text.replace("\ufffd", "").replace("\x00", "")
            return text, ("ok" if text.strip() else "empty")

        if ext == ".csv":
            text = read_text_file(path)
            return text, ("ok" if text.strip() else "empty")

        if ext == ".xls":
            import xlrd

            book = xlrd.open_workbook(str(path))
            parts = []
            for sheet in book.sheets():
                parts.append(f"## 工作表：{sheet.name}")
                for r in range(sheet.nrows):
                    cells = [str(c).strip() for c in sheet.row_values(r) if str(c).strip()]
                    if cells:
                        parts.append(" | ".join(cells))
            text = "\n".join(parts)
            return text, ("ok" if text.strip() else "empty")

        if ext == ".xlsx":
            try:
                from openpyxl import load_workbook

                wb = load_workbook(str(path), read_only=True, data_only=True)
                parts = []
                for ws in wb.worksheets:
                    parts.append(f"## 工作表：{ws.title}")
                    for row in ws.iter_rows(values_only=True):
                        cells = [str(c).strip() for c in row if c is not None and str(c).strip()]
                        if cells:
                            parts.append(" | ".join(cells))
                wb.close()
                text = "\n".join(parts)
                return text, ("ok" if text.strip() else "empty")
            except Exception:  # noqa: BLE001 - 非标准 xlsx（样式异常）降级：直接从 zip 抽字符串
                import zipfile

                with zipfile.ZipFile(str(path)) as zf:
                    strings: list[str] = []
                    for n in zf.namelist():
                        if n.endswith("sharedStrings.xml"):
                            raw = zf.read(n).decode("utf-8", "ignore")
                            strings = re.findall(r"<t[^>]*>(.*?)</t>", raw, re.S)
                text = "\n".join(s.strip() for s in strings if s.strip())
                return text, ("ok" if text.strip() else "empty")

        if ext == ".pptx":
            from pptx import Presentation

            prs = Presentation(str(path))
            parts = []
            for i, slide in enumerate(prs.slides, 1):
                buf = []
                for shape in slide.shapes:
                    if getattr(shape, "has_text_frame", False) and shape.text_frame.text.strip():
                        buf.append(shape.text_frame.text.strip())
                    if getattr(shape, "has_table", False) and shape.has_table:
                        for row in shape.table.rows:
                            cells = [c.text.strip() for c in row.cells if c.text.strip()]
                            if cells:
                                buf.append(" | ".join(cells))
                if slide.has_notes_slide and slide.notes_slide.notes_text_frame.text.strip():
                    buf.append("（备注）" + slide.notes_slide.notes_text_frame.text.strip())
                if buf:
                    parts.append(f"## 第 {i} 页\n" + "\n".join(buf))
            text = "\n\n".join(parts)
            return text, ("ok" if text.strip() else "needs_ocr")

        if ext == ".xmind":
            import zipfile

            titles: list[str] = []
            with zipfile.ZipFile(str(path)) as zf:
                for name in [n for n in zf.namelist() if n.endswith(".json")][:40]:
                    try:
                        data = json.loads(zf.read(name).decode("utf-8", "ignore"))
                    except Exception:  # noqa: BLE001
                        continue
                    stack = [data]
                    while stack:
                        node = stack.pop()
                        if isinstance(node, dict):
                            t = node.get("title")
                            if isinstance(t, str) and t.strip():
                                titles.append(t.strip())
                            stack.extend(node.values())
                        elif isinstance(node, list):
                            stack.extend(node)
            text = "\n".join(dict.fromkeys(titles))
            return text, ("ok" if text.strip() else "empty")

        if ext == ".pdf":
            import fitz  # pymupdf

            doc = fitz.open(str(path))
            parts = []
            for i, page in enumerate(doc):
                t = page.get_text().strip()
                if t:
                    parts.append(f"## 第 {i + 1} 页\n{t}")
            doc.close()
            text = "\n\n".join(parts)
            if len(text.strip()) > 40:
                return text, "ok"
            # 无文本层（扫描件/图册）→ 用 ocr_pdf.py 的缓存兜底
            ocr_text = ocr_cache.get(str(path)) or ocr_cache.get(path.name) or ""
            if ocr_text.strip():
                return "（本 PDF 无文本层，以下为逐页 OCR 结果）\n\n" + ocr_text, "ok"
            return text, "needs_ocr"

        return "", "unsupported"
    except Exception as exc:  # noqa: BLE001 - 单个文件失败不中断整批
        return "", f"error:{type(exc).__name__}:{str(exc)[:160]}"


# ------------------------------------------------------------------ 扫描
def scan(root: Path, max_depth: int = 12, source_tag: str = "z-share", include_assets: bool = True) -> dict:
    picked: list[dict] = []
    excluded: list[dict] = []
    root = root.resolve()

    for p in root.rglob("*"):
        if not p.is_file() or p.name in SKIP_NAMES:
            continue
        try:
            rel_parts = p.relative_to(root).parts
        except ValueError:
            continue
        if len(rel_parts) > max_depth:
            continue
        if any(part.lower() in SKIP_DIR_NAMES for part in rel_parts[:-1]):
            continue
        rel = "/".join(rel_parts)
        ext = p.suffix.lower()
        kind = kind_of(ext)
        if not include_assets and kind in ("image", "video", "audio", "archive", "other"):
            continue
        try:
            size = p.stat().st_size
        except OSError:
            continue
        item = {"rel": rel, "size": size, "ext": ext or "(无扩展名)", "kb": guess_kb(rel), "kind": kind}
        kw = hit_blacklist(rel)
        if kw:
            item["blacklist"] = kw
            excluded.append(item)
        else:
            picked.append(item)

    by_kb: dict[str, list[dict]] = {}
    for it in picked:
        by_kb.setdefault(it["kb"], []).append(it)

    return {
        "root": str(root),
        "scanned_at": _now(),
        "source": source_tag,
        "picked": picked,
        "excluded": excluded,
        "by_kb": by_kb,
    }


def write_plan_md(plan: dict, out_md: Path) -> None:
    kind_label = {"text": "文档", "image": "图片", "video": "视频", "archive": "压缩包/程序", "other": "其他"}
    lines = [
        f"# 待灌清单（扫描于 {plan['scanned_at']}）",
        "",
        f"来源目录：`{plan['root']}`",
        f"入选：**{len(plan['picked'])}** 个 ｜ 黑名单排除：**{len(plan['excluded'])}** 个",
        "",
        "> 人工确认：在 `data/ingest-plan.json` 里删条目=不灌、改 `kb`=换库、加 `\"skip\": true`=跳过索引。",
        "> 注意：无论是否入索引，**原件都会由 archive.py 搬到本机**（源盘将被删除）。",
        "",
    ]
    for kb, items in sorted(plan["by_kb"].items(), key=lambda kv: -len(kv[1])):
        label = config.KBS.get(kb, {}).get("label", kb)
        total = sum(i["size"] for i in items)
        lines.append(f"## {kb}（{label}）— {len(items)} 个 / {total / 1024 / 1024:.1f} MB")
        lines.append("")
        by_kind: dict[str, list[dict]] = {}
        for it in items:
            by_kind.setdefault(it["kind"], []).append(it)
        for kind, rows in sorted(by_kind.items(), key=lambda kv: -len(kv[1])):
            lines.append(f"### [{kind_label.get(kind, kind)}] {len(rows)} 个")
            lines.append("")
            for it in sorted(rows, key=lambda i: i["rel"])[:300]:
                lines.append(f"- `{it['rel']}`  ({it['size'] / 1024:.0f} KB)")
            lines.append("")
    if plan["excluded"]:
        lines += ["## 被黑名单排除（凭据/财务/证书/隐私 —— 不入索引，但原件仍会搬运）", ""]
        for it in sorted(plan["excluded"], key=lambda i: i["rel"])[:300]:
            lines.append(f"- ~~{it['rel']}~~  → 命中: {it['blacklist']}")
        lines.append("")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text("\n".join(lines), encoding="utf-8")


# ------------------------------------------------------------------ 入库
def ingest_items(
    items: list[dict],
    root: Path | None,
    source: str,
    provider,
    log_lines: list[str],
    ocr_cache: dict[str, str] | None = None,
    max_text_mb: float = 20.0,
) -> dict:
    stats: dict[str, int] = {}
    total_chars = 0
    # 同名文件（SKILL.md / .abstract.md / 发布文案.txt …）加父目录前缀，
    # 否则检索结果会是一整屏看不出内容的 "SKILL-1239d0.md"
    stem_counts: dict[str, int] = {}
    for it in items:
        s = Path(it.get("rel", "")).stem.lower()
        stem_counts[s] = stem_counts.get(s, 0) + 1

    for it in items:
        if it.get("skip"):
            stats["skipped"] = stats.get("skipped", 0) + 1
            continue
        kind = it.get("kind") or kind_of(it.get("ext", ""))
        if kind in ("archive", "other"):
            stats["archived_only"] = stats.get("archived_only", 0) + 1
            continue
        rel = it["rel"]
        p = (root / rel) if root else Path(it.get("abs") or rel)
        if not p.exists():
            stats["missing"] = stats.get("missing", 0) + 1
            log_lines.append(f"[缺文件] {rel}")
            continue
        text, status = extract(p, ocr_cache, max_text_mb)
        if len(text) > MAX_TEXT_CHARS:
            text = text[:MAX_TEXT_CHARS] + f"\n\n（正文超过 {MAX_TEXT_CHARS} 字，已截断；原件见 files\\）"
        key = status.split(":")[0]
        stats[key] = stats.get(key, 0) + 1
        if key.startswith("error"):
            log_lines.append(f"[{status}] {rel}")
            continue
        if key in ("needs_ocr", "no_ocr_text", "too_large", "unsupported", "empty"):
            log_lines.append(f"[{status}] {rel}")
        kb = it.get("kb") or "common"
        doc_id = f"{kb}/{_slug(p.stem)}-{_sha6(rel)}{p.suffix.lower() or '.bin'}"
        if doc_id in exclude_list()["doc_ids"]:
            # 已删文档的墓碑：来源目录或旧计划把它带回来时，别再写回索引
            stats["tombstoned"] = stats.get("tombstoned", 0) + 1
            log_lines.append(f"[墓碑跳过] {rel}")
            continue
        size = it.get("size") or (p.stat().st_size if p.exists() else 0)
        header = f"# {p.stem}\n\n> 原件：{rel}（{_human(size)}）\n> 来源：{source}\n\n"
        title = f"{p.parent.name}/{p.stem}" if stem_counts.get(p.stem.lower(), 0) > 1 else p.stem
        provider.upsert_doc(
            doc_id=doc_id,
            kb=kb,
            title=title,
            content=header + (text or "（无文本内容）"),
            source=source,
            author="ingest",
            path=str(p),
            mime="text/markdown",
        )
        total_chars += len(text or "")
    stats["chars"] = total_chars
    return stats


def cmd_scan(args: argparse.Namespace) -> int:
    root = Path(args.path)
    if not root.exists():
        print(f"[错误] 目录不存在: {root}")
        return 2
    print(f"扫描 {root} ...")
    plan = scan(root, max_depth=args.max_depth, source_tag=args.source, include_assets=not args.text_only)
    plan_path = Path(args.out) if args.out else config.DATA_DIR / "ingest-plan.json"
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    md_path = plan_path.with_suffix(".md")
    write_plan_md(plan, md_path)

    kinds: dict[str, int] = {}
    for it in plan["picked"]:
        kinds[it["kind"]] = kinds.get(it["kind"], 0) + 1
    print(f"\n入选 {len(plan['picked'])} 个 / 黑名单排除 {len(plan['excluded'])} 个")
    print(f"  类型分布: {kinds}")
    for kb, items in sorted(plan["by_kb"].items(), key=lambda kv: -len(kv[1])):
        print(f"  {kb:<14} {len(items):>6} 个  {sum(i['size'] for i in items) / 1024 / 1024:>8.1f} MB")
    print(f"\n清单：{md_path}\n计划：{plan_path}")
    print("\n下一步顺序（重要）：")
    print(f"  1) 看清单，改 {plan_path.name} 划掉不要的")
    print(f"  2) 只有源盘要删时才先搬原件：python tools/ingest/archive.py copy \"{plan['root']}\"")
    print("     源盘保留可跳过这步，但图片/扫描件仍需复制到本机才能 OCR（引擎读不了网络盘）")
    print(f"  3) python tools/ingest/kb_ingest.py ocrqueue \"{plan_path}\"  # 导出图片清单（可选）")
    print("  4) python tools/ingest/ocr_batch.py --list data/ocr-queue.txt --out data/ocr-cache.jsonl  # 需装好 OCR 引擎")
    print(f"  5) python tools/ingest/kb_ingest.py apply \"{plan_path}\"     # 入库")
    return 0


def cmd_ocrqueue(args: argparse.Namespace) -> int:
    plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
    root = Path(plan["root"])
    # 默认仍是 data/ocr-queue.txt；批量流程用 --out 区分，避免多批互相覆盖
    out = Path(args.out) if getattr(args, "out", None) else config.DATA_DIR / "ocr-queue.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    paths = [str(root / it["rel"]) for it in plan["picked"] if it.get("kind") == "image" and not it.get("skip")]
    out.write_text("\n".join(paths), encoding="utf-8")
    print(f"图片 {len(paths)} 张 → {out}")
    if paths:
        print("跑 OCR（需要已安装 OCR 引擎的 python 环境，见 README「图片 OCR」）：")
        print(f"  python tools/ingest/ocr_batch.py --list \"{out}\" --out data/ocr-cache.jsonl")
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    plan_path = Path(args.plan)
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    root = Path(plan["root"]) if plan.get("root") else None
    provider = get_provider()
    ocr_cache = load_ocr_cache(Path(args.ocr_cache)) if args.ocr_cache else {}
    print(f"入库 {len(plan['picked'])} 个（OCR 缓存 {len(ocr_cache)} 条）...")
    log_lines: list[str] = []
    stats = ingest_items(plan["picked"], root, plan.get("source", "ingest"), provider, log_lines, ocr_cache, args.max_text_mb)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    lf = config.INGEST_LOG
    lf.parent.mkdir(parents=True, exist_ok=True)
    with open(lf, "a", encoding="utf-8") as fh:
        fh.write(f"\n=== apply {_now()} {plan_path} ===\n")
        fh.write("\n".join(log_lines[:3000]) + "\n")
        fh.write(json.dumps(stats, ensure_ascii=False) + "\n")
    print(f"明细：{lf}（{len(log_lines)} 条备注）")
    print("规模：")
    for k in provider.stat()["kbs"]:
        print(f"  {k['name']:<14} {k['doc_count']:>5} 篇")
    return 0


def cmd_dir(args: argparse.Namespace) -> int:
    root = Path(args.path)
    if not root.exists():
        print(f"[错误] 目录不存在: {root}")
        return 2
    provider = get_provider()
    items = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.name in SKIP_NAMES:
            continue
        if any(part.lower() in SKIP_DIR_NAMES for part in p.relative_to(root).parts[:-1]):
            continue
        rel = p.relative_to(root).as_posix()
        if hit_blacklist(rel):
            continue
        ext = p.suffix.lower()
        kind = kind_of(ext)
        if kind in ("archive", "other"):
            continue
        items.append({"rel": rel, "kb": args.kb, "size": p.stat().st_size, "ext": ext, "kind": kind})
    log_lines: list[str] = []
    ocr_cache = load_ocr_cache(Path(args.ocr_cache)) if args.ocr_cache else {}
    stats = ingest_items(items, root, args.source, provider, log_lines, ocr_cache, args.max_text_mb)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    print(f"库 {args.kb} 现有 {[k['doc_count'] for k in provider.stat()['kbs'] if k['name'] == args.kb][0]} 篇")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="KB 灌库管线")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("scan", help="扫描目录，出待灌清单")
    p.add_argument("path")
    p.add_argument("--out", default=None, help="计划文件路径（默认 data/ingest-plan.json）")
    p.add_argument("--max-depth", type=int, default=12)
    p.add_argument("--source", default="local")
    p.add_argument("--text-only", action="store_true", help="只扫文档类，跳过图片/视频/压缩包")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("ocrqueue", help="导出待 OCR 图片清单")
    p.add_argument("plan")
    p.add_argument("--out", default=None, help="清单输出路径（默认 data/ocr-queue.txt）")
    p.set_defaults(func=cmd_ocrqueue)

    p = sub.add_parser("apply", help="按计划入库")
    p.add_argument("plan")
    p.add_argument("--ocr-cache", default=str(config.DATA_DIR / "ocr-cache.jsonl"))
    p.add_argument("--max-text-mb", type=float, default=20.0)
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("dir", help="直接灌一个目录到指定库")
    p.add_argument("path")
    p.add_argument("--kb", required=True)
    p.add_argument("--source", default="local")
    p.add_argument("--ocr-cache", default=None)
    p.add_argument("--max-text-mb", type=float, default=20.0)
    p.set_defaults(func=cmd_dir)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
