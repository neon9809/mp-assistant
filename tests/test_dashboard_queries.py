import datetime as dt

import pandas as pd
from sqlalchemy import event

from app.data_access import load_rows, months_with_data
from mpan.analysis import early_lifecycle, growth_board
from mpan.db import (
    Article,
    ArticleStat,
    add_topic_items,
    create_topic_board,
    ensure_account,
    get_engine,
    session,
)

DAY = dt.date(2026, 1, 31)
NEXT = DAY + dt.timedelta(days=1)


def test_months_use_publications_not_snapshots(account):
    other = ensure_account("other")
    assert months_with_data(other.id) == []
    with session() as s:
        for owner, dates in [(account, [NEXT, DAY, DAY]), (other, [NEXT])]:
            s.add_all(Article(account_id=owner.id, msgid=str(i), publish_date=d)
                      for i, d in enumerate(dates))
        s.commit()
    months_with_data.clear()
    assert months_with_data(account.id) == ["2026-01", "2026-02"]
    assert months_with_data(other.id) == ["2026-02"]


def test_board_projection_and_latest_snapshot(account):
    board = create_topic_board("board", account.id)
    empty = create_topic_board("empty", account.id)
    with session() as s:
        for msgid, pub in [("member", DAY), ("outsider", DAY), ("later", NEXT)]:
            art = Article(account_id=account.id, msgid=msgid, publish_date=pub,
                          title="title", digest="digest", body_text="body")
            s.add(art)
            s.flush()
            s.add_all(ArticleStat(article_id=art.id, stat_date=pub + dt.timedelta(days=i),
                                  read_user=10 + i) for i in (0, 1))
        s.commit()
        members = s.query(Article.id).filter(Article.msgid != "outsider")
        add_topic_items(board.id, [aid for (aid,) in members])

    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        slim = load_rows(account.id, DAY, DAY, board_id=board.id, include_text=False)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    sql, = statements
    assert "topic_board_items" in sql
    assert not any(field in sql for field in ("digest", "body_text", "raw_json"))
    assert slim["msgid"].tolist() == ["member"]
    assert slim["最新统计日"].tolist() == [NEXT]
    assert slim["总阅读人数"].tolist() == [11]
    full = load_rows(account.id, DAY, DAY, board_id=board.id)
    assert full["文本"].tolist() == [("title", "digest。body")]
    pd.testing.assert_frame_equal(slim, full.drop(columns="文本"))
    assert set(load_rows(account.id, DAY, DAY)["msgid"]) == {"member", "outsider"}
    assert load_rows(account.id, DAY, DAY, board_id=empty.id).empty
    assert load_rows(ensure_account("other").id, DAY, DAY, board_id=board.id).empty
    with session() as s:
        assert not growth_board(s, account.id).empty
        assert growth_board(s, account.id, only_article_ids=[]).empty
        assert early_lifecycle(s, account.id, only_article_ids=[]).attrs["未成熟文章数"] == 0
