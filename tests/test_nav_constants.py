"""导航重构守护（v0.1.12 PR-1）：页面分支禁止再用数字下标。

背景：`app/app.py` 曾有 30 处 `NAV[n]` 下标引用。往 PAGES 中间插入新页会让
下标错位（系统状态分支变检索页），而且 `label = {...}[nav]` 漏键直接 KeyError。
改为按页名常量判断后，插页不再产生这类回归。
"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app" / "app.py"


def test_no_numeric_nav_subscripts():
    """app.py 里不得再出现 NAV[0] / NAV[5] 这类数字下标。"""
    src = APP.read_text(encoding="utf-8")
    hits = re.findall(r"NAV\[\d+\]", src)
    assert hits == [], f"仍有数字下标引用：{hits}"


def test_page_constants_cover_all_nav_pages():
    """每个导航页都有对应的页名常量，且常量值与 PAGES 完全一致。"""
    from mpan import constants as C

    names = [getattr(C, n) for n in dir(C) if n.startswith("PAGE_")]
    assert set(names) == set(C.PAGES), (
        f"页名常量与 PAGES 不一致：常量={sorted(names)} PAGES={C.PAGES}")


@pytest.mark.parametrize("page", ["总览", "榜单", "关键词", "选题助手", "专题榜单",
                                  "检索", "系统状态"])
def test_page_constant_values(page):
    from mpan import constants as C

    mapping = {"总览": C.PAGE_OVERVIEW, "榜单": C.PAGE_RANK, "关键词": C.PAGE_KEYWORDS,
               "选题助手": C.PAGE_TOPICS, "专题榜单": C.PAGE_BOARDS, "检索": C.PAGE_SEARCH,
               "系统状态": C.PAGE_STATUS}
    assert mapping[page] == page
    assert page in C.PAGES


def test_search_page_sits_before_status():
    """检索页在「系统状态」左侧（导航倒数第二项；管理面板是 PAGES 最后一项）——定稿 §6.1。"""
    from mpan import constants as C

    assert C.PAGES.index(C.PAGE_SEARCH) == C.PAGES.index(C.PAGE_STATUS) - 1
    assert C.PAGES[-3] == C.PAGE_SEARCH
