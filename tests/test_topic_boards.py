"""v0.5.6 专题榜单：创建/重名拦截、成员增删去重、删除级联、成员列表。"""
from __future__ import annotations

import pytest
from conftest import account as account_fixture  # noqa: F401


@pytest.fixture()
def board(account):
    from mpan.db import create_topic_board
    return create_topic_board("开学季专题", account.id)


def _mk_articles(account, n: int = 3):
    import datetime as dt

    from conftest import PUB_START

    from mpan.db import Article, session
    s = session()
    arts = []
    for i in range(n):
        a = Article(account_id=account.id, msgid=f"tb{i:04d}", title=f"专题文章{i}",
                    publish_date=PUB_START + dt.timedelta(days=i))
        s.add(a)
        arts.append(a)
    s.commit()
    for a in arts:
        s.refresh(a)
    s.close()
    return arts


def test_create_and_duplicate(account, board):
    from mpan.db import create_topic_board, ensure_account
    assert board.name == "开学季专题"
    with pytest.raises(ValueError, match="已存在"):
        create_topic_board("开学季专题", account.id)
    # 不同账号允许同名
    other = ensure_account("另一个号", mock=True)
    b2 = create_topic_board("开学季专题", other.id)
    assert b2.id != board.id


def test_add_remove_and_dedupe(account, board):
    from mpan.db import add_topic_items, remove_topic_items, topic_board_article_ids
    arts = _mk_articles(account)
    ids = [a.id for a in arts]
    assert add_topic_items(board.id, ids) == len(ids)
    assert add_topic_items(board.id, ids[:2]) == 0  # 重复加入跳过
    got = topic_board_article_ids(board.id)
    assert sorted(got) == sorted(ids)
    assert remove_topic_items(board.id, ids[:1]) == 1
    assert len(topic_board_article_ids(board.id)) == len(ids) - 1


def test_list_boards_counts(account, board):
    from mpan.db import add_topic_items, list_topic_boards, topic_board_article_ids
    arts = _mk_articles(account, 2)
    add_topic_items(board.id, [a.id for a in arts])
    boards = list_topic_boards(account.id)
    assert boards and boards[0][1] == "开学季专题" and boards[0][2] == 2
    assert topic_board_article_ids(board.id) == [a.id for a in arts][::-1]  # 按发表日倒序


def test_member_account_boundary(account, board):
    from mpan.db import (
        TopicBoardItem,
        add_topic_items,
        ensure_account,
        list_topic_boards,
        session,
        topic_board_article_ids,
        topic_board_members,
    )
    own = _mk_articles(account, 1)[0]
    other = _mk_articles(ensure_account("其他号"), 1)[0]
    assert add_topic_items(board.id, [own.id, own.id, other.id, 99999]) == 1
    # 模拟旧库中已存在的错误关系，成员选择和计数应一致。
    with session() as s:
        s.add(TopicBoardItem(board_id=board.id, article_id=other.id))
        s.commit()
    assert topic_board_article_ids(board.id) == [own.id]
    assert topic_board_members(board.id) == [(own.id, own.title, own.publish_date)]
    assert list_topic_boards(account.id) == [(board.id, board.name, 1)]


def test_delete_cascades_items(account, board):
    from mpan.db import add_topic_items, delete_topic_board, list_topic_boards, topic_board_article_ids
    arts = _mk_articles(account)
    add_topic_items(board.id, [a.id for a in arts])
    n = delete_topic_board(board.id)
    assert n == len(arts)
    assert list_topic_boards(account.id) == []
    assert topic_board_article_ids(board.id) == []
