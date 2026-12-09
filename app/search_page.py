"""看板「检索」页（v0.1.12）：关键词胶囊两段式 + AND/OR + 片段/全文 + CSV。

设计要点（定稿 §六）：
- 两段式胶囊：text_input 收一行按 `\\s+ , ，、` 拆词 → session_state["search_terms"]；
  multiselect 仅作胶囊展示与删除（原生 ×）。st.multiselect 不支持空格隔断（实测 1.50）。
- 不自动搜索：点「搜索」才执行（避免每次 rerun 重扫全库）。
- 高亮用 markdown 加粗（不 unsafe_allow_html）——正文含 `& < >` 的 12 篇零注入面。
- 取数走 st.cache_data（terms 必须 tuple 才可哈希），内核与 API 共用 mpan.search。
"""
from __future__ import annotations

import datetime as dt
from typing import Dict, List, Optional, Tuple

import pandas as pd
import streamlit as st

from mpan.search import split_terms

PAGE_SIZE = 20
CSV_EXPORT_MAX = 1000


def markdown_snippet(snippet: str, highlights: List[List[int]]) -> str:
    """按 [start,end) 坐标（相对片段）插入 markdown 加粗；从后往前保坐标。"""
    out = snippet
    for s, e in sorted(highlights, key=lambda r: r[0], reverse=True):
        out = out[:s] + "**" + out[s:e] + "**" + out[e:]
    return out


def format_reads(read_user: Optional[int]) -> str:
    if read_user is None:
        return "—"
    if read_user >= 10000:
        return f"{read_user / 10000:.1f} 万"
    return str(read_user)


def build_csv(items: List[Dict]) -> bytes:
    """结果导出（utf-8-sig 带 BOM，Excel 直接打开不乱码）。"""
    rows = [{
        "标题": it.get("title", ""),
        "链接": it.get("url", ""),
        "发表日期": it.get("publish_date", ""),
        "分类": it.get("category", ""),
        "阅读": it.get("read_user") if it.get("read_user") is not None else "",
        "正文缺失": "" if it.get("has_body") else "是",
        "片段": it.get("snippet", ""),
    } for it in items]
    return pd.DataFrame(rows, columns=["标题", "链接", "发表日期", "分类", "阅读",
                                       "正文缺失", "片段"]).to_csv(index=False).encode("utf-8-sig")


@st.cache_data(ttl=60, max_entries=50)
def _cached_search(acc_id: int, terms: Tuple[str, ...], mode: str, sort: str,
                   date_from: Optional[str], date_to: Optional[str],
                   category: Optional[str], content: str, limit: int, offset: int) -> Dict:
    from mpan.search import search
    return search(
        [acc_id], list(terms), mode=mode, sort=sort,
        date_from=dt.date.fromisoformat(date_from) if date_from else None,
        date_to=dt.date.fromisoformat(date_to) if date_to else None,
        category=category, content=content, snippet_chars=40,
        limit=limit, offset=offset,
    )


@st.cache_data(ttl=300)
def categories_of(acc_id: int) -> List[str]:
    """检索页分类下拉：该账号内出现过的分类（distinct）。"""
    from mpan.db import Article, session
    s = session()
    try:
        rows = s.query(Article.category).filter(Article.account_id == acc_id).distinct().all()
    finally:
        s.close()
    return sorted({(r[0] or "").strip() or "未分类" for r in rows})


def _term_capsules() -> List[str]:
    """两段式关键词胶囊：输入框拆词 + multiselect 展示/删除。返回最终词表。

    全部 session_state 改写都必须在对应控件实例化**之前**（实例化后再改同 key
    会抛 StreamlitAPIException，浏览器实测踩过）；text_input 无 form 时 change
    即提交，Enter 只是收焦点，所以上一轮输入在下一轮 run 开头处理。
    """
    terms = list(st.session_state.get("search_terms", []))
    pending = str(st.session_state.get("search_input") or "")
    if pending.strip():
        added = [t for t in split_terms(pending) if t not in terms]
        if added:
            terms = terms + added
            st.session_state["search_terms"] = terms
            st.session_state["search_capsules"] = list(terms)   # 同步胶囊壳选中项
        st.session_state["search_input"] = ""                   # 清空输入行
    st.text_input("输入关键词（空格 / 逗号 / 顿号分隔，回车添加）",
                  key="search_input", placeholder="如：科研 招生，回车确认")
    picked = st.multiselect("关键词（点 × 删除单个词）", options=terms, default=None,
                            key="search_capsules", label_visibility="collapsed")
    if picked != terms:
        st.session_state["search_terms"] = list(picked)
        st.rerun()
    return list(st.session_state.get("search_terms", []))


def render_search_page(acc_id: int, categories: List[str]) -> None:
    terms = _term_capsules()
    if not terms:
        st.info("先在上方输入关键词（回车成胶囊），再点「搜索」。"
                "全部词 = 必须都出现；任一词 = 出现其一即可。")
        return

    c1, c2, c3, c4 = st.columns([1, 1.4, 1.2, 1])
    with c1:
        match_label = st.segmented_control("匹配", ["全部词", "任一词"], default="全部词",
                                           key="search_match")
        mode = "all" if match_label == "全部词" else "any"
    with c2:
        sort_label = st.segmented_control(
            "排序", ["时间倒序", "相关度", "阅读量"],
            default="相关度" if mode == "any" else "时间倒序", key="search_sort")
        sort = {"时间倒序": "date", "相关度": "relevance", "阅读量": "reads"}[sort_label]
    with c3:
        content_label = st.segmented_control("返回", ["片段", "全文"], default="片段",
                                             key="search_content")
        content = "snippet" if content_label == "片段" else "full"
    with c4:
        category = st.selectbox("分类", ["全部"] + list(categories), key="search_category")
        category = None if category == "全部" else category

    d1, d2, d3 = st.columns([1, 1, 2.2])
    with d1:
        date_from = st.date_input("发表起", value=None, key="search_from",
                                  min_value=dt.date(2000, 1, 1))
    with d2:
        date_to = st.date_input("发表止", value=None, key="search_to",
                                min_value=dt.date(2000, 1, 1))
    with d3:
        st.write("")
        if st.button("搜索", type="primary", key="search_go"):
            st.session_state["search_offset"] = 0
            st.session_state["search_ran"] = True
        if st.session_state.get("search_ran") and content == "full":
            st.caption(f"全文单页上限 {PAGE_SIZE} 篇（防止整库拖取）")

    if not st.session_state.get("search_ran"):
        st.caption("设好条件后点「搜索」。")
        return

    # 复审 P2-6：条件变更（含胶囊增删）后翻页 offset 归零，避免在第 3 页看新结果
    fingerprint = (tuple(terms), mode, sort, content, category,
                   str(date_from), str(date_to))
    if st.session_state.get("search_fingerprint") != fingerprint:
        st.session_state["search_fingerprint"] = fingerprint
        st.session_state["search_offset"] = 0
    offset = int(st.session_state.get("search_offset", 0))
    limit = PAGE_SIZE                      # 片段/全文统一每页 20（复审偏差 #3：对齐定稿）
    try:
        result = _cached_search(
            acc_id, tuple(terms), mode, sort,
            date_from.isoformat() if isinstance(date_from, dt.date) else None,
            date_to.isoformat() if isinstance(date_to, dt.date) else None,
            category, content, limit, offset)
    except ValueError as e:
        st.error(f"检索参数有误：{e}")
        return

    total = result["total"]
    matched = "　".join(f"{t}×{n}" for t, n in result["matched_terms"].items())
    st.caption(f"共 {total} 篇 · 第 {offset + 1}–{min(offset + limit, total)} 条 · "
               f"逐词命中：{matched}")

    for it in result["items"]:
        meta = [f"{it['publish_date']}", it["category"] or "未分类",
                f"阅读 {format_reads(it['read_user'])}"]
        if not it["has_body"]:
            meta.append("正文缺失")
        st.markdown(f"[{it['title']}]({it['url']})")
        st.caption("　·　".join(meta))
        if content == "full":
            st.text(it["body_text"])
        else:
            st.markdown(markdown_snippet(it["snippet"], it["highlights"]))
        st.divider()

    nav1, nav2, nav3 = st.columns([1, 1, 2])
    with nav1:
        if st.button("上一页", disabled=offset <= 0, key="search_prev"):
            st.session_state["search_offset"] = max(0, offset - limit)
            st.rerun()
    with nav2:
        if st.button("下一页", disabled=offset + limit >= total, key="search_next"):
            st.session_state["search_offset"] = offset + limit
            st.rerun()
    with nav3:
        if total:
            csv_rows = result["items"] if total <= limit else _cached_search(
                acc_id, tuple(terms), mode, sort,
                date_from.isoformat() if isinstance(date_from, dt.date) else None,
                date_to.isoformat() if isinstance(date_to, dt.date) else None,
                category, "snippet", CSV_EXPORT_MAX, 0)["items"]
            st.download_button("导出 CSV（最多 1000 条片段）", build_csv(csv_rows),
                               file_name=f"检索结果_{dt.date.today().isoformat()}.csv",
                               mime="text/csv", key="search_csv")
