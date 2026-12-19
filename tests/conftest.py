"""pytest 公共夹具：临时库 + 确定性 Mock 客户端 + 同步辅助。"""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# v0.1.18：看板 TOTP 安全引导的「永久跳过」标记。夹具默认视为管理员已完成引导——绝大多数用例与引导无关；
# 引导专项用例（test_v0118_onboarding.py）自行改写 auth 段，从全新状态起步。
ONBOARDING_SKIPPED = {"version": 1, "accepted_at": "2026-01-01T00:00:00+08:00"}


@pytest.fixture(autouse=True)
def _tmp_env(tmp_path, monkeypatch):
    """每个用例独立的库与项目根；不触碰真实 data/mpan.db。"""
    root = tmp_path / "projroot"
    (root / "data").mkdir(parents=True)
    monkeypatch.setenv("MPAN_ROOT", str(root))
    monkeypatch.setenv("MPAN_DB_URL", f"sqlite:///{tmp_path}/test.db")
    # 统一配置：一个 mock 账号，无鉴权
    (root / "config.toml").write_text(
        '[app]\ndb_url = "unused"\n\n[[accounts]]\nname = "测试号"\nappid = ""\nsecret = ""\nmock = true\n',
        encoding="utf-8")
    (root / "data" / "settings.json").write_text(
        json.dumps({"auth": {"totp_onboarding_skip": ONBOARDING_SKIPPED}}), encoding="utf-8")
    from mpan.db import reset_engine, reset_ro_engine
    reset_engine()
    reset_ro_engine()
    # v0.5.1：瞬时错误退避在测试里归零（否则 errcode=-1/-2 的用例真实 sleep 14s×天數）
    monkeypatch.setattr("mpan.ingest.RETRY_BACKOFF", (0, 0, 0))
    try:  # streamlit 的进程级缓存跨用例共享，必须清掉
        import streamlit as st
        st.cache_data.clear()
        st.cache_resource.clear()
    except Exception:
        pass
    yield
    from mpan.db import reset_engine, reset_ro_engine
    reset_engine()
    reset_ro_engine()


@pytest.fixture()
def unlock_admin():
    """在临时项目配置管理员密码，经真实 UI 解锁，不注入会话凭证。

    默认带永久跳过标记（见 ONBOARDING_SKIPPED），解锁后直达管理任务。"""
    from mpan.ingest import set_admin_password

    password = "test-admin-password"
    set_admin_password(password)

    def unlock(at):
        assert not at.exception, at.exception
        assert not any(r.key == "admin_task" for r in at.radio)
        at.text_input(key="__admin_pw__").set_value(password)
        at.button(key="__admin_go__").click().run()
        assert not at.exception, at.exception
        assert at.radio(key="admin_task")
        return at

    return unlock


@pytest.fixture()
def account():
    from mpan.db import ensure_account
    return ensure_account("测试号", mock=True)


HORIZON = dt.date(2026, 6, 30)   # 测试用「今天」（mock 地平线）
PUB_START = dt.date(2026, 6, 1)


def make_client(start=PUB_START, end=HORIZON, today=HORIZON):
    from mpan.wechat_client import MockClient
    return MockClient(start=start, end=end, today=today)


def run_sync(account, client, start=None, end=None, **kw):
    from mpan.ingest import sync_account
    kw.setdefault("sleep_s", 0)
    return sync_account(account, client, start=start, end=end, **kw)
