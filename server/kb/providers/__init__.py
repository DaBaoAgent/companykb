"""检索后端适配层：local_fts（默认，SQLite FTS5 + jieba）。

provider 只认契约（search/read/upsert/list/stat），换引擎不动接入层。
新增引擎时实现 base.Provider 并在下面的注册表里加一行。
"""

from .base import Provider, SearchHit  # noqa: F401
from .local_fts import LocalFtsProvider  # noqa: F401

__all__ = ["Provider", "SearchHit", "LocalFtsProvider", "get_provider", "available"]

# 检索后端注册表：换引擎只在这里加一行，接入层不动。
_PROVIDERS = {
    "local_fts": LocalFtsProvider,
}


def available() -> list[str]:
    return sorted(_PROVIDERS)


def get_provider(name: str | None = None, **kwargs):
    """按名字取 provider。优先级：显式入参 > KB_PROVIDER 环境变量 > local_fts。"""
    from .. import config

    resolved = (name or config.PROVIDER or "local_fts").strip().lower()
    cls = _PROVIDERS.get(resolved)
    if cls is None:
        raise ValueError(
            f"未知 provider: {resolved!r}；当前可用：{', '.join(available())}。"
            "新增引擎请实现 base.Provider 并在 providers/__init__.py 的注册表里加一行"
        )
    return cls(**kwargs)
