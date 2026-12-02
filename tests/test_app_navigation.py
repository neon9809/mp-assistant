"""跨页回归：同一 AppTest 会话内操作真实控件，不重建页面状态。"""
import datetime as dt
import os
from pathlib import Path

import pytest
from conftest import PROJECT_ROOT
from streamlit.testing.v1 import AppTest

from mpan.db import Article, ArticleStat, add_topic_items, create_topic_board, ensure_account, session


def _start():
    at = AppTest.from_file(str(PROJECT_ROOT / "app" / "app.py"), default_timeout=60)
    at.session_state["__trust_raw__"] = "{}"  # AppTest 不执行浏览器令牌组件。
    return _run(at)


def _run(control):
    at = control.run()
    assert not at.exception, [exc.message for exc in at.exception]
    return at


def _page(at, name):
    assert [h.value for h in at.header] == [name]


def _nav(at, name):
    if not hasattr(at, "segmented_control"):
        pytest.skip("此版本 AppTest 不支持驱动 segmented_control")
    _run(at.segmented_control(key="main_nav").set_value(name))
    _page(at, name)


def _label(controls, label):
    match, = [c for c in controls if c.label == label]
    return match


def _period(at, expected):
    labels = {c.label for c in at.selectbox}
    assert labels & {"统计口径", "年份", "月份", "学期"} == expected


def _article(account, title, month=1, *, stats=True):
    day = dt.date(2024, month, 1)
    with session() as s:
        article = Article(account_id=account.id, msgid=title, title=title, publish_date=day)
        s.add(article)
        s.flush()
        aid = article.id
        if stats:
            s.add(ArticleStat(article_id=aid, stat_date=day, read_user=100))
        s.commit()
    return aid


@pytest.mark.parametrize(("origin", "entry", "task"), [
    ("榜单", "管理", None),
    ("专题榜单", "管理专题榜单", "专题榜单"),
    ("系统状态", "管理同步任务", "数据起点与同步"),
])
def test_management_returns_to_origin(account, origin, entry, task, unlock_admin):
    at = _start()
    _nav(at, origin)
    _run(_label(at.button, entry).click())
    unlock_admin(at)
    _page(at, "管理工作区")
    assert not at.segmented_control
    if task:
        assert at.radio(key="admin_task").value == task
    _run(at.button(key="back_to_analysis").click())
    _page(at, origin)
    assert at.segmented_control(key="main_nav").value == origin


def test_first_setup_without_accounts():
    (Path(os.environ["MPAN_ROOT"]) / "config.toml").write_text("accounts = []\n", encoding="utf-8")
    at = _start()
    _page(at, "连接第一个公众号")
    assert not at.selectbox and not at.metric
    _run(_label(at.button, "开始配置").click())
    _page(at, "管理工作区")
    assert any("admin-passwd" in c.value for c in at.code)
    assert not at.text_input
    _run(at.button(key="back_to_analysis").click())
    _page(at, "连接第一个公众号")


def test_period_follows_page_and_rank_view(account):
    _article(account, "一月文章")
    _article(account, "二月文章", 2)
    at = _start()
    _page(at, "总览")
    _period(at, {"统计口径", "年份"})
    _nav(at, "榜单")
    _run(_label(at.selectbox, "统计口径").select("月度"))
    for month, title in [("2024-01", "一月文章"), ("2024-02", "二月文章")]:
        _run(_label(at.selectbox, "月份").select(month))
        assert at.dataframe[0].value["标题"].tolist() == [title]
    _run(at.segmented_control(key="rank_view_榜单").set_value("增量榜"))
    _period(at, set())
    _run(at.segmented_control(key="growth_win").set_value("近 7 天"))
    assert any("近 7 天阅读增量" in c.value for c in at.caption)
    _run(at.segmented_control(key="rank_view_榜单").set_value("朋友圈"))
    assert "统计口径" in [c.label for c in at.selectbox]
    _nav(at, "关键词")
    _run(_label(at.selectbox, "统计口径").select("学期"))
    _period(at, {"统计口径", "学期"})
    for page in ["选题助手", "专题榜单", "系统状态"]:
        _nav(at, page)
        _period(at, set())


@pytest.mark.parametrize(("board_name", "member", "message"), [
    (None, False, "还没有专题榜单"),
    ("空榜", False, "该榜单还没有成员文章"),
    ("待同步", True, "成员文章暂无统计"),
])
def test_topic_empty_states(account, board_name, member, message):
    _article(account, "不属于专题的文章")
    if board_name:
        board = create_topic_board(board_name, account.id)
        if member:
            add_topic_items(board.id, [_article(account, "无快照成员", stats=False)])
    at = _start()
    _nav(at, "专题榜单")
    assert any(message in info.value for info in at.info)
    assert not at.dataframe
    assert _label(at.button, "管理专题榜单")


def test_switch_account_scopes_board_and_articles(account):
    other = ensure_account("第二个号", mock=True)
    for owner in [account, other]:
        board = create_topic_board(owner.name + "专题", owner.id)
        add_topic_items(board.id, [_article(owner, owner.name + "文章")])
    at = _start()
    _nav(at, "专题榜单")
    for owner in [account, other, account]:
        _run(at.selectbox(key="current_account").select((owner.id, owner.name, owner.mock)))
        _page(at, "专题榜单")
        picker = at.selectbox(key="topic_pick")
        assert picker.options == [owner.name + "专题"]
        assert picker.value == owner.name + "专题"
        assert at.dataframe[0].value["标题"].tolist() == [owner.name + "文章"]
