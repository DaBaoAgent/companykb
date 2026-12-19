#!/usr/bin/env python
"""P5 验收：回收站取回（8789 只读 trash root + GET /api/trash + POST /api/restore）。

背景：P4 的 `POST /api/delete` 默认把文件移进 `_trash\\<时间戳>\\<root>\\<路径>`，但 `_trash`
不在 root 白名单里 —— HTTP 侧既看不到也取不回，只能人上宿主机翻目录。P5 补上这条回路。

要断言的契约：
  1) root 白名单新增只读 `trash`（writable=false），files/archive/inbox 仍可写
  2) 默认删除后：`GET /api/trash` 列得出条目（item / 时间 / 原 root / 原路径 / 大小），
     `root=trash` 能列目录、能取回字节且与上传内容逐字节一致
  3) `POST /api/restore` 把条目搬回原 root 原路径，内容一致，回收站不再有它
  4) 目标已存在 → 409（不静默覆盖）；`&overwrite=1` 才覆盖
  5) `&purge=1` = 从回收站彻底删除（原位置也不会冒出来）
  6) 三段式 item 是硬约束：格式错 / 穿越 / 目标 root 不可写 → 400，条目不存在 → 404
  7) 权限：读回收站 = 有效 token；restore/purge = writer 或 admin（reader 403）；
     trash 只读（对 trash 做 put/delete → 403）
  8) 目录条目能整棵取回；取回后变空的 `<时间戳>/<root>` 目录会被收掉
  9) 审计留 trash_list / restore / trash_purge

用法：python tools/verify_p5.py [--file-url http://127.0.0.1:8789]
脚本临时签发 writer/reader 两枚 token，跑完自动吊销。
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

import httpx2  # noqa: E402

from kb import config, tokens  # noqa: E402

TRASH_ROOT = config.TRASH_DIR
PASS, FAIL = "PASS", "FAIL"
results: list[tuple[str, str, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((PASS if ok else FAIL, name, detail))
    print(f"  [{PASS if ok else FAIL}] {name}" + (f"  -- {detail}" if detail else ""))


def parse(text: str) -> dict:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"_raw": text[:200]}


def fresh_ts() -> str:
    """取一个还没被占用的时间戳目录名（保证 prune 断言不被同秒的其它条目干扰）。"""
    t = datetime.now()
    for _ in range(300):
        key = t.strftime("%Y%m%d-%H%M%S")
        if not (TRASH_ROOT / key).exists():
            return key
        t += timedelta(seconds=1)
    raise RuntimeError("no free trash timestamp")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file-url", default="http://127.0.0.1:8789")
    args = ap.parse_args()
    F = args.file_url.rstrip("/")

    stamp = time.strftime("%H%M%S")
    writer = tokens.issue(f"__p5-writer-{stamp}", role="writer", kbs=["*"], note="P5 回收站取回验收")
    reader = tokens.issue(f"__p5-reader-{stamp}", role="reader", kbs=["*"], note="P5 回收站取回验收")
    wtok, rtok = writer["token"], reader["token"]
    W = {"Authorization": f"Bearer {wtok}"}
    R = {"Authorization": f"Bearer {rtok}"}

    name = f"_p5-{stamp}.txt"
    body = ("p5 trash restore " + stamp).encode()
    made: list[str] = []  # 测试期间在 inbox 留下的文件，收尾清理

    try:
        with httpx2.Client(timeout=30.0) as c:
            print("== 1) root 白名单与 healthz ==")
            resp = c.get(f"{F}/healthz")
            hj = parse(resp.text)
            check("healthz 200 且 roots 含 trash", resp.status_code == 200 and "trash" in (hj.get("roots") or []),
                  str(hj)[:120])
            resp = c.get(f"{F}/api/roots", headers=W)
            roots = parse(resp.text).get("roots", {})
            check("root 白名单含 trash", "trash" in roots, str(sorted(roots)))
            check("trash 只读（writable=false）", roots.get("trash", {}).get("writable") is False)
            check("可写 root（files / inbox）仍可写",
                  all(roots.get(k, {}).get("writable") is True for k in ("files", "inbox")))

            print("== 2) 无 token 一律 401 ==")
            check("GET /api/trash 无 token → 401", c.get(f"{F}/api/trash").status_code == 401)
            check("POST /api/restore 无 token → 401",
                  c.post(f"{F}/api/restore", params={"item": "x/y/z"}).status_code == 401)

            print("== 3) 删除 → 列出 → 读回收站 ==")
            resp = c.post(f"{F}/api/put", params={"root": "inbox", "path": name}, content=body, headers=W)
            check("上传测试文件", resp.status_code == 200, str(resp.status_code))
            made.append(name)
            resp = c.post(f"{F}/api/delete", params={"root": "inbox", "path": name}, headers=W)
            j = parse(resp.text)
            item = j.get("item", "")
            check("默认删除返回可恢复 item", resp.status_code == 200 and bool(item) and j.get("purged") is False, item)

            resp = c.get(f"{F}/api/trash", headers=W)
            j = parse(resp.text)
            entries = [x for x in (j.get("items") or []) if x.get("item") == item]
            check("GET /api/trash 列到该条目", len(entries) == 1, f"total={j.get('total')}")
            e = entries[0] if entries else {}
            check("条目字段与原位置一致",
                  e.get("root") == "inbox" and e.get("path") == name and e.get("is_dir") is False
                  and e.get("size") == len(body) and e.get("restorable") is True,
                  str({k: e.get(k) for k in ("root", "path", "is_dir", "size", "restorable")}))

            ts = item.split("/")[0]
            resp = c.get(f"{F}/api/list", params={"root": "trash", "path": f"{ts}/inbox"}, headers=W)
            names = [x.get("name") for x in (parse(resp.text).get("entries") or [])]
            check("root=trash 能列出回收站目录", resp.status_code == 200 and name in names, f"{len(names)} 项")
            resp = c.get(f"{F}/api/get", params={"root": "trash", "path": item}, headers=W)
            check("root=trash 取回的字节与上传一致",
                  resp.status_code == 200 and resp.content == body, f"{resp.status_code} {len(resp.content)}B")

            print("== 4) 权限边界 ==")
            check("reader 能看回收站（读）", c.get(f"{F}/api/trash", headers=R).status_code == 200)
            check("reader restore → 403",
                  c.post(f"{F}/api/restore", params={"item": item}, headers=R).status_code == 403)
            check("对 trash 做 put → 403（只读）",
                  c.post(f"{F}/api/put", params={"root": "trash", "path": "x.txt"}, content=b"x", headers=W).status_code == 403)
            # 回归：被拒的 put 若不消费请求体，残留字节会顶掉同一 keep-alive 连接上的下一个请求
            check("被拒的 put 之后，同一连接上的下一个请求仍正常", c.get(f"{F}/healthz").status_code == 200)
            check("对 trash 做 delete → 403（只读）",
                  c.post(f"{F}/api/delete", params={"root": "trash", "path": item}, headers=W).status_code == 403)

            print("== 5) item 校验：格式 / 穿越 / 目标 root / 缺条目 ==")
            check("缺 item → 400", c.post(f"{F}/api/restore", headers=W).status_code == 400)
            check("item 段数不足 → 400",
                  c.post(f"{F}/api/restore", params={"item": f"{ts}/inbox"}, headers=W).status_code == 400)
            check("时间戳段非法 → 400",
                  c.post(f"{F}/api/restore", params={"item": f"not-a-ts/inbox/{name}"}, headers=W).status_code == 400)
            check("目标 root 不可写（trash）→ 400",
                  c.post(f"{F}/api/restore", params={"item": f"{ts}/trash/{name}"}, headers=W).status_code == 400)
            check("目标 root 非白名单 → 400",
                  c.post(f"{F}/api/restore", params={"item": f"{ts}/data/x.txt"}, headers=W).status_code == 400)
            check("路径穿越 → 400",
                  c.post(f"{F}/api/restore", params={"item": f"{ts}/inbox/../../../data/.issued/x.token"},
                         headers=W).status_code == 400)
            check("回收站里没有的条目 → 404",
                  c.post(f"{F}/api/restore", params={"item": f"20200101-000000/inbox/nope-{stamp}.txt"},
                         headers=W).status_code == 404)

            print("== 6) 取回：回到原路径 ==")
            resp = c.post(f"{F}/api/restore", params={"item": item}, headers=W)
            j = parse(resp.text)
            check("restore 200 且回到原 root 原路径",
                  resp.status_code == 200 and j.get("root") == "inbox" and j.get("path") == name
                  and j.get("overwritten") is False, str(j)[:150])
            check("取回后内容逐字节一致",
                  (config.INBOX_DIR / name).is_file() and (config.INBOX_DIR / name).read_bytes() == body)
            resp = c.get(f"{F}/api/trash", headers=W)
            check("取回后回收站不再有该条目",
                  not any(x.get("item") == item for x in (parse(resp.text).get("items") or [])))
            check("取回后回收站里那个文件也没了", not (TRASH_ROOT / ts / "inbox" / name).exists())

            print("== 7) 目标已存在：409，overwrite 才覆盖 ==")
            n2 = f"_p5-ow-{stamp}.txt"
            old, new = b"old-" + stamp.encode(), b"new-" + stamp.encode()
            c.post(f"{F}/api/put", params={"root": "inbox", "path": n2}, content=old, headers=W)
            made.append(n2)
            j = parse(c.post(f"{F}/api/delete", params={"root": "inbox", "path": n2}, headers=W).text)
            item2 = j.get("item", "")
            c.post(f"{F}/api/put", params={"root": "inbox", "path": n2}, content=new, headers=W)
            resp = c.post(f"{F}/api/restore", params={"item": item2}, headers=W)
            check("目标已存在 → 409", resp.status_code == 409, str(parse(resp.text))[:120])
            check("409 后原位置内容未被改动", (config.INBOX_DIR / n2).read_bytes() == new)
            resp = c.post(f"{F}/api/restore", params={"item": item2, "overwrite": "1"}, headers=W)
            check("overwrite=1 → 200 且 overwritten=true",
                  resp.status_code == 200 and parse(resp.text).get("overwritten") is True, str(resp.status_code))
            check("覆盖后内容=回收站里的旧版", (config.INBOX_DIR / n2).read_bytes() == old)

            print("== 8) purge=1：从回收站彻底删除 ==")
            n3 = f"_p5-purge-{stamp}.txt"
            c.post(f"{F}/api/put", params={"root": "inbox", "path": n3}, content=b"purge-" + stamp.encode(), headers=W)
            j = parse(c.post(f"{F}/api/delete", params={"root": "inbox", "path": n3}, headers=W).text)
            item3 = j.get("item", "")
            resp = c.post(f"{F}/api/restore", params={"item": item3, "purge": "1"}, headers=W)
            check("purge=1 → 200 purged=true",
                  resp.status_code == 200 and parse(resp.text).get("purged") is True, str(resp.status_code))
            check("彻底删除后原位不存在", not (config.INBOX_DIR / n3).exists())
            resp = c.get(f"{F}/api/trash", headers=W)
            check("彻底删除后回收站也没有",
                  not any(x.get("item") == item3 for x in (parse(resp.text).get("items") or [])))

            print("== 9) 目录条目整棵取回 + 空目录回收 ==")
            ts2 = fresh_ts()
            dname = f"_p5dir-{stamp}"
            dsrc = TRASH_ROOT / ts2 / "inbox" / dname / "sub"
            dsrc.mkdir(parents=True, exist_ok=True)
            (dsrc / "a.txt").write_bytes(b"dir-payload")
            resp = c.post(f"{F}/api/restore", params={"item": f"{ts2}/inbox/{dname}"}, headers=W)
            check("目录条目 restore 200", resp.status_code == 200, str(parse(resp.text))[:120])
            dst = config.INBOX_DIR / dname / "sub" / "a.txt"
            check("目录树整棵回来了", dst.is_file() and dst.read_bytes() == b"dir-payload", str(dst))
            check("取回后空的时间戳目录被收掉", not (TRASH_ROOT / ts2).exists(), str(TRASH_ROOT / ts2))

            print("== 10) 审计 ==")
            lines = (config.LOGS_DIR / "file-access.jsonl").read_text(encoding="utf-8").splitlines()[-500:]
            recs = []
            for ln in lines:
                try:
                    recs.append(json.loads(ln))
                except json.JSONDecodeError:
                    continue
            acts = {x.get("action") for x in recs}
            check("审计含 trash_list / restore / trash_purge",
                  {"trash_list", "restore", "trash_purge"} <= acts, str(sorted(a for a in acts if a)))
            check("审计记录了 restore 的原路径",
                  any(x.get("action") == "restore" and x.get("path") == name for x in recs))
            check("审计区分冲突（conflict）",
                  any(x.get("action") == "restore" and x.get("result") == "conflict" for x in recs))

            print("== 11) 清理 ==")
            for f in (name, n2):
                c.post(f"{F}/api/delete", params={"root": "inbox", "path": f, "purge": "1"}, headers=W)
            if (config.INBOX_DIR / dname).exists():
                shutil.rmtree(config.INBOX_DIR / dname, ignore_errors=True)
            left = (config.INBOX_DIR / dname).exists()
            check("测试文件已清理", not left)
    finally:
        tokens.revoke(writer["name"])
        tokens.revoke(reader["name"])
        # 验收用的临时 token 不进台账：吊销后删掉记录，反复跑不污染 clients.json
        data = tokens.load()
        before = len(data["tokens"])
        data["tokens"] = [r for r in data["tokens"] if r.get("name") not in (writer["name"], reader["name"])]
        if len(data["tokens"]) != before:
            tokens.save(data)

    ok = sum(1 for s, _, _ in results if s == PASS)
    bad = [n for s, n, _ in results if s == FAIL]
    print(f"\n== 结果：{ok}/{len(results)} 通过 ==")
    if bad:
        print("失败项：" + "；".join(bad))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
