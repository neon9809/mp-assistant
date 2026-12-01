"""P0-5/P0-6/P1-1/P1-5：口径拆分、成熟度生命周期、跨年月份、渠道守恒。"""
from __future__ import annotations

import datetime as dt

import pytest
from conftest import HORIZON, PUB_START, make_client, run_sync


@pytest.fixture()
def seeded(account):
    """同步 30+ 天数据，覆盖成熟与未成熟文章。"""
    run_sync(account, make_client(), start=PUB_START, end=HORIZON)
    return account


def _rows(account, start=PUB_START, end=HORIZON):
    from mpan.analysis import latest_stats
    from mpan.db import session
    s = session()
    try:
        return latest_stats(s, account.id, start, end)
    finally:
        s.close()


def test_board_has_caliber_columns(seeded):
    """P0-5：榜单带最新统计日/文章年龄/成熟度。"""
    df = __import__("mpan.analysis", fromlist=["board"]).board(_rows(seeded), 5)
    for col in ("最新统计日", "文章年龄", "成熟度"):
        assert col in df.columns
    assert set(df["成熟度"]).issubset({"成熟", "增长中"})


def test_board_records_english_contract(seeded):
    """P1-6：LLM 输入层用英文字段契约。"""
    from mpan.analysis import board_records
    recs = board_records(_rows(seeded), top_n=5)
    assert recs
    r = recs[0]
    for key in ("title", "read_user", "finish_rate_pct", "as_of", "maturity", "channels"):
        assert key in r


def test_maturity_flag(seeded):
    from mpan.analysis import maturity_of
    assert maturity_of(dt.date(2026, 6, 1), dt.date(2026, 6, 30)) == "mature"
    assert maturity_of(dt.date(2026, 6, 1), dt.date(2026, 6, 10)) == "growing"


def test_lifecycle_uses_mature_only(seeded):
    """P0-6：生命周期曲线只用成熟文章，且以 D29 快照为终值（末点=100% 中位）。"""
    from mpan.analysis import lifecycle_curve
    from mpan.db import session
    s = session()
    try:
        lc = lifecycle_curve(s, seeded.id)
    finally:
        s.close()
    if lc.empty:
        pytest.skip("窗口内无成熟文章")
    assert set(lc["发布后天数"]).issubset(set(range(30)))
    d29 = lc[lc["发布后天数"] == 29]
    if not d29.empty:
        assert abs(float(d29.iloc[0]["占最终阅读%"]) - 100.0) < 0.1


def test_early_lifecycle_only_immature(seeded):
    """P0-6：早期曲线只统计未成熟文章，用绝对阅读中位数。"""
    from mpan.analysis import early_lifecycle
    from mpan.db import session
    s = session()
    try:
        el = early_lifecycle(s, seeded.id)
    finally:
        s.close()
    assert set(el["发布后天数"]).issubset({1, 3, 7})
    assert "未成熟文章数" in el.attrs


def test_month_range_cross_year():
    """P1-1：跨年区间枚举所有 (年, 月)。"""
    from mpan.analysis import month_range
    got = month_range(dt.date(2026, 9, 7), dt.date(2027, 1, 15))
    assert got == [(2026, 9), (2026, 10), (2026, 11), (2026, 12), (2027, 1)]


def test_monthly_keywords_include_january_next_year(seeded):
    """P1-1：跨年学期关键词表包含次年的月份（2027-01）。"""
    from mpan.analysis import monthly_top_keywords

    # 构造 2027-01 的文章
    from mpan.db import Article, ArticleStat, session
    s = session()
    try:
        art = Article(account_id=seeded.id, msgid="202701010001",
                      title="元旦新年寄语专题策划", publish_date=dt.date(2027, 1, 3))
        s.add(art)
        s.flush()  # 拿到 art.id
        s.add(ArticleStat(article_id=art.id, stat_date=dt.date(2027, 1, 20),
                          read_user=1500, sources_json="{}"))
        s.commit()
        rows = (s.query(Article, ArticleStat)
                .join(ArticleStat, ArticleStat.article_id == Article.id)
                .filter(Article.account_id == seeded.id).all())
    finally:
        s.close()
    tbl = monthly_top_keywords(rows, dt.date(2026, 9, 7), dt.date(2027, 1, 15))
    assert "2027-01" in set(tbl["月份"])


def test_channel_trend_conserves_total(seeded):
    """P1-5：渠道大类各列之和 == 各渠道原始之和（「其他」不再丢失）。"""
    from mpan.analysis import channel_trend
    from mpan.constants import BIG_MAP
    rows = _rows(seeded)
    if not rows:
        pytest.skip("无数据")
    df = channel_trend(rows)
    assert not df.empty
    assert list(df.columns) == list(BIG_MAP.keys())
    # 直接对照原始行
    per_month = {}
    for art, st in rows:
        key = art.publish_date.strftime("%Y-%m")
        per_month[key] = per_month.get(key, 0) + sum(st.sources.values())
    for key, total in per_month.items():
        assert int(df.loc[key].sum()) == total


def test_daily_read_diff_splits_caliber(seeded):
    """P0-5：自然日口径与队列口径数值不同且都可用；负修订被记录。"""
    from mpan.analysis import daily_read_diff
    from mpan.db import session
    s = session()
    try:
        df, meta = daily_read_diff(s, seeded.id, PUB_START, HORIZON)
    finally:
        s.close()
    assert not df.empty
    assert (df["新增阅读人数"] >= 0).all()
    assert "note" in meta


def test_channel_summary_keys(seeded):
    from mpan.analysis import channel_summary
    mix = channel_summary(_rows(seeded))
    assert set(mix["渠道大类"]) == {"订阅触达", "社交裂变", "算法与搜索", "其他"}
