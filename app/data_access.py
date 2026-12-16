"""看板数据访问（从 app.py 拆出，P2-3）。

口径（P0-5）：load_rows 每行带「最新统计日 as_of、文章年龄、成熟度」；
关键词（P1-8）传 (标题, 摘要+正文) 结构化文档，标题通道真实生效；
粉丝趋势（P1-2）按所选区间查询。
"""
from __future__ import annotations

import datetime as dt
from typing import List

import pandas as pd
import streamlit as st
from sqlalchemy import func
from sqlalchemy.orm import load_only

from mpan.analysis import latest_stats_query, maturity_of, month_range, period_bounds_month
from mpan.constants import BIG_MAP, CALIBER_QUEUE_NOTE, SCENES
from mpan.db import Account, Article, ArticleStat, ContentNode, DailyAccount, session
from mpan.nlp import aggregate_keywords, extract_keywords, keyword_input
from mpan.topics import node_history


@st.cache_data(ttl=120)
def months_with_data(account_id: int | None = None) -> list:
    """账号有发文的月份（YYYY-MM，升序）；无参兼容旧版全账号下拉。"""
    s = session()
    try:
        month = func.strftime("%Y-%m", Article.publish_date)
        query = s.query(month)
        if account_id is not None:
            query = query.filter(Article.account_id == account_id)
        return [m for (m,) in query.distinct().order_by(month) if m]
    finally:
        s.close()


@st.cache_data(ttl=30)
def topic_boards(account_id: int) -> list:
    """[(id, 名称, 成员数)]——专题榜单下拉与创建页共用。"""
    from mpan.db import list_topic_boards
    return list_topic_boards(account_id)


@st.cache_data(ttl=30)
def topic_board_ids(board_id: int) -> tuple:
    """榜单成员的 (article_id 列表, msgid 列表)，按发表日倒序。"""
    from mpan.db import Article, TopicBoardItem, session
    s = session()
    try:
        rows = (s.query(TopicBoardItem.article_id, Article.msgid)
                .join(Article, Article.id == TopicBoardItem.article_id)
                .filter(TopicBoardItem.board_id == board_id)
                .order_by(Article.publish_date.desc()).all())
    finally:
        s.close()
    return [r[0] for r in rows], [r[1] for r in rows]


@st.cache_data(ttl=120)
def accounts() -> list:
    s = session()
    try:
        return [(a.id, a.name, a.mock) for a in s.query(Account).all()]
    finally:
        s.close()


@st.cache_data(ttl=60)
def load_rows(account_id: int, start: dt.date, end: dt.date, *,
              include_text: bool = True, board_id: int | None = None) -> pd.DataFrame:
    """内容队列口径：期内发表 × 每篇最新快照；带 as_of / 文章年龄 / 成熟度。"""
    s = session()
    try:
        fields = [Article.msgid, Article.title, Article.publish_date, Article.category]
        if include_text:
            fields.extend((Article.digest, Article.body_text))
        rows = latest_stats_query(s, account_id, start, end, board_id=board_id).options(
            load_only(*fields, raiseload=True),
            load_only(ArticleStat.read_user, ArticleStat.share_user, ArticleStat.read_finish_rate,
                      ArticleStat.stat_date, ArticleStat.sources_json, raiseload=True))
        recs = []
        for art, stt in rows:
            sources = stt.sources
            rec = {
                "msgid": art.msgid,
                "标题": art.title, "发布日期": art.publish_date,
                "分类": art.category or "未分类", "总阅读人数": stt.read_user,
                "分享人数": stt.share_user,
                "完读率%": round(stt.read_finish_rate * 100, 1),
                "最新统计日": stt.stat_date,
                "文章年龄": (stt.stat_date - art.publish_date).days,
                "成熟度": "成熟" if maturity_of(art.publish_date, stt.stat_date) == "mature" else "增长中",
                **{sc: sources.get(sc, 0) for sc in SCENES},
            }
            if include_text:
                rec["文本"] = keyword_input(art.title, art.digest, art.body_text)
            recs.append(rec)
        return pd.DataFrame(recs)
    finally:
        s.close()


@st.cache_data(ttl=60)
def follower_trend(account_id: int, start: dt.date, end: dt.date) -> pd.DataFrame:
    """P1-2：粉丝趋势按所选区间查询（不再永远全量）。"""
    s = session()
    try:
        rows = (s.query(DailyAccount)
                .filter(DailyAccount.account_id == account_id,
                        DailyAccount.ref_date >= start, DailyAccount.ref_date <= end)
                .order_by(DailyAccount.ref_date).all())
        if not rows:
            return pd.DataFrame()
        return pd.DataFrame({"日期": [r.ref_date for r in rows],
                             "累计粉丝": [r.cumulate_user for r in rows]}).set_index("日期")
    finally:
        s.close()


@st.cache_data(ttl=300, show_spinner=False)
def node_history_cached(node_name: str, account_id: int) -> dict:
    s = session()
    try:
        node = s.query(ContentNode).filter_by(name=node_name).first()
    finally:
        s.close()
    if node is None:
        return {"n": 0, "median_read": 0, "avg_read": 0, "titles": [], "keywords": []}
    return node_history(node, account_id)


def kw_from_df(df: pd.DataFrame, only_top: int, excl=(), top_k: int = 60, limit: int = 20):
    """聚合深池（60 词）后滤除排除词，返回前 limit 个。"""
    use = df.sort_values("总阅读人数", ascending=False).head(only_top) if only_top else df
    kws = aggregate_keywords(use["文本"].tolist(), top_k=top_k)
    return [(w, wt) for w, wt in kws if w not in excl][:limit]


def monthly_kw_table(df: pd.DataFrame, bounds, excl=()) -> pd.DataFrame:
    """P1-1：按实际日期区间逐月分组（含年份），跨年学期不再漏掉次年的月份。"""
    d0, d1 = bounds
    out = []
    for y, m in month_range(d0, d1):
        m_start, m_end = period_bounds_month(y, m)
        month_df = df[(df["发布日期"] >= m_start) & (df["发布日期"] <= m_end)]
        if month_df.empty:
            continue
        top10 = month_df.sort_values("总阅读人数", ascending=False).head(10)
        kws = [(w, wt) for w, wt in aggregate_keywords(top10["文本"].tolist(), top_k=30)
               if w not in excl][:3]
        out.append({"月份": f"{y}-{m:02d}", "发文数": len(month_df),
                    **{f"关键词{i + 1}": (kws[i][0] if i < len(kws) else "") for i in range(3)},
                    "当月最热": month_df.sort_values("总阅读人数", ascending=False).iloc[0]["标题"][:24]})
    return pd.DataFrame(out)


def per_article_keywords(df: pd.DataFrame, excl=()) -> List[dict]:
    """阅读 Top10 文章各自的 top3 关键词。"""
    top10 = df.sort_values("总阅读人数", ascending=False).head(10)
    rows = []
    for _, r in top10.iterrows():
        ek = [(w, _wt) for w, _wt in extract_keywords(r["文本"], top_k=12) if w not in excl][:3]
        rows.append({"标题": r["标题"], "总阅读人数": int(r["总阅读人数"]),
                     "前三关键词": "、".join(w for w, _ in ek)})
    return rows


def big_class_sums(df: pd.DataFrame) -> pd.Series:
    return pd.Series({big: int(df[[c for c in scenes if c in df.columns]].sum().sum())
                      for big, scenes in BIG_MAP.items()})


def caliber_note() -> str:
    return CALIBER_QUEUE_NOTE
