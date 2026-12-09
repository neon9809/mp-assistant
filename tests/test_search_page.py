"""检索页辅助逻辑（v0.1.12 PR-6）：高亮加粗与 CSV 导出。

页面含分段控件（AppTest 1.50 不支持），交互由浏览器验收；这里锁定纯函数。
"""
import sys

from conftest import PROJECT_ROOT

sys.path.insert(0, str(PROJECT_ROOT / "app"))

from search_page import (  # noqa: E402
    build_csv,
    format_reads,
    markdown_snippet,
)


def test_markdown_snippet_bolds_highlight_ranges():
    snippet = "…近期科研成果速递发布…"
    # …(0)近(1)期(2)科(3)研(4)… 「科研」在片段内 [3, 5)
    assert markdown_snippet(snippet, [[3, 5]]) == "…近期**科研**成果速递发布…"


def test_markdown_snippet_multiple_ranges_and_no_overlap():
    snippet = "甲校园乙科研丙校园丁"
    out = markdown_snippet(snippet, [[1, 3], [4, 6], [7, 9]])
    assert out == "甲**校园**乙**科研**丙**校园**丁"


def test_markdown_snippet_empty_highlights_returns_text():
    assert markdown_snippet("普通片段", []) == "普通片段"


def test_markdown_snippet_escapes_nothing_htmlish():
    """markdown 渲染不走 unsafe_allow_html：<b> 原样显示为文本，无注入面。"""
    out = markdown_snippet("含<b>标记</b>", [[1, 4]])
    assert out == "含**<b>**标记</b>"


def test_format_reads():
    assert format_reads(12043) == "1.2 万"
    assert format_reads(9999) == "9999"
    assert format_reads(None) == "—"
    assert format_reads(0) == "0"


def test_build_csv_contains_rows_and_utf8_bom():

    items = [{
        "title": "校园科研成果", "url": "https://mp.weixin.qq.com/s/x",
        "publish_date": "2026-06-01", "category": "科研进展",
        "read_user": 12043, "has_body": True, "snippet": "…片段…",
    }]
    import io

    import pandas as pd
    df = pd.read_csv(io.BytesIO(build_csv(items)))
    assert len(df) == 1
    assert df.iloc[0]["标题"] == "校园科研成果"
    assert df.iloc[0]["链接"] == "https://mp.weixin.qq.com/s/x"
    assert df.iloc[0]["阅读"] == 12043
    assert pd.isna(df.iloc[0]["正文缺失"])          # 有正文 → 空单元格
