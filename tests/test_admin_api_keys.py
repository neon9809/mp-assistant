"""管理面板「API 密钥」区块（v0.1.12 PR-4）：AppTest 驱动真实 UI 流程。

管理员面板用 radio（非 segmented_control），AppTest 可驱动；检索页才需要浏览器。
"""

import pytest
from conftest import PROJECT_ROOT
from streamlit.testing.v1 import AppTest

from mpan.config import _root
from mpan.ingest import set_admin_password

PASSWORD = "test-admin-password"


@pytest.fixture()
def panel(monkeypatch):
    """解锁管理员后直达「API 密钥」任务的 AppTest 工厂。"""
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / "app"))
    set_admin_password(PASSWORD)
    from mpan.config import load_config
    cached = load_config()

    def _fn():
        import streamlit as st
        from admin_ui import render_admin_dialog, sync_trust

        conf = st.session_state["cached"]
        sync_trust(conf)
        render_admin_dialog("测试号", conf)

    def start(task="API 密钥"):
        at = AppTest.from_function(_fn, default_timeout=30)
        at.session_state["cached"] = cached
        at.session_state["admin_task"] = task
        at.run()
        at.text_input(key="__admin_pw__").set_value(PASSWORD)
        at.button(key="__admin_go__").click().run()
        assert not at.exception, at.exception
        return at

    return start


def test_admin_task_radio_contains_api_keys(panel):
    at = panel(task="公众号凭据")
    assert "API 密钥" in at.radio(key="admin_task").options


def test_limits_inputs_default_and_save(panel):
    at = panel()
    rate = at.number_input(key="api_rate_limit")
    quota = at.number_input(key="api_full_quota")
    assert rate.value == 150 and quota.value == 500
    rate.set_value(300)
    quota.set_value(800)
    at.button(key="api_limits_save").click().run()
    assert not at.exception, at.exception
    from mpan.api_keys import api_limits
    assert api_limits() == {"rate_limit_per_minute": 300, "full_hourly_quota": 800}
    audit = (_root() / "data" / "audit.log").read_text(encoding="utf-8")
    assert "save-api-limits" in audit


def test_create_key_shows_token_once_and_records(panel, account):
    at = panel()
    at.text_input(key="api_key_label").set_value("公文写作系统")
    at.button(key="api_key_create").click().run()
    assert not at.exception, at.exception
    codes = [c.value for c in at.code]
    tokens = [c for c in codes if c.startswith("mpa_")]
    assert len(tokens) == 1
    from mpan.api_keys import authenticate
    assert authenticate(tokens[0]) is not None
    # 清除后不再显示
    at.button(key="api_token_dismiss").click().run()
    assert not [c for c in (c.value for c in at.code) if c.startswith("mpa_")]


def test_create_key_requires_label(panel, account):
    at = panel()
    at.button(key="api_key_create").click().run()      # 备注为空
    assert not at.exception, at.exception
    assert len(at.error) > 0                           # 面板给出错误提示
    from mpan.api_keys import list_api_keys
    assert list_api_keys() == []


def test_scope_edit_and_revoke(panel, account):
    from mpan.api_keys import (
        authenticate,
        create_api_key,
        list_api_keys,
        revoke_api_key,
    )
    from mpan.db import ensure_account
    other = ensure_account("第二账号", mock=True)
    row, token = create_api_key("面板测试", [account.id])
    at = panel()
    # 改作用域 → 第二账号
    at.multiselect(key=f"api_scope_ms_{row.key_id}").set_value([other.id])
    at.button(key=f"api_scope_save_{row.key_id}").click().run()
    assert not at.exception, at.exception
    _, scope = authenticate(token)
    assert scope == [other.id]
    assert "scope-edit" in (_root() / "data" / "audit.log").read_text(encoding="utf-8")
    # 吊销
    at.button(key=f"api_revoke_{row.key_id}").click().run()
    assert not at.exception, at.exception
    assert authenticate(token) is None
    revoke_api_key(row.key_id)                         # 幂等不抛错
    rows = [r for r in list_api_keys() if r["key_id"] == row.key_id]
    assert rows[0]["revoked"] is True
