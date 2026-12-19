"""local_fts provider —— SQLite FTS5 + jieba 分词，零外部依赖。

中文检索的关键：写入和检索两侧都过同一个 jieba 切词，FTS 表存的是「空格分隔的词」，
所以 BM25 作用在词上而不是单字上；命中后从原文 chunk 回填 snippet，不返回切碎的文本。

并发：单进程串行写（_WRITE_LOCK + BEGIN IMMEDIATE），读走每线程独立连接，WAL 模式。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import jieba

from .. import config
from .base import ConflictError, DocMeta, SearchHit

jieba.setLogLevel(logging.WARNING)
logger = logging.getLogger("kb.providers.local_fts")

SCHEMA_VERSION = 1

# 每个文档最多保留这么多份旧版快照。没有上限时 .versions 只增不减
# （2026-11-14 实测 34,679 个 doc 目录 / 83,997 个文件 / 96.5 MB，且 _archive 的
# OSError 是静默吞掉的），长期跑下去会把磁盘和备份预算一起吃光。
VERSIONS_KEEP = 10

_STOPWORDS = {
    "的", "了", "和", "与", "及", "或", "在", "是", "有", "为", "对", "到", "从", "把", "被",
    "这", "那", "什么", "怎么", "如何", "吗", "呢", "吧", "啊", "一个", "我们", "你们", "他们",
    "它", "我", "你", "他", "她", "请", "帮", "想", "要", "就", "也", "都", "会", "能", "可以",
}

_LOCAL = threading.local()
_WRITE_LOCK = threading.RLock()


# ------------------------------------------------------------------ 工具函数
def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _prune_versions(d: Path, keep: int = VERSIONS_KEEP) -> int:
    """只留最新的 keep 份快照，返回删掉的数量。

    按 mtime 而不是文件名排序：`v10-...` 字典序排在 `v2-...` 前面，按名字排会删错。
    """
    files = [p for p in d.glob("v*.md") if p.is_file()]
    if keep <= 0:
        keep = 0
    files.sort(key=lambda p: p.stat().st_mtime)
    removed = 0
    for p in files[: len(files) - keep]:
        try:
            p.unlink()
            removed += 1
        except OSError as e:
            logger.warning("prune version failed: %s (%s)", p, e)
    return removed


def _safe_name(doc_id: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", doc_id).strip("_")[:120] or "doc"


def tokenize(text: str) -> str:
    """中文+英文混合切词，返回空格分隔的词串（索引与查询共用）。"""
    out: list[str] = []
    for w in jieba.cut_for_search(text or ""):
        w = (w or "").strip().strip('"').replace("\n", "")
        if not w or w in _STOPWORDS:
            continue
        if not any(ch.isalnum() for ch in w):
            continue
        out.append(w)
    return " ".join(out)


def query_tokens(query: str) -> list[str]:
    """查询侧分词：额外丢掉中文单字（"侠""后"这类噪音大、拉低精度）。"""
    seen: set[str] = set()
    out: list[str] = []
    for w in tokenize(query).split():
        if len(w) == 1 and "\u4e00" <= w <= "\u9fff":
            continue
        if w not in seen:
            seen.add(w)
            out.append(w)
    return out or tokenize(query).split()  # 全是单字时兜底，别把查询清空


def _fts_query(tokens: list[str], op: str) -> str:
    return f" {op} ".join(f'"{t}"' for t in tokens)


def split_chunks(text: str) -> list[str]:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    paras = [p.strip() for p in re.split(r"\n\s*\n+", text) if p.strip()]
    if not paras and text.strip():
        paras = [text.strip()]
    limit = config.CHUNK_MAX_CHARS
    overlap = config.CHUNK_OVERLAP
    chunks: list[str] = []
    buf = ""
    for p in paras:
        while len(p) > limit:  # 单段过长：硬切，保留重叠
            if buf:
                chunks.append(buf)
                buf = ""
            chunks.append(p[:limit])
            p = p[limit - overlap :]
        if not buf:
            buf = p
        elif len(buf) + 2 + len(p) <= limit:
            buf = f"{buf}\n\n{p}"
        else:
            chunks.append(buf)
            tail = buf[-overlap:] if len(buf) > overlap else buf
            buf = f"{tail}\n\n{p}"
    if buf:
        chunks.append(buf)
    return chunks


def make_snippet(raw: str, tokens: list[str], width: int = 240) -> str:
    flat = raw.replace("\n", " ").strip()
    if len(flat) <= width:
        return flat
    pos = -1
    for t in tokens:
        p = flat.find(t)
        if p >= 0 and (pos < 0 or p < pos):
            pos = p
    if pos < 0:
        return flat[:width] + "…"
    start = max(0, pos - width // 3)
    end = min(len(flat), start + width)
    return ("…" if start > 0 else "") + flat[start:end] + ("…" if end < len(flat) else "")


# ------------------------------------------------------------------ provider
class LocalFtsProvider:
    name = "local_fts"
    # 只有关键词检索：FTS5 + jieba（写入与检索都过同一套分词）。
    # 向量/混合检索需另接 provider（在 providers/__init__.py 的注册表里加一行）。
    modes = ("keyword",)
    default_mode = "keyword"

    def __init__(self, db_path: str | Path | None = None):
        self.db_path = Path(db_path) if db_path else config.DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.ensure_schema()

    # ---------- 连接与建表 ----------
    @property
    def conn(self) -> sqlite3.Connection:
        c = getattr(_LOCAL, "conn", None)
        if c is None or getattr(_LOCAL, "db_path", None) != str(self.db_path):
            c = sqlite3.connect(str(self.db_path), timeout=30, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            _LOCAL.conn = c
            _LOCAL.db_path = str(self.db_path)
        return c

    def ensure_schema(self) -> None:
        with _WRITE_LOCK:
            c = self.conn
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS docs (
                    doc_id      TEXT PRIMARY KEY,
                    kb          TEXT NOT NULL,
                    title       TEXT NOT NULL DEFAULT '',
                    source      TEXT NOT NULL DEFAULT '',
                    author      TEXT NOT NULL DEFAULT '',
                    path        TEXT NOT NULL DEFAULT '',
                    mime        TEXT NOT NULL DEFAULT 'text/markdown',
                    tags        TEXT NOT NULL DEFAULT '[]',
                    readonly    INTEGER NOT NULL DEFAULT 0,
                    version     INTEGER NOT NULL DEFAULT 1,
                    size        INTEGER NOT NULL DEFAULT 0,
                    sha256      TEXT NOT NULL DEFAULT '',
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    created_at  TEXT NOT NULL DEFAULT '',
                    updated_at  TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS chunks (
                    id     INTEGER PRIMARY KEY AUTOINCREMENT,
                    doc_id TEXT NOT NULL,
                    kb     TEXT NOT NULL,
                    ord    INTEGER NOT NULL,
                    raw    TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(body, tokenize='unicode61');
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
                CREATE INDEX IF NOT EXISTS idx_docs_kb ON docs(kb);
                CREATE INDEX IF NOT EXISTS idx_docs_updated ON docs(updated_at);
                CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);
                """
            )
            c.execute(
                "INSERT INTO meta(key,value) VALUES('schema_version',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )

    # ---------- 读侧小工具 ----------
    def _join_chunks(self, doc_id: str) -> str:
        rows = self.conn.execute(
            "SELECT raw FROM chunks WHERE doc_id=? ORDER BY ord", (doc_id,)
        ).fetchall()
        return "\n\n".join(r["raw"] for r in rows)

    def _archive(self, doc_id: str, version: int) -> None:
        """覆盖前把旧版存进 data/.versions/<doc>/v<n>-<ts>.md（可人工回滚）。"""
        try:
            old = self._join_chunks(doc_id)
            if not old.strip():
                return
            d = config.VERSIONS_DIR / _safe_name(doc_id)
            d.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y%m%dT%H%M%S")
            (d / f"v{version}-{ts}.md").write_text(old, encoding="utf-8")
            _prune_versions(d)
        except OSError as e:
            # 存档失败不能静默：留不下旧版就说明"可回滚"是假的，必须能在日志里查到
            logger.warning("archive doc %s failed: %s", doc_id, e)

    def get_doc(self, doc_id: str) -> DocMeta | None:
        row = self.conn.execute("SELECT * FROM docs WHERE doc_id=?", (doc_id,)).fetchone()
        return self._row_to_meta(row) if row else None

    def _row_to_meta(self, row: sqlite3.Row) -> DocMeta:
        try:
            tags = json.loads(row["tags"] or "[]")
        except json.JSONDecodeError:
            tags = []
        return DocMeta(
            doc_id=row["doc_id"],
            kb=row["kb"],
            title=row["title"],
            version=int(row["version"] or 1),
            updated_at=row["updated_at"] or "",
            created_at=row["created_at"] or "",
            author=row["author"] or "",
            source=row["source"] or "",
            tags=tags,
            readonly=bool(row["readonly"]),
            size=int(row["size"] or 0),
            mime=row["mime"] or "text/markdown",
            path=row["path"] or "",
        )

    # ---------- 写入 ----------
    def upsert_doc(
        self,
        *,
        doc_id: str,
        kb: str,
        title: str,
        content: str,
        source: str = "kb_write",
        author: str = "",
        tags: list[str] | None = None,
        readonly: bool = False,
        mime: str = "text/markdown",
        path: str = "",
        expected_version: int | None = None,
        archive: bool = True,
    ) -> DocMeta:
        if kb not in config.kb_names():
            raise ValueError(f"未知知识库: {kb}")
        if not doc_id.strip():
            raise ValueError("doc_id 不能为空")

        content = content or ""
        now = _now()
        data = content.encode("utf-8")
        digest = hashlib.sha256(data).hexdigest()
        chunks = split_chunks(content)

        with _WRITE_LOCK:
            c = self.conn
            c.execute("BEGIN IMMEDIATE")
            try:
                row = c.execute("SELECT * FROM docs WHERE doc_id=?", (doc_id,)).fetchone()
                cur_version = int(row["version"]) if row else 0
                if expected_version is not None and int(expected_version) != cur_version:
                    c.execute("ROLLBACK")
                    cur = self._row_to_meta(row) if row else None
                    raise ConflictError(
                        cur or DocMeta(doc_id=doc_id, kb=kb, title=title),
                        self._join_chunks(doc_id) if row else "",
                    )
                # 快路径：正文与元数据都没变就直接返回，跳过「归档旧版 + 删全部 chunk
                # + 重插 + 重建 FTS」这套全量 IO。全量重灌时这一条能省掉 3.2 万次写。
                # 元数据也要比：path 会随文件搬家变化，只比 sha 会让索引停在旧路径上。
                if row and row["sha256"] == digest and (
                    row["kb"], row["title"], row["source"], row["path"],
                    row["mime"], row["tags"], int(row["readonly"]),
                ) == (kb, title or doc_id, source, path, mime,
                      json.dumps(tags or [], ensure_ascii=False), 1 if readonly else 0):
                    c.execute("ROLLBACK")
                    return self._row_to_meta(row)
                if row and archive:
                    self._archive(doc_id, cur_version)
                if row:
                    # 旧 chunk 必须无条件清掉：archive=False 只是不留版本快照，
                    # 若把删除也放进 archive 分支里，重写会留下重复 chunk。
                    c.execute(
                        "DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE doc_id=?)",
                        (doc_id,),
                    )
                    c.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))

                for i, ch in enumerate(chunks):
                    cur = c.execute(
                        "INSERT INTO chunks(doc_id,kb,ord,raw) VALUES(?,?,?,?)",
                        (doc_id, kb, i, ch),
                    )
                    c.execute(
                        "INSERT INTO chunks_fts(rowid, body) VALUES(?,?)",
                        (cur.lastrowid, tokenize(ch)),
                    )

                new_version = cur_version + 1 if row else 1
                created_at = (row["created_at"] if row else now) or now
                c.execute(
                    """
                    INSERT INTO docs(doc_id,kb,title,source,author,path,mime,tags,readonly,
                                     version,size,sha256,chunk_count,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(doc_id) DO UPDATE SET
                        kb=excluded.kb, title=excluded.title, source=excluded.source,
                        author=excluded.author, path=excluded.path, mime=excluded.mime,
                        tags=excluded.tags, readonly=excluded.readonly, version=excluded.version,
                        size=excluded.size, sha256=excluded.sha256,
                        chunk_count=excluded.chunk_count, updated_at=excluded.updated_at
                    """,
                    (
                        doc_id, kb, title or doc_id, source, author, path, mime,
                        json.dumps(tags or [], ensure_ascii=False), 1 if readonly else 0,
                        new_version, len(data), digest, len(chunks), created_at, now,
                    ),
                )
                c.execute("COMMIT")
            except Exception:
                try:
                    c.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise

        meta = self.get_doc(doc_id)
        assert meta is not None
        return meta

    def delete_doc(self, doc_id: str) -> bool:
        with _WRITE_LOCK:
            c = self.conn
            c.execute("BEGIN IMMEDIATE")
            try:
                row = c.execute("SELECT 1 FROM docs WHERE doc_id=?", (doc_id,)).fetchone()
                if not row:
                    c.execute("ROLLBACK")
                    return False
                self._archive(doc_id, int(c.execute("SELECT version FROM docs WHERE doc_id=?", (doc_id,)).fetchone()[0]))
                c.execute(
                    "DELETE FROM chunks_fts WHERE rowid IN (SELECT id FROM chunks WHERE doc_id=?)",
                    (doc_id,),
                )
                c.execute("DELETE FROM chunks WHERE doc_id=?", (doc_id,))
                c.execute("DELETE FROM docs WHERE doc_id=?", (doc_id,))
                c.execute("COMMIT")
            except Exception:
                try:
                    c.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise
        return True

    # ---------- 检索 ----------
    def _fts_rows(self, tokens: list[str], op: str, allow: list[str], limit: int):
        if not tokens or not allow:
            return []
        placeholders = ",".join("?" for _ in allow)
        sql = f"""
            SELECT c.doc_id, c.kb, c.raw, c.ord,
                   d.title, d.updated_at, d.author, d.source, d.path,
                   bm25(chunks_fts) AS rank
            FROM chunks_fts
            JOIN chunks c ON c.id = chunks_fts.rowid
            JOIN docs  d ON d.doc_id = c.doc_id
            WHERE chunks_fts MATCH ? AND c.kb IN ({placeholders})
            ORDER BY rank
            LIMIT ?
        """
        try:
            return self.conn.execute(sql, [_fts_query(tokens, op), *allow, limit]).fetchall()
        except sqlite3.OperationalError as exc:
            # 不能静默吞：FTS5 语法异常在调用方看来就是「搜不到」，排查成本极高。
            logger.warning("FTS 查询失败 op=%s tokens=%s: %s", op, tokens[:8], exc)
            return []

    @staticmethod
    def _best_per_doc(rows, exclude=None) -> dict[str, sqlite3.Row]:
        """按 doc 聚合：每个 doc 只保留 bm25 最好的那个 chunk。"""
        skip = exclude or ()
        best: dict[str, sqlite3.Row] = {}
        for r in rows:
            if r["doc_id"] in skip:
                continue
            cur = best.get(r["doc_id"])
            if cur is None or r["rank"] < cur["rank"]:
                best[r["doc_id"]] = r
        return best

    def search(
        self,
        query: str,
        kbs: list[str] | None = None,
        top_k: int = config.DEFAULT_TOP_K,
        mode: str = "keyword",
    ) -> list[SearchHit]:
        top_k = max(1, min(int(top_k or config.DEFAULT_TOP_K), config.MAX_TOP_K))
        tokens = query_tokens(query)
        if not tokens:
            return []
        allow = [k for k in (kbs or config.kb_names()) if k in config.KBS]
        if not allow:
            return []

        # 先要「命中全部词」的；不够再补「命中部分词」的。
        # 不足判断按文档数而不是 chunk 行数：一篇文档有 8 个 chunk 时行数早够 top_k，
        # 但实际只命中 1 篇，OR 回退就永远不触发。
        strict = self._fts_rows(tokens, "AND", allow, top_k * 4)
        best_strict = self._best_per_doc(strict)
        loose_rows: list[sqlite3.Row] = []
        if len(best_strict) < top_k:
            seen = {(r["doc_id"], r["ord"]) for r in strict}
            loose_rows = [
                r
                for r in self._fts_rows(tokens, "OR", allow, top_k * 4)
                if (r["doc_id"], r["ord"]) not in seen
            ]
        best_loose = self._best_per_doc(loose_rows, exclude=set(best_strict))

        # 分层而不是混排：AND 组整体在前，OR 组在后。
        # 两组的 bm25 不在同一标度上（bm25 不按命中词数归一，OR 查询词多、分值绝对值
        # 天然更大），混在一起排序会让「只命中一个词」的条目压过「命中全部词」的条目。
        # 组内仍按 bm25 升序（越负越相关）。
        ordered = (
            sorted(best_strict.values(), key=lambda r: r["rank"])
            + sorted(best_loose.values(), key=lambda r: r["rank"])
        )[:top_k]

        hits: list[SearchHit] = []
        ranks: list[float] = []
        for r in ordered:
            p = r["path"] or ""
            # 只对本地盘做存在性检查：UNC 路径（\\server\share）一次 stat 要几十毫秒，
            # 放在检索热路径上会把响应拖垮；网络盘原件是否存在交给调用方按需判断。
            exists = bool(p) and not p.startswith("\\\\") and Path(p).is_file()
            hits.append(
                SearchHit(
                    doc_id=r["doc_id"],
                    title=r["title"] or r["doc_id"],
                    kb=r["kb"],
                    score=0.0,  # 归一化在下面统一算
                    snippet=make_snippet(r["raw"], tokens),
                    updated_at=r["updated_at"] or "",
                    author=r["author"] or "",
                    source=r["source"] or "",
                    path=p,
                    path_exists=exists,
                )
            )
            ranks.append(abs(r["rank"]))

        # 分组归一化：AND 组落在 (0.5, 0.99]，OR 组落在 [0, 0.5]。
        # 这样 score 与排序一致，调用方也能从分值一眼看出是强匹配还是弱匹配。
        if hits:
            strict_ids = set(best_strict)
            for is_strict, lo, hi in ((True, 0.5, 0.99), (False, 0.0, 0.5)):
                idx = [i for i, h in enumerate(hits) if (h.doc_id in strict_ids) is is_strict]
                if not idx:
                    continue
                top = max(ranks[i] for i in idx) or 1.0
                denom = math.log1p(top) or 1.0
                for i in idx:
                    ratio = min(1.0, math.log1p(ranks[i]) / denom)
                    hits[i].score = lo + (hi - lo) * ratio
        return hits

    # ---------- 读全文 ----------
    def read(self, doc_id: str, offset: int = 0, max_chars: int = 6000) -> dict:
        meta = self.get_doc(doc_id)
        if meta is None:
            raise KeyError(doc_id)
        full = self._join_chunks(doc_id)
        total = len(full)
        offset = max(0, int(offset or 0))
        max_chars = max(1, min(int(max_chars or 6000), config.MAX_READ_CHARS))
        part = full[offset : offset + max_chars]
        return {
            "doc_id": meta.doc_id,
            "kb": meta.kb,
            "title": meta.title,
            "content": part,
            "offset": offset,
            "total_chars": total,
            "has_more": offset + max_chars < total,
            "version": meta.version,
            "updated_at": meta.updated_at,
            "author": meta.author,
            "source": meta.source,
            "path": meta.path,
            "readonly": meta.readonly,
            "tags": meta.tags,
        }

    # ---------- 列举 / 统计 ----------
    def list_docs(
        self,
        kb: str | None = None,
        prefix: str | None = None,
        updated_after: str | None = None,
        limit: int = 50,
    ) -> dict:
        where: list[str] = []
        args: list = []
        if kb:
            where.append("kb = ?")
            args.append(kb)
        if prefix:
            where.append("(doc_id LIKE ? OR title LIKE ?)")
            args += [f"{prefix}%", f"{prefix}%"]
        if updated_after:
            where.append("updated_at >= ?")
            args.append(updated_after)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        limit = max(1, min(int(limit or 50), 500))
        rows = self.conn.execute(
            f"""SELECT doc_id,kb,title,version,size,author,source,tags,readonly,updated_at
                FROM docs {clause} ORDER BY updated_at DESC, doc_id LIMIT ?""",
            [*args, limit + 1],
        ).fetchall()
        has_more = len(rows) > limit
        items = []
        for r in rows[:limit]:
            try:
                tags = json.loads(r["tags"] or "[]")
            except json.JSONDecodeError:
                tags = []
            items.append(
                {
                    "doc_id": r["doc_id"],
                    "kb": r["kb"],
                    "title": r["title"],
                    "version": int(r["version"] or 1),
                    "size": int(r["size"] or 0),
                    "author": r["author"] or "",
                    "source": r["source"] or "",
                    "tags": tags,
                    "readonly": bool(r["readonly"]),
                    "updated_at": r["updated_at"] or "",
                }
            )
        return {"items": items, "has_more": has_more, "count": len(items)}

    def stat(self) -> dict:
        rows = self.conn.execute(
            """SELECT kb, COUNT(*) AS doc_count, MAX(updated_at) AS last_ingest_at,
                      COALESCE(SUM(size),0) AS bytes
               FROM docs GROUP BY kb"""
        ).fetchall()
        by_kb = {r["kb"]: r for r in rows}
        kbs = []
        for name, spec in config.KBS.items():
            r = by_kb.get(name)
            kbs.append(
                {
                    "name": name,
                    "label": spec.get("label", name),
                    "doc_count": int(r["doc_count"]) if r else 0,
                    "last_ingest_at": (r["last_ingest_at"] if r else None) or None,
                    "readonly": bool(spec.get("readonly")),
                }
            )
        total = self.conn.execute("SELECT COUNT(*) AS n FROM docs").fetchone()["n"]
        return {
            "server_version": config.SERVER_VERSION,
            "provider": self.name,
            "doc_total": int(total or 0),
            "db_path": str(self.db_path),
            "kbs": kbs,
        }
