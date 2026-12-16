"""完整榜单弹窗（app/rank_boards.py）：主表 Top10 不动，按钮弹出全表 + CSV。

AppTest 1.50 对 st.segmented_control 不友好，所以不驱动 app.py 整页，只直接驱动独立模块。
"""
from __future__ import annotations

import io

import pandas as pd
from conftest import PROJECT_ROOT
from streamlit.testing.v1 import AppTest


def _rb(monkeypatch):
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / "app"))
    import rank_boards
    return rank_boards


def _frame(n: int = 25) -> pd.DataFrame:
    return pd.DataFrame({"标题": [f"文章{i:02d}" for i in range(n)],
                         "总阅读人数": list(range(n)),  # 文章24 最高
                         "完读率%": [50.0] * n})


def test_full_board_df_keeps_all_rows_sorted_by_key(monkeypatch):
    rb = _rb(monkeypatch)
    out = rb.full_board_df(_frame(25), "总阅读人数", ["标题", "总阅读人数", "不存在的列"])
    assert len(out) == 25
    assert out.iloc[0]["标题"] == "文章24" and out.iloc[-1]["标题"] == "文章00"
    assert list(out.columns) == ["标题", "总阅读人数"]


def test_full_board_df_empty_passthrough(monkeypatch):
    rb = _rb(monkeypatch)
    empty = pd.DataFrame(columns=["标题", "总阅读人数"])
    assert rb.full_board_df(empty, "总阅读人数").empty


def test_csv_is_utf8_sig_with_all_rows(monkeypatch):
    rb = _rb(monkeypatch)
    data = rb.csv_bytes(_frame(30))
    assert data.startswith(b"\xef\xbb\xbf")
    assert len(pd.read_csv(io.BytesIO(data))) == 30


def test_safe_filename_drops_path_chars_and_quotes(monkeypatch):
    rb = _rb(monkeypatch)
    assert rb.safe_filename("专题「甲/乙」 2026 年") == "专题甲乙2026年"


def test_button_opens_dialog_with_full_table(monkeypatch):
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / "app"))
    at = AppTest.from_string("""
import pandas as pd
from rank_boards import full_board_button
df = pd.DataFrame({"标题": [f"文章{i:02d}" for i in range(25)], "总阅读人数": list(range(25))[::-1]})
full_board_button(df, "2026 年 · 总榜", {}, key="k", csv_name="榜单.csv")
""").run()
    assert not at.exception
    assert len(at.button) == 1 and "25 篇" in at.button[0].label
    assert len(at.dataframe) == 0  # 未点击时弹窗不渲染
    at.button[0].click().run()
    assert not at.exception
    assert len(at.dataframe) == 1 and len(at.dataframe[0].value) == 25


def test_button_hidden_when_empty(monkeypatch):
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / "app"))
    at = AppTest.from_string("""
import pandas as pd
from rank_boards import full_board_button
full_board_button(pd.DataFrame(columns=["标题"]), "x", {}, key="k")
""").run()
    assert not at.exception and len(at.button) == 0
