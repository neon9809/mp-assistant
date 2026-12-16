"""完整榜单弹窗（v0.1.11）。

「榜单」与「专题榜单」的 8 个子榜主表只显示 Top10（柱图、大模型总结也只喂 Top10），
口径内其余条目此前没有任何查看/导出入口。这里提供「查看完整榜单」按钮：点击弹出
`st.dialog`（width="large"）显示按同一排序的全表，并附带 CSV 下载（utf-8-sig，Excel 直开）。

与 app.py 解耦成独立模块，便于 AppTest 直接驱动（app.py 是顶层执行的脚本，不能被 import）。
"""
from __future__ import annotations

import re
from typing import List, Optional

import pandas as pd
import streamlit as st

TOP_N = 10  # 各子榜主表条数，与 app.py 的 Top10 一致；完整榜单不截断


def full_board_df(df: pd.DataFrame, key: str, cols: Optional[List[str]] = None) -> pd.DataFrame:
    """按 key 降序的完整榜单（不截断）。cols 给定时按该顺序取列，缺失的列跳过。"""
    if df.empty:
        return df.copy()
    out = df.sort_values(key, ascending=False, kind="stable")
    if cols:
        out = out[[c for c in cols if c in out.columns]]
    return out.reset_index(drop=True)


def safe_filename(s: str) -> str:
    """CSV 文件名：去掉路径符、引号、「」和空白。"""
    return re.sub(r'[\\/:*?"<>|「」\s]+', "", str(s))


def csv_bytes(df: pd.DataFrame) -> bytes:
    """UTF-8 with BOM：Excel 双击打开中文不乱码。"""
    return df.to_csv(index=False).encode("utf-8-sig")


@st.dialog("完整榜单", width="large")
def show_full_board(df: pd.DataFrame, title: str, column_config: Optional[dict] = None,
                    csv_name: str = "榜单.csv") -> None:
    st.caption(title)
    st.download_button("下载 CSV", csv_bytes(df), file_name=csv_name, mime="text/csv",
                       key=f"download_{csv_name}")
    st.dataframe(df, width="stretch", height=min(560, 60 + 36 * len(df)), hide_index=True,
                 column_config=column_config or {})


def full_board_button(df: pd.DataFrame, title: str, column_config: Optional[dict] = None, *,
                      key: str, csv_name: str = "榜单.csv") -> None:
    """在 Top10 表下方放触发按钮；df 为空（口径内没有条目）时不显示。"""
    if df.empty:
        return
    if st.button(f"查看完整榜单（{len(df)} 篇）", key=key):
        show_full_board(df, title, column_config, csv_name)
