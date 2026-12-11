"""大屏数据聚合（v0.1.14）：把看板现成口径汇成一个只读 JSON 载荷。

全部复用榜单页/总览页已核实的口径函数，不自创新口径：
- KPI：累计阅读 / 近 1 天与近 7 天增量（growth_board 同款「最新快照 − N 天前快照」的
  全库合计版）/ 发文总数 / 近 30 天发文 / 完读率中位（近 30 天发文 · 阅读≥50）/ 数据截止。
- 趋势：analysis.daily_read_diff（自然日差分口径，负修订不计入新增）+ 每日发文数。
- 生命周期：analysis.lifecycle_curve（只用成熟文章，占 D30 终值比例的中位数）。
- 渠道构成：analysis.channel_summary（4 渠道大类）。
- TOP 轮播：总榜（board_records）/ 7 日增量榜（growth_board）/ 完读率榜（近 30 天、阅读≥50）。
- 滚动条：最新 10 篇发文。
- 无账号 / 无数据时返回 empty 载荷（kpi 仍有 6 卡结构、数值为 0），前端出友好空态。
"""
from __future__ import annotations

import datetime as dt
import statistics
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import and_, func
from sqlalchemy.orm import Session

from .analysis import (
    BIG_MAP,
    board_records,
    channel_summary,
    daily_read_diff,
    growth_board,
    latest_stats,
    lifecycle_curve,
)
from .constants import SCENES
from .db import Account, Article, ArticleStat, SyncRun

_ALL_TIME_START = dt.date(2000, 1, 1)
_FINISH_MIN_READS = 50          # 完读率榜门槛：阅读人数 ≥ 50（样本太小无意义）
_TREND_DAYS = 30


def _sum_reads_at(s: Session, account_id: int, target: dt.date) -> int:
    """全库「每篇最新快照 ≤ target」的阅读合计（增量口径的基点）。"""
    mx = (s.query(ArticleStat.article_id, func.max(ArticleStat.stat_date).label("maxd"))
          .join(Article, Article.id == ArticleStat.article_id)
          .filter(Article.account_id == account_id,
                  ArticleStat.stat_date <= target)
          .group_by(ArticleStat.article_id).subquery())
    total = (s.query(func.coalesce(func.sum(ArticleStat.read_user), 0))
             .join(mx, and_(ArticleStat.article_id == mx.c.article_id,
                            ArticleStat.stat_date == mx.c.maxd))).scalar()
    return int(total or 0)


def _latest_stat_date(s: Session, account_id: int) -> Optional[dt.date]:
    return s.query(func.max(ArticleStat.stat_date)).join(
        Article, Article.id == ArticleStat.article_id).filter(
        Article.account_id == account_id).scalar()


def _growth_totals(s: Session, account_id: int, latest: dt.date,
                   days: int) -> int:
    base = _sum_reads_at(s, account_id, latest - dt.timedelta(days=days))
    now = _sum_reads_at(s, account_id, latest)
    return max(0, now - base)


def resolve_account(s: Session, account_name: str = "") -> Optional[Account]:
    """大屏展示账号：settings.bigscreen.account_name 优先，否则第一个账号。"""
    if account_name:
        acc = s.query(Account).filter(Account.name == account_name).first()
        if acc is not None:
            return acc
    return s.query(Account).order_by(Account.id).first()


def _finish_board(rows: List[Tuple[Article, ArticleStat]], top_n: int = 10) -> List[Dict[str, Any]]:
    """完读率榜：近 30 天发文、阅读≥50，按完读率降序（口径在大屏为独立展示面，文档已写明）。"""
    today = dt.date.today()
    recs = []
    for art, st in rows:
        if st.read_user < _FINISH_MIN_READS:
            continue
        age = (today - art.publish_date).days
        if age > _TREND_DAYS:
            continue
        recs.append({"title": art.title, "value": round(st.read_finish_rate * 100, 1),
                     "date": art.publish_date, "category": art.category or "未分类",
                     "unit": "%"})
    recs.sort(key=lambda r: -r["value"])
    return recs[:top_n]


def _total_board(rows: List[Tuple[Article, ArticleStat]], top_n: int = 10) -> List[Dict[str, Any]]:
    out = []
    for r in board_records(rows, top_n=top_n):
        out.append({"title": r["title"], "value": r["read_user"],
                    "date": r["publish_date"], "category": r["category"], "unit": ""})
    return out


def _growth_board_items(s: Session, account_id: int, top_n: int = 10) -> List[Dict[str, Any]]:
    df = growth_board(s, account_id, days=7, top_n=top_n)
    if df.empty:
        return []
    out = []
    for _, row in df.iterrows():
        out.append({"title": str(row["标题"]), "value": int(row["增量"]),
                    "date": row["发布日期"], "category": "", "unit": ""})
    return out


def collect(s: Session, account: Account, *, display_name: str = "") -> Dict[str, Any]:
    """聚合大屏全部数据。只读；任何子块失败都降级为空块，不整页 500。

    display_name：看板横幅同口径的显示名（settings 别名优先），空则用内部名。
    """
    today = dt.date.today()
    rows_all = latest_stats(s, account.id, _ALL_TIME_START, today)
    latest = _latest_stat_date(s, account.id)
    as_of_d = latest or today          # 类型收窄：empty 分支不会用到聚合块
    acc = {"id": account.id, "name": display_name or account.name,
           "mock": bool(account.mock)}

    kpi: List[Dict[str, Any]] = []
    trend: List[Dict[str, Any]] = []
    lifecycle: List[Dict[str, Any]] = []
    channels: List[Dict[str, Any]] = []
    tops: List[Dict[str, Any]] = []
    ticker: List[Dict[str, Any]] = []
    empty = not rows_all

    if not empty:
        total_reads = sum(st.read_user for _, st in rows_all)
        posts_30 = sum(1 for a, _ in rows_all if (today - a.publish_date).days <= _TREND_DAYS)
        finish_vals = [st.read_finish_rate * 100 for art, st in rows_all
                       if st.read_user >= _FINISH_MIN_READS
                       and (today - art.publish_date).days <= _TREND_DAYS]
        finish_med = round(statistics.median(finish_vals), 1) if finish_vals else 0.0
        kpi = [
            {"key": "total", "label": "累计阅读", "value": total_reads, "unit": "人次"},
            {"key": "g1", "label": "近 1 天增量", "value": _growth_totals(s, account.id, as_of_d, 1),
             "unit": "人次"},
            {"key": "g7", "label": "近 7 天增量", "value": _growth_totals(s, account.id, as_of_d, 7),
             "unit": "人次"},
            {"key": "posts", "label": "发文总数", "value": len(rows_all), "unit": "篇"},
            {"key": "posts30", "label": "近 30 天发文", "value": posts_30, "unit": "篇"},
            {"key": "finish", "label": "完读率中位", "value": finish_med,
             "unit": "%", "subtitle": "近 30 天发文 · 阅读≥50"},
        ]

        t_start = as_of_d - dt.timedelta(days=_TREND_DAYS - 1)
        tdf, tmeta = daily_read_diff(s, account.id, t_start, as_of_d)
        reads_by_date = {}
        if not tdf.empty:
            for _, row in tdf.iterrows():
                reads_by_date[row["日期"]] = int(row["新增阅读人数"])
        posts_by_date: Dict[dt.date, int] = {}
        for pub, cnt in (s.query(Article.publish_date, func.count(Article.id))
                         .filter(Article.account_id == account.id,
                                 Article.publish_date >= t_start,
                                 Article.publish_date <= latest)
                         .group_by(Article.publish_date)):
            posts_by_date[pub] = int(cnt)
        day = t_start
        while day <= as_of_d:
            trend.append({"date": day.isoformat(), "reads": reads_by_date.get(day, 0),
                          "posts": posts_by_date.get(day, 0)})
            day += dt.timedelta(days=1)

        lcd = lifecycle_curve(s, account.id, lookback_days=45)
        if not lcd.empty:
            lifecycle = [{"day": int(r["发布后天数"]), "pct": float(r["占最终阅读%"])}
                         for _, r in lcd.iterrows()]

        cs = channel_summary(rows_all)
        channels = [{"name": str(r["渠道大类"]), "value": int(r["阅读人数"]),
                     "pct": float(r["占比%"])} for _, r in cs.iterrows()]

        tops = [
            {"kind": "total", "label": "阅读总榜",
             "items": _total_board(rows_all)},
            {"kind": "growth", "label": "7 日增量榜",
             "items": _growth_board_items(s, account.id)},
            {"kind": "finish", "label": "完读率榜",
             "items": _finish_board(rows_all)},
        ]

        for art in (s.query(Article)
                    .filter(Article.account_id == account.id)
                    .order_by(Article.publish_date.desc(), Article.id.desc())
                    .limit(10)):
            ticker.append({"title": art.title, "date": art.publish_date.isoformat(),
                           "category": art.category or ""})

    last_sync: Dict[str, Any] = {}
    run = (s.query(SyncRun).filter(SyncRun.account_id == account.id)
           .order_by(SyncRun.id.desc()).first())
    if run is not None:
        last_sync = {"status": run.status,
                     "started_at": run.started_at.isoformat(timespec="seconds") if run.started_at else "",
                     "finished_at": run.finished_at.isoformat(timespec="seconds") if run.finished_at else ""}

    return {
        "account": acc,
        "as_of": latest.isoformat() if latest else "",
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "empty": empty,
        "kpi": kpi,
        "trend": trend,
        "trend_meta": {"negative_revisions": int(tmeta.get("negative_revisions", 0))} if not empty else {},
        "lifecycle": lifecycle,
        "channels": channels,
        "scenes_note": "渠道大类映射：" + "；".join(f"{k}={'/'.join(v)}" for k, v in BIG_MAP.items())
                       + f"（来源 scene 共 {len(SCENES)} 类）",
        "tops": tops,
        "ticker": ticker,
        "last_sync": last_sync,
    }


def empty_payload(account: Optional[Account]) -> Dict[str, Any]:
    """无账号时的空载荷（结构完整，前端按 empty 出空态）。"""
    return {
        "account": {"id": 0, "name": "", "mock": False},
        "as_of": "",
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "empty": True,
        "kpi": [], "trend": [], "trend_meta": {}, "lifecycle": [],
        "channels": [], "scenes_note": "", "tops": [], "ticker": [],
        "last_sync": {},
    }
