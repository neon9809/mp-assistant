"""大屏数据聚合（v0.1.15）：把看板现成口径汇成一个只读 JSON 载荷。

信息架构分四层（大屏指标与信息架构定稿）：
- 状态（页头）：累计阅读 / 发文总数 / 数据延迟 / 同步状态；
- 判断（KPI 6 卡）：g1 / g7（含前 7 天对比与环比）/ r30（近 30 天发文阅读 + 篇均）/
  finish（完读率中位 + 样本数 n）/ fans（7 天净增 + 总粉）/ engage（分享+在看 7 天增量）；
- 分析（4 图）：渠道构成（本期 vs 上期 + 近 12 月趋势）/ 近 30 天增长趋势（阅读 + MA7 +
  发文 + 净增粉丝）/ 分类效能 / 生命周期（中位 + p25/p75 分位带）；
- 行动（5 榜 + 滚动条）：7 日增量 / 完读率 / 阅读总 / 涨幅 / 分享 + 最新发文 72h 增量。

所有时间窗口以 as_of（最新快照日）为锚点，不用当天日期，避免周末/延迟导致口径漂移。
聚合成本：latest 直接用 rows_all 求和；as_of−1 / −7 / −14 各一次全库 group by
（`_totals_at` 一次返回 7 项合计），把原来的 4 次扫描降为 3 次。
"""
from __future__ import annotations

import datetime as dt
import re
import statistics
import threading
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import and_, func
from sqlalchemy.orm import Session

from .analysis import (
    BIG_MAP,
    channel_summary,
    channel_trend,
    daily_read_diff,
    growth_board,
    keywords_for_period,
    latest_stats,
    lifecycle_bundle,
    monthly_top_keywords,
)
from .constants import BIG_COLORS
from .db import Account, Article, ArticleStat, DailyAccount, FollowersDaily, SyncRun

_ALL_TIME_START = dt.date(2000, 1, 1)
_FINISH_MIN_READS = 50          # 完读率榜门槛：阅读人数 ≥ 50（样本太小无意义）
_GAIN_MIN_BASE = 500            # 涨幅榜最小基数门槛：当前阅读 ≥ 500
_TREND_DAYS = 30
_URL_RE = re.compile(r"^https?://", re.I)

# 关键词聚合（jieba）按 (库, 账号, as_of, 数据版本) 做进程内缓存：数据日更，
# 同一 as_of 下无需每 300s 重复分词（复审 P2-9）。保留最近 8 份，避免常驻增长。
_KEYWORD_CACHE: Dict[Any, Tuple[List[str], List[str]]] = {}
_KEYWORD_CACHE_LOCK = threading.Lock()
_KEYWORD_CACHE_MAX = 8


def _safe_url(u: Any) -> str:
    s = str(u or "").strip()
    return s if _URL_RE.match(s) else ""


def _fmt_int(n: Any) -> str:
    try:
        return f"{int(n):,}"
    except (TypeError, ValueError):
        return "—"


def _num_or_none(v: Any) -> Optional[float]:
    """NaN/inf → None（避免 NaN 进入 JSON 变成非法响应）。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _totals_at(s: Session, account_id: int, target: dt.date) -> Dict[str, int]:
    """全库「每篇最新快照 ≤ target」的 7 项合计（增量口径基点，一次查询覆盖所有交互指标）。"""
    mx = (s.query(ArticleStat.article_id, func.max(ArticleStat.stat_date).label("maxd"))
          .join(Article, Article.id == ArticleStat.article_id)
          .filter(Article.account_id == account_id,
                  ArticleStat.stat_date <= target)
          .group_by(ArticleStat.article_id).subquery())
    row = (s.query(
        func.coalesce(func.sum(ArticleStat.read_user), 0),
        func.coalesce(func.sum(ArticleStat.share_user), 0),
        func.coalesce(func.sum(ArticleStat.like_user), 0),
        func.coalesce(func.sum(ArticleStat.zaikan_user), 0),
        func.coalesce(func.sum(ArticleStat.collection_user), 0),
        func.coalesce(func.sum(ArticleStat.comment_count), 0),
        func.coalesce(func.sum(ArticleStat.read_subscribe_user), 0),
    ).join(mx, and_(ArticleStat.article_id == mx.c.article_id,
                    ArticleStat.stat_date == mx.c.maxd)).one())
    keys = ("reads", "share", "like", "zaikan", "collection", "comment", "subscribe")
    return {k: int(v or 0) for k, v in zip(keys, row)}


def _latest_totals(rows: List[Tuple[Article, ArticleStat]]) -> Dict[str, int]:
    out = {k: 0 for k in ("reads", "share", "like", "zaikan", "collection",
                          "comment", "subscribe")}
    for _, st in rows:
        out["reads"] += int(st.read_user or 0)
        out["share"] += int(st.share_user or 0)
        out["like"] += int(st.like_user or 0)
        out["zaikan"] += int(st.zaikan_user or 0)
        out["collection"] += int(st.collection_user or 0)
        out["comment"] += int(st.comment_count or 0)
        out["subscribe"] += int(st.read_subscribe_user or 0)
    return out


def _latest_stat_date(s: Session, account_id: int) -> Optional[dt.date]:
    return s.query(func.max(ArticleStat.stat_date)).join(
        Article, Article.id == ArticleStat.article_id).filter(
        Article.account_id == account_id).scalar()


def resolve_account(s: Session, account_name: str = "") -> Optional[Account]:
    """大屏展示账号：settings.bigscreen.account_name 优先，否则第一个账号。"""
    if account_name:
        acc = s.query(Account).filter(Account.name == account_name).first()
        if acc is not None:
            return acc
    return s.query(Account).order_by(Account.id).first()


def _row_date(v: Any) -> str:
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()[:10]
    return str(v or "")


# ---------------------------------------------------------------- 榜单
def _finish_board(rows: List[Tuple[Article, ArticleStat]], top_n: int = 10) -> List[Dict[str, Any]]:
    """完读率榜：近 30 天发文、阅读≥50，按完读率降序；带阅读基数 base。"""
    recs = []
    for art, st in rows:
        if st.read_user < _FINISH_MIN_READS:
            continue
        recs.append({"title": art.title, "value": round(st.read_finish_rate * 100, 1),
                     "date": art.publish_date.isoformat(), "category": art.category or "未分类",
                     "unit": "%", "url": _safe_url(art.url), "base": int(st.read_user)})
    recs.sort(key=lambda r: -r["value"])
    return recs[:top_n]


def _total_board(rows: List[Tuple[Article, ArticleStat]], top_n: int = 10) -> List[Dict[str, Any]]:
    recs = []
    for art, st in rows:
        recs.append({"title": art.title, "value": int(st.read_user), "unit": "",
                     "date": art.publish_date.isoformat(), "category": art.category or "未分类",
                     "url": _safe_url(art.url)})
    recs.sort(key=lambda r: -r["value"])
    return recs[:top_n]


def _growth_board_items(df, top_n: int = 10, *, mode: str = "growth") -> List[Dict[str, Any]]:
    """由 growth_board 结果构造 7 日增量榜（mode=growth）或涨幅榜（mode=gain）。"""
    if df is None or df.empty:
        return []
    recs = []
    for _, row in df.iterrows():
        delta = int(row["增量"])
        base = int(row["当前阅读"])
        pct = _num_or_none(row.get("涨幅%"))
        recs.append({
            "title": str(row["标题"]),
            "value": delta if mode == "growth" else (round(pct, 1) if pct is not None else 0.0),
            "unit": "" if mode == "growth" else "%",
            "date": _row_date(row["发布日期"]),
            "category": "",
            "url": _safe_url(row.get("url")),
            "base": base if mode == "growth" else delta,
            "extra": pct if mode == "growth" else base,
        })
    if mode == "gain":
        recs = [r for r in recs if int(r.get("extra") or 0) >= _GAIN_MIN_BASE]
        recs.sort(key=lambda r: -r["value"])
    else:
        recs.sort(key=lambda r: -r["value"])
    return recs[:top_n]


def _share_board(rows: List[Tuple[Article, ArticleStat]], top_n: int = 10) -> List[Dict[str, Any]]:
    recs = []
    for art, st in rows:
        share = int(st.share_user or 0)
        reads = int(st.read_user or 0)
        recs.append({
            "title": art.title, "value": share, "unit": "",
            "date": art.publish_date.isoformat(), "category": art.category or "未分类",
            "url": _safe_url(art.url), "base": reads,
            "extra": round(share / reads * 100, 1) if reads else 0.0,
        })
    recs.sort(key=lambda r: -r["value"])
    return recs[:top_n]


# ---------------------------------------------------------------- 渠道 / 分类 / 关键词
def _channels_payload(rows: List[Tuple[Article, ArticleStat]]) -> List[Dict[str, Any]]:
    cs = channel_summary(rows)
    return [{"name": str(r["渠道大类"]), "value": int(r["阅读人数"]),
             "pct": float(r["占比%"])} for _, r in cs.iterrows()]


def _channels_trend_payload(rows: List[Tuple[Article, ArticleStat]], months: int = 12) -> List[Dict[str, Any]]:
    df = channel_trend(rows, freq="M")
    if df.empty:
        return []
    names = list(BIG_MAP.keys())
    out = []
    for month, row in df.tail(months).iterrows():
        vals = {n: int(row.get(n, 0) or 0) for n in names}
        total = sum(vals.values())
        out.append({
            "month": str(month),
            "items": [{"name": n, "value": vals[n],
                       "pct": round(vals[n] / total * 100, 1) if total else 0.0,
                       # 渠道固定语义色（constants.BIG_COLORS）：与上图「本期/上期」主题系列色区分，
                       # 不随主题 tokens 变（渠道色是跨主题恒定语义，文档已注明）
                       "color": BIG_COLORS.get(n)}
                      for n in names],
        })
    return out


def _category_payload(rows: List[Tuple[Article, ArticleStat]]) -> List[Dict[str, Any]]:
    groups: Dict[str, Dict[str, Any]] = {}
    for art, st in rows:
        name = art.category or "未分类"
        g = groups.setdefault(name, {"posts": 0, "reads": 0, "finish": []})
        g["posts"] += 1
        g["reads"] += int(st.read_user or 0)
        if st.read_user >= _FINISH_MIN_READS:
            g["finish"].append(st.read_finish_rate * 100)
    ordered = sorted(groups.items(), key=lambda kv: -kv[1]["reads"])
    items: List[Dict[str, Any]] = []
    for i, (name, g) in enumerate(ordered):
        if i >= 8:
            tail = ordered[8:]
            all_finish: List[float] = []
            for _, tg in tail:
                all_finish.extend(tg["finish"])
            # 真实分类名为「其他」且已进前 8 时，合并项换名避免重名（P2-11）
            merged_name = "其他" if all(n != "其他" for n, _ in ordered[:8]) \
                else f"其余 {len(tail)} 类"
            items.append({
                "name": merged_name,
                "posts": sum(tg["posts"] for _, tg in tail),
                "reads": sum(tg["reads"] for _, tg in tail),
                "finish_median": round(statistics.median(all_finish), 1)
                if len(all_finish) >= 3 else None,
                "n": len(all_finish),
            })
            break
        vals = g["finish"]
        items.append({"name": name, "posts": g["posts"], "reads": g["reads"],
                      "finish_median": round(statistics.median(vals), 1)
                      if len(vals) >= 3 else None,
                      "n": len(vals)})
    return items


def _keywords_payload(rows: List[Tuple[Article, ArticleStat]]) -> List[str]:
    if not rows:
        return []
    try:
        return [str(w) for w, _ in keywords_for_period(rows, top_k=5)]
    except Exception:
        return []


def _month_keywords(rows: List[Tuple[Article, ArticleStat]], as_of: dt.date) -> List[str]:
    if not rows:
        return []
    try:
        start = as_of.replace(day=1)
        df = monthly_top_keywords(rows, start, as_of, per_month=3)
        if df.empty:
            return []
        last = df.iloc[-1]
        return [str(last[f"关键词{i}"]) for i in (1, 2, 3) if str(last.get(f"关键词{i}", "")).strip()]
    except Exception:
        return []


def _keywords_cached(s: Session, account_id: int,
                     rows_all: List[Tuple[Article, ArticleStat]],
                     rows30: List[Tuple[Article, ArticleStat]],
                     as_of: dt.date) -> Tuple[List[str], List[str]]:
    """热词与本月热词共用缓存键：同一数据版本（as_of + 行数 + 最大 id）不重复跑 jieba。"""
    try:
        db_url = str(getattr(s.get_bind(), "url", ""))
    except Exception:
        db_url = ""
    max_id = max((a.id for a, _ in rows_all), default=0)
    key = (db_url, account_id, as_of.isoformat(), len(rows_all), max_id)
    with _KEYWORD_CACHE_LOCK:
        hit = _KEYWORD_CACHE.get(key)
        if hit is not None:
            return list(hit[0]), list(hit[1])
    kw = _keywords_payload(rows30)
    mkw = _month_keywords(rows_all, as_of)
    with _KEYWORD_CACHE_LOCK:
        _KEYWORD_CACHE[key] = (kw, mkw)
        if len(_KEYWORD_CACHE) > _KEYWORD_CACHE_MAX:
            for old in list(_KEYWORD_CACHE.keys())[:-_KEYWORD_CACHE_MAX]:
                _KEYWORD_CACHE.pop(old, None)
    return kw, mkw


# ---------------------------------------------------------------- 粉丝 / 次级指标
def _fans_payload(s: Session, account_id: int, as_of: dt.date) -> Dict[str, Any]:
    rows = (s.query(DailyAccount)
            .filter(DailyAccount.account_id == account_id)
            .order_by(DailyAccount.ref_date).all())
    if not rows:
        return {"has": False, "win_has": False, "net7": None, "total": None,
                "new7": None, "cancel7": None, "by_date": {}}
    win_start = as_of - dt.timedelta(days=6)
    win = [r for r in rows if win_start <= r.ref_date <= as_of]
    win_has = bool(win)
    new7 = sum(int(r.new_user or 0) for r in win) if win_has else None
    cancel7 = sum(int(r.cancel_user or 0) for r in win) if win_has else None
    net7 = (sum(int(r.new_user or 0) - int(r.cancel_user or 0) for r in win)
            if win_has else None)
    last = rows[-1]
    # 趋势图只需要近 30 天（+少量余量）；历史净增不进载荷，避免常驻增长（复审备注）
    keep_from = (as_of - dt.timedelta(days=35)).isoformat()
    return {
        "has": True,
        "win_has": win_has,
        "net7": net7,
        "total": int(last.cumulate_user or 0),
        "new7": new7,
        "cancel7": cancel7,
        "by_date": {r.ref_date.isoformat(): int(r.new_user or 0) - int(r.cancel_user or 0)
                    for r in rows if r.ref_date.isoformat() >= keep_from},
    }


def _fans_source_top3(s: Session, account_id: int, as_of: dt.date) -> str:
    start = as_of - dt.timedelta(days=6)
    rows = (s.query(FollowersDaily)
            .filter(FollowersDaily.account_id == account_id,
                    FollowersDaily.ref_date >= start,
                    FollowersDaily.ref_date <= as_of).all())
    if not rows:
        return ""
    agg: Dict[str, List[int]] = defaultdict(lambda: [0, 0])
    for r in rows:
        agg[r.source][0] += int(r.new_user or 0)
        agg[r.source][1] += int(r.cancel_user or 0)
    top = sorted(agg.items(), key=lambda kv: -kv[1][0])[:3]
    parts = []
    for src, (n, c) in top:
        txt = f"{src} +{n}"
        if c:
            txt += f"/−{c}"
        parts.append(txt)
    return " · ".join(parts)


# ---------------------------------------------------------------- 聚合入口
def collect(s: Session, account: Account, *, display_name: str = "") -> Dict[str, Any]:
    """聚合大屏全部数据。只读。

    关键词两处各自兜底为空；其余子块若抛异常，端点按统一错误契约返回 500，
    大屏端进入指数退避重试并保留上一帧画面（不再声称“任何子块失败都降级为空块”）。
    display_name：看板横幅同口径的显示名（settings 别名优先），空则用内部名。
    """
    today = dt.date.today()
    rows_all = latest_stats(s, account.id, _ALL_TIME_START, today)
    latest = _latest_stat_date(s, account.id)
    as_of_d = latest or today          # 类型收窄：empty 分支不会用到聚合块
    acc = {"id": account.id, "name": display_name or account.name,
           "mock": bool(account.mock)}

    kpi: List[Dict[str, Any]] = []
    secondary: List[Dict[str, Any]] = []
    trend: List[Dict[str, Any]] = []
    lifecycle: List[Dict[str, Any]] = []
    lifecycle_early: Dict[str, Any] = {}
    channels: List[Dict[str, Any]] = []
    channels_previous: List[Dict[str, Any]] = []
    channels_trend: List[Dict[str, Any]] = []
    categories: List[Dict[str, Any]] = []
    keywords: List[str] = []
    month_keywords: List[str] = []
    tops: List[Dict[str, Any]] = []
    ticker: List[Dict[str, Any]] = []
    trend_meta: Dict[str, Any] = {}
    empty = not rows_all
    total_posts = int(s.query(func.count(Article.id))
                      .filter(Article.account_id == account.id).scalar() or 0)
    total_reads = 0

    if not empty:
        now = _latest_totals(rows_all)
        total_reads = now["reads"]
        t1 = _totals_at(s, account.id, as_of_d - dt.timedelta(days=1))
        t7 = _totals_at(s, account.id, as_of_d - dt.timedelta(days=7))
        t14 = _totals_at(s, account.id, as_of_d - dt.timedelta(days=14))

        g1 = max(0, now["reads"] - t1["reads"])
        g7 = max(0, now["reads"] - t7["reads"])
        prev7 = max(0, t7["reads"] - t14["reads"])
        pct7 = round((g7 - prev7) / prev7 * 100, 1) if prev7 > 0 else None

        win30_start = as_of_d - dt.timedelta(days=_TREND_DAYS - 1)
        rows30 = [r for r in rows_all if win30_start <= r[0].publish_date <= as_of_d]
        win_prev_end = as_of_d - dt.timedelta(days=_TREND_DAYS)
        win_prev_start = win_prev_end - dt.timedelta(days=_TREND_DAYS - 1)
        rows_prev30 = [r for r in rows_all
                       if win_prev_start <= r[0].publish_date <= win_prev_end]
        r30_reads = sum(int(st.read_user or 0) for _, st in rows30)
        # 篇均分母与分子同源（窗口内有快照的文章数）：避免同步延迟时无快照文章稀释篇均（P2-2）
        posts30 = len(rows30)
        r30_avg = round(r30_reads / posts30) if posts30 else None

        finish_vals = [st.read_finish_rate * 100 for _, st in rows30
                       if st.read_user >= _FINISH_MIN_READS]
        finish_n = len(finish_vals)
        finish_med = round(statistics.median(finish_vals), 1) if finish_vals else None

        fans = _fans_payload(s, account.id, as_of_d)
        if fans["has"] and fans["win_has"]:
            fans_sub = (f"总粉 {_fmt_int(fans['total'])} · 新 {fans['new7']} / "
                        f"取关 {fans['cancel7']}")
        elif fans["has"]:
            fans_sub = f"总粉 {_fmt_int(fans['total'])} · 近 7 天无数据"
        else:
            fans_sub = "暂无粉丝数据"

        engage = max(0, (now["share"] + now["zaikan"]) - (t7["share"] + t7["zaikan"]))
        share_d = max(0, now["share"] - t7["share"])
        zaikan_d = max(0, now["zaikan"] - t7["zaikan"])
        like_d = max(0, now["like"] - t7["like"])
        coll_d = max(0, now["collection"] - t7["collection"])
        comm_d = max(0, now["comment"] - t7["comment"])
        sub_d = now["subscribe"] - t7["subscribe"]

        kpi = [
            {"key": "g1", "label": "近 1 天增量", "value": g1, "unit": "人次",
             "subtitle": "截至数据截止日 · 全号合计，含老文余温"},
            {"key": "g7", "label": "近 7 天增量", "value": g7, "unit": "人次",
             "subtitle": (f"前 7 天 {_fmt_int(prev7)} · 环比 "
                          + ("—" if pct7 is None else f"{pct7:+.1f}%")),
             "compare": {"prev": prev7, "pct": pct7}},
            {"key": "r30", "label": "近 30 天文章阅读", "value": r30_reads, "unit": "人次",
             "subtitle": (f"发文 {posts30} 篇（有快照） · 篇均 "
                          + ("—" if r30_avg is None else _fmt_int(r30_avg))),
             "posts": posts30, "avg": r30_avg},
            {"key": "finish", "label": "完读率中位",
             "value": finish_med if finish_med is not None else None, "unit": "%",
             "subtitle": f"近 30 天 · 阅读≥50 · n={finish_n} 篇", "n": finish_n},
            {"key": "fans", "label": "粉丝净增",
             "value": fans["net7"] if fans["has"] else None, "unit": "人",
             "subtitle": fans_sub},
            {"key": "engage", "label": "分享 + 在看", "value": engage, "unit": "人次",
             "subtitle": (f"近 7 天 · 分享 {_fmt_int(share_d)} · 在看 {_fmt_int(zaikan_d)}"
                          f" · 赞 {_fmt_int(like_d)} · 收藏 {_fmt_int(coll_d)}"
                          f" · 评论 {_fmt_int(comm_d)}")},
        ]

        # 次级指标条
        q_rows = [st for _, st in rows30 if st.read_user >= _FINISH_MIN_READS]
        q_reads = sum(int(st.read_user or 0) for st in q_rows)
        if q_rows and q_reads > 0:
            delivery = round(sum(st.read_delivery_rate * st.read_user for st in q_rows) / q_reads * 100, 1)
            act = round(sum(st.read_avg_activetime * st.read_user for st in q_rows) / q_reads, 2)
        else:
            delivery = None
            act = None
        top3 = _fans_source_top3(s, account.id, as_of_d)
        secondary = [
            {"key": "delivery", "label": "送达率", "value": delivery, "unit": "%",
             "n": len(q_rows)},
            {"key": "activetime", "label": "平均阅读时长", "value": act, "unit": "分钟",
             "n": len(q_rows)},
            {"key": "subscribe", "label": "阅读后关注（7 天）", "value": sub_d, "unit": "人"},
            {"key": "fans_source", "label": "增粉来源 TOP3", "value": top3 or "—", "unit": ""},
        ]

        # 近 30 天增长趋势：每日新增阅读 + 每日发文 + 每日净增粉丝
        t_start = as_of_d - dt.timedelta(days=_TREND_DAYS - 1)
        tdf, tmeta = daily_read_diff(s, account.id, t_start, as_of_d)
        trend_meta = {
            "negative_revisions": int(
                tmeta.get("negative_revisions_in_window",
                          tmeta.get("negative_revisions", 0)))}
        reads_by_date = {}
        if not tdf.empty:
            for _, row in tdf.iterrows():
                reads_by_date[row["日期"]] = int(row["新增阅读人数"])
        posts_by_date: Dict[dt.date, int] = {}
        for pub, cnt in (s.query(Article.publish_date, func.count(Article.id))
                         .filter(Article.account_id == account.id,
                                 Article.publish_date >= t_start,
                                 Article.publish_date <= as_of_d)
                         .group_by(Article.publish_date)):
            posts_by_date[pub] = int(cnt)
        fans_by_date = fans["by_date"]
        day = t_start
        while day <= as_of_d:
            trend.append({"date": day.isoformat(), "reads": reads_by_date.get(day, 0),
                          "posts": posts_by_date.get(day, 0),
                          "fans": fans_by_date.get(day.isoformat()) if fans["has"] else None})
            day += dt.timedelta(days=1)

        # 生命周期（成熟文章）：中位 + p25/p75 分位带 + 样本数；与未成熟早期曲线共用一次扫描
        lcd, el = lifecycle_bundle(s, account.id, lookback_days=45)
        if not lcd.empty:
            for _, r in lcd.iterrows():
                lifecycle.append({
                    "day": int(r["发布后天数"]), "pct": float(r["占最终阅读%"]),
                    "n": int(r["样本数"]),
                    "p25": _num_or_none(r["p25"]) or 0.0,
                    "p75": _num_or_none(r["p75"]) or 0.0,
                })
        lifecycle_early = {
            "n_immature": int(el.attrs.get("未成熟文章数", 0) or 0),
            "at_days": [{"day": int(r["发布后天数"]),
                         "reads_median": int(r["阅读中位数"]),
                         "n": int(r["样本数"])} for _, r in el.iterrows()],
        }

        # 渠道构成：本期（近 30 天）vs 上期 + 近 12 个月趋势
        channels = _channels_payload(rows30)
        channels_previous = _channels_payload(rows_prev30)
        channels_trend = _channels_trend_payload(rows_all, months=12)

        # 分类效能 + 热词（热词按 as_of/数据版本缓存，同一版本不重复跑 jieba）
        categories = _category_payload(rows30)
        keywords, month_keywords = _keywords_cached(s, account.id, rows_all, rows30, as_of_d)

        # 榜单：① 7 日增量 ② 完读率 ③ 阅读总榜 ④ 涨幅 ⑤ 分享
        gb_full = growth_board(s, account.id, days=7, top_n=10 ** 6)
        tops = [
            {"kind": "growth", "label": "7 日增量榜", "note": "",
             "items": _growth_board_items(gb_full, mode="growth")},
            {"kind": "finish", "label": "完读率榜", "note": "近 30 天 · 阅读≥50",
             "items": _finish_board(rows30)},
            {"kind": "total", "label": "阅读总榜", "note": "",
             "items": _total_board(rows_all)},
            {"kind": "gain", "label": "涨幅榜", "note": "当前阅读≥500",
             "items": _growth_board_items(gb_full, mode="gain")},
            {"kind": "share", "label": "分享榜", "note": "",
             "items": _share_board(rows_all)},
        ]

        # 底部滚动条：最新 10 篇 + 72h 增量
        arts = (s.query(Article)
                .filter(Article.account_id == account.id)
                .order_by(Article.publish_date.desc(), Article.id.desc())
                .limit(10).all())
        ids = [a.id for a in arts]
        pts_by_art: Dict[int, List[Tuple[dt.date, int]]] = defaultdict(list)
        if ids:
            for aid, sd, ru in (s.query(ArticleStat.article_id, ArticleStat.stat_date,
                                        ArticleStat.read_user)
                                .filter(ArticleStat.article_id.in_(ids))
                                .order_by(ArticleStat.article_id, ArticleStat.stat_date)):
                pts_by_art[aid].append((sd, int(ru or 0)))
        for art in arts:
            pts = pts_by_art.get(art.id, [])
            delta = None
            if pts:
                target = min(art.publish_date + dt.timedelta(days=3), as_of_d)
                end = None
                for sd, ru in pts:
                    if sd <= target:
                        end = (sd, ru)
                if end is not None:
                    delta = max(0, end[1] - pts[0][1])
            age_days = (as_of_d - art.publish_date).days
            window = "72h" if age_days >= 3 else f"截至 {max(0, age_days) * 24}h"
            ticker.append({
                "title": art.title, "date": art.publish_date.isoformat(),
                "category": art.category or "", "url": _safe_url(art.url),
                "delta_72h": delta, "window": window,
            })

    last_sync: Dict[str, Any] = {}
    run = (s.query(SyncRun).filter(SyncRun.account_id == account.id)
           .order_by(SyncRun.id.desc()).first())
    if run is not None:
        last_sync = {"status": run.status,
                     "started_at": run.started_at.isoformat(timespec="seconds") if run.started_at else "",
                     "finished_at": run.finished_at.isoformat(timespec="seconds") if run.finished_at else ""}
    status = {
        "total_reads": total_reads,
        "total_posts": total_posts,
        "delay_days": max(0, (today - as_of_d).days) if latest else 0,
        "sync_status": last_sync.get("status", ""),
        "sync_at": last_sync.get("finished_at") or last_sync.get("started_at") or "",
    }

    return {
        "account": acc,
        "as_of": latest.isoformat() if latest else "",
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "empty": empty,
        "status": status,
        "kpi": kpi,
        "secondary": secondary,
        "trend": trend,
        "trend_meta": trend_meta,
        "lifecycle": lifecycle,
        "lifecycle_early": lifecycle_early,
        "channels": channels,
        "channels_previous": channels_previous,
        "channels_trend": channels_trend,
        "categories": categories,
        "keywords": keywords,
        "month_keywords": month_keywords,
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
        "status": {"total_reads": 0, "total_posts": 0, "delay_days": 0,
                   "sync_status": "", "sync_at": ""},
        "kpi": [], "secondary": [], "trend": [], "trend_meta": {},
        "lifecycle": [], "lifecycle_early": {},
        "channels": [], "channels_previous": [], "channels_trend": [],
        "categories": [], "keywords": [], "month_keywords": [],
        "tops": [], "ticker": [], "last_sync": {},
    }
