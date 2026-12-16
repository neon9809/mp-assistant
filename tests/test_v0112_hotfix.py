"""AutoClaw 复审 P2 修复（v0.1.12 补丁）：P2-1/2/3/4/5/9/10。

P2-1 小时配额预扣+修正（原子）；P2-2/3 _Window 加锁与空键清理；
P2-4 统计缓冲加锁、flush 失败 merge 回滚不丢并发计数；P2-5 settings.json
损坏时 api_limits 回落默认；P2-9 语料字数统计；P2-10 写引擎 busy_timeout 显式。
"""
import datetime as dt
import threading

import pytest


@pytest.fixture()
def quota_app():
    from mpan.api import create_app
    app = create_app(flush_interval=9999)
    return app


# ---------------------------------------------------------------- P2-1 配额预扣修正
def test_hour_quota_reserve_finalize_is_exact(quota_app):
    quota = quota_app.state.quota
    # 配额 25：预扣 20 交付 5，修正后已计 5——不是 20
    assert quota.reserve("k", 20, 25) == (None, 20)
    quota.finalize("k", 20, 5)
    assert quota._counts["k"][1] == 5
    # 剩余 20：再预扣 20 即满
    assert quota.reserve("k", 20, 25) == (None, 20)
    assert quota._counts["k"][1] == 25
    # 满额后拒绝（返回等待秒数、预扣 0）
    wait, taken = quota.reserve("k", 20, 25)
    assert wait is not None and wait >= 1 and taken == 0
    assert quota._counts["k"][1] == 25                # 账面精确，无漂移


def test_hour_quota_reserve_stops_at_limit(quota_app):
    """剩余配额不足一页时按剩余预扣放行本次，下一页 429。"""
    quota = quota_app.state.quota
    assert quota.reserve("k", 20, 25) == (None, 20)
    quota.finalize("k", 20, 20)                       # 实际交付 20
    assert quota.reserve("k", 20, 25) == (None, 5)    # 剩 5：预扣 5 放行
    quota.finalize("k", 5, 5)
    wait, taken = quota.reserve("k", 20, 25)
    assert wait is not None and taken == 0


def test_full_flow_reserves_before_minute_and_finalizes(account):
    """HTTP 全流程：full 请求预扣后即使被分钟限流拒绝也退回预扣。"""
    from fastapi.testclient import TestClient

    from mpan.api import create_app
    from mpan.api_keys import create_api_key
    from mpan.config import save_settings
    from mpan.db import Article, init_db, session

    init_db()
    with session() as s:
        s.add(Article(account_id=account.id, msgid="seed-1", title="校园",
                      body_text="校园正文", publish_date=dt.date(2026, 6, 1), url="u"))
        s.commit()
    save_settings({"api": {"rate_limit_per_minute": 1, "full_hourly_quota": 500}})
    row, token = create_api_key("预扣退回", [account.id])
    app = create_app(flush_interval=9999)
    client = TestClient(app)
    hdrs = {"Authorization": f"Bearer {token}"}
    assert client.get("/api/v1/search", params={"q": "校园", "content": "full"},
                      headers=hdrs).status_code == 200
    r2 = client.get("/api/v1/search", params={"q": "校园", "content": "full"},
                    headers=hdrs)
    assert r2.status_code == 429                      # 分钟限流（1 次/分）
    assert app.state.quota._counts.get(row.key_id, (None, 0))[1] <= 1   # 预扣已退回


# ---------------------------------------------------------------- P2-2/3 窗口加锁与空键清理
def test_window_is_threadsafe_and_records_all():
    from mpan.api import _Window
    w = _Window(window_s=60)

    def hammer():
        for _ in range(500):
            w.check("k", 10 ** 9)

    threads = [threading.Thread(target=hammer) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sum(len(dq) for dq in w._hits.values()) == 20 * 500


def test_window_drops_empty_keys():
    import time as _t

    from mpan.api import _Window
    w = _Window(window_s=0.05)
    w.record("gone")
    _t.sleep(0.1)
    assert w.peek("gone", 10) is None
    assert "gone" not in w._hits                      # 空键被清，不无界增长


# ---------------------------------------------------------------- P2-4 缓冲加锁与 merge 回滚
def test_usage_buffer_threadsafe_record(account):
    from mpan.api_keys import UsageBuffer, create_api_key
    row, _ = create_api_key("stress", [account.id])
    buf = UsageBuffer(period_s=3600)

    def hammer():
        for _ in range(500):
            buf.record(row.key_id)

    threads = [threading.Thread(target=hammer) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert buf.flush() == 1
    from mpan.db import ApiKey, session
    with session() as s:
        assert s.query(ApiKey).filter_by(key_id=row.key_id).first().call_count == 20 * 500


def test_flush_failure_merges_back_concurrent_records(account, monkeypatch):
    """flush 写库失败时，失败期间新 record 的计数不得被整体覆盖丢弃。"""
    from mpan import api_keys as ak
    from mpan.api_keys import UsageBuffer, create_api_key
    from mpan.db import ApiKey
    from mpan.db import session as real_session
    row, _ = create_api_key("merge", [account.id])

    calls = {"n": 0}

    def flaky_session():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db busy")
        return real_session()

    buf = UsageBuffer(period_s=3600)
    buf.record(row.key_id)
    monkeypatch.setattr(ak, "session", flaky_session)
    with pytest.raises(RuntimeError):
        buf.flush()
    buf.record(row.key_id)                            # 失败期间的新计数
    buf.record(row.key_id)
    assert buf.flush() == 1                           # 修好后一次落库
    with real_session() as s:
        assert s.query(ApiKey).filter_by(key_id=row.key_id).first().call_count == 3


def test_audit_buffer_flush_failure_merges(account, monkeypatch):
    from mpan import api_keys as ak
    from mpan.api_keys import AuditBuffer
    from mpan.db import ApiAudit
    from mpan.db import session as real_session
    buf = AuditBuffer()
    buf.record("kid", full_articles=2)
    calls = {"n": 0}

    def flaky_session():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("busy")
        return real_session()

    monkeypatch.setattr(ak, "session", flaky_session)
    with pytest.raises(RuntimeError):
        buf.flush()
    buf.record("kid", full_articles=1)
    buf.flush()
    with session_ok() as s:
        row = s.query(ApiAudit).filter_by(key_id="kid").first()
        assert row.calls == 2 and row.full_articles == 3


def session_ok():
    from mpan.db import session
    return session()


# ---------------------------------------------------------------- P2-5 损坏配置回落
def test_api_limits_falls_back_when_settings_corrupted():
    from mpan.api_keys import api_limits
    from mpan.config import _settings_path, save_settings
    save_settings({"api": {"rate_limit_per_minute": 300}})
    _settings_path().write_text("{broken json", encoding="utf-8")
    assert api_limits() == {"rate_limit_per_minute": 150, "full_hourly_quota": 500}


# ---------------------------------------------------------------- P2-10 写引擎 busy_timeout
def test_write_engine_busy_timeout_explicit():
    """db.py 的默认（写）引擎必须显式 connect_args timeout。源码锁定。"""
    from conftest import PROJECT_ROOT
    src = (PROJECT_ROOT / "mpan" / "db.py").read_text(encoding="utf-8")
    assert 'connect_args={"timeout": 5.0}' in src, "默认写引擎需显式 connect_args timeout"


def test_concurrent_write_tx_and_search_smoke(account):
    """worker 持写事务进行中，检索（只读连接）不受阻；flush 遇 busy 失败不丢数，
    事务释放后统计落库成功。"""
    from fastapi.testclient import TestClient

    from mpan.api import create_app
    from mpan.api_keys import create_api_key
    from mpan.db import ApiKey, Article, init_db, session

    init_db()
    with session() as s:
        s.add(Article(account_id=account.id, msgid="seed-1", title="校园",
                      body_text="校园正文", publish_date=dt.date(2026, 6, 1), url="u"))
        s.commit()
    row, token = create_api_key("并发冒烟", [account.id])
    app = create_app(flush_interval=9999)
    client = TestClient(app)

    hold = session()                                  # 模拟 worker 持写事务（未提交）
    hold.add(Article(account_id=account.id, msgid="hold-1", title="占位",
                     publish_date=dt.date(2026, 6, 3), url="u"))
    hold.flush()                                      # 拿到写锁

    r = client.get("/api/v1/search", params={"q": "校园"},
                   headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200                       # 只读检索不受写锁影响

    app.state.usage.record(row.key_id)
    app.state.audit.record(row.key_id, 0)
    try:
        app.state.flusher.flush_now()                 # 写锁被持有：busy 5s 后失败或排队成功
    except Exception:
        pass                                          # 失败必须回缓冲（merge 行为）
    hold.rollback()
    hold.close()
    app.state.flusher.flush_now()                     # 释放后成功落库
    with session() as s:
        assert s.query(ApiKey).filter_by(key_id=row.key_id).first().call_count >= 1


# ---------------------------------------------------------------- P2-9 语料字数
def test_corpus_chars_counts_body_length(account):
    from mpan.db import Article, corpus_chars, session
    with session() as s:
        s.add(Article(account_id=account.id, msgid="seed-1", title="校园",
                      body_text="校园正文", publish_date=dt.date(2026, 6, 1), url="u"))
        s.commit()
    assert corpus_chars(account.id) == 4
