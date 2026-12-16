"""P0-3/P0-4：分片水位、缺口回补、is_delay 入库与重查。"""
from __future__ import annotations

import datetime as dt

from conftest import PUB_START, make_client, run_sync

WINDOW_END = PUB_START + dt.timedelta(days=29)  # 6 月 1 日发文 → 6 月 30 日走完窗口


def test_shard_completes_after_window(account):
    """发表日分片：窗口走完（D29 快照到手）→ complete=True。"""
    from mpan.db import SyncShard, session
    run_sync(account, make_client(), start=PUB_START, end=WINDOW_END)
    s = session()
    try:
        shard = s.query(SyncShard).filter_by(account_id=account.id,
                                             publish_date=PUB_START).first()
        assert shard is not None
        assert shard.complete is True
        assert shard.last_stat_date == WINDOW_END
    finally:
        s.close()


def test_shard_open_then_backfilled(account):
    """先只同步发文日当天 → 分片未完成；地平线推进后重跑 → 回补到完整（P0-3）。"""
    from mpan.db import SyncShard, session
    # 第一轮：地平线只到发文日 +2
    run_sync(account, make_client(today=PUB_START + dt.timedelta(days=2)),
             start=PUB_START, end=PUB_START + dt.timedelta(days=2))
    s = session()
    try:
        shard = s.query(SyncShard).filter_by(account_id=account.id,
                                             publish_date=PUB_START).first()
        assert shard is not None and shard.complete is False
    finally:
        s.close()
    # 第二轮：「今天」推进到窗口结束，区间已同步过的日期跳过，分片被回补
    run_sync(account, make_client(today=WINDOW_END), start=PUB_START, end=WINDOW_END)
    s = session()
    try:
        shard = s.query(SyncShard).filter_by(account_id=account.id,
                                             publish_date=PUB_START).first()
        assert shard.complete is True
        assert shard.last_stat_date == WINDOW_END
        # 快照从 3 条涨到 30 条
        from mpan.db import Article, ArticleStat
        art = s.query(Article).filter_by(account_id=account.id,
                                         publish_date=PUB_START).first()
        n = s.query(ArticleStat).filter_by(article_id=art.id).count()
        assert n == 30
    finally:
        s.close()


def test_is_delay_recorded(account):
    """P0-4：延迟标志、入库时间、原始响应都落库。"""
    from mpan.db import ArticleStat, session
    run_sync(account, make_client(today=PUB_START + dt.timedelta(days=5)),
             start=PUB_START, end=PUB_START + dt.timedelta(days=5))
    s = session()
    try:
        st = s.query(ArticleStat).first()
        assert st is not None
        assert st.ingested_at is not None
        assert isinstance(st.is_delay, bool)
        assert st.raw_json  # 原始响应留档
        delayed = s.query(ArticleStat).filter(ArticleStat.is_delay == True).all()  # noqa: E712
        # 同步窗口内含延迟文章时，对应分片应标记 delayed 待重查
        from mpan.db import SyncShard
        open_shards = s.query(SyncShard).filter_by(account_id=account.id, complete=False).all()
        if delayed:
            assert any(sh.delayed for sh in open_shards)
    finally:
        s.close()


def test_delayed_follower_day_recorded(account):
    """P0-4：粉丝累计行的延迟标志入库（mock 纯日期规则：toordinal%11==2）。"""
    from mpan.db import DailyAccount, session
    target = next(d for d in (PUB_START + dt.timedelta(days=i) for i in range(20))
                  if d.toordinal() % 11 == 2)
    run_sync(account, make_client(today=target), start=target, end=target)
    s = session()
    try:
        da = s.query(DailyAccount).filter_by(account_id=account.id, ref_date=target).first()
        assert da is not None and da.is_delay is True
    finally:
        s.close()


def test_fans_vary_by_date(account):
    """粉丝逐日变化（P0-7：不再所有日期同值）。"""
    from mpan.db import DailyAccount, session
    run_sync(account, make_client(), start=PUB_START, end=PUB_START + dt.timedelta(days=9))
    s = session()
    try:
        vals = [da.cumulate_user for da in s.query(DailyAccount)
                .filter_by(account_id=account.id).order_by(DailyAccount.ref_date).all()]
        assert len(vals) >= 9 and len(set(vals)) >= 5  # 多数日期不同
    finally:
        s.close()


def test_gap_backfill_after_break(account):
    """断更若干天后同步：缺口自动计算并补齐（P0-3 的断更场景）。"""
    from mpan.db import SyncShard, session
    # 先同步 6/1-6/5，再跳到 6/20 同步——中间缺口应被分片规划自动补
    run_sync(account, make_client(today=dt.date(2026, 6, 5)),
             start=PUB_START, end=dt.date(2026, 6, 5))
    run_sync(account, make_client(today=dt.date(2026, 6, 22)),
             start=dt.date(2026, 6, 20), end=dt.date(2026, 6, 22))
    s = session()
    try:
        dates = {sh.publish_date for sh in
                 s.query(SyncShard).filter_by(account_id=account.id).all()}
        # 6/6..6/19 的缺口被回补（backfill 分批上限内）
        assert dt.date(2026, 6, 6) in dates
        assert dt.date(2026, 6, 19) in dates
    finally:
        s.close()
