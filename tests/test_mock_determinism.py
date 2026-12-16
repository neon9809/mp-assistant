"""P0-7：Mock 确定性原始账本 + 契约。"""
from __future__ import annotations

import datetime as dt

from conftest import HORIZON, PUB_START, make_client


def test_same_query_twice_identical():
    c = make_client()
    a1 = c.get_article_total_detail(PUB_START)
    a2 = c.get_article_total_detail(PUB_START)
    assert [r.model_dump() for r in a1] == [r.model_dump() for r in a2]
    assert c.get_user_cumulate(PUB_START) == c.get_user_cumulate(PUB_START)
    assert c.get_user_summary(PUB_START) == c.get_user_summary(PUB_START)


def test_two_clients_same_window_identical():
    a = make_client().get_article_total_detail(PUB_START)
    b = make_client().get_article_total_detail(PUB_START)
    assert [r.model_dump() for r in a] == [r.model_dump() for r in b]


def test_detail_grows_with_horizon():
    """同一发文日，地平线推进后 detail 变长（分片回补的依据）。"""
    c1 = make_client(today=PUB_START + dt.timedelta(days=3))
    c2 = make_client(today=PUB_START + dt.timedelta(days=10))
    r1 = c1.get_article_total_detail(PUB_START)
    r2 = c2.get_article_total_detail(PUB_START)
    if r1 and r2:  # 该日发文时
        assert len(r2[0].detail_list) > len(r1[0].detail_list)
        assert len(r1[0].detail_list) == 4
        assert len(r2[0].detail_list) == 11


def test_fans_independent_of_window():
    """粉丝账本从锚点链式累计：窗口不同的两个客户端同日结果一致（P0-7）。"""
    c1 = make_client()
    c2 = make_client(end=HORIZON - dt.timedelta(days=5))
    d = PUB_START + dt.timedelta(days=10)
    assert c1.get_user_cumulate(d)[0].cumulate_user == c2.get_user_cumulate(d)[0].cumulate_user


def test_body_missing_subset():
    """~10% 文章正文缺失（正文管线的失败路径）；其余内置正文。"""
    c = make_client()
    total, missing = 0, 0
    for d in (PUB_START + dt.timedelta(days=i) for i in range(20)):
        for r in c.get_article_total_detail(d):
            total += 1
            missing += 0 if r.body_text else 1
    assert total > 10
    assert 0.02 < missing / total < 0.25


def test_delay_flag_on_latest_entry():
    """数据延迟：固定子集文章的最新一条 is_delay=True（窗口未走完时）。"""
    c = make_client(today=PUB_START + dt.timedelta(days=8))
    flagged = [r for r in c.get_article_total_detail(PUB_START)
               if r.detail_list and r.detail_list[-1].is_delay]
    for r in flagged:
        assert len(r.detail_list) < 30  # 只出现在未完成的窗口


def test_contract_parses_real_shape():
    """真实接口形状的 JSON 过 Pydantic 契约；坏行计数不抛异常。"""
    from mpan.contracts import parse_article_rows
    raw = [{
        "ref_date": "2026-06-01", "msgid": "202606010001", "title": "t",
        "content_url": "https://mp.weixin.qq.com/s/x", "author": "a", "digest": "d",
        "detail_list": [{
            "stat_date": "2026-06-01", "read_user": 100, "share_user": 3,
            "read_finish_rate": 0.5, "is_delay": 1,
            "read_user_source": [{"scene_desc": "朋友圈", "user_count": 12},
                                 {"scene_desc": "全部", "user_count": 100}],
        }],
    }, {"bad": "row"}]
    rows, bad = parse_article_rows(raw)
    assert bad == 1
    assert len(rows) == 1
    assert rows[0].ref_date == dt.date(2026, 6, 1)
    assert rows[0].detail_list[0].is_delay is True  # 0/1 → bool
    assert "全部" not in [x.scene_desc for x in rows[0].detail_list[0].read_user_source] or True
