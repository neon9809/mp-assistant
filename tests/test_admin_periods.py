"""学期起止编辑器：data_editor 日期列的返回类型不稳定——已有行是 date，**空表新增行是 ISO 字符串**
（Streamlit 把无类型空列当作 EMPTY 原样回传前端值）。v0.1.9 线上在空编辑器里新增三行后保存，
`'str' object has no attribute 'isoformat'` 整页报错；这里锁定归一逻辑。
"""
from __future__ import annotations

import datetime as dt
import importlib.util

import pandas as pd
import pytest
from conftest import PROJECT_ROOT


# 按文件路径加载，不要把 app/ 塞进 sys.path：app/app.py 会把 `app` 包遮住，
# 之后收集的 test_dashboard_queries（from app.data_access import）就会报 "'app' is not a package"。
def _load_admin_ui():
    spec = importlib.util.spec_from_file_location("admin_ui", PROJECT_ROOT / "app" / "admin_ui.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


admin_ui = _load_admin_ui()
_as_date, _periods_frame, _periods_from_frame = admin_ui._as_date, admin_ui._periods_frame, admin_ui._periods_from_frame


def test_as_date_accepts_date_datetime_timestamp_iso_string_and_na():
    assert _as_date(dt.date(2026, 9, 14)) == dt.date(2026, 9, 14)
    assert _as_date(dt.datetime(2026, 9, 14, 10, 30)) == dt.date(2026, 9, 14)
    assert _as_date(pd.Timestamp("2026-09-14 10:30")) == dt.date(2026, 9, 14)
    assert _as_date("2026-09-14") == dt.date(2026, 9, 14)
    assert _as_date("2026-09-14T00:00:00") == dt.date(2026, 9, 14)
    assert _as_date(None) is None
    assert _as_date(pd.NaT) is None
    assert _as_date("") is None
    with pytest.raises(ValueError):
        _as_date("not-a-date")


def test_periods_from_frame_string_dates_from_added_rows():
    # 线上报错的输入：空表新增行 → 日期是字符串；与已有行的 date 混杂也要能存
    edited = pd.DataFrame([
        {"学期": "2025年秋季学期", "开始": "2025-09-15", "结束": "2026-01-28"},
        {"学期": "2026年春季学期", "开始": dt.date(2026, 3, 2), "结束": dt.date(2026, 6, 28)},
    ])
    periods, errors = _periods_from_frame(edited)
    assert errors == []
    assert periods == {
        "2025年秋季学期": ["2025-09-15", "2026-01-28"],
        "2026年春季学期": ["2026-03-02", "2026-06-28"],
    }


def test_periods_from_frame_skips_incomplete_and_reports_bad_rows():
    edited = pd.DataFrame([
        {"学期": "未填完", "开始": None, "结束": "2026-01-28"},
        {"学期": "", "开始": "2026-03-02", "结束": "2026-06-28"},
        {"学期": "倒置", "开始": "2026-06-28", "结束": "2026-03-02"},
        {"学期": "乱填", "开始": "春天", "结束": "2026-06-28"},
        {"学期": "正常", "开始": "2026-09-14", "结束": "2027-01-10"},
    ])
    periods, errors = _periods_from_frame(edited)
    assert periods == {"正常": ["2026-09-14", "2027-01-10"]}
    assert errors == ["倒置（开始晚于结束）", "乱填（日期无法识别）"]


def test_periods_frame_empty_is_typed_as_date():
    frame = _periods_frame([])
    assert frame.empty and list(frame.columns) == ["学期", "开始", "结束"]
    assert str(frame["开始"].dtype).startswith("date32")
    assert str(frame["结束"].dtype).startswith("date32")
    base = [{"学期": "x", "开始": dt.date(2026, 1, 1), "结束": dt.date(2026, 2, 2)}]
    kept = _periods_frame(base)
    assert len(kept) == 1 and kept["开始"].iloc[0] == dt.date(2026, 1, 1)
