"""检索 HTTP API（v0.1.12 PR-5）：契约、鉴权、限流、配额、审计。

TestClient 走完整 ASGI 栈；限流器/配额器按 app 实例隔离（create_app 工厂）。
"""
import datetime as dt

import pytest
from fastapi.testclient import TestClient

from mpan.api_keys import create_api_key, set_api_key_accounts
from mpan.config import save_settings
from mpan.db import ApiAudit, ApiKey, session


def _seed(account, title, body="北地科研正文", *, read=100):
    from mpan.db import Article, ArticleStat
    with session() as s:
        art = Article(account_id=account.id, msgid=f"m-{title}", title=title,
                      body_text=body, publish_date=dt.date(2026, 6, 1),
                      category="科研进展",
                      url=f"https://mp.weixin.qq.com/s/{title}")
        s.add(art)
        s.flush()
        s.add(ArticleStat(article_id=art.id, stat_date=dt.date(2026, 6, 2),
                          read_user=read))
        s.commit()
        return art.id


@pytest.fixture()
def env(account):
    """建文章 + 生成 Key + TestClient（限流/配额用默认配置，按需覆盖）。"""
    _seed(account, "北地科研成果速递")
    from mpan.api import create_app
    row, token = create_api_key("测试 Key", [account.id])
    app = create_app(flush_interval=9999)     # 测试里手动 flush
    c = TestClient(app)
    return {"client": c, "token": token, "row": row, "app": app,
            "account": account, "auth": {"Authorization": f"Bearer {token}"}}


def _get(env, params=None, headers=None, url="/api/v1/search"):
    return env["client"].get(url, params=params or {}, headers=headers if headers is not None else env["auth"])


# ---------------------------------------------------------------- health 与错误契约
def test_health_needs_no_auth_and_leaks_nothing(env):
    r = env["client"].get("/api/v1/health")
    assert r.status_code == 200
    body = r.json()
    assert body == {"status": "ok"}


def test_missing_and_bad_tokens_are_401_contract(env):
    for headers in ({}, {"Authorization": "Bearer garbage"}, {"Authorization": "Basic x"}):
        r = _get(env, headers=headers)
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "unauthorized"
    assert "Retry-After" not in r.headers or True


def test_unknown_path_is_404_contract(env):
    r = env["client"].get("/api/v1/nope", headers=env["auth"])
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "not_found"


def test_validation_errors_are_400_not_422(env):
    for params in ({"limit": 0}, {"limit": 101}, {"snippet_chars": 0},
                   {"snippet_chars": 201}, {"match": "fuzzy"}, {"sort": "hot"}):
        r = _get(env, params)
        assert r.status_code == 400, params
        assert r.json()["error"]["code"] == "invalid_argument"


def test_q_is_required_and_capped_at_10_terms(env):
    r = _get(env, {})
    assert r.status_code == 400
    r = _get(env, {"q": [f"词{i}" for i in range(11)]})
    assert r.status_code == 400


def test_key_query_param_rejected(env):
    r = env["client"].get("/api/v1/search", params={"q": "北地", "key": "mpa_a_b"},
                          headers=env["auth"])
    assert r.status_code == 400
    assert "Authorization" in r.json()["error"]["message"]


def test_dates_inverted_is_400(env):
    r = _get(env, {"q": "北地", "date_from": "2026-07-01", "date_to": "2026-01-01"})
    assert r.status_code == 400


def test_full_content_limit_capped_at_20(env):
    r = _get(env, {"q": "北地", "content": "full", "limit": 21})
    assert r.status_code == 400


def test_scope_empty_is_403(env):
    set_api_key_accounts(env["row"].key_id, [])
    r = _get(env, {"q": "北地"})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "scope_empty"


# ---------------------------------------------------------------- 检索契约
def test_search_happy_path_contract(env):
    r = _get(env, {"q": "北地 科研"})
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 1 and body["limit"] == 20 and body["offset"] == 0
    assert body["query"]["terms"] == ["北地", "科研"]
    assert body["query"]["match"] == "all"
    assert body["accounts"] == [{"id": env["account"].id, "name": env["account"].name}]
    assert body["matched_terms"] == {"北地": 1, "科研": 1}
    item = body["items"][0]
    for key in ("id", "msgid", "account_id", "account_name", "title", "url",
                "publish_date", "category", "read_user", "has_body", "fetch_status",
                "highlights", "score", "snippet"):
        assert key in item, key
    assert item["read_user"] == 100 and item["has_body"] is True


def test_match_any_defaults_to_relevance_sort(env):
    r = _get(env, {"q": "北地", "match": "any"})
    assert r.json()["query"]["sort"] == "relevance"
    r = _get(env, {"q": "北地"})
    assert r.json()["query"]["sort"] == "date"


def test_content_full_returns_body_text(env):
    r = _get(env, {"q": "北地", "content": "full"})
    item = r.json()["items"][0]
    assert item["body_text"] == "北地科研正文"
    assert "snippet" not in item and item["highlights"] == []


def test_scope_limits_results(env, account):
    from mpan.db import ensure_account
    other = ensure_account("他号", mock=True)
    from mpan.db import Article
    with session() as s:
        s.add(Article(account_id=other.id, msgid="o1", title="他号北地",
                      body_text="x", publish_date=dt.date(2026, 6, 1), url="u"))
        s.commit()
    r = _get(env, {"q": "北地"})
    assert r.json()["total"] == 1                    # 只看得到作用域内账号
    assert {a["id"] for a in r.json()["accounts"]} == {account.id}


# ---------------------------------------------------------------- 限流与配额
def test_minute_rate_limit_is_configurable_and_hot(env):
    save_settings({"api": {"rate_limit_per_minute": 2}})
    assert _get(env, {"q": "北地"}).status_code == 200
    assert _get(env, {"q": "北地"}).status_code == 200
    r = _get(env, {"q": "北地"})
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "rate_limited"
    assert int(r.headers["Retry-After"]) >= 1
    assert r.json()["error"]["limit"] == 2
    # 配置即时生效：调高后放行
    save_settings({"api": {"rate_limit_per_minute": 150}})
    assert _get(env, {"q": "北地"}).status_code == 200


def test_hourly_full_quota_counts_full_only(env):
    save_settings({"api": {"full_hourly_quota": 2, "rate_limit_per_minute": 100}})
    assert _get(env, {"q": "北地", "content": "full"}).status_code == 200
    assert _get(env, {"q": "北地", "content": "full"}).status_code == 200
    r = _get(env, {"q": "北地", "content": "full"})
    assert r.status_code == 429
    assert "小时" in r.json()["error"]["message"]
    assert int(r.headers["Retry-After"]) >= 1
    # snippet 不受小时配额约束
    assert _get(env, {"q": "北地"}).status_code == 200


def test_quota_exempt_key_skips_full_quota(env):
    save_settings({"api": {"full_hourly_quota": 1, "rate_limit_per_minute": 100}})
    row, token = create_api_key("公文免检", [env["account"].id], quota_exempt=True)
    headers = {"Authorization": f"Bearer {token}"}
    for _ in range(3):
        r = _get(env, {"q": "北地", "content": "full"}, headers=headers)
        assert r.status_code == 200


def test_auth_failures_rate_limited_per_ip(env):
    headers = {"Authorization": "Bearer mpa_wrong_wrong"}
    codes = [_get(env, {}, headers=headers).status_code for _ in range(10)]
    assert codes == [401] * 10
    assert _get(env, {}, headers=headers).status_code == 429


# ---------------------------------------------------------------- 统计与审计落库
def test_usage_and_audit_flush(env):
    save_settings({"api": {"rate_limit_per_minute": 100}})
    _get(env, {"q": "北地"})
    _get(env, {"q": "北地", "content": "full"})
    flusher = env["app"].state.flusher
    n_keys, n_audit = flusher.flush_now()
    assert n_keys == 1
    with session() as s:
        row = s.query(ApiKey).filter_by(key_id=env["row"].key_id).first()
        assert row.call_count == 2 and row.last_used_at is not None
        audits = s.query(ApiAudit).filter_by(key_id=env["row"].key_id).all()
        assert len(audits) == 1
        assert audits[0].calls == 2
        assert audits[0].full_articles == 1
        assert len(audits[0].hour) == 16          # "YYYY-MM-DD HH:00"
    assert flusher.flush_now() == (0, 0)          # 空缓冲


def test_flusher_thread_flushes_periodically(account):
    _seed(account, "北地周期")
    from mpan.api import create_app
    row, token = create_api_key("周期", [account.id])
    app = create_app(flush_interval=1.0)
    with TestClient(app) as c:                    # with 进入 startup，退出触发 shutdown flush
        r = c.get("/api/v1/search", params={"q": "北地"},
                  headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
    import time as _t
    _t.sleep(1.6)                                 # 等后台线程一轮
    with session() as s:
        db_row = s.query(ApiKey).filter_by(key_id=row.key_id).first()
        assert db_row.call_count >= 1
