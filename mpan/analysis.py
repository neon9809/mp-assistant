"""分析层：口径拆分（P0-5/6）+ 榜单 / 渠道 / 关键词 / 生命周期。

两种口径严格分开（P0-5）：
- 内容队列口径：期内「发表」的文章 × 每篇最新一条累计快照；带 as_of、文章年龄、成熟度。
- 自然日口径：每篇文章累计快照按 stat_date 差分汇总「某日发生了多少阅读」；负数修订保留记录。
生命周期（P0-6）：最终占比只用走完 30 天窗口的成熟文章；未成熟文章单独给 D1/D3/D7 曲线。

v0.5.1（审计 P0-5）：自然日口径把每篇文章 D0 快照（发表当天的累计值就是当天发生量）计入发表日；
此前首条快照因无前值被跳过，发文日阅读全部丢失。
"""
from __future__ import annotations

import calendar
import datetime as dt
from collections import Counter
from typing import Dict, List, Optional, Tuple

import pandas as pd
from sqlalchemy import and_, func
from sqlalchemy.orm import Session

from .constants import (
    BIG_MAP,
    CALIBER_D30_NOTE,
    CALIBER_DAILY_NOTE,
    DEFAULT_SEMESTERS,
    SCENES,
    STAT_WINDOW_DAYS,
)
from .db import Article, ArticleStat, TopicBoard, TopicBoardItem
from .nlp import aggregate_keywords, keyword_input

# 渠道大类映射见 mpan/constants.py（P2-4 收敛）


# ---------------------------------------------------------------- 基础查询
def latest_stats_query(s: Session, account_id: int, start: dt.date, end: dt.date,
                       *, board_id: Optional[int] = None):
    """先限定发表队列，再取各篇最新快照；调用方可按需裁剪投影。"""
    cohort = (s.query(ArticleStat.article_id, func.max(ArticleStat.stat_date).label("maxd"))
          .join(Article, Article.id == ArticleStat.article_id)
          .filter(Article.account_id == account_id,
                  Article.publish_date >= start, Article.publish_date <= end))
    if board_id is not None:
        cohort = (cohort.join(TopicBoardItem, TopicBoardItem.article_id == Article.id)
                  .join(TopicBoard, TopicBoard.id == TopicBoardItem.board_id)
                  .filter(TopicBoard.id == board_id, TopicBoard.account_id == account_id))
    mx = cohort.group_by(ArticleStat.article_id).subquery()
    return (s.query(Article, ArticleStat)
            .join(ArticleStat, ArticleStat.article_id == Article.id)
            .join(mx, and_(mx.c.article_id == ArticleStat.article_id,
                           mx.c.maxd == ArticleStat.stat_date)))


def latest_stats(s: Session, account_id: int, start: dt.date, end: dt.date) -> List[Tuple[Article, ArticleStat]]:
    """内容队列口径：期内发表的文章 × 每篇最新一条累计快照。"""
    return latest_stats_query(s, account_id, start, end).all()


def maturity_of(publish_date: dt.date, as_of: dt.date) -> str:
    """成熟度：mature=30 天窗口走完（可当终值）；growing=窗口内（数值会继续涨）。"""
    return "mature" if (as_of - publish_date).days >= STAT_WINDOW_DAYS - 1 else "growing"


def period_bounds_month(year: int, month: int) -> Tuple[dt.date, dt.date]:
    last = calendar.monthrange(year, month)[1]
    return dt.date(year, month, 1), dt.date(year, month, last)


def period_bounds_year(year: int) -> Tuple[dt.date, dt.date]:
    return dt.date(year, 1, 1), dt.date(year, 12, 31)


def month_range(d0: dt.date, d1: dt.date) -> List[Tuple[int, int]]:
    """闭区间内的所有 (year, month)（P1-1：跨年学期不再只算起始年份）。"""
    out, y, m = [], d0.year, d0.month
    while (y, m) <= (d1.year, d1.month):
        out.append((y, m))
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def semester_list(conf_periods=None) -> List[Tuple[str, dt.date, dt.date]]:
    """兼容三种输入：None（用默认）、config 原始 dict、已解析的元组列表。"""
    if not conf_periods:
        return DEFAULT_SEMESTERS
    if isinstance(conf_periods, dict):
        parsed = []
        for name, span in conf_periods.items():
            try:
                parsed.append((name, dt.date.fromisoformat(span[0]), dt.date.fromisoformat(span[1])))
            except Exception:
                continue
        parsed.sort(key=lambda x: x[1])
        return parsed or DEFAULT_SEMESTERS
    return conf_periods


# ---------------------------------------------------------------- 内容队列口径（榜单）
def board_records(rows: List[Tuple[Article, ArticleStat]], top_n: int = 10,
                  scene: Optional[str] = None) -> List[Dict]:
    """P1-6：跨层统一英文字段的记录（LLM 输入用）；中文列只在展示层生成。"""
    recs = []
    for art, st in rows:
        recs.append({
            "msgid": art.msgid,
            "title": art.title,
            "publish_date": art.publish_date,
            "category": art.category or "未分类",
            "read_user": st.read_user,
            "share_user": st.share_user,
            "finish_rate_pct": round(st.read_finish_rate * 100, 1),
            "as_of": st.stat_date,                      # 该篇最新快照日
            "article_age_days": (st.stat_date - art.publish_date).days,
            "maturity": maturity_of(art.publish_date, st.stat_date),
            "channels": {sc: st.sources.get(sc, 0) for sc in SCENES},
        })
    if scene is None:
        recs.sort(key=lambda r: -r["read_user"])
    else:
        recs.sort(key=lambda r: -r["channels"].get(scene, 0))
    return recs[:top_n]


def board(rows: List[Tuple[Article, ArticleStat]], top_n: int = 10,
          scene: Optional[str] = None) -> pd.DataFrame:
    """总榜（中文展示列；scene=None 总榜，否则按该渠道阅读人数排序）。"""
    recs = board_records(rows, top_n=10 ** 6)
    data = []
    for r in recs:
        rec = {"标题": r["title"], "发布日期": r["publish_date"], "分类": r["category"],
               "总阅读人数": r["read_user"], "完读率": r["finish_rate_pct"],
               "分享人数": r["share_user"], "最新统计日": r["as_of"],
               "文章年龄": r["article_age_days"], "成熟度": "成熟" if r["maturity"] == "mature" else "增长中"}
        for sc in SCENES:
            rec[sc] = r["channels"].get(sc, 0)
        data.append(rec)
    df = pd.DataFrame(data)
    if df.empty:
        return df
    key = "总阅读人数" if scene is None else scene
    return df.sort_values(key, ascending=False).head(top_n).reset_index(drop=True)


def channel_summary(rows: List[Tuple[Article, ArticleStat]]) -> pd.DataFrame:
    """渠道大类汇总（期内所有文章最新快照的阅读人数构成）。"""
    sums = {big: 0 for big in BIG_MAP}
    scene_sums = {sc: 0 for sc in SCENES}
    for _, st in rows:
        for sc, v in st.sources.items():
            scene_sums[sc] = scene_sums.get(sc, 0) + v
    for big, scenes in BIG_MAP.items():
        sums[big] = sum(scene_sums.get(sc, 0) for sc in scenes)
    total = sum(sums.values()) or 1
    return pd.DataFrame([{"渠道大类": k, "阅读人数": v, "占比%": round(v / total * 100, 1)}
                         for k, v in sums.items()])


def channel_trend(rows: List[Tuple[Article, ArticleStat]], freq: str = "M") -> pd.DataFrame:
    """按月渠道构成（P1-5：直接构建新 DataFrame，「其他」不再被误删；列守恒由测试保障）。"""
    per: Dict[str, Dict[str, int]] = {}
    for art, st in rows:
        key = art.publish_date.strftime("%Y-%m")
        rec = per.setdefault(key, {sc: 0 for sc in SCENES})
        for sc, v in st.sources.items():
            rec[sc] = rec.get(sc, 0) + v
    if not per:
        return pd.DataFrame()
    index = sorted(per.keys())
    out = pd.DataFrame(index=index)
    for big, scenes in BIG_MAP.items():
        out[big] = [sum(per[k].get(sc, 0) for sc in scenes) for k in index]
    return out.sort_index()


# ---------------------------------------------------------------- 自然日口径（P0-5）
def daily_read_diff(s: Session, account_id: int, start: dt.date, end: dt.date,
                    ) -> Tuple[pd.DataFrame, Dict]:
    """自然日口径：每篇文章累计快照按 stat_date 差分，汇总每日新增阅读人数。

    返回 (df[日期, 新增阅读人数, 负修订条数], meta)。负数（平台修订）保留在
    负修订条数里并给出合计，不静默丢弃，也不计入新增合计（避免合计为负）。

    v0.5.1（P0-5）：首条快照若就是发表日（D0），其累计值即发表当天发生的阅读，计入当日；
    若首条快照晚于发表日（只加载了窗口尾部），无法得知此前增量，保持不计。
    """
    rows = (s.query(ArticleStat.article_id, ArticleStat.stat_date, ArticleStat.read_user,
                    Article.publish_date)
            .join(Article, Article.id == ArticleStat.article_id)
            .filter(Article.account_id == account_id,
                    ArticleStat.stat_date >= start - dt.timedelta(days=STAT_WINDOW_DAYS),
                    ArticleStat.stat_date <= end)
            .order_by(ArticleStat.article_id, ArticleStat.stat_date).all())
    daily: Dict[dt.date, int] = {}
    neg_count = neg_in_window = neg_sum = d0_count = 0
    prev = {}
    for aid, sd, ru, pub in rows:
        p = prev.get(aid)
        prev[aid] = (sd, int(ru))
        if p is None:
            if sd == pub and int(ru) > 0:
                daily[sd] = daily.get(sd, 0) + int(ru)
                d0_count += 1
            continue
        p_sd, p_ru = p
        if sd <= p_sd:
            continue  # 重复/乱序快照跳过
        delta = int(ru) - p_ru
        if delta < 0:
            neg_count += 1
            if start <= sd <= end:
                neg_in_window += 1
            neg_sum += delta
            continue
        daily[sd] = daily.get(sd, 0) + delta
    series = [{"日期": d, "新增阅读人数": v} for d, v in sorted(daily.items())
              if start <= d <= end]
    df = pd.DataFrame(series)
    meta = {"negative_revisions": neg_count, "negative_revision_sum": neg_sum,
            "negative_revisions_in_window": neg_in_window,
            "d0_articles": d0_count, "note": CALIBER_DAILY_NOTE}
    return df, meta


# ---------------------------------------------------------------- 关键词
def keywords_for_period(rows: List[Tuple[Article, ArticleStat]], top_k: int = 20,
                        only_top: int = 0) -> List[Tuple[str, float]]:
    arts = rows
    if only_top:
        arts = sorted(rows, key=lambda r: r[1].read_user, reverse=True)[:only_top]
    docs = (keyword_input(a.title, a.digest, a.body_text) for a, _ in arts)
    return aggregate_keywords(docs, top_k)


def monthly_top_keywords(rows: List[Tuple[Article, ArticleStat]], start: dt.date,
                         end: dt.date, mode: str = "all", per_month: int = 3) -> pd.DataFrame:
    """每月前三个高频关键词；mode='top' 只取当月阅读 Top10 文章。

    P1-1：按实际日期区间逐月分组（含年份），跨年学期不再漏掉次年的月份。
    """
    out = []
    for y, m in month_range(start, end):
        m0, m1 = period_bounds_month(y, m)
        month_rows = [r for r in rows if m0 <= r[0].publish_date <= m1]
        if not month_rows:
            continue
        use = month_rows
        if mode == "top":
            use = sorted(month_rows, key=lambda r: r[1].read_user, reverse=True)[:10]
        docs = (keyword_input(a.title, a.digest, a.body_text) for a, _ in use)
        kws = aggregate_keywords(docs, top_k=per_month)
        top_art = max(month_rows, key=lambda r: r[1].read_user)
        out.append({"月份": f"{y}-{m:02d}", "发文数": len(month_rows),
                    **{f"关键词{i + 1}": (kws[i][0] if i < len(kws) else "") for i in range(per_month)},
                    "当月最热": top_art[0].title[:24]})
    return pd.DataFrame(out)


# ---------------------------------------------------------------- 特征画像
def feature_profile(rows: List[Tuple[Article, ArticleStat]]) -> Dict:
    if not rows:
        return {}
    n = len(rows)
    cats = Counter(a.category or "未分类" for a, _ in rows)
    kw = keywords_for_period(rows, top_k=10)
    avg_finish = sum(st.read_finish_rate for _, st in rows) / n
    return {
        "文章数": n,
        "平均标题长度": round(sum(len(a.title) for a, _ in rows) / n, 1),
        "数字标题占比%": round(sum(1 for a, _ in rows if any(ch.isdigit() for ch in a.title)) / n * 100, 1),
        "平均完读率%": round(avg_finish * 100, 1),
        "成熟文章数": sum(1 for a, st in rows if maturity_of(a.publish_date, st.stat_date) == "mature"),
        "分类分布": dict(cats.most_common()),
        "高频词": [w for w, _ in kw],
    }


def describe_rows(rows: List[Tuple[Article, ArticleStat]], label: str,
                  llm_summarize=None) -> str:
    """榜单特征总结：LLM 可用则生成（英文契约字段，P1-6），否则规则拼接。"""
    if not rows:
        return f"{label}：暂无数据。"
    recs = board_records(rows, top_n=10)
    feats = feature_profile(rows)
    if llm_summarize:
        try:
            text = llm_summarize(label, recs, feats)
            if text:
                return text
        except Exception:
            pass
    cats = "、".join(f"{k}({v}篇)" for k, v in list(feats["分类分布"].items())[:3])
    mix = channel_summary(rows)
    top_mix = mix.sort_values("阅读人数", ascending=False).head(2)
    mix_txt = "、".join(f"{r['渠道大类']}{r['占比%']}%" for _, r in top_mix.iterrows())
    return (f"{label}：共 {feats['文章数']} 篇进入统计（成熟 {feats['成熟文章数']} 篇），"
            f"平均标题长度 {feats['平均标题长度']} 字，含数字标题 {feats['数字标题占比%']}%，"
            f"平均完读率 {feats['平均完读率%']}%。"
            f"内容类型以 {cats} 为主；阅读来源主要是 {mix_txt}；高频词：{'、'.join(feats['高频词'][:8])}。"
            f"（{CALIBER_D30_NOTE}）")


# ---------------------------------------------------------------- CLI 演示
def demo(year: int = 2026) -> None:
    from . import llm as mpan_llm
    from .config import load_config
    from .db import ensure_account, session

    conf = load_config()
    mpan_llm.configure(conf["llm"])
    name = conf["accounts"][0]["name"]
    acc = ensure_account(name)
    s = session()
    try:
        start, end = period_bounds_year(year)
        rows = latest_stats(s, acc.id, start, end)
        print(f"== {year} 年度总览（{len(rows)} 篇）==")
        print(channel_summary(rows).to_string(index=False))
        print("\n== 年度阅读总榜 Top10 ==")
        print(board(rows, 10).to_string(index=False))
        for scene in ("公众号消息", "推荐", "朋友圈"):
            print(f"\n== 「{scene}」渠道 Top10 ==")
            print(board(rows, 10, scene=scene).to_string(index=False))
        print("\n== 年度关键词 Top20（全部文章）==")
        print("、".join(w for w, _ in keywords_for_period(rows, 20)))
        print("\n== 高阅读文章（Top20）关键词 Top10 ==")
        print("、".join(w for w, _ in keywords_for_period(rows, 10, only_top=20)))
        print("\n== 每月前三高频关键词（阅读 Top10 口径）==")
        print(monthly_top_keywords(rows, start, end, mode="top").to_string(index=False))
        print("\n== 榜单特征（LLM 未配置时为规则总结）==")
        print(describe_rows(rows, f"{year} 年度总榜",
                            mpan_llm.board_summary if conf["llm"].get("enabled") else None))
    finally:
        s.close()


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="榜单与关键词分析")
    ap.add_argument("--year", type=int, default=dt.date.today().year)
    a = ap.parse_args()
    demo(a.year)


# ---------------------------------------------------------------- 增量 / 生命周期
def growth_board(s: Session, account_id: int, days: int = 1, top_n: int = 10,
                 only_article_ids: Optional[List[int]] = None) -> pd.DataFrame:
    """过去 N 天阅读增量榜：同一篇文章「最新快照 - N 天前快照」。

    官方逐篇数据只保留发表后 30 天，故只有窗口内文章有增量意义。
    only_article_ids：限定文章范围（专题榜单用）。
    """
    latest = (s.query(func.max(ArticleStat.stat_date))
              .join(Article, Article.id == ArticleStat.article_id)
              .filter(Article.account_id == account_id).scalar())
    if latest is None:
        return pd.DataFrame()
    since = latest - dt.timedelta(days=days + 35)
    query = (s.query(ArticleStat.article_id, ArticleStat.stat_date, ArticleStat.read_user,
                    Article.title, Article.publish_date, Article.url)
            .join(Article, Article.id == ArticleStat.article_id)
            .filter(Article.account_id == account_id, ArticleStat.stat_date >= since))
    if only_article_ids is not None:
        query = query.filter(ArticleStat.article_id.in_(only_article_ids))
    rows = query.order_by(ArticleStat.article_id, ArticleStat.stat_date).all()
    series = {}
    for aid, sd, ru, title, pub, url in rows:
        series.setdefault(aid, {"title": title, "pub": pub, "url": url or "", "pts": []})["pts"].append((sd, int(ru)))
    target = latest - dt.timedelta(days=days)
    out = []
    for _aid, d in series.items():
        pts = d["pts"]
        last_sd, last_ru = pts[-1]
        if last_sd < latest - dt.timedelta(days=1):
            continue  # 该文 30 天窗口已结束，不再有当日增量
        base = [p for p in pts if p[0] <= target]
        if not base:
            continue
        base_ru = base[-1][1]
        delta = last_ru - base_ru
        if delta <= 0:
            continue
        out.append({"标题": d["title"], "发布日期": d["pub"], "url": d["url"],
                    "当前阅读": last_ru,
                    "增量": delta, "涨幅%": round(delta / base_ru * 100, 1) if base_ru else None,
                    "距发布天数": (last_sd - d["pub"]).days, "统计日": last_sd})
    df = pd.DataFrame(out)
    if df.empty:
        return df
    return df.sort_values("增量", ascending=False).head(top_n).reset_index(drop=True)


def lifecycle_bundle(s: Session, account_id: int, lookback_days: int = 45,
                     at_days: Tuple[int, ...] = (1, 3, 7),
                     only_article_ids: Optional[List[int]] = None,
                     ) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """一次 `_series_by_article` 扫描同时产出成熟曲线与未成熟早期曲线（大屏同屏用）。

    - 成熟曲线（P0-6）：D29 为终值，占终值比例的中位 + p25/p75 分位 + 样本数；
    - 早期曲线（P0-6）：未成熟文章 D1/D3/D7 的绝对阅读中位数，attrs 带未成熟文章数。
    两图共用同一批逐篇序列，避免同一次聚合里重复全量扫描（复审 P2-9）。
    """
    latest = _latest_stat_date(s, account_id)
    if latest is None:
        return pd.DataFrame(), pd.DataFrame()
    cutoff = latest - dt.timedelta(days=lookback_days)
    recs = []
    early_out: Dict[int, List[int]] = {d: [] for d in at_days}
    n_immature = 0
    for art, series in _series_by_article(s, account_id, cutoff, only_article_ids):
        day_n = {day: r for day, r in (((sd - art.publish_date).days, ru) for sd, ru in series)
                 if 0 <= day < STAT_WINDOW_DAYS}
        if not day_n:
            continue
        final = day_n.get(STAT_WINDOW_DAYS - 1)
        if final is not None and final > 0 and len(day_n) >= 3:
            for day, r in day_n.items():
                recs.append({"day": day, "pct": min(1.0, r / final) * 100})
        if maturity_of(art.publish_date,
                       art.publish_date + dt.timedelta(days=max(day_n))) != "mature":
            n_immature += 1
            for d in at_days:
                if d in day_n:
                    early_out[d].append(day_n[d])

    lc = pd.DataFrame(recs)
    if not lc.empty:
        g = lc.groupby("day")["pct"].agg(
            median="median", count="count",
            p25=lambda x: x.quantile(0.25), p75=lambda x: x.quantile(0.75)
        ).reset_index()
        g = g.rename(columns={"day": "发布后天数", "median": "占最终阅读%", "count": "样本数"})
        g["p25"] = g["p25"].round(1)
        g["p75"] = g["p75"].round(1)
        g["占最终阅读%"] = g["占最终阅读%"].round(1)
        lc = g

    rows = []
    for d in at_days:
        vals = sorted(early_out[d])
        if vals:
            med = vals[len(vals) // 2] if len(vals) % 2 else (vals[len(vals) // 2 - 1] + vals[len(vals) // 2]) / 2
        else:
            med = 0
        rows.append({"发布后天数": d, "阅读中位数": int(med), "样本数": len(vals)})
    early = pd.DataFrame(rows)
    early.attrs["未成熟文章数"] = n_immature
    early.attrs["note"] = "未成熟文章的早期曲线，数值会继续增长，不代表最终阅读。"
    return lc, early


def lifecycle_curve(s: Session, account_id: int, lookback_days: int = 45,
                    only_article_ids: Optional[List[int]] = None) -> pd.DataFrame:
    """P0-6：D30 生命周期只用「完整走完 30 天窗口」的成熟文章。

    最终阅读 = 该文 D29（发布后第 29 天）快照，不再把当前最大值当终值。
    """
    return lifecycle_bundle(s, account_id, lookback_days, only_article_ids=only_article_ids)[0]


def early_lifecycle(s: Session, account_id: int, lookback_days: int = 45,
                    at_days: Tuple[int, ...] = (1, 3, 7),
                    only_article_ids: Optional[List[int]] = None) -> pd.DataFrame:
    """P0-6：未成熟文章单独展示 D1/D3/D7 的绝对阅读中位数（不称最终值）。"""
    return lifecycle_bundle(s, account_id, lookback_days, at_days=at_days,
                            only_article_ids=only_article_ids)[1]


def _latest_stat_date(s: Session, account_id: int) -> Optional[dt.date]:
    return (s.query(func.max(ArticleStat.stat_date))
            .join(Article, Article.id == ArticleStat.article_id)
            .filter(Article.account_id == account_id).scalar())


def _series_by_article(s: Session, account_id: int, since: dt.date,
                       only_article_ids: Optional[List[int]] = None):
    """近 N 天发布文章的逐篇 (article, [(stat_date, read_user), ...]) 序列。"""
    q = (s.query(ArticleStat.article_id, ArticleStat.stat_date, ArticleStat.read_user,
                 Article.publish_date, Article.title)
         .join(Article, Article.id == ArticleStat.article_id)
         .filter(Article.account_id == account_id,
                 Article.publish_date >= since))
    if only_article_ids is not None:
        q = q.filter(ArticleStat.article_id.in_(only_article_ids))
    rows = q.order_by(ArticleStat.article_id, ArticleStat.stat_date).all()
    series: Dict[int, List] = {}
    for aid, sd, ru, pub, title in rows:
        series.setdefault(aid, {"pub": pub, "title": title, "pts": []})["pts"].append((sd, int(ru)))
    for aid, d in series.items():
        art = Article(id=aid, publish_date=d["pub"], title=d["title"])
        yield art, d["pts"]
