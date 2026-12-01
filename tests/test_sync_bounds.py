"""P0-1：终点截断到昨日 + 失败日期不推进水位 + 61501 结构化处理。"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

from conftest import make_client, run_sync


def freeze_today(monkeypatch, today: dt.date):
    """把 mpan.ingest 眼里的 date.today() 冻结到指定日期。"""
    import mpan.ingest as ingest
    frozen = type("_F", (dt.date,), {"today": classmethod(lambda cls: today)})
    monkeypatch.setattr(ingest, "dt", SimpleNamespace(date=frozen, datetime=dt.datetime,
                                                      timedelta=dt.timedelta, time=dt.time))


def test_yesterday_default(monkeypatch):
    freeze_today(monkeypatch, dt.date(2026, 7, 1))
    from mpan.ingest import yesterday
    assert yesterday() == dt.date(2026, 6, 30)


def test_requested_today_clamped(monkeypatch, account):
    """--to 传「今天」时自动截断到昨日，并在运行信息里注明（P0-1 核心）。"""
    freeze_today(monkeypatch, dt.date(2026, 7, 1))
    client = make_client(start=dt.date(2026, 6, 25), end=dt.date(2026, 6, 30),
                         today=dt.date(2026, 6, 30))
    run = run_sync(account, client, start=dt.date(2026, 6, 28), end=dt.date(2026, 7, 1))
    assert run.status == "success"
    assert "2026-06-30" in run.message  # 截断后的终点写入运行信息


def test_failed_day_does_not_advance_watermark(account):
    """中途某天接口失败：水位停在该天之前，其后日期仍入库，运行记为 partial（P0-1）。"""
    from mpan.db import SyncState, session
    from mpan.wechat_client import APIError

    base = make_client()

    class FlakyClient:
        """6 月 15 日永远报 61501（范围错误类，不重试）。"""

        def get_article_total_detail(self, d):
            if d == dt.date(2026, 6, 15):
                raise APIError("getarticletotaldetail 失败: errcode 61501", errcode=61501)
            return base.get_article_total_detail(d)

        def get_user_summary(self, d):
            return base.get_user_summary(d)

        def get_user_cumulate(self, d):
            return base.get_user_cumulate(d)

    run = run_sync(account, FlakyClient(),
                   start=dt.date(2026, 6, 14), end=dt.date(2026, 6, 20))
    assert run.status == "partial"
    assert "61501" in run.message
    s = session()
    try:
        ss = s.query(SyncState).filter_by(account_id=account.id, kind="stats").first()
        assert ss.last_date == dt.date(2026, 6, 14)  # 水位停在失败日之前
    finally:
        s.close()


def test_all_failed_marks_run_failed(account):
    from mpan.wechat_client import APIError

    class Dead:
        def get_article_total_detail(self, d):
            raise APIError("boom", errcode=-1)

        def get_user_summary(self, d):
            return []

        def get_user_cumulate(self, d):
            return []

    run = run_sync(account, Dead(), start=dt.date(2026, 6, 14), end=dt.date(2026, 6, 16))
    assert run.status == "failed"
    from mpan.db import SyncState, session
    s = session()
    try:
        ss = s.query(SyncState).filter_by(account_id=account.id, kind="stats").first()
        assert ss is None or ss.last_date is None or ss.last_date < dt.date(2026, 6, 14)
    finally:
        s.close()


def test_watermark_advances_on_full_success(account):
    from mpan.db import SyncState, session
    run = run_sync(account, make_client(),
                   start=dt.date(2026, 6, 26), end=dt.date(2026, 6, 30))
    assert run.status == "success"
    s = session()
    try:
        ss = s.query(SyncState).filter_by(account_id=account.id, kind="stats").first()
        assert ss.last_date == dt.date(2026, 6, 30)
    finally:
        s.close()
