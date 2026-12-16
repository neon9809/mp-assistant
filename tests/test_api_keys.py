"""API 密钥存储、作用域与使用统计（v0.1.12 PR-3）。

覆盖：模型/create_all、alembic 与 create_all 双路径同构、init_db 幂等、
token 格式与 HMAC 校验、吊销、多账号作用域、级联删除、缓冲写入。
"""
import hmac as hmac_mod
import sqlite3

import pytest

from mpan.db import Account, ApiKey, ApiKeyAccount, Base, init_db, session


@pytest.fixture()
def two_accounts(account):
    from mpan.db import ensure_account
    other = ensure_account("另一个号", mock=True)
    return account, other


# ---------------------------------------------------------------- 模型与建表
def test_tables_created_with_expected_columns():
    init_db()
    con = sqlite3.connect(str(_db_path()))
    try:
        cols = {r[1]: r for r in con.execute("PRAGMA table_info(api_keys)")}
        assert {"id", "key_id", "secret_hash", "label", "created_at", "revoked_at",
                "last_used_at", "call_count", "quota_exempt"} <= set(cols)
        scope = {r[1]: r for r in con.execute("PRAGMA table_info(api_key_accounts)")}
        assert {"id", "api_key_id", "account_id"} <= set(scope)
    finally:
        con.close()


def _db_path():
    import os

    from mpan.config import _root
    url = os.environ.get("MPAN_DB_URL") or "sqlite:///data/mpan.db"
    name = url.replace("sqlite:///", "").replace("sqlite:////", "/")
    return _root() / name if not name.startswith("/") else name


def test_init_db_idempotent_when_tables_present():
    init_db()
    added = init_db()          # 第二次不得补列/建表
    assert added == []


def test_alembic_and_create_all_produce_identical_schema(tmp_path, monkeypatch):
    """双路径建表必须逐列一致：alembic upgrade head vs Base.metadata.create_all。"""
    from alembic.config import Config

    from alembic import command

    url_a = f"sqlite:////{tmp_path/'via_alembic.db'}"
    url_b = f"sqlite:////{tmp_path/'via_createall.db'}"
    monkeypatch.setenv("MPAN_DB_URL", url_a)
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "head")

    from sqlalchemy import create_engine
    engine_b = create_engine(url_b, future=True)
    Base.metadata.create_all(engine_b)
    engine_b.dispose()

    def snapshot(path):
        con = sqlite3.connect(str(path))
        try:
            out = {}
            for table in ("api_keys", "api_key_accounts", "api_audit"):
                out[table] = {
                    "cols": [(r[1], r[2].upper(), bool(r[3]), r[4], r[5])
                             for r in con.execute(f"PRAGMA table_info({table})")],
                    "indexes": sorted((r[1], bool(r[2]), r[3])
                                      for r in con.execute(f"PRAGMA index_list({table})")),
                }
            return out
        finally:
            con.close()

    a, b = snapshot(tmp_path / "via_alembic.db"), snapshot(tmp_path / "via_createall.db")
    assert a == b


# ---------------------------------------------------------------- token 与 HMAC
def test_create_returns_token_once_and_stores_only_hash(two_accounts):
    from mpan.api_keys import key_hmac
    acc, _ = two_accounts
    row, token = _create(acc.id)
    assert token.startswith("mpa_") and token.count("_") >= 2
    assert 8 <= len(row.key_id) <= 12
    assert hmac_mod.compare_digest(row.secret_hash, key_hmac(token.split("_", 2)[2]))
    assert token.split("_", 2)[2] not in row.secret_hash      # 存的是 HMAC，不是明文/普通 sha
    # 模型没有存明文的列
    assert not any("secret" == c.name for c in ApiKey.__table__.columns)


def _create(acc_id, **kw):
    from mpan.api_keys import create_api_key
    return create_api_key("公文写作系统", [acc_id], **kw)


@pytest.mark.parametrize("token", ["", "garbage", "mpa_", "mpa_onlykid", "mpa_kid_",
                                   "mpa_nothing_here"])
def test_authenticate_rejects_malformed_tokens(two_accounts, token):
    from mpan.api_keys import authenticate
    acc, _ = two_accounts
    _create(acc.id)
    assert authenticate(token) is None


def test_authenticate_happy_path_wrong_secret_and_revoked(two_accounts):
    from mpan.api_keys import authenticate, revoke_api_key
    acc, _ = two_accounts
    row, token = _create(acc.id)
    got = authenticate(token)
    assert got is not None
    key_row, scope = got
    assert key_row.key_id == row.key_id and scope == [acc.id]
    kid, _, secret = token.partition("_")
    kid = kid[len("mpa_"):]
    bad = token[:-1] + ("A" if token[-1] != "A" else "B")
    assert authenticate(bad) is None
    assert authenticate("mpa_" + "k" * 10 + "_" + "s" * 43) is None
    revoke_api_key(row.key_id)
    assert authenticate(token) is None
    with session() as s:
        r = s.query(ApiKey).filter_by(key_id=row.key_id).first()
        assert r.revoked_at is not None


def test_token_with_underscore_in_secret_parses(account):
    from mpan.api_keys import authenticate, create_api_key
    # urlsafe secret 允许包含 '_'：解析必须用 partition 而不是 split('_')
    row, _ = create_api_key("t", [account.id])
    forged = f"mpa_{row.key_id}_a_b_c"       # 没有对应 HMAC，必须拒绝且不抛异常
    assert authenticate(forged) is None


def test_key_ids_are_unique_across_creations(two_accounts):
    acc, _ = two_accounts
    r1, _ = _create(acc.id)
    r2, _ = _create(acc.id)
    assert r1.key_id != r2.key_id


def test_create_requires_label_and_scope(two_accounts):
    from mpan.api_keys import create_api_key
    acc, _ = two_accounts
    with pytest.raises(ValueError):
        create_api_key("", [acc.id])
    with pytest.raises(ValueError):
        create_api_key("x", [])


# ---------------------------------------------------------------- 作用域与吊销
def test_scope_edit_takes_effect_immediately(two_accounts):
    from mpan.api_keys import authenticate, set_api_key_accounts
    acc, other = two_accounts
    row, token = _create(acc.id)
    set_api_key_accounts(row.key_id, [acc.id, other.id])
    _, scope = authenticate(token)
    assert sorted(scope) == sorted([acc.id, other.id])
    set_api_key_accounts(row.key_id, [other.id])
    _, scope = authenticate(token)
    assert scope == [other.id]
    set_api_key_accounts(row.key_id, [])
    _, scope = authenticate(token)
    assert scope == []                        # API 层负责把空作用域转成 403


def test_quota_exempt_flag_persists(two_accounts):
    acc, _ = two_accounts
    row, _ = _create(acc.id, quota_exempt=True)
    with session() as s:
        assert s.query(ApiKey).filter_by(key_id=row.key_id).first().quota_exempt is True


def test_revoke_is_idempotent(two_accounts):
    from mpan.api_keys import revoke_api_key
    acc, _ = two_accounts
    row, _ = _create(acc.id)
    revoke_api_key(row.key_id)
    revoke_api_key(row.key_id)                # 第二次不抛错
    revoke_api_key("nonexistent")             # 未知 key_id 也不抛错


def test_cascade_delete_account_and_key(two_accounts):
    acc, other = two_accounts
    row, _ = _create(other.id)
    with session() as s:
        s.query(Account).filter_by(id=other.id).delete()
        s.commit()
    with session() as s:
        assert s.query(ApiKeyAccount).filter_by(api_key_id=row.id).count() == 0
    with session() as s:
        s.add(ApiKeyAccount(api_key_id=row.id, account_id=acc.id))  # 重新挂一条
        s.commit()
    with session() as s:
        s.query(ApiKey).filter_by(id=row.id).delete()
        s.commit()
    with session() as s:
        assert s.query(ApiKeyAccount).filter_by(api_key_id=row.id).count() == 0


# ---------------------------------------------------------------- 使用统计缓冲
def test_usage_buffer_flushes_batch(two_accounts):
    from mpan.api_keys import UsageBuffer
    acc, _ = two_accounts
    row, _ = _create(acc.id)
    buf = UsageBuffer(period_s=3600)          # 长窗口：只测手动 flush
    buf.record(row.key_id)
    buf.record(row.key_id)
    buf.record(row.key_id)
    assert buf.should_flush() is False        # 窗口未到、行数未满
    n = buf.flush()
    assert n == 1
    with session() as s:
        r = s.query(ApiKey).filter_by(key_id=row.key_id).first()
        assert r.call_count == 3
        assert r.last_used_at is not None
    assert buf.flush() == 0                   # 空缓冲不写库
    with session() as s:
        assert s.query(ApiKey).filter_by(key_id=row.key_id).first().call_count == 3


def test_usage_buffer_triggers_on_period_or_rows(two_accounts):
    from mpan.api_keys import UsageBuffer
    acc, _ = two_accounts
    row, _ = _create(acc.id)
    row2, _ = _create(acc.id)
    buf = UsageBuffer(period_s=0)             # 立即到期
    buf.record(row.key_id)
    assert buf.should_flush() is True
    assert buf.flush() == 1
    buf2 = UsageBuffer(period_s=3600, max_rows=2)
    buf2.record(row.key_id)
    assert buf2.should_flush() is False
    buf2.record(row2.key_id)
    assert buf2.should_flush() is True        # 达到行数上限
    assert buf2.flush() == 2
