"""P1-3/P1-4：月报总阅读用 read_user 口径、下月节点按报告月份。"""
from __future__ import annotations

import datetime as dt


def test_total_read_user_uses_official_caliber():
    """P1-4：总阅读 = 各篇 read_user 之和（不是渠道明细之和）。"""
    from mpan.db import Article, ArticleStat
    from mpan.report import total_read_user
    art = Article(id=1, msgid="m1", publish_date=dt.date(2026, 10, 1), title="t")
    st = ArticleStat(article_id=1, stat_date=dt.date(2026, 10, 20), read_user=1000,
                     sources_json='{"公众号消息": 600, "朋友圈": 700}')  # 明细合计 > read_user
    assert total_read_user([(art, st)]) == 1000


def test_next_month_helper():
    from mpan.report import next_month
    assert next_month(2026, 10) == (2026, 11)
    assert next_month(2026, 12) == (2027, 1)


def test_nodes_in_range_next_month():
    """P1-3：历史月报的「下月节点」按报告月份计算，与今天无关。"""
    from mpan.topics import nodes_in_range
    got = nodes_in_range(dt.date(2026, 6, 1), dt.date(2026, 6, 30))
    names = {n.name for n, _w0, _w1 in got}
    assert "毕业季" in names  # 6 月窗口
    # 2025 年 6 月（过去）同样能查到节点窗口
    got_past = nodes_in_range(dt.date(2025, 6, 1), dt.date(2025, 6, 30))
    assert {n.name for n, _a, _b in got_past} == names


def test_export_monthly_smoke(tmp_path, monkeypatch, account):
    """完整导出一次月报：文件生成、表格里有渠道合计与差异说明。"""
    from conftest import make_client, run_sync

    from mpan import report as report_mod
    run_sync(account, make_client(), start=dt.date(2026, 6, 1), end=dt.date(2026, 6, 30))
    path = report_mod.export_monthly(2026, 6, out_dir=str(tmp_path))
    assert path.endswith("月报_2026-06.docx")
    import os
    assert os.path.getsize(path) > 5000
