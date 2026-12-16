"""P0-2：统计→正文→分类流水线；正文失败不影响统计。"""
from __future__ import annotations

import datetime as dt

from conftest import PUB_START, make_client, run_sync


def test_mock_pipeline_marks_body_status(account):
    """Mock 模式：有正文的标 ok（含 body_hash），缺失的标 failed，统计不受影响。"""
    from mpan.db import Article, ArticleStat, session
    run_sync(account, make_client(), start=PUB_START, end=PUB_START + dt.timedelta(days=3))
    s = session()
    try:
        n_stats = s.query(ArticleStat).count()
        assert n_stats > 0
        ok = s.query(Article).filter_by(fetch_status="ok").all()
        failed = s.query(Article).filter_by(fetch_status="failed").all()
        assert all(a.body_hash for a in ok)
        assert all(a.fetch_error for a in failed)
        assert all(a.fetch_attempts == 1 for a in failed)
    finally:
        s.close()


def test_classification_fills_category(account):
    """分类阶段：无分类文章在正文可用后被规则分类填充。"""
    from mpan.db import Account, Article, session
    from mpan.ingest import run_body_pipeline
    run_sync(account, make_client(), start=PUB_START, end=PUB_START + dt.timedelta(days=5))
    s = session()
    try:
        s.query(Article).update({"category": "", "cat_source": ""})
        s.commit()
        acc = s.query(Account).filter_by(id=account.id).first()
        stats = run_body_pipeline(s, acc, mock=True, limit=100)
        assert stats["classified"] > 0
        with_cat = s.query(Article).filter(Article.category != "").all()
        assert with_cat
        assert all(a.cat_source == "rule" for a in with_cat)
    finally:
        s.close()


def test_real_body_failure_isolated(account, monkeypatch):
    """真实模式：抓取失败的正文只记 fetch_error，不抛出、不回滚统计（P0-2）。"""
    from mpan.db import Account, Article, ArticleStat, session
    from mpan.ingest import run_body_pipeline
    run_sync(account, make_client(), start=PUB_START, end=PUB_START + dt.timedelta(days=2))
    s = session()
    try:
        acc = s.query(Account).filter_by(id=account.id).first()
        art = s.query(Article).filter_by(account_id=acc.id).first()
        art.body_text, art.fetch_status, art.fetch_attempts = "", "", 0
        art.url = "https://mp.weixin.qq.com/s/whatever"
        s.commit()
        art_id = art.id

        def boom(url, delay=3):
            raise RuntimeError("HTTP 404")

        monkeypatch.setattr("mpan.ingest.article_fetcher.fetch_article", boom)
        stats = run_body_pipeline(s, acc, mock=False, limit=5)
        assert stats["failed"] >= 1
        a = s.get(Article, art_id)
        assert a.fetch_status == "failed"
        assert "HTTP 404" in a.fetch_error
        assert s.query(ArticleStat).count() > 0  # 统计仍在
    finally:
        s.close()


def test_sync_lock_mutex(account):
    """P1-9：文件锁互斥——第二个持锁尝试立即失败。"""
    from mpan.ingest import SyncLocked, sync_lock
    with sync_lock():
        try:
            with sync_lock():
                raise AssertionError("第二把锁不应拿到")
        except SyncLocked:
            pass
