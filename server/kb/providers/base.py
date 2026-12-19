"""provider 契约 —— 接入层只依赖这里定义的方法。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class SearchHit:
    doc_id: str
    title: str
    kb: str
    score: float
    snippet: str
    updated_at: str = ""
    author: str = ""
    source: str = ""
    path: str = ""
    # 原件此刻是否还在磁盘上。素材只索引、不落地的批次是「搜得到、取不到」，
    # 不回传这个标记，agent 只能先下载失败再重试（三次无效调用）。
    path_exists: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "title": self.title,
            "kb": self.kb,
            "score": round(self.score, 4),
            "snippet": self.snippet,
            "updated_at": self.updated_at,
            "author": self.author,
            "source": self.source,
            "path": self.path,
            "path_exists": self.path_exists,
        }


@dataclass
class DocMeta:
    doc_id: str
    kb: str
    title: str
    version: int = 1
    updated_at: str = ""
    created_at: str = ""
    author: str = ""
    source: str = ""
    tags: list[str] = field(default_factory=list)
    readonly: bool = False
    size: int = 0
    mime: str = "text/markdown"
    path: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "kb": self.kb,
            "title": self.title,
            "version": self.version,
            "updated_at": self.updated_at,
            "created_at": self.created_at,
            "author": self.author,
            "source": self.source,
            "tags": self.tags,
            "readonly": self.readonly,
            "size": self.size,
            "mime": self.mime,
            "path": self.path,
        }


class ConflictError(Exception):
    """写入版本冲突（乐观锁）。payload 带服务端当前版本与内容。"""

    def __init__(self, current: DocMeta, content: str):
        super().__init__(f"版本冲突：服务端当前 version={current.version}")
        self.current = current
        self.content = content


class Provider(Protocol):
    name: str
    # 本后端实际支持的检索模式。接入层据此拒绝并降级未知 mode，
    # 而不是把 mode 参数静默丢掉（客户端会以为走了向量检索）。
    modes: tuple[str, ...]
    default_mode: str

    def ensure_schema(self) -> None: ...

    def search(self, query: str, kbs: list[str] | None, top_k: int, mode: str = "keyword") -> list[SearchHit]: ...

    def read(self, doc_id: str, offset: int = 0, max_chars: int = 6000) -> dict[str, Any]: ...

    def upsert_doc(self, **kwargs: Any) -> DocMeta: ...

    def delete_doc(self, doc_id: str) -> bool: ...

    def list_docs(self, kb: str | None, prefix: str | None, updated_after: str | None, limit: int) -> dict[str, Any]: ...

    def stat(self) -> dict[str, Any]: ...

    def get_doc(self, doc_id: str) -> DocMeta | None: ...
