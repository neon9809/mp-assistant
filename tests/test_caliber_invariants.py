"""v0.5.1 口径不变量（审计 P0-5）：自然日口径计入 D0；Mock D0 > 0；两种口径合计守恒。"""
from __future__ import annotations

import datetime as dt

from conftest import PUB_START, make_client, run_sync


def test_mock_d0_is_nonzero():
    """Mock 发表当天就有阅读（此前恒为 0，把自然日口径丢 D0 的缺陷完全掩盖）。"""
    end = PUB_START + dt.timedelta(days=10)
    c = make_client(start=PUB_START, end=end, today=end + dt.timedelta(days=40))  # 所有窗口走完
    checked = 0
    for i in range(11):
        for art in c.get_article_total_detail(PUB_START + dt.timedelta(days=i)):
            d0 = art.detail_list[0]
            assert d0.stat_date == art.ref_date
            assert len(art.detail_list) == 30
            assert d0.read_user > 0, f"{art.title} D0 为 0"
            assert 0.10 <= d0.read_user / art.detail_list[-1].read_user <= 0.40, \
                "D0 应占终值 10%–40%（真实公众号形态）"
            checked += 1
    assert checked >= 5


def test_daily_diff_counts_publish_day(account):
    """手构 D0=1000、每日 +100：发表日应记 1000，合计 1400（v0.5 时只有 400）。"""
    from mpan.analysis import daily_read_diff
    from mpan.db import Article, ArticleStat, session
    s = session()
    try:
        pub = dt.date(2026, 6, 10)
        art = Article(account_id=account.id, msgid="d0", title="t", publish_date=pub)
        s.add(art)
        s.flush()
        for k in range(5):
            s.add(ArticleStat(article_id=art.id, stat_date=pub + dt.timedelta(days=k),
                              read_user=1000 + 100 * k, sources_json="{}"))
        s.commit()
        df, meta = daily_read_diff(s, account.id, pub - dt.timedelta(days=5), pub + dt.timedelta(days=10))
    finally:
        s.close()
    assert int(df.loc[df["日期"] == pub, "新增阅读人数"].iloc[0]) == 1000
    assert int(df["新增阅读人数"].sum()) == 1400
    assert meta["d0_articles"] == 1


def test_daily_diff_ignores_first_snapshot_if_not_d0(account):
    """只加载了窗口尾部（首条快照晚于发表日）时不臆造增量。"""
    from mpan.analysis import daily_read_diff
    from mpan.db import Article, ArticleStat, session
    s = session()
    try:
        pub = dt.date(2026, 6, 1)
        art = Article(account_id=account.id, msgid="tail", title="t", publish_date=pub)
        s.add(art)
        s.flush()
        for k in (3, 4, 5):
            s.add(ArticleStat(article_id=art.id, stat_date=pub + dt.timedelta(days=k),
                              read_user=500 + 100 * (k - 3), sources_json="{}"))
        s.commit()
        df, meta = daily_read_diff(s, account.id, pub - dt.timedelta(days=1), pub + dt.timedelta(days=10))
    finally:
        s.close()
    assert meta["d0_articles"] == 0
    assert pub + dt.timedelta(days=3) not in set(df["日期"]), "D3 快照不能当成当天增量"
    assert int(df["新增阅读人数"].sum()) == 200


def test_daily_total_equals_queue_total_when_window_covers_all(account):
    """守恒：区间覆盖所有快照时，自然日合计 + 被跳过的负修订 == 内容队列口径合计。

    负修订（平台把累计值改小）按口径只记录不扣减，所以差值必须恰好等于 negative_revision_sum。
    """
    from mpan.analysis import daily_read_diff, latest_stats
    from mpan.db import session
    end = PUB_START + dt.timedelta(days=59)
    run_sync(account, make_client(start=PUB_START, end=end, today=end), start=PUB_START, end=end)
    s = session()
    try:
        df, meta = daily_read_diff(s, account.id, PUB_START, end)
        rows = latest_stats(s, account.id, PUB_START, end)
    finally:
        s.close()
    queue_total = sum(st.read_user for _, st in rows)
    daily_total = int(df["新增阅读人数"].sum())
    assert queue_total > 0
    assert daily_total + meta["negative_revision_sum"] == queue_total, \
        f"自然日 {daily_total} + 负修订 {meta['negative_revision_sum']} != 队列 {queue_total}"
    assert meta["d0_articles"] == len(rows), "每篇的 D0 都应计入"


def test_daily_series_never_negative_and_publish_days_are_peaks(account):
    """发文日的自然日阅读应是区间内的高点（D0 是最大的一天）。"""
    from mpan.analysis import daily_read_diff
    from mpan.db import Article, session
    end = PUB_START + dt.timedelta(days=29)
    run_sync(account, make_client(start=PUB_START, end=end, today=end), start=PUB_START, end=end)
    s = session()
    try:
        df, _meta = daily_read_diff(s, account.id, PUB_START, end)
        pub_days = {a.publish_date for a in s.query(Article).filter_by(account_id=account.id).all()}
    finally:
        s.close()
    assert (df["新增阅读人数"] >= 0).all()
    on_pub = df[df["日期"].isin(pub_days)]["新增阅读人数"]
    off_pub = df[~df["日期"].isin(pub_days)]["新增阅读人数"]
    assert not on_pub.empty
    if not off_pub.empty:
        assert on_pub.mean() > off_pub.mean(), "发文日均值应高于非发文日"
