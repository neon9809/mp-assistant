"""v0.5.5 LLM 分类：批量分类、新建类别、失败降级规则、JSON 解析（流水线单元级）。"""
from __future__ import annotations

import datetime as dt
import json

from conftest import PUB_START


def _enable_llm():
    """临时配置里打开 LLM（不需要真实网络：classify_articles 会被 monkeypatch）。"""
    import os
    from pathlib import Path
    cfg = Path(os.environ["MPAN_ROOT"]) / "config.toml"
    cfg.write_text(cfg.read_text(encoding="utf-8") +
                   '\n[llm]\nenabled = true\nbase_url = "https://llm.example/v4"\n'
                   'api_key = "test-key"\nmodel = "test-model"\n', encoding="utf-8")


def _mk_articles(account, n: int = 3):
    """直接插入「正文已抓、未分类」的文章（模拟正文阶段完成后的状态）。"""
    from mpan.db import Article, session
    s = session()
    arts = []
    for i in range(n):
        art = Article(account_id=account.id, msgid=f"{PUB_START:%Y%m%d}{i:04d}t",
                      title=f"测试推文标题{i}", publish_date=PUB_START + dt.timedelta(days=i),
                      body_text=f"这是第{i}篇测试正文，内容涉及校园动态。", fetch_status="ok")
        s.add(art)
        arts.append(art)
    s.commit()
    for a in arts:
        s.refresh(a)
    s.close()
    return arts


def _run_pipeline(account):
    """跑一次正文/分类阶段（文章 fetch_status=ok → 直接进分类）。"""
    from mpan.db import Account, session
    from mpan.ingest import run_body_pipeline
    s = session()
    try:
        acc = s.query(Account).filter_by(id=account.id).first()
        return run_body_pipeline(s, acc, mock=False, limit=50)
    finally:
        s.close()


def test_llm_classifies_and_creates_category(account, monkeypatch):
    """LLM 启用：cat_source=llm；新类别被接受并写审计日志。"""
    _enable_llm()
    arts = _mk_articles(account)
    fake = {a.msgid: "文体赛讯" for a in arts}
    calls = []

    def fake_cls(items, existing_categories, timeout=90):
        calls.append([i["id"] for i in items])
        return fake

    monkeypatch.setattr("mpan.llm.classify_articles", fake_cls)
    stats = _run_pipeline(account)
    assert stats.get("classified_llm") == len(arts), (stats, calls)
    from mpan.config import _audit_path
    from mpan.db import Article, session
    s = session()
    try:
        rows = s.query(Article).filter(Article.category == "文体赛讯").all()
        assert len(rows) == len(arts)
        assert all(a.cat_source == "llm" for a in rows)
    finally:
        s.close()
    assert _audit_path().exists() and "llm-new-category" in _audit_path().read_text(encoding="utf-8")


def test_llm_failure_falls_back_to_rule(account, monkeypatch):
    """LLM 调用失败（返回 None）：整批降级规则分类器，cat_source=rule。"""
    _enable_llm()
    _mk_articles(account)
    monkeypatch.setattr("mpan.llm.classify_articles",
                        lambda items, existing_categories, timeout=90: None)
    stats = _run_pipeline(account)
    assert stats["classified"] >= 1
    from mpan.db import Article, session
    s = session()
    try:
        rows = s.query(Article).filter(Article.category != "").all()
        assert rows
        assert all(a.cat_source == "rule" for a in rows)
    finally:
        s.close()


def test_worker_classification_uses_config_without_ui(account, monkeypatch):
    from functools import partial

    from mpan import llm, worker
    from mpan.db import Article, session

    _enable_llm()
    art, = _mk_articles(account, n=1)
    monkeypatch.setattr(llm, "_CONF", {"enabled": False})
    calls = []

    def chat(conf, messages, timeout):
        calls.append((conf["base_url"], conf["api_key"], conf["model"]))
        return json.dumps({"结果": [{"id": art.msgid, "类别": "科研进展"}]})

    monkeypatch.setattr(llm, "_chat", chat)
    monkeypatch.setattr(worker, "sync_account", partial(worker.sync_account, end=PUB_START, sleep_s=0))
    assert worker.run_once()
    assert calls == [("https://llm.example/v4", "test-key", "test-model")]
    with session() as s:
        assert s.get(Article, art.id).cat_source == "llm"


def test_llm_disabled_uses_rule(account):
    """LLM 未启用：直接走规则分类器（默认路径不回归）。"""
    _mk_articles(account)
    stats = _run_pipeline(account)
    assert stats["classified"] >= 1
    from mpan.db import Article, session
    s = session()
    try:
        rows = s.query(Article).filter(Article.category != "").all()
        assert rows
        assert all(a.cat_source == "rule" for a in rows)
    finally:
        s.close()


def test_invalid_category_falls_back_per_article(account, monkeypatch):
    """LLM 单篇输出无效（超长）：仅该篇降级规则，其余仍为 llm。"""
    _enable_llm()
    arts = _mk_articles(account)
    fake = {a.msgid: ("这是一个超过十二个字的长类别名" if i % 2 else "文体赛讯")
            for i, a in enumerate(arts)}
    monkeypatch.setattr("mpan.llm.classify_articles",
                        lambda items, existing_categories, timeout=90: fake)
    _run_pipeline(account)
    from mpan.db import Article, session
    s = session()
    try:
        rows = s.query(Article).filter(Article.category != "").all()
        assert {a.cat_source for a in rows} == {"llm", "rule"}
    finally:
        s.close()


def test_reclassify_scope_only_touches_non_llm(account, monkeypatch):
    """复核范围：cat_source=llm 的文章不再被重分。"""
    _enable_llm()
    arts = _mk_articles(account)
    fake = {a.msgid: "文体赛讯" for a in arts}
    monkeypatch.setattr("mpan.llm.classify_articles",
                        lambda items, existing_categories, timeout=90: fake)
    _run_pipeline(account)
    # 再插一篇规则分类的旧文章
    from mpan.db import Article, session
    s = session()
    s.add(Article(account_id=account.id, msgid="20260101old", title="旧文一篇",
                  publish_date=PUB_START, body_text="旧文正文。", fetch_status="ok",
                  category="通知公告", cat_source="rule"))
    s.commit()
    s.close()
    from mpan.db import Account
    from mpan.ingest import llm_reclassify_scope
    s = session()
    try:
        acc = s.query(Account).filter_by(id=account.id).first()
        stats = llm_reclassify_scope(s, acc, {"enabled": True, "api_key": "k"})
        assert stats["total"] == 1  # 只有那篇 rule 文章在范围内
    finally:
        s.close()


def test_classify_articles_parses_fenced_json():
    from mpan import llm as L2
    L2.configure({"enabled": True, "api_key": "k", "base_url": "https://llm.example/v4",
                  "model": "test-model"})
    reply = {"choices": [{"message": {"content":
        '```json\n{"结果": [{"id": "m1", "类别": "科研进展"}, '
        '{"id": "m2", "类别": "文体赛讯"}]}\n```'}}]}

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return reply

    L2.requests.post = lambda *a, **k: FakeResp()
    out = L2.classify_articles([{"id": "m1", "title": "t"}, {"id": "m2", "title": "t"}],
                               ["科研进展"])
    assert out == {"m1": "科研进展", "m2": "文体赛讯"}
