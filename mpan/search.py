"""全文检索内核（v0.1.12）：看板检索页与检索 API 共用的唯一实现。

语义（定稿 §四）：
- match=all：每个词作为连续子串命中（AND）；match=any：任一词命中（OR）。
- 不做分词扩展/同义词/近似匹配——那些归入将来的矢量检索。
- ASCII 大小写不敏感（SQLite LOWER 只折叠 ASCII）。
- 不建 FTS 索引：349 篇 / 72 万字实测双词 AND 5.9ms，INSTR 全表扫描足够。
  切换阈值见定稿 §三（语料 ≤ 2000 万字且 p95 ≤ 500ms 且并发 ≤ 5）。

正确性约束：
- 无阅读快照的文章必须保留（LEFT JOIN，内连接会丢掉它们）。
- 三种排序都有最终并列键，保证 offset 分页不重复不漏。
- content=full 不等于有正文：has_body / fetch_status 显式声明。
- score 为不透明数值，换内核（如 FTS5 BM25）后语义会变，调用方不得跨查询比较。
"""
from __future__ import annotations

import datetime as dt
import math
import re
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import aliased

from mpan.db import Account, Article, ArticleStat, session

MODES = ("all", "any")
SORTS = ("date", "relevance", "reads")
CONTENTS = ("snippet", "full")
_SPLIT = re.compile(r"[\s,，、]+")


def split_terms(raw: Sequence[str] | str) -> List[str]:
    """把输入拆成检索词：空格/逗号/顿号分隔，去空白、去重（保持顺序）。

    空词必须在这里过滤——INSTR(x,'') 在 SQLite 里返回 1，一个空词会命中全库。
    """
    if isinstance(raw, str):
        raw = [raw]
    out: List[str] = []
    for chunk in raw:
        for term in _SPLIT.split(chunk or ""):
            term = term.strip()
            if term and term not in out:
                out.append(term)
    return out


def _match_expr(term: str):
    """标题 + 正文的连续子串匹配（作者字段当前全空，预留）。"""
    haystack = func.lower(
        Article.title.op("||")(func.char(10)).op("||")(func.coalesce(Article.body_text, ""))
    )
    return func.instr(haystack, term.lower()) > 0


def _latest_stats_subquery():
    """每篇最新一条累计快照（与 analysis.latest_stats_query 同口径，但调用方用 LEFT JOIN）。"""
    return (select(ArticleStat.article_id, func.max(ArticleStat.stat_date).label("md"))
            .group_by(ArticleStat.article_id).subquery())


def _snippet(body: str, terms: Sequence[str], n: int):
    """命中词前后各 n 字；多词取正文最早命中位置。

    返回 (snippet, highlights)：highlights 是码点索引、[start,end)、相对 snippet。
    """
    if not body:
        return "", []
    low = body.lower()
    pos = None
    for t in terms:
        p = low.find(t.lower())
        if p >= 0 and (pos is None or p < pos):
            pos = p
    if pos is None:
        return body[:n] + ("…" if len(body) > n else ""), []
    a, b = max(0, pos - n), min(len(body), pos + n)
    # 窗口要覆盖最早命中词本身
    first_len = min(len(t) for t in terms if low.find(t.lower()) == pos)
    b = min(len(body), max(b, pos + first_len + n))
    seg = body[a:b]
    lead = 1 if a > 0 else 0
    text = ("…" if lead else "") + seg + ("…" if b < len(body) else "")

    ranges = []
    low_seg = seg.lower()
    for t in terms:
        tl = t.lower()
        start = 0
        while tl:
            p = low_seg.find(tl, start)
            if p < 0:
                break
            ranges.append((p, p + len(tl)))
            start = p + len(tl)
    ranges.sort()
    merged: List[List[int]] = []
    for s, e in ranges:
        if merged and s < merged[-1][1]:
            continue
        merged.append([s + lead, e + lead])
    return text, merged


def _score(title: str, body: str, terms: Sequence[str]) -> float:
    """标题命中权重高于正文：标题命中词另有 coverage 加分，保证「标题命中」
    不会被「正文里出现几十次」压过去（test_relevance_prefers_title_hits）。"""
    tl, bl = title.lower(), body.lower()
    score, coverage, title_coverage = 0.0, 0, 0
    for t in terms:
        tt = t.lower()
        in_title, in_body = tl.count(tt), bl.count(tt)
        score += in_title * 3.0 + math.log1p(in_body)
        if in_title or in_body:
            coverage += 1
        if in_title:
            title_coverage += 1
    score += coverage * 2.0 + title_coverage * 4.0
    score -= 0.5 * math.log1p(len(body) / 1000)
    return score


def search(
    account_ids: Sequence[int],
    terms: Sequence[str] | str,
    *,
    mode: str = "all",
    sort: str = "date",
    date_from: Optional[dt.date] = None,
    date_to: Optional[dt.date] = None,
    category: Optional[str] = None,
    content: str = "snippet",
    snippet_chars: int = 40,
    limit: int = 20,
    offset: int = 0,
    session_factory=None,
) -> Dict[str, Any]:
    """返回 {"total", "items", "matched_terms"}。空词表/空账号集返回空结果。

    session_factory：API 服务传 mpan.db.session_ro（只读连接）；缺省用默认会话。
    """
    if mode not in MODES:
        raise ValueError(f"mode 必须是 {MODES}")
    if sort not in SORTS:
        raise ValueError(f"sort 必须是 {SORTS}")
    if content not in CONTENTS:
        raise ValueError(f"content 必须是 {CONTENTS}")
    if limit < 1 or offset < 0:
        raise ValueError("limit 必须 >= 1，offset 必须 >= 0")
    terms = split_terms(terms)
    account_ids = [int(a) for a in account_ids]
    if not terms or not account_ids:
        return {"total": 0, "items": [], "matched_terms": {}}

    s = (session_factory or session)()
    try:
        base = s.query(Article).filter(Article.account_id.in_(account_ids))
        if category:
            base = base.filter(Article.category == category)
        if date_from:
            base = base.filter(Article.publish_date >= date_from)
        if date_to:
            base = base.filter(Article.publish_date <= date_to)

        matched_terms = {t: base.filter(_match_expr(t)).count() for t in terms}

        if mode == "all":
            for t in terms:
                base = base.filter(_match_expr(t))
        else:
            base = base.filter(or_(*[_match_expr(t) for t in terms]))

        total = base.count()
        mx = _latest_stats_subquery()
        stat = aliased(ArticleStat)
        query = (base.outerjoin(mx, mx.c.article_id == Article.id)
                     .outerjoin(stat, and_(stat.article_id == Article.id,
                                           stat.stat_date == mx.c.md))
                     .with_entities(Article, stat.read_user))

        if sort == "date":
            query = query.order_by(Article.publish_date.desc(), Article.id.desc())
            rows = query.limit(limit).offset(offset).all()
        elif sort == "reads":
            query = query.order_by(stat.read_user.is_(None), stat.read_user.desc(),
                                   Article.publish_date.desc(), Article.id.desc())
            rows = query.limit(limit).offset(offset).all()
        else:
            # 相关度：全量打分后在 Python 侧排序（当前语料量级下成本可忽略）
            rows = query.all()
            rows.sort(key=lambda r: (-_score(r[0].title or "", r[0].body_text or "", terms),
                                     -(r[0].publish_date.toordinal()), -r[0].id))
            rows = rows[offset:offset + limit]

        names = {a.id: a.name for a in s.query(Account).filter(Account.id.in_(account_ids))}
        items = []
        for art, read_user in rows:
            body = art.body_text or ""
            if content == "full":
                snippet, highlights = body, []
            else:
                snippet, highlights = _snippet(body, terms, snippet_chars)
            item = {
                "id": art.id,
                "msgid": art.msgid,
                "account_id": art.account_id,
                "account_name": names.get(art.account_id, ""),
                "title": art.title,
                "url": art.url,
                "publish_date": art.publish_date.isoformat() if art.publish_date else None,
                "category": art.category,
                "read_user": read_user,
                "has_body": bool(body.strip()),
                "fetch_status": art.fetch_status or "",
                "highlights": highlights,
                "score": round(_score(art.title or "", body, terms), 4),
            }
            item["body_text" if content == "full" else "snippet"] = snippet
            items.append(item)
        return {"total": total, "items": items, "matched_terms": matched_terms}
    finally:
        s.close()
