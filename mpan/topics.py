"""选题助手：高校内容节点日历 + 历史同期表现 + 选题建议（LLM 可用则增强）。

python -m mpan.topics advise --days 45

v0.5（P1-3）：节点种子在 ensure_nodes() 里幂等入库（初始化/迁移负责写入，
月报、看板、CLI 都先 ensure 再查询）；新增 nodes_in_range()：任意日期区间
（如「报告月份的下一个月」）的节点窗口，不再只能从今天往后看。
"""
from __future__ import annotations

import argparse
import datetime as dt
from typing import List, Optional, Tuple

from .config import load_config
from .db import Article, ArticleStat, ContentNode, ensure_account, init_db, session
from .llm import topic_suggestion
from .nlp import aggregate_keywords, keyword_input

# 高校年度内容节点（month/day 起始，span_days 窗口长度；每年循环）
NODE_SEED = [
    ("寒假与春节", 1, 15, 25, "假期安排/年味/返乡见闻"),
    ("春季开学季", 2, 24, 14, "开学典礼/新学期寄语/课表攻略"),
    ("学雷锋纪念日", 3, 5, 3, "志愿服务/公益"),
    ("三八妇女节", 3, 8, 2, "女教师女职工风采"),
    ("世界地球日", 4, 22, 3, "结合本校学科特色的科普"),
    ("世界读书日", 4, 23, 3, "图书馆/荐书"),
    ("五四青年节", 5, 4, 4, "青年师生/团日活动"),
    ("毕业季", 6, 1, 30, "毕业典礼/合影/师长寄语"),
    ("高考出分与招生季", 6, 24, 16, "招生政策/报考指南/学院巡礼"),
    ("暑期社会实践", 7, 10, 25, "实践团队纪实/田野故事"),
    ("秋季开学季", 8, 28, 16, "迎新/军训/新生攻略"),
    ("教师节", 9, 10, 4, "教师节策划/师者人物"),
    ("国庆中秋", 9, 28, 10, "家国叙事/假期安排"),
    ("校庆", 11, 7, 5, "校史/校友（日期请按学校实际调整）"),
    ("考研冲刺", 11, 20, 30, "考研加油/自习室/初试送考"),
    ("年度盘点与元旦", 12, 25, 10, "年度新闻/新年祝福/跨年"),
]


def ensure_nodes() -> None:
    """幂等写入节点种子（初始化/迁移入口；已有同名节点不覆盖管理员修改）。"""
    init_db()
    s = session()
    try:
        for name, month, day, span, note in NODE_SEED:
            if s.query(ContentNode).filter_by(name=name).first() is None:
                s.add(ContentNode(name=name, month=month, day=day, span_days=span, note=note))
        s.commit()
    finally:
        s.close()


def window_of(node: ContentNode, year: int) -> Tuple[dt.date, dt.date]:
    anchor = dt.date(year, node.month, node.day)
    return (anchor - dt.timedelta(days=max(0, node.span_days // 3)),
            anchor + dt.timedelta(days=node.span_days))


def _overlaps(a0: dt.date, a1: dt.date, b0: dt.date, b1: dt.date) -> bool:
    return a0 <= b1 and b0 <= a1


def upcoming(days: int = 45, today: Optional[dt.date] = None) -> List[Tuple[ContentNode, dt.date, dt.date]]:
    """未来 days 天内（含今天）会命中的节点，返回 (节点, 窗口起, 窗口止)。"""
    today = today or dt.date.today()
    return nodes_in_range(today, today + dt.timedelta(days=days))


def nodes_in_range(start: dt.date, end: dt.date) -> List[Tuple[ContentNode, dt.date, dt.date]]:
    """窗口与 [start, end] 有交集的所有节点（P1-3：历史月报按报告月份算下月节点）。"""
    ensure_nodes()
    out = []
    s = session()
    try:
        nodes = s.query(ContentNode).all()
    finally:
        s.close()
    for node in nodes:
        for year in (start.year, end.year):
            try:
                w_start, w_end = window_of(node, year)
            except ValueError:
                continue  # 2/30 等非法日期
            if _overlaps(w_start, w_end, start, end):
                out.append((node, w_start, w_end))
                break  # 同一节点同区间只报一次
    out.sort(key=lambda x: x[1])
    return out


def node_history(node: ContentNode, account_id: int) -> dict:
    """该节点窗口内（近两年）的历史表现。"""
    init_db()
    s = session()
    try:
        agg = {"n": 0, "reads": [], "texts": [], "titles": []}
        seen = {}  # article_id -> (art, 最新快照)：同一文章多条逐日快照只计一次
        today = dt.date.today()
        for year in (today.year, today.year - 1):
            w_start, w_end = window_of(node, year)
            rows = (s.query(Article, ArticleStat)
                    .join(ArticleStat, ArticleStat.article_id == Article.id)
                    .filter(Article.account_id == account_id,
                            Article.publish_date >= w_start, Article.publish_date <= w_end)
                    .all())
            for art, st in rows:
                prev = seen.get(art.id)
                if prev is None or st.stat_date > prev[1].stat_date:
                    seen[art.id] = (art, st)
        for art, st in seen.values():
            agg["n"] += 1
            agg["reads"].append(st.read_user)
            agg["texts"].append(keyword_input(art.title, art.digest, art.body_text))
            agg["titles"].append(art.title)
        titles = agg["titles"]
        reads = sorted(agg["reads"])
        if reads:
            mid = len(reads) // 2
            median_read = reads[mid] if len(reads) % 2 else (reads[mid - 1] + reads[mid]) // 2
        else:
            median_read = 0
        return {"n": agg["n"], "median_read": median_read,
                "avg_read": int(sum(agg["reads"]) / len(agg["reads"])) if agg["reads"] else 0,
                "titles": titles[:6],
                "keywords": aggregate_keywords(agg["texts"], top_k=8)}
    finally:
        s.close()


def advise(days: int = 45) -> None:
    conf = load_config()
    acc = ensure_account(conf["accounts"][0]["name"])
    today = dt.date.today()
    print(f"== 未来 {days} 天内容节点（今天 {today}）==\n")
    for node, w_start, w_end in upcoming(days, today):
        hist = node_history(node, acc.id)
        print(f"◆ {node.name}（窗口 {w_start} ~ {w_end}）：{node.note}")
        if hist["n"]:
            print(f"  往期：{hist['n']} 篇，阅读中位数 {hist['median_read']:,}，高频词："
                  + "、".join(w for w, _ in hist["keywords"]))
            for t in hist["titles"][:3]:
                print(f"    - {t[:40]}")
        else:
            print("  往期：暂无数据（首次遇到该节点）")
        tip = topic_suggestion(node.name, node.note,
                               f"往期 {hist['n']} 篇，阅读中位数 {hist['median_read']}",
                               "、".join(w for w, _ in hist["keywords"])) \
            if conf["llm"].get("enabled") else None
        if tip:
            print(f"  选题建议（LLM）：{tip}")
        print()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="选题助手")
    ap.add_argument("--days", type=int, default=45)
    a = ap.parse_args()
    advise(a.days)
