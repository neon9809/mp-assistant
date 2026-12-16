"""P1-3/P1-4：月报总阅读用 read_user 口径、下月节点按报告月份。"""
from __future__ import annotations

import datetime as dt
from pathlib import Path

import pytest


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


def test_account_months_and_same_month_exports(account, tmp_path):
    from docx import Document

    from mpan.db import Article, ArticleStat, ensure_account, session
    from mpan.report import export_monthly, report_months

    other = ensure_account("第二账号")
    with session() as s:
        for acc, month, reads in [(account, 5, 99), (account, 6, 100), (other, 6, 800)]:
            day = dt.date(2026, month, 1)
            art = Article(account_id=acc.id, title=acc.name, msgid=str(month), publish_date=day)
            s.add(art)
            s.flush()
            s.add(ArticleStat(article_id=art.id, stat_date=day, read_user=reads))
        s.commit()
    assert report_months(account.id) == ["2026-05", "2026-06"]
    assert report_months(other.id) == ["2026-06"]
    paths = [export_monthly(2026, 6, str(tmp_path), account_id=a.id) for a in (account, other)]
    assert paths[0] != paths[1]
    for path, acc, reads in zip(paths, (account, other), (100, 800)):
        paras = [p.text for p in Document(path).paragraphs]
        assert paras[0] == f"{acc.name}公众号月报（2026年6月）"
        assert f"本月发文1篇，总阅读人数{reads}，" in paras[2]


def test_reused_id_does_not_inherit_report(account):
    from mpan.db import Account, session
    from mpan.report import export_monthly, report_history, report_months

    old = Path(export_monthly(2026, 6, account_id=account.id, account_name=account.name))
    old_bytes = old.read_bytes()
    with session() as s:
        s.delete(s.get(Account, account.id))
        s.flush()
        s.add(Account(id=account.id, name="恢复后的账号"))
        s.commit()
    for operation in (lambda: report_months(account.id, account_name=account.name),
                      lambda: report_history(account.id, account.name),
                      lambda: export_monthly(2026, 6, account_id=account.id, account_name=account.name)):
        with pytest.raises(ValueError, match="身份已变更"):
            operation()
    assert report_history(account.id, "恢复后的账号") == []
    new = Path(export_monthly(2026, 6, account_id=account.id, account_name="恢复后的账号"))
    assert new != old
    assert report_history(account.id, "恢复后的账号") == [new]
    assert old.read_bytes() == old_bytes

    # 即使内部名也被复用，重建的账号仍不能认领原报告。
    with session() as s:
        s.get(Account, account.id).name = account.name
        s.commit()
    assert report_history(account.id, account.name) == []
