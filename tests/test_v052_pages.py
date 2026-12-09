"""v0.5.2：按页门禁（哪些页面需要验证可见）与 TOTP 校验逻辑。

自动提交本身由静态自定义组件完成（浏览器实测），这里覆盖 Python 侧的配置解析、默认值合并、
校验与持久化。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
from pathlib import Path

from conftest import PROJECT_ROOT, PUB_START, make_client, run_sync

APP_DIR = PROJECT_ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))
from admin_ui import (  # noqa: E402
    gate_configured,
    protected_pages,
    save_protected_pages,
    verify_totp,
)

SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # 160-bit RFC test vector


def test_protected_pages_default_is_all():
    from mpan.constants import PAGES
    assert PAGES[-1] == "管理" and "总览" in PAGES
    assert protected_pages({}) == set(PAGES), "未配置 = 全部受保护（v0.5 行为）"
    assert protected_pages({"auth": {}}) == set(PAGES)


def test_protected_pages_explicit_unknown_ignored_and_empty():
    conf = {"auth": {"totp_pages": ["系统状态", "管理", "不存在的页面", " 管理员 "]}}
    assert protected_pages(conf) == {"系统状态", "管理"}
    assert protected_pages({"auth": {"totp_pages": []}}) == set(), "显式空列表 = 全部公开"


def test_load_config_fills_partial_auth_table():
    """config.toml 的 [auth] 只写 totp_secret 时，其余键（含 totp_pages）补默认值。"""
    root = Path(os.environ["MPAN_ROOT"])
    (root / "config.toml").write_text(
        '[[accounts]]\nname = "测试号"\nappid = ""\nsecret = ""\nmock = true\n\n'
        f'[auth]\ntotp_secret = "{SECRET}"\n', encoding="utf-8")
    from mpan.config import load_config
    from mpan.constants import PAGES
    auth = load_config()["auth"]
    assert auth["totp_secret"] == SECRET
    assert auth["debug_noauth"] is False and "session_hours" not in auth
    assert auth["totp_pages"] == list(PAGES)


def test_settings_auth_merges_with_toml_not_replaces():
    """回归：settings.json 的 auth 段只覆盖它写的键；config.toml 的 totp_secret 不能丢（否则门禁被静默关闭）。"""
    root = Path(os.environ["MPAN_ROOT"])
    (root / "config.toml").write_text(
        '[[accounts]]\nname = "测试号"\nappid = ""\nsecret = ""\nmock = true\n\n'
        f'[auth]\ntotp_secret = "{SECRET}"\nsession_hours = 3\n', encoding="utf-8")
    (root / "data" / "settings.json").write_text(
        json.dumps({"admin": {"password_hash": "x"}, "auth": {"totp_pages": ["系统状态"]}}), encoding="utf-8")
    from mpan.config import load_config
    conf = load_config()
    assert conf["auth"]["totp_secret"] == SECRET, "toml 的密钥必须保留"
    assert conf["auth"]["totp_pages"] == ["系统状态"], "settings 的受保护页面生效"
    assert conf["auth"]["session_hours"] == 3, "toml 的其他键保留"
    assert conf["auth"]["debug_noauth"] is False, "未写的键补默认"
    assert conf["admin"]["password_hash"] == "x"
    assert protected_pages(conf) == {"系统状态"}
    assert gate_configured(conf)


def test_verify_totp():
    import pyotp

    code = pyotp.TOTP(SECRET).now()
    assert verify_totp(SECRET, code)
    assert verify_totp(SECRET, f" {code} ")
    now = dt.datetime.now()
    nearby = {pyotp.TOTP(SECRET).at(now + dt.timedelta(seconds=30 * i)) for i in range(-2, 3)}
    wrong = next(f"{i:06}" for i in range(6) if f"{i:06}" not in nearby)
    assert not verify_totp(SECRET, wrong)
    assert not verify_totp(SECRET, "") and not verify_totp(SECRET, "abc")
    assert not verify_totp("not-a-secret", code)


def test_totp_fallback_submits_complete_code(monkeypatch):
    import admin_ui
    import streamlit.components.v1 as components

    def unavailable(*args, **kwargs):
        raise RuntimeError("component unavailable")

    monkeypatch.setattr(components, "declare_component", unavailable)
    for value, expected in [("", None), ("123", None), ("12345x", None), ("012345", "012345")]:
        monkeypatch.setattr(admin_ui.st, "text_input", lambda *a, result=value, **kw: result)
        assert admin_ui._totp_component("test", "验证码") == expected


def test_fresh_admin_requires_local_cli(monkeypatch):
    import admin_ui
    from streamlit.testing.v1 import AppTest

    from mpan import ingest
    from mpan.config import load_settings

    def panel():
        from admin_ui import render_admin_dialog

        from mpan.config import load_config

        render_admin_dialog("", load_config())

    at = AppTest.from_function(panel).run()
    assert not at.exception and not at.text_input and not at.button
    assert "admin-passwd" in at.code[0].value
    assert not load_settings().get("admin")

    monkeypatch.setattr(sys, "argv", ["ingest", "admin-passwd"])
    monkeypatch.setattr("getpass.getpass", lambda _: "local-admin-password")
    ingest.main()
    at.run()
    assert not at.exception and at.button(key="__admin_go__")
    conf = {"auth": {"password": "shared"}, "admin": load_settings()["admin"]}
    assert admin_ui._verify_password_input(conf, "shared")
    assert not admin_ui._verify_password_input(conf, "local-admin-password")
    assert not admin_ui.admin_verify("shared")
    assert admin_ui.admin_verify("local-admin-password")


def test_save_protected_pages_writes_settings_in_page_order():
    root = Path(os.environ["MPAN_ROOT"])
    chosen = save_protected_pages({}, ["管理", "榜单", "总览", "无关"])
    assert chosen == ["总览", "榜单", "管理"], "按 PAGES 顺序保存，忽略未知项"
    saved = json.loads((root / "data" / "settings.json").read_text(encoding="utf-8"))
    assert saved["auth"]["totp_pages"] == ["总览", "榜单", "管理"]
    assert "save-totp-pages" in (root / "data" / "audit.log").read_text(encoding="utf-8")


def test_gate_configured_vs_not():
    assert not gate_configured({})
    assert not gate_configured({"auth": {"totp_secret": "", "password": ""}})
    assert gate_configured({"auth": {"totp_secret": SECRET}})
    assert gate_configured({"auth": {"password": "x"}})
    # 管理员密码哈希只保护管理面板，不构成看板门禁（与 is_authed 一致）
    assert not gate_configured({"admin": {"password_hash": "argon2:$..."}})


def _account():
    from mpan.db import ensure_account
    return ensure_account("测试号", mock=True)


def _run_app(monkeypatch):
    from mpan.db import reset_engine
    reset_engine()
    monkeypatch.chdir(PROJECT_ROOT)
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(PROJECT_ROOT / "app" / "app.py"), default_timeout=120)
    at.run()
    return at


def test_admin_panel_renders_protected_pages_section(monkeypatch, unlock_admin):
    """真实解锁后，管理面板「安全」页显示默认全选的受保护页面。"""
    run_sync(_account(), make_client(), start=PUB_START, end=PUB_START + dt.timedelta(days=6))
    from mpan.db import reset_engine
    reset_engine()
    monkeypatch.chdir(PROJECT_ROOT)
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(str(PROJECT_ROOT / "app" / "app.py"), default_timeout=120)
    at.session_state["__trust_raw__"] = "{}"   # AppTest 不执行组件：视为浏览器已回报无令牌
    at.session_state["show_admin"] = True
    unlock_admin(at.run())
    at.radio(key="admin_task").set_value("安全").run()
    assert not at.exception, at.exception
    assert at.radio(key="admin_task").value == "安全"
    assert any("需要验证的页面" in (h.value or "") for h in at.subheader), [h.value for h in at.subheader]
    ms = at.multiselect(key="totp_pages_ms")
    assert list(ms.value) == PAGES_ALL, "默认全部受保护"
    assert at.button(key="save_pages") and at.button(key="reset_pages")


PAGES_ALL = ["总览", "榜单", "关键词", "选题助手", "专题榜单", "检索", "系统状态", "管理"]
