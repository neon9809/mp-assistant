"""月报导出：python -m mpan.report --month 2025-11

排版为公文格式（参考 make_docx.py 的成文样式）：
  标题         方正小标宋简体 二号 居中，标题后空一行
  正文         仿宋_GB2312 三号，首行缩进 2 字符，行距固定值 30 磅，两端对齐
  一、级标题   黑体 三号（缩进/行距/对齐同正文）
  表格         仿宋_GB2312 小四，表头黑体，单倍行距

数据口径：总阅读 = 各篇最新快照 read_user 之和（P1-4）；下月节点按报告月份计算（P1-3）。
"""
from __future__ import annotations

import argparse
import calendar
import datetime as dt
import hashlib
import json
from pathlib import Path
from typing import List, Tuple

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Pt, Twips

from .analysis import (
    board,
    channel_summary,
    keywords_for_period,
    latest_stats,
    period_bounds_month,
)
from .config import _root, load_config
from .db import Account, Article, ArticleStat, ensure_account, session
from .topics import ensure_nodes, nodes_in_range

FONT_TITLE = "方正小标宋简体"
FONT_BODY = "仿宋_GB2312"
FONT_HEI = "黑体"
SZ_TITLE = 22   # 二号
SZ_BODY = 16    # 三号
SZ_TABLE = 12   # 小四
LINE_PT = 30    # 行距固定值 30 磅


def total_read_user(rows: List[Tuple[Article, ArticleStat]]) -> int:
    """期内总阅读 = 各篇最新快照 read_user 之和（官方 read_user 口径）。"""
    return int(sum(st.read_user for _, st in rows))


def next_month(year: int, month: int) -> Tuple[int, int]:
    y, m = (year + 1, 1) if month == 12 else (year, month + 1)
    return y, m


# ---------------------------------------------------------------- 公文排版辅助
def _run_font(run, name: str = FONT_BODY, size: int = SZ_BODY, bold: bool = False):
    run.font.name = name
    run._element.rPr.rFonts.set(qn("w:eastAsia"), name)
    run.font.size = Pt(size)
    run.font.bold = bold


def _para(doc, text: str = "", font: str = FONT_BODY, size: int = SZ_BODY,
          bold: bool = False, align=WD_ALIGN_PARAGRAPH.JUSTIFY,
          indent: bool = True):
    """正文段：仿宋 三号，行距固定 30 磅，首行缩进 2 字符，两端对齐。"""
    p = doc.add_paragraph()
    pf = p.paragraph_format
    pf.alignment = align
    pf.line_spacing = Pt(LINE_PT)
    pf.space_before = Pt(0)
    pf.space_after = Pt(0)
    if indent:
        pf.first_line_indent = Pt(size * 2)
        p._p.pPr.find(qn("w:ind")).set(qn("w:firstLineChars"), "200")
    if text:
        _run_font(p.add_run(text), font, size, bold)
    return p


def _title(doc, text: str):
    _para(doc, text, font=FONT_TITLE, size=SZ_TITLE,
          align=WD_ALIGN_PARAGRAPH.CENTER, indent=False)
    _para(doc, "", indent=False)  # 标题后空一行


def _heading(doc, text: str):
    """一、级标题：黑体 三号，缩进/行距/对齐同正文。"""
    _para(doc, text, font=FONT_HEI, size=SZ_BODY)


def _table(doc, headers: List[str], rows: List[List[str]]):
    """表格：表头黑体、内容仿宋（小四），单倍行距，居中。"""
    t = doc.add_table(rows=1, cols=len(headers))
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    for i, h in enumerate(headers):
        p = t.rows[0].cells[i].paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.line_spacing = 1.0
        _run_font(p.add_run(h), FONT_HEI, SZ_TABLE)
    for row in rows:
        cells = t.add_row().cells
        for i, v in enumerate(row):
            p = cells[i].paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER if i else WD_ALIGN_PARAGRAPH.LEFT
            p.paragraph_format.line_spacing = 1.0
            _run_font(p.add_run(str(v)), FONT_BODY, SZ_TABLE)


# ---------------------------------------------------------------- 导出
def _report_account(s, account_id: int, account_name: str | None) -> Account:
    acc = s.get(Account, account_id)
    if acc is None or (account_name is not None and acc.name != account_name):
        raise ValueError("账号不存在或身份已变更，请刷新后重新选择账号")
    return acc


def _report_prefix(acc: Account) -> str:
    identity = json.dumps([acc.name, acc.appid, acc.created_at.isoformat()], ensure_ascii=False)
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[-6:]  # 短指纹：账号内区分身份足够
    return f"账号{acc.id}_{digest}_月报_"


def report_history(account_id: int, account_name: str) -> list[Path]:
    with session() as s:
        prefix = _report_prefix(_report_account(s, account_id, account_name))
    return sorted((p for p in (_root() / "data/reports").glob(prefix + "????-??.docx")
                   if not p.is_symlink() and p.is_file()), reverse=True)[:12]


def report_months(account_id: int, *, account_name: str | None = None) -> list[str]:
    from sqlalchemy import func
    month = func.strftime("%Y-%m", Article.publish_date)
    with session() as s:
        _report_account(s, account_id, account_name)
        return [m for (m,) in s.query(month).filter_by(account_id=account_id)
                .distinct().order_by(month) if m]


def export_monthly(year: int, month: int, out_dir: str = "data/reports", *,
                   account_id: int | None = None, account_name: str | None = None) -> str:
    ensure_nodes()
    if account_id is None:  # 兼容未指定账号的旧 CLI 调用
        accounts = load_config()["accounts"]
        if not accounts:
            raise ValueError("尚未配置公众号账号")
        if account_name is None:
            account_name = accounts[0]["name"]
        elif account_name not in {a["name"] for a in accounts}:
            raise ValueError("账号未配置")
        account_id = ensure_account(account_name).id
    with session() as s:
        acc = _report_account(s, account_id, account_name)
        prefix = _report_prefix(acc)
        start, end = period_bounds_month(year, month)
        rows = latest_stats(s, acc.id, start, end)

    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Twips(11906), Twips(16838)  # A4
    sec.top_margin = sec.bottom_margin = Twips(1440)          # 上下 2.54cm
    sec.left_margin = sec.right_margin = Twips(1800)          # 左右 3.18cm
    sec.header_distance, sec.footer_distance = Twips(851), Twips(992)

    _title(doc, f"{acc.name}公众号月报（{year}年{month}月）")

    total = total_read_user(rows)
    n_articles = len(rows)
    _para(doc, f"本月发文{n_articles}篇，总阅读人数{total:,}，"
               f"篇均{int(total / max(1, n_articles)):,}。")

    _heading(doc, "一、渠道构成")
    mix = channel_summary(rows)
    _table(doc, ["渠道大类", "阅读人数", "占比%"],
           [[r["渠道大类"], f"{int(r['阅读人数']):,}", f"{r['占比%']}%"]
            for _, r in mix.iterrows()])

    _heading(doc, "二、阅读总榜（前10篇）")
    bd = board(rows, 10)
    _table(doc, ["标题", "日期", "总阅读", "朋友圈", "推荐"],
           [[str(r["标题"])[:36], str(r["发布日期"]), f"{int(r['总阅读人数']):,}",
             f"{int(r['朋友圈']):,}", f"{int(r['推荐']):,}"]
            for _, r in bd.iterrows()])

    _heading(doc, "三、本月高频关键词")
    kws = keywords_for_period(rows, 15, only_top=10)
    _para(doc, "、".join(w for w, _ in kws) or "—")

    ny, nm = next_month(year, month)
    _heading(doc, f"四、{ny}年{nm}月内容节点提醒")
    n0 = dt.date(ny, nm, 1)
    n1 = dt.date(ny, nm, calendar.monthrange(ny, nm)[1])
    for node, w_start, _w_end in nodes_in_range(n0, n1):
        _para(doc, f"{node.name}（{w_start}起）：{node.note}。")

    out = _root() / out_dir
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{prefix}{year:04d}-{month:02d}.docx"
    doc.save(str(path))
    return str(path)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="导出月报")
    ap.add_argument("--month", required=True, help="YYYY-MM")
    ap.add_argument("--account-id", type=int, help="公众号账号 ID（默认配置中的首个账号）")
    ap.add_argument("--account-name", help="账号内部名；与 ID 同时指定时必须匹配")
    a = ap.parse_args()
    y, m = a.month.split("-")
    path = export_monthly(int(y), int(m), account_id=a.account_id, account_name=a.account_name)
    print(f"已导出：{path}")
