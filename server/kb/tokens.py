"""token 签发与校验 —— 身份 = 「人 + 客户端」。

明文 token 只在签发那一刻返回一次，服务端只存 sha256。校验走 constant-time 比对。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
from datetime import datetime, timedelta, timezone

from . import config

_LOCK = threading.Lock()
TOKEN_PREFIX = "ckb_"


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _expired(rec: dict) -> bool:
    """expires_at 缺失 = 永不过期（兼容历史 token，签发时没这个字段）。"""
    exp = rec.get("expires_at")
    if not exp:
        return False
    try:
        return datetime.fromisoformat(exp) < datetime.now(timezone.utc).astimezone()
    except (TypeError, ValueError):
        return False


def load() -> dict:
    if not config.CLIENTS_JSON.exists():
        return {"tokens": []}
    try:
        data = json.loads(config.CLIENTS_JSON.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"tokens": []}
    if not isinstance(data, dict) or "tokens" not in data:
        return {"tokens": []}
    return data


def save(data: dict) -> None:
    config.CLIENTS_JSON.parent.mkdir(parents=True, exist_ok=True)
    tmp = config.CLIENTS_JSON.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(config.CLIENTS_JSON)


def _find(data: dict, name: str) -> dict | None:
    for rec in data["tokens"]:
        if rec.get("name") == name:
            return rec
    return None


def issue(
    name: str,
    role: str = "reader",
    kbs: list[str] | None = None,
    note: str = "",
    days: int | None = None,
) -> dict:
    """签发一枚 token。同名即轮换（旧 token 立即失效）。返回含明文 token 的记录。

    days：有效期天数，None = 永不过期（默认，兼容既有部署）。
    长期驻留的自动化凭据（如 home-agent）建议给 90 天，到期轮换。
    """
    if role not in config.ROLES:
        raise ValueError(f"role 必须是 {config.ROLES} 之一，收到 {role!r}")
    unknown = [k for k in (kbs or []) if k not in config.kb_names() and k != "*"]
    if unknown:
        raise ValueError(f"未知知识库: {unknown}；可用: {config.kb_names()}")

    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    expires_at = None
    if days:
        expires_at = (datetime.now(timezone.utc).astimezone() + timedelta(days=int(days))).isoformat(
            timespec="seconds"
        )
    with _LOCK:
        data = load()
        existing = _find(data, name)
        rec = {
            "name": name,
            "token_hash": _hash(token),
            "token_prefix": token[:12],
            "role": role,
            "kbs": kbs or ["*"],
            "note": note,
            "created_at": now_iso(),
            "expires_at": expires_at,
            "revoked_at": None,
        }
        if existing:
            rec["created_at"] = existing.get("created_at") or rec["created_at"]
            rec["rotated_at"] = now_iso()
            data["tokens"][data["tokens"].index(existing)] = rec
        else:
            data["tokens"].append(rec)
        save(data)
    return {**rec, "token": token}


def revoke(name: str) -> bool:
    with _LOCK:
        data = load()
        rec = _find(data, name)
        if not rec:
            return False
        rec["revoked_at"] = now_iso()
        save(data)
    return True


def verify(token: str | None) -> dict | None:
    """校验 token，返回记录（不含明文/token_hash）或 None。"""
    if not token:
        return None
    token = token.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        return None
    h = _hash(token)
    for rec in load()["tokens"]:
        if rec.get("revoked_at") or _expired(rec):
            continue
        if hmac.compare_digest(rec.get("token_hash", ""), h):
            return {k: v for k, v in rec.items() if k not in ("token_hash", "token_prefix")}
    return None


def can_read(rec: dict, kb: str | None = None) -> bool:
    if not rec:
        return False
    kbs = rec.get("kbs") or []
    if kb is None or "*" in kbs:
        return True
    return kb in kbs


def can_write(rec: dict, kb: str) -> bool:
    if not rec or rec.get("role") not in ("writer", "admin"):
        return False
    return can_read(rec, kb)


def can_delete(rec: dict, kb: str) -> bool:
    """删除文档：与写入同级（writer/admin），并受 kbs 范围约束。

    与 can_write 分开定义是为了将来能单独收紧（只给 admin 删），
    现在两者条件相同 —— 所有 writer token 都能删自己库里的文档。
    """
    if not rec or rec.get("role") not in ("writer", "admin"):
        return False
    return can_read(rec, kb)


def list_tokens() -> list[dict]:
    return [{k: v for k, v in rec.items() if k != "token_hash"} for rec in load()["tokens"]]
