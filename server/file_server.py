#!/usr/bin/env python
"""KB 文件服务 —— 给自动化 agent 提供图片/原件的 HTTP 读写通道。

为什么单独做一个服务：
  - MCP 接口（8788）是纯文本的：检索、读写文档、任务看板，没有二进制通道。
  - SMB 共享对「无人值守的 agent」有凭据障碍：非交互会话（计划任务/服务/SSH）拿不到
    凭据缓存，会卡在认证或直接失败；人拖拽没问题，自动化不稳。
  - HTTP + token 两个问题都没有：curl/httpx 直接可用，跨平台，路径范围可控。

鉴权复用知识库自己的 token（data/clients.json，与 8788 同一套）：
  - 读：token 有效即可
  - 写 / 删 / 取回：role 必须是 writer 或 admin

路由（全部要求 Authorization: Bearer <token>，/healthz 除外）：
  GET  /healthz
  GET  /api/roots                          列出可用的 root 与权限
  GET  /api/list?root=<r>&path=<rel>       目录清单（JSON）
  GET  /api/stat?root=<r>&path=<rel>       单文件元数据（JSON）
  GET  /api/get?root=<r>&path=<rel>        下载文件（原始字节）
  GET  /api/trash[?ts=<时间戳>&limit=]     回收站条目清单（扁平，取回前先看这个）
  POST /api/put?root=inbox&path=<rel>      上传（请求体即文件内容）。目标已存在 → 409，
                                           &overwrite=1 才覆盖
  POST /api/delete?root=<r>&path=<rel>     删除。默认移到 _trash\\<时间戳>\\<root>\\<path>（可人工取回），
                                           带 &purge=1 才是真删（目录必须显式 purge=1）
  POST /api/restore?item=<时间戳>/<root>/<路径>
                                           把回收站条目移回原位置（HTTP 删的能用 HTTP 取回）；
                                           &overwrite=1 覆盖已存在的目标；&purge=1 则从回收站彻底删掉

安全边界：
  - root 是**白名单枚举**，只映射到归档/上传目录。项目根绝不能暴露：
    它含 data/.issued/*.token（明文凭据）与 clients.json。
  - `trash` root 只读（不许往回收站里灌文件）；`/api/restore` 的 item 被强制解析成
    <时间戳>/<root>/<路径> 三段，第二段必须是可写 root —— 借它写不到白名单之外。
  - 路径穿越：拼接后 resolve()，必须仍在 root 之内，否则 400。
  - 所有写操作落 logs/file-access.jsonl。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

from kb import audit  # noqa: E402
from kb import config  # noqa: E402
from kb import tokens  # noqa: E402

ROOT = config.ROOT

# 删除的默认归宿：POST /api/delete 先把文件移到这里（可人工/HTTP 取回）；purge=1 才真删。
TRASH_ROOT = config.TRASH_DIR

# root 白名单：名字 -> (目录, 是否允许写入)
# files = 原件树（kb_ingest / archive 的归档目录），inbox = 上传区，trash = 回收站（只读）
ROOTS: dict[str, tuple[Path, bool]] = {
    "files": (config.FILES_DIR, True),
    "inbox": (config.INBOX_DIR, True),
    "trash": (TRASH_ROOT, False),             # 回收站：只读，取回走 POST /api/restore
}

ACCESS_LOG = config.LOGS_DIR / "file-access.jsonl"
MAX_PUT_BYTES = 512 * 1024 * 1024  # 单次上传上限，防误操作塞进巨大文件
TRASH_TS_RE = re.compile(r"^\d{8}-\d{6}$")


class _SafeThreadingHTTPServer(ThreadingHTTPServer):
    """绕开 Windows 主机名里的非 IDNA 字符导致的启动崩溃。

    stdlib 的 HTTPServer.server_bind() 会无条件执行 ``socket.getfqdn(host)``。
    本机计算机名含私用区字符（U+E100），`gethostbyaddr` 的结果在 idna 编码时抛
    UnicodeError，8789 因此永远起不来（8788 用 ASGI 栈，不受影响）。
    server_name 只用于生成自引用 URL，回退成绑定地址即可，不影响任何路由。
    """

    def server_bind(self) -> None:
        TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        try:
            name = socket.getfqdn(host)
            name.encode("ascii")  # 非 ASCII 主机名会污染自引用 URL
            self.server_name = name
        except (UnicodeError, OSError, ValueError, AttributeError):
            self.server_name = str(host)
        self.server_port = port


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def _audit(rec: dict) -> None:
    rec["ts"] = _now()
    # 与 MCP 侧共用同一套轮转（50 MB 切一次），两个服务的日志口径保持一致
    audit.append_jsonl(ACCESS_LOG, rec)


def _resolve(root_name: str, rel: str, *, allow_root: bool = False) -> tuple[Path | None, str]:
    """把 (root, 相对路径) 解析成真实路径，并保证不越出 root。

    默认还拒绝「解析结果就是 root 本身」：`.`、`a/..` 这类相对路径虽然没越界，
    但会让 /api/delete 的 purge 直接 rmtree 整棵 root。只有列目录/取属性
    （list、stat）需要允许停在 root，由调用方显式传 allow_root=True。
    """
    if root_name not in ROOTS:
        return None, "unknown root: %s" % root_name
    base, _writable = ROOTS[root_name]
    rel = (rel or "").strip().lstrip("/\\")
    base_resolved = base.resolve()
    target = (base / rel).resolve()
    try:
        target.relative_to(base_resolved)
    except ValueError:
        return None, "path escapes root"
    if target == base_resolved and not allow_root:
        return None, "path resolves to the root itself (拒绝整棵 root 操作)"
    return target, ""


def _content_disposition(name: str) -> str:
    """构造可安全放进 HTTP 头的 Content-Disposition。

    HTTP 头只能 latin-1，而原件里大量中文文件名（如「主图-标准款.jpg」）。
    直接塞进 filename= 会抛 UnicodeEncodeError，响应头没发完就断开 —— 客户端表现为空响应。
    按 RFC 6266/5987：filename= 给 ASCII 兜底名，真实文件名放 filename*=UTF-8''。
    """
    p = Path(name)
    fallback = p.name.encode("ascii", "ignore").decode("ascii")
    if fallback != p.name or not fallback:
        # 含非 ASCII 字符或全被忽略：给一个确定、干净的兜底名，真实名走 filename*
        fallback = "download" + p.suffix.encode("ascii", "ignore").decode("ascii")
    return 'attachment; filename="%s"; filename*=UTF-8\'\'%s' % (
        fallback.replace('"', ""), quote(p.name, safe=""))


def _trash_entries(ts: str = "", limit: int = 200) -> tuple[list[dict], int]:
    """把 _trash/<时间戳>/<root>/<相对路径> 摊平成条目清单。

    一个「顶层条目」= 一次删除动作（一个文件，或一整棵被删的目录），所以目录里的
    子项不单独列 —— 取回时按 item 整条搬回原位。
    """
    items: list[dict] = []
    if not TRASH_ROOT.exists():
        return items, 0
    for ts_dir in sorted((p for p in TRASH_ROOT.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True):
        if ts and ts_dir.name != ts:
            continue
        for root_dir in sorted((p for p in ts_dir.iterdir() if p.is_dir()), key=lambda p: p.name.lower()):
            root_name = root_dir.name
            target_root = ROOTS.get(root_name, (None, False))[0]
            for entry in sorted(root_dir.iterdir(), key=lambda p: p.name.lower()):
                rel = entry.relative_to(root_dir)
                if entry.is_dir():
                    files = [f for f in entry.rglob("*") if f.is_file()]
                    size = sum(f.stat().st_size for f in files)
                else:
                    files = [entry]
                    size = entry.stat().st_size if entry.exists() else 0
                items.append({
                    "item": entry.relative_to(TRASH_ROOT).as_posix(),
                    "ts": ts_dir.name,
                    "trashed_at": _fmt_ts(ts_dir.name),
                    "root": root_name,
                    "path": rel.as_posix(),
                    "is_dir": entry.is_dir(),
                    "size": size,
                    "files": len(files),
                    "restorable": bool(target_root),
                    "restore_to": str(target_root / rel) if target_root else "",
                })
    total = len(items)
    return items[:limit], total


def _fmt_ts(ts: str) -> str:
    try:
        return datetime.strptime(ts, "%Y%m%d-%H%M%S").strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ts


def _prune_empty_trash(path: Path) -> None:
    """取回 / 清理后把 _trash 里变空的 <时间戳>/<root> 目录收掉（只删空目录，不碰别处）。"""
    cur = path.parent
    while cur != TRASH_ROOT and TRASH_ROOT in cur.parents:
        try:
            cur.rmdir()
        except OSError:  # 还有内容（或被人占用）就停手
            break
        cur = cur.parent


class Handler(BaseHTTPRequestHandler):
    server_version = "kb-file/0.2"
    protocol_version = "HTTP/1.1"
    BODY_DRAIN_MAX = 64 * 1024  # 被拒请求的残留 body：不超过它就读掉（连接可复用），更大就关连接

    # ---------------------------------------------------------------- helpers
    def _json(self, code: int, payload: dict) -> None:
        # 响应前先处理掉没被消费的请求体，否则 keep-alive 上残留的 body 会顶掉下一个请求
        self._settle_body()
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if getattr(self, "_close_reply", False):
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _settle_body(self) -> None:
        """响应前收尾 POST 请求体。

        请求体只有 /api/put 会消费。被拒的 put（400/403/413）或带了 body 的其它路由若不处理掉
        残留字节，keep-alive 连接上的**下一个请求会被这截 body 当成请求行** —— 客户端看到的是
        「上一个请求好好的，下一个莫名其妙失败」。小体量直接读掉（连接可复用），大体量关连接。
        """
        total = int(self.headers.get("Content-Length") or 0)
        left = total - getattr(self, "_body_read", 0)
        if left <= 0:
            return
        if left <= self.BODY_DRAIN_MAX:
            self.rfile.read(left)
            self._body_read = total
            return
        self.close_connection = True
        self._close_reply = True

    def _auth(self) -> dict | None:
        """返回 token 记录，或 None（并已写出 401）。"""
        hdr = self.headers.get("Authorization", "")
        token = hdr[7:].strip() if hdr.lower().startswith("bearer ") else ""
        rec = tokens.verify(token) if token else None
        if not rec:
            # 失败的鉴权也要留痕：否则暴力猜 token、或过期客户端反复重试，日志里完全无痕。
            # 只记 token 前 6 位，够定位是哪一枚，又不足以复原。
            _audit({
                "author": "-",
                "action": "auth",
                "result": "denied",
                "reason": "missing token" if not token else "invalid or revoked token",
                "token_prefix": token[:6],
                "route": urlsplit(self.path).path,
                "path": self.path[:200],
                "client": self.client_address[0] if self.client_address else "",
            })
            self._json(401, {"ok": False, "error": "missing or invalid token"})
            return None
        return rec

    def _params(self) -> tuple[str, str]:
        q = parse_qs(urlsplit(self.path).query)
        return (q.get("root", [""])[0], unquote(q.get("path", [""])[0]))

    def _parse_range(self, size: int) -> tuple[int, int, bool]:
        """解析 Range 头 → (start, end, partial)。无 Range 返回整段；非法返回 (-1, -1, False)。

        支持 `bytes=0-99`、`bytes=100-`、`bytes=-500`（最后 500 字节）。
        不支持多段 Range（取第一段）—— 下载大图/视频用不上。
        """
        hdr = (self.headers.get("Range") or "").strip()
        if not hdr:
            return 0, size - 1, False
        if not hdr.lower().startswith("bytes="):
            return -1, -1, False
        spec = hdr[6:].split(",")[0].strip()
        if "-" not in spec:
            return -1, -1, False
        a, _, b = spec.partition("-")
        try:
            if not a:  # bytes=-500
                n = int(b)
                if n <= 0:
                    return -1, -1, False
                return max(0, size - n), size - 1, True
            start = int(a)
            end = int(b) if b else size - 1
        except ValueError:
            return -1, -1, False
        if start > end or start >= size:
            return -1, -1, False
        return start, min(end, size - 1), True

    def log_message(self, fmt: str, *args) -> None:  # 静音默认 stderr 噪声
        pass

    # ---------------------------------------------------------------- routes
    def do_GET(self) -> None:  # noqa: N802
        self._body_read = 0  # 连接会被复用，这两个标记必须每个请求重置
        self._close_reply = False
        route = urlsplit(self.path).path.rstrip("/") or "/"

        if route == "/healthz":
            self._json(200, {"ok": True, "service": "kb-file", "roots": sorted(ROOTS)})
            return

        rec = self._auth()
        if rec is None:
            return

        if route == "/api/roots":
            self._json(200, {
                "ok": True,
                "author": rec["name"],
                "roles": rec.get("role"),
                "roots": {k: {"dir": str(v[0]), "writable": v[1], "exists": v[0].exists()}
                          for k, v in ROOTS.items()},
            })
            return

        if route == "/api/trash":
            self._trash_list(rec)
            return

        if route not in ("/api/list", "/api/stat", "/api/get"):
            self._json(404, {"ok": False, "error": "unknown route: %s" % route})
            return

        root_name, rel = self._params()
        # 只有列目录/取属性允许 path 为空或指向 root 本身
        allow_root = route in ("/api/list", "/api/stat")
        target, err = _resolve(root_name, rel, allow_root=allow_root)
        if err:
            _audit({"author": rec["name"], "action": route, "root": root_name, "path": rel, "result": "denied", "error": err})
            self._json(400, {"ok": False, "error": err})
            return

        if route == "/api/get":
            if not target.is_file():
                self._json(404, {"ok": False, "error": "not a file"})
                return
            size = target.stat().st_size
            start, end, partial = self._parse_range(size)
            if start < 0:
                _audit({"author": rec["name"], "action": "get", "root": root_name, "path": rel,
                        "result": "denied", "error": "bad range"})
                body = b"range not satisfiable"
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                return
            length = max(0, end - start + 1)
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Disposition", _content_disposition(target.name))
            self.end_headers()
            # 流式发送：之前是 read_bytes() 整个读进内存，单个 300 MB 视频就是 300 MB 常驻，
            # 而 ThreadingHTTPServer 是每连接一线程 —— 几个 agent 并发拉大文件就能把进程打爆。
            sent = 0
            with target.open("rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
                    sent += len(chunk)
            if sent != length:
                # 文件在传输途中被改小：Content-Length 已经发出去，只能断开连接，
                # 否则 keep-alive 上残留的字节会顶掉下一个请求。
                self.close_connection = True
            _audit({"author": rec["name"], "action": "get", "root": root_name, "path": rel,
                    "bytes": sent, "partial": partial, "result": "ok" if sent == length else "truncated"})
            return

        if not target.exists():
            self._json(404, {"ok": False, "error": "not found"})
            return

        if route == "/api/stat":
            st = target.stat()
            self._json(200, {"ok": True, "name": target.name, "is_dir": target.is_dir(),
                             "size": st.st_size, "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                             "root": root_name, "path": rel})
            return

        # /api/list
        if target.is_file():
            self._json(400, {"ok": False, "error": "not a directory (use /api/stat or /api/get)"})
            return
        entries = []
        for child in sorted(target.iterdir(), key=lambda p: (p.is_file(), p.name.lower())):
            try:
                st = child.stat()
                entries.append({"name": child.name, "is_dir": child.is_dir(), "size": st.st_size,
                                "ext": child.suffix.lower()})
            except OSError:
                continue
        _audit({"author": rec["name"], "action": "list", "root": root_name, "path": rel, "n": len(entries), "result": "ok"})
        self._json(200, {"ok": True, "root": root_name, "path": rel, "count": len(entries), "entries": entries})

    def do_POST(self) -> None:  # noqa: N802
        self._body_read = 0  # 连接会被复用，这两个标记必须每个请求重置
        self._close_reply = False
        route = urlsplit(self.path).path.rstrip("/") or "/"
        rec = self._auth()
        if rec is None:
            return

        if route not in ("/api/put", "/api/delete", "/api/restore"):
            self._json(404, {"ok": False, "error": "unknown route: %s" % route})
            return

        if rec.get("role") not in ("writer", "admin"):
            _audit({"author": rec["name"], "action": route.strip("/"), "result": "denied",
                    "error": "role=%s" % rec.get("role")})
            self._json(403, {"ok": False, "error": "write/delete/restore requires writer or admin role"})
            return

        # 取回 / 清理回收站：参数是 item（回收站内相对路径），没有 root 参数，单独分派
        if route == "/api/restore":
            self._restore(rec)
            return

        root_name, rel = self._params()
        if not rel:
            self._json(400, {"ok": False, "error": "path is required"})
            return
        if not ROOTS.get(root_name, (None, False))[1]:
            _audit({"author": rec["name"], "action": route.strip("/"), "root": root_name,
                    "result": "denied", "error": "root not writable"})
            self._json(403, {"ok": False, "error": "root not writable: %s" % root_name})
            return
        target, err = _resolve(root_name, rel)
        if err:
            self._json(400, {"ok": False, "error": err})
            return

        # ------------------------------------------------------------ delete
        if route == "/api/delete":
            if not target.exists():
                _audit({"author": rec["name"], "action": "delete", "root": root_name, "path": rel,
                        "result": "not_found"})
                self._json(404, {"ok": False, "error": "not found"})
                return
            q = parse_qs(urlsplit(self.path).query)
            purge = _truthy(q.get("purge", ["0"])[0])
            if target.is_dir() and not purge:
                _audit({"author": rec["name"], "action": "delete", "root": root_name, "path": rel,
                        "result": "denied", "error": "directory needs purge=1"})
                self._json(400, {"ok": False,
                                 "error": "目录删除需要显式 purge=1（默认只移文件到 _trash）"})
                return
            if purge:
                if target.is_dir():
                    # 目录级彻底删除只给 admin：一次误操作就是整棵目录树
                    if rec.get("role") != "admin":
                        _audit({"author": rec["name"], "action": "delete", "root": root_name, "path": rel,
                                "purge": True, "result": "denied", "error": "directory purge requires admin"})
                        self._json(403, {"ok": False, "error": "目录级彻底删除仅限 admin"})
                        return
                    shutil.rmtree(target)
                else:
                    target.unlink()
                _audit({"author": rec["name"], "action": "delete", "root": root_name, "path": rel,
                        "purge": True, "result": "ok"})
                self._json(200, {"ok": True, "root": root_name, "deleted": rel, "purged": True})
                return
            # 默认：移到 _trash（可人工取回），不真删 —— 误删的代价比磁盘空间大
            dest = TRASH_ROOT / datetime.now().strftime("%Y%m%d-%H%M%S") / root_name / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(target), str(dest))
            _audit({"author": rec["name"], "action": "delete", "root": root_name, "path": rel,
                    "purge": False, "trashed_to": str(dest), "result": "ok"})
            self._json(200, {"ok": True, "root": root_name, "deleted": rel, "purged": False,
                             "trashed_to": str(dest), "item": dest.relative_to(TRASH_ROOT).as_posix()})
            return

        # ------------------------------------------------------------ put
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            self._json(400, {"ok": False, "error": "empty body"})
            return
        if length > MAX_PUT_BYTES:
            self._json(413, {"ok": False, "error": "body exceeds %d bytes" % MAX_PUT_BYTES})
            return

        # 覆盖保护：目标已存在时必须显式 &overwrite=1，否则 409。
        # 与 /api/restore 同一套约定（docs/06）；默认静默覆盖会让"传错名字"变成不可见的旧文件丢失。
        q = parse_qs(urlsplit(self.path).query)
        overwrite = _truthy(q.get("overwrite", ["0"])[0])
        if target.exists():
            if target.is_dir():
                _audit({"author": rec["name"], "action": "put", "root": root_name, "path": rel,
                        "result": "conflict", "error": "target is a directory"})
                self._json(409, {"ok": False, "error": "目标已是目录：%s（换成文件路径再传）" % rel})
                return
            if not overwrite:
                try:
                    st = target.stat()
                    size = st.st_size
                    mtime = datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")
                except OSError:
                    size, mtime = 0, ""
                _audit({"author": rec["name"], "action": "put", "root": root_name, "path": rel,
                        "result": "conflict", "existing_size": size})
                self._json(409, {"ok": False,
                                 "error": "目标已存在：%s（要覆盖请加 &overwrite=1）" % rel,
                                 "existing_size": size, "existing_mtime": mtime})
                return

        target.parent.mkdir(parents=True, exist_ok=True)
        existed = target.exists()
        # 先写 .part 再原子替换：中途断连不会留下半截文件，更不会把旧版本先截断成 0 字节。
        # 之前直接 open("wb") 覆盖，连接一断就是「新旧都不可用」。
        part = target.with_name(target.name + ".part")
        read = 0
        try:
            with part.open("wb") as fh:
                while read < length:
                    chunk = self.rfile.read(min(1 << 20, length - read))
                    if not chunk:
                        break
                    fh.write(chunk)
                    read += len(chunk)
            self._body_read = read
            if read != length:
                part.unlink(missing_ok=True)
                _audit({"author": rec["name"], "action": "put", "root": root_name, "path": rel,
                        "bytes": read, "expected": length, "result": "truncated"})
                self._json(400, {"ok": False, "error": f"incomplete body: {read}/{length}"})
                return
            os.replace(part, target)
        except OSError as exc:
            part.unlink(missing_ok=True)
            _audit({"author": rec["name"], "action": "put", "root": root_name, "path": rel,
                    "result": "error", "error": str(exc)[:200]})
            self._json(500, {"ok": False, "error": str(exc)})
            return
        _audit({"author": rec["name"], "action": "put", "root": root_name, "path": rel,
                "bytes": read, "overwritten": existed, "result": "ok"})
        self._json(200, {"ok": True, "root": root_name, "path": rel, "bytes": read,
                         "overwritten": existed, "saved_to": str(target)})

    # ------------------------------------------------------- 回收站：清单与取回
    def _trash_list(self, rec: dict) -> None:
        """GET /api/trash —— 回收站条目清单（取回前先看有哪些可恢复的东西）。"""
        q = parse_qs(urlsplit(self.path).query)
        ts = (q.get("ts", [""])[0] or "").strip()
        try:
            limit = max(1, min(int(q.get("limit", ["200"])[0]), 2000))
        except ValueError:
            limit = 200
        items, total = _trash_entries(ts, limit)
        _audit({"author": rec["name"], "action": "trash_list", "ts": ts, "n": len(items), "result": "ok"})
        self._json(200, {"ok": True, "total": total, "count": len(items),
                         "truncated": len(items) < total, "items": items})

    def _restore(self, rec: dict) -> None:
        """POST /api/restore —— 把 _trash 里的条目移回原 root 原路径；&purge=1 则是从回收站彻底删除。"""
        q = parse_qs(urlsplit(self.path).query)
        item = unquote(q.get("item", [""])[0]).strip().lstrip("/\\")
        purge = _truthy(q.get("purge", ["0"])[0])
        overwrite = _truthy(q.get("overwrite", ["0"])[0])

        def deny(code: int, err: str, result: str = "denied", **extra) -> None:
            _audit(dict({"author": rec["name"], "action": "restore", "item": item,
                         "purge": purge, "result": result, "error": err}, **extra))
            self._json(code, {"ok": False, "error": err})

        if not item:
            deny(400, "item is required（形如 <时间戳>/<root>/<相对路径>，清单见 GET /api/trash）")
            return
        parts = Path(item).parts
        if len(parts) < 3:
            deny(400, "item 必须形如 <时间戳>/<root>/<相对路径>：%s" % item)
            return
        ts, root_name, rest = parts[0], parts[1], parts[2:]
        if any(p in (".", "..") for p in rest):
            deny(400, "item 的路径分量不能含 . 或 ..：%s" % item)
            return
        # 三段结构是硬约束：时间戳目录 + 白名单内的可写 root + 相对路径，
        # 所以借 restore 也写不到白名单之外（路径穿越另由 _resolve 兜一层）。
        if not TRASH_TS_RE.match(ts):
            deny(400, "item 第一段应为删除时间戳 YYYYMMDD-HHMMSS：%s" % ts)
            return
        if root_name not in ROOTS or not ROOTS[root_name][1]:
            deny(400, "取回目标必须是可写的 root：%s" % root_name)
            return
        rel = "/".join(rest)
        src, err = _resolve("trash", item)
        if err:
            deny(400, err)
            return
        target, err = _resolve(root_name, rel)
        if err:
            deny(400, err)
            return
        if not src.exists():
            deny(404, "回收站里没有这个条目：%s" % item, result="not_found")
            return

        if purge:
            if src.is_dir():
                shutil.rmtree(src)
            else:
                src.unlink()
            _prune_empty_trash(src)
            _audit({"author": rec["name"], "action": "trash_purge", "item": item, "root": root_name,
                    "path": rel, "result": "ok"})
            self._json(200, {"ok": True, "purged": True, "item": item})
            return

        existed = target.exists()
        if existed and not overwrite:
            deny(409, "目标已存在：%s（要覆盖请加 &overwrite=1）" % target, result="conflict",
                 root=root_name, path=rel, restore_to=str(target))
            return
        if existed:
            if target.is_dir():
                # 目录级覆盖只给 admin：rmtree 掉的是整棵目录树
                if rec.get("role") != "admin":
                    deny(403, "目录级覆盖仅限 admin：%s" % target)
                    return
                shutil.rmtree(target)
            else:
                target.unlink()
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(target))
        _prune_empty_trash(src)
        _audit({"author": rec["name"], "action": "restore", "item": item, "root": root_name, "path": rel,
                "overwritten": existed, "restored_to": str(target), "result": "ok"})
        self._json(200, {"ok": True, "root": root_name, "path": rel, "item": item,
                         "overwritten": existed, "restored_to": str(target)})


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="KB 文件服务（HTTP，token 鉴权）")
    ap.add_argument("--host", default=os.environ.get("KB_FILE_HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("KB_FILE_PORT", "8789")))
    args = ap.parse_args(argv)

    for path, _w in ROOTS.values():
        path.mkdir(parents=True, exist_ok=True)

    for name, (path, _w) in ROOTS.items():
        if not path.exists():
            print("[warn] root %s 不存在：%s（该 root 会返回 404）" % (name, path))

    srv = _SafeThreadingHTTPServer((args.host, args.port), Handler)
    print("kb-file serving on http://%s:%d  roots=%s" % (args.host, args.port, sorted(ROOTS)))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
