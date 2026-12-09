"""管理面板「API 密钥」支撑逻辑：全局限流配置与密钥列表（v0.1.12 PR-4）。

面板 UI 走 AppTest（tests/test_admin_api_keys.py）；这里锁定取数与配置函数。
"""
import json

import pytest

from mpan.config import load_settings


# ---------------------------------------------------------------- 全局限流配置
def test_api_limits_defaults_when_unset():
    from mpan.api_keys import api_limits
    assert api_limits() == {"rate_limit_per_minute": 150, "full_hourly_quota": 500}


def test_save_api_limits_roundtrip_and_persists_only_those_keys():
    from mpan.api_keys import api_limits, save_api_limits
    save_api_limits(rate_limit_per_minute=300, full_hourly_quota=800)
    assert api_limits() == {"rate_limit_per_minute": 300, "full_hourly_quota": 800}
    raw = json.dumps(load_settings())
    assert "300" in raw and "800" in raw
    # 局部保存：只改一个，另一个保持
    save_api_limits(full_hourly_quota=1000)
    assert api_limits() == {"rate_limit_per_minute": 300, "full_hourly_quota": 1000}


@pytest.mark.parametrize("kw", [dict(rate_limit_per_minute=0),
                                dict(rate_limit_per_minute=-5),
                                dict(full_hourly_quota=0),
                                dict(rate_limit_per_minute="abc"),
                                dict(rate_limit_per_minute=1.5)])
def test_save_api_limits_rejects_invalid_and_leaves_settings_unchanged(kw):
    from mpan.api_keys import api_limits, save_api_limits
    save_api_limits(rate_limit_per_minute=200, full_hourly_quota=600)
    with pytest.raises(ValueError):
        save_api_limits(**kw)
    assert api_limits() == {"rate_limit_per_minute": 200, "full_hourly_quota": 600}


# ---------------------------------------------------------------- 密钥列表
def test_list_api_keys_reports_scope_status_and_usage(account):
    from mpan.api_keys import create_api_key, list_api_keys, revoke_api_key
    row, token = create_api_key("公文写作", [account.id])
    row2, _ = create_api_key("Agent-B", [account.id], quota_exempt=True)
    revoke_api_key(row2.key_id)
    from mpan.api_keys import authenticate
    authenticate(token)                      # 产生一次使用计数（缓冲，未落库不影响列表）
    rows = list_api_keys()
    assert len(rows) == 2
    pub = next(r for r in rows if r["key_id"] == row.key_id)
    assert pub["label"] == "公文写作"
    assert pub["accounts"] == [account.name]
    assert pub["revoked"] is False
    assert pub["quota_exempt"] is False
    assert "token" not in pub and "secret_hash" not in pub   # 列表永不回显敏感材料
    agent = next(r for r in rows if r["key_id"] == row2.key_id)
    assert agent["revoked"] is True and agent["revoked_at"] is not None
    assert agent["quota_exempt"] is True


def test_list_api_keys_handles_deleted_scope_accounts(account):
    """作用域账号被删除后列表仍可用（作用域显示为空，不抛错）。"""
    from mpan.api_keys import create_api_key, list_api_keys
    from mpan.db import Account, session
    row, _ = create_api_key("t", [account.id])
    with session() as s:
        s.query(Account).filter_by(id=account.id).delete()
        s.commit()
    rows = list_api_keys()
    assert rows[0]["accounts"] == []
