"""核心纯逻辑单测。

选这些函数的理由：它们错了都不会立刻抛异常，而是「静默给出错误结果」——
分词错了只是召回差、路径校验错了是安全问题、依赖环错了是任务永久 blocked。
这类逻辑最值得用测试锁死。
"""

from __future__ import annotations

import os

import pytest


# ---------------------------------------------------------------- 分词与切块
def test_query_tokens_drops_cjk_single_chars():
    from kb.providers.local_fts import query_tokens

    toks = query_tokens("知识库的检索性能测试")
    assert "的" not in toks  # 停用词
    assert all(len(t) > 1 for t in toks if "\u4e00" <= t <= "\u9fff")
    assert any("检索" in t for t in toks)


def test_query_tokens_keeps_english_and_numbers():
    from kb.providers.local_fts import query_tokens

    toks = query_tokens("SKU A100 24V")
    joined = " ".join(toks).upper()
    assert "SKU" in joined and "A100" in joined and "24V" in joined


def test_query_tokens_never_empty_for_pure_single_chars():
    """全是中文单字时不能把查询清空（会变成无条件全库扫描）。"""
    from kb.providers.local_fts import query_tokens

    assert query_tokens("字") != []


def test_split_chunks_respects_limit_and_overlap():
    from kb import config
    from kb.providers.local_fts import split_chunks

    text = "段落内容。" * 2000  # 单段远超上限
    chunks = split_chunks(text)
    assert len(chunks) > 1
    assert all(len(c) <= config.CHUNK_MAX_CHARS for c in chunks)
    # 重叠：相邻块首尾应有交集
    assert chunks[0][-config.CHUNK_OVERLAP:] == chunks[1][: config.CHUNK_OVERLAP]


def test_split_chunks_keeps_short_text_single():
    from kb.providers.local_fts import split_chunks

    assert split_chunks("很短的一段") == ["很短的一段"]
    assert split_chunks("") == []


def test_make_snippet_centers_on_keyword():
    from kb.providers.local_fts import make_snippet

    raw = "无关内容。" * 100 + "检索性能实测很好" + "无关内容。" * 100
    snip = make_snippet(raw, ["性能"], width=120)
    assert "性能" in snip and len(snip) <= 130


# ---------------------------------------------------------------- 检索排序分层
def test_search_puts_full_match_before_partial(tmp_path):
    """命中全部词的文档必须排在只命中部分词的前面，哪怕后者的 bm25 更「好」。

    弱匹配文档里「检索」出现 8 次，词频高、bm25 绝对值更大；改动前它会被混排到
    强匹配文档前面。分层后强匹配整组前置。
    """
    from kb.providers.local_fts import LocalFtsProvider

    p = LocalFtsProvider(db_path=tmp_path / "t.sqlite")
    p.upsert_doc(
        doc_id="common/full.txt", kb="common", title="全部命中",
        content="知识库的检索性能表现与实测数据", source="t",
    )
    p.upsert_doc(
        doc_id="common/partial.txt", kb="common", title="部分命中",
        content="检索 检索 检索 检索 检索 检索 检索 检索", source="t",
    )
    hits = p.search("知识库 检索 性能", kbs=["common"], top_k=5)
    assert [h.doc_id for h in hits][0] == "common/full.txt"
    assert hits[0].score > 0.5          # 强匹配落在 (0.5, 0.99]
    assert hits[1].score <= 0.5         # 弱匹配落在 [0, 0.5]
    # score 必须与排序一致（单调不增），否则客户端按 score 重排会打乱分组
    assert all(hits[i].score >= hits[i + 1].score for i in range(len(hits) - 1))


def test_search_returns_results_for_rare_combo(tmp_path):
    """罕见组合会触发 OR 回退，不能返回空。"""
    from kb.providers.local_fts import LocalFtsProvider

    p = LocalFtsProvider(db_path=tmp_path / "t.sqlite")
    p.upsert_doc(doc_id="common/a.txt", kb="common", title="A", content="报销 流程", source="t")
    hits = p.search("报销 流程 发票 审批", kbs=["common"], top_k=5)
    assert hits, "OR 回退没有生效"


# ---------------------------------------------------------------- 路径校验
@pytest.mark.parametrize(
    "rel",
    ["../../Windows/win.ini", "产品图/../../../clients.json", "a/../../b"],
)
def test_resolve_blocks_traversal(rel):
    from file_server import _resolve

    target, err = _resolve("files", rel)
    assert target is None
    assert "escapes" in err


@pytest.mark.skipif(os.name != "nt", reason="反斜杠是 Windows 路径分隔符；POSIX 下只是普通文件名字符")
def test_resolve_blocks_windows_backslash_traversal():
    from file_server import _resolve

    target, err = _resolve("files", "..\\..\\boot.ini")
    assert target is None
    assert "escapes" in err


def test_resolve_normalizes_absolute_like_path_into_root():
    """前导斜杠被 lstrip 后当成 root 内相对路径 —— 不越界，这是安全的设计。"""
    from file_server import ROOTS, _resolve

    target, err = _resolve("files", "/etc/passwd")
    assert err == ""
    assert target.is_relative_to(ROOTS["files"][0].resolve())


def test_resolve_allows_normal_path():
    from file_server import _resolve

    target, err = _resolve("files", "产品图")
    assert err == "" and target is not None


def test_resolve_rejects_unknown_root():
    from file_server import _resolve

    target, err = _resolve("data", "kb.sqlite")
    assert target is None and "unknown root" in err


def test_trash_root_is_not_writable():
    from file_server import ROOTS

    assert ROOTS["trash"][1] is False


@pytest.mark.parametrize("rel", ["", ".", "./", "a/..", "产品图/.."])
def test_resolve_rejects_root_itself(rel):
    """. / a/.. 都解析成 root 本身：旧实现放行，delete&purge=1 就能 rmtree 整棵树。"""
    from file_server import _resolve

    target, err = _resolve("files", rel)
    assert target is None
    assert "root itself" in err


def test_resolve_allow_root_only_for_listing():
    """列目录必须还能停在 root，否则 /api/list?root=files 直接坏掉。"""
    from file_server import ROOTS, _resolve

    target, err = _resolve("files", "", allow_root=True)
    assert err == ""
    assert target == ROOTS["files"][0].resolve()


def test_prune_versions_keeps_newest(tmp_path):
    """版本快照按 mtime 留最新 N 份：按文件名排会把 v10 当成最新的。"""
    import os

    from kb.providers.local_fts import _prune_versions

    d = tmp_path / "doc"
    d.mkdir()
    for i in range(12):
        p = d / f"v{i + 1}-2026010{i}T000000.md"
        p.write_text("body", encoding="utf-8")
        os.utime(p, (1000 + i, 1000 + i))

    removed = _prune_versions(d, keep=5)
    assert removed == 7
    assert len(list(d.glob("v*.md"))) == 5


# ---------------------------------------------------------------- 下载响应头
def test_content_disposition_encodes_chinese_filename():
    """中文文件名曾让 send_header 抛 UnicodeEncodeError，客户端收到空响应。"""
    from file_server import _content_disposition

    hdr = _content_disposition("产品主图-标准款.jpg")
    hdr.encode("latin-1")  # HTTP 头必须可 latin-1 编码，这里不应抛异常
    assert "filename*=UTF-8''" in hdr
    assert "%E4%B8%BB%E5%9B%BE" in hdr  # 「主图」
    assert 'filename="download.jpg"' in hdr


def test_content_disposition_keeps_ascii_filename():
    from file_server import _content_disposition

    hdr = _content_disposition("HY105L-01.jpg")
    assert 'filename="HY105L-01.jpg"' in hdr
    hdr.encode("latin-1")


# ---------------------------------------------------------------- 权限与库名解析
def test_resolve_kbs_accepts_name_and_label():
    from kb.server import _resolve_kbs

    assert _resolve_kbs("product") == ["product"]
    assert _resolve_kbs("产品资料") == ["product"]
    assert _resolve_kbs("common,marketing") == ["common", "marketing"]
    assert _resolve_kbs("common、marketing") == ["common", "marketing"]
    assert _resolve_kbs("common marketing") == ["common", "marketing"]


def test_resolve_kbs_ignores_unknown_and_dedupes():
    from kb.server import _resolve_kbs

    assert _resolve_kbs("nope") is None
    assert _resolve_kbs(["common", "common"]) == ["common"]
    assert _resolve_kbs("") is None


def test_visible_kbs_respects_scope():
    from kb.server import _visible_kbs

    rec = {"name": "t", "role": "writer", "kbs": ["common"]}
    assert _visible_kbs(rec, None) == ["common"]
    assert _visible_kbs(rec, ["common", "marketing"]) == ["common"]


def test_can_write_requires_role():
    from kb import tokens

    reader = {"name": "r", "role": "reader", "kbs": ["*"]}
    writer = {"name": "w", "role": "writer", "kbs": ["*"]}
    assert not tokens.can_write(reader, "common")
    assert tokens.can_write(writer, "common")
    assert not tokens.can_delete(reader, "common")


# ---------------------------------------------------------------- token 生命周期
def test_token_issue_verify_revoke(tmp_path, monkeypatch):
    from kb import config, tokens

    monkeypatch.setattr(config, "CLIENTS_JSON", tmp_path / "clients.json")
    rec = tokens.issue("t1", role="writer", kbs=["common"])
    got = tokens.verify(rec["token"])
    assert got is not None and got["name"] == "t1"
    assert "token_hash" not in got  # 不回传哈希

    assert tokens.revoke("t1") is True
    assert tokens.verify(rec["token"]) is None


def test_token_rotation_invalidates_old(tmp_path, monkeypatch):
    from kb import config, tokens

    monkeypatch.setattr(config, "CLIENTS_JSON", tmp_path / "clients.json")
    old = tokens.issue("same", role="reader")
    new = tokens.issue("same", role="reader")
    assert tokens.verify(old["token"]) is None
    assert tokens.verify(new["token"]) is not None


def test_token_expiry(tmp_path, monkeypatch):
    from kb import config, tokens

    monkeypatch.setattr(config, "CLIENTS_JSON", tmp_path / "clients.json")
    expired = tokens.issue("old", role="reader", days=-1)
    alive = tokens.issue("new", role="reader", days=30)
    forever = tokens.issue("forever", role="reader")
    assert tokens.verify(expired["token"]) is None
    assert tokens.verify(alive["token"]) is not None
    assert tokens.verify(forever["token"]) is not None  # 无 expires_at = 永不过期


def test_token_issue_rejects_bad_input(tmp_path, monkeypatch):
    from kb import config, tokens

    monkeypatch.setattr(config, "CLIENTS_JSON", tmp_path / "clients.json")
    with pytest.raises(ValueError):
        tokens.issue("x", role="root")
    with pytest.raises(ValueError):
        tokens.issue("y", kbs=["nope"])


# ---------------------------------------------------------------- 任务依赖
def test_task_dep_blocked_until_parent_done(tmp_path, monkeypatch):
    from kb import config, tasks

    monkeypatch.setattr(config, "TASKS_DB", tmp_path / "tasks.sqlite")
    tasks.ensure_schema()
    a = tasks.create("父任务", created_by="alice")
    b = tasks.create("子任务", created_by="alice", depends_on=[a["task_id"]])
    assert b["blocked"] is True
    assert b["unmet_deps"] == [a["task_id"]]

    with pytest.raises(tasks.TaskError):
        tasks.claim(b["task_id"], actor="bob")  # 依赖没完成，不能认领

    tasks.claim(a["task_id"], actor="alice")
    tasks.done(a["task_id"], actor="alice", result="做完了")
    assert tasks.get(b["task_id"])["blocked"] is False


def test_task_rejects_missing_dependency(tmp_path, monkeypatch):
    from kb import config, tasks

    monkeypatch.setattr(config, "TASKS_DB", tmp_path / "tasks.sqlite")
    tasks.ensure_schema()
    with pytest.raises(tasks.TaskError):
        tasks.create("孤儿", created_by="alice", depends_on=["T-not-exist"])


def test_task_claim_is_conditional(tmp_path, monkeypatch):
    """两个人同时抢，只有一个成功（条件更新兜住）。"""
    from kb import config, tasks

    monkeypatch.setattr(config, "TASKS_DB", tmp_path / "tasks.sqlite")
    tasks.ensure_schema()
    t = tasks.create("抢活", created_by="alice")
    tasks.claim(t["task_id"], actor="bob")
    with pytest.raises(tasks.TaskConflict):
        tasks.claim(t["task_id"], actor="carol")


def test_task_done_only_by_claimant(tmp_path, monkeypatch):
    from kb import config, tasks

    monkeypatch.setattr(config, "TASKS_DB", tmp_path / "tasks.sqlite")
    tasks.ensure_schema()
    t = tasks.create("活", created_by="alice")
    tasks.claim(t["task_id"], actor="bob")
    with pytest.raises(tasks.TaskError):
        tasks.done(t["task_id"], actor="carol", result="替别人交")
    assert tasks.done(t["task_id"], actor="bob", result="我做的")["status"] == "done"


# ---------------------------------------------------------------- 日志轮转
def test_append_jsonl_rotates(tmp_path):
    from kb import audit

    p = tmp_path / "audit.jsonl"
    audit.append_jsonl(p, {"i": 1}, max_bytes=1)
    audit.append_jsonl(p, {"i": 2}, max_bytes=1)
    names = sorted(x.name for x in tmp_path.iterdir())
    assert len(names) == 2, names
    assert any(n.startswith("audit-") for n in names)  # 旧文件被改名归档
    assert p.read_text(encoding="utf-8").count("\n") == 1  # 当前文件只剩新的一条


def test_append_jsonl_survives_unwritable_path(tmp_path):
    """写不进去不能抛异常（审计失败不能拖垮检索）。"""
    from kb import audit

    audit.append_jsonl(tmp_path / "no_such_dir" / "a" / "b.jsonl", {"i": 1})  # 会自动建目录
    assert (tmp_path / "no_such_dir" / "a" / "b.jsonl").exists()


# ---------------------------------------------------------------- 知识库配置（config/kbs.json）
def test_load_kbs_file_reads_custom_definition(tmp_path):
    import json

    from kb import config

    p = tmp_path / "kbs.json"
    p.write_text(json.dumps({"kbs": [
        {"name": "docs", "label": "文档", "readonly": True, "routing": ["制度"]},
        {"name": "misc"},
    ]}, ensure_ascii=False), encoding="utf-8")
    kbs, routing = config._build_registry(config.load_kbs_file(p))
    assert list(kbs) == ["docs", "misc"]
    assert kbs["docs"]["readonly"] is True and kbs["misc"]["label"] == "misc"
    assert [(rx.pattern, kb) for rx, kb in routing] == [("制度", "docs")]


def test_load_kbs_file_falls_back_on_bad_file(tmp_path):
    from kb import config

    assert config.load_kbs_file(tmp_path / "nope.json")[0]["name"] == config.DEFAULT_KBS[0]["name"]
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert [k["name"] for k in config.load_kbs_file(bad)] == [k["name"] for k in config.DEFAULT_KBS]


def test_shipped_kbs_config_matches_builtin_defaults():
    """config/kbs.json 与内置 DEFAULT_KBS 必须同名同顺序，防两份定义漂移。"""
    from kb import config

    assert [k["name"] for k in config.load_kbs_file()] == [k["name"] for k in config.DEFAULT_KBS]
    assert config.is_readonly("sop") is True
    assert config.is_readonly("common") is False
