"""AppTest 冒烟（P1-10 / P2-6 / v0.5.2）：整页脚本可运行、总览页渲染、登录门与按页门禁工作。

注：streamlit 1.50 的 AppTest 没有 segmented_control 访问器，无法驱动导航；也不执行自定义组件内部，
所以这里覆盖默认落地的「总览」路径 + 登录门/锁卡文案；其余页面由 data_access/analysis 的单元测试兜底，
TOTP 自动提交在真实浏览器里实测（见开发文档）。
"""
from __future__ import annotations

import datetime as dt

from conftest import PROJECT_ROOT, PUB_START, make_client, run_sync

# pyotp 文档里的公开示例密钥（非真实凭据）
TEST_SECRET = "JBSWY3DPEHPK3PXP"


def _account():
    from mpan.db import ensure_account
    return ensure_account("测试号", mock=True)


def _run_app(monkeypatch):
    from mpan.db import reset_engine
    reset_engine()
    monkeypatch.chdir(PROJECT_ROOT)
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(PROJECT_ROOT / "app" / "app.py"), default_timeout=120)
    # v0.5.3：信任令牌由浏览器组件回报，AppTest 不执行组件 → 预设“已回报、无令牌”
    at.session_state["__trust_raw__"] = "{}"
    at.run()
    return at


def _write_auth_config(auth_body: str):
    """写一个只含测试账号 + [auth] 段的 config.toml。"""
    import os
    from pathlib import Path
    root = Path(os.environ["MPAN_ROOT"])
    body = '[[accounts]]\nname = "测试号"\nappid = ""\nsecret = ""\nmock = true\n\n[auth]\n' + auth_body
    (root / "config.toml").write_text(body, encoding="utf-8")


def test_app_smoke_overview(monkeypatch):
    run_sync(_account(), make_client(),
             start=PUB_START, end=PUB_START + dt.timedelta(days=29))
    at = _run_app(monkeypatch)
    assert not at.exception, at.exception
    assert len(at.metric) >= 3  # 发文数/总阅读/篇均等指标卡已渲染
    assert any("内容队列口径" in (c.value or "") for c in at.caption)  # 口径说明在页


def test_login_gate_blocks_with_totp(monkeypatch):
    """配置 TOTP 后（默认所有页面受保护），未登录停在整页登录门：不渲染指标，出现验证码输入说明。"""
    _write_auth_config(f'totp_secret = "{TEST_SECRET}"\n')
    run_sync(_account(), make_client(),
             start=PUB_START, end=PUB_START + dt.timedelta(days=6))
    at = _run_app(monkeypatch)
    assert not at.exception, at.exception
    assert not at.metric, "未登录不应渲染看板指标"
    # v0.5.2：验证码输入是自动提交的自定义组件（AppTest 不进入组件内部），断言登录卡的品牌标题
    assert any("公众号分析助手" in (m.value or "") for m in at.markdown), [m.value for m in at.markdown]
    assert not any("「总览」需要验证" in (m.value or "") for m in at.markdown), "全部受保护时是整页登录门，不是页内锁卡"


def test_partial_gate_overview_public(monkeypatch):
    """v0.5.2：只保护「系统状态」「管理」时，未验证也能看总览（指标渲染），不弹整页登录门。"""
    _write_auth_config(f'totp_secret = "{TEST_SECRET}"\ntotp_pages = ["系统状态", "管理"]\n')
    run_sync(_account(), make_client(),
             start=PUB_START, end=PUB_START + dt.timedelta(days=6))
    at = _run_app(monkeypatch)
    assert not at.exception, at.exception
    assert len(at.metric) >= 3, "总览不受保护，应直接渲染指标卡"
    assert not any("「总览」需要验证" in (m.value or "") for m in at.markdown)


def test_partial_gate_locked_page_renders_lock(monkeypatch):
    """v0.5.2：总览在受保护列表里且未验证 → 该页显示锁卡而非数据；管理按钮带锁。"""
    _write_auth_config(f'totp_secret = "{TEST_SECRET}"\ntotp_pages = ["总览", "管理"]\n')
    run_sync(_account(), make_client(),
             start=PUB_START, end=PUB_START + dt.timedelta(days=6))
    at = _run_app(monkeypatch)
    assert not at.exception, at.exception
    assert not at.metric, "总览受保护且未验证，不应渲染指标"
    assert any("「总览」需要验证" in (m.value or "") for m in at.markdown), [m.value for m in at.markdown]
    assert any("管理 🔒" == (b.label or "") for b in at.button), [b.label for b in at.button]
