"""大屏（v0.1.14）：主题包加载/校验/回退、服务鉴权契约、数据聚合口径、行为配置合并。

TestClient 走完整 ASGI 栈；数据用确定性 Mock 同步灌入，口径断言对齐看板既有函数。
"""
from __future__ import annotations

import json

import pytest
from conftest import HORIZON, PROJECT_ROOT, PUB_START, make_client, run_sync
from fastapi.testclient import TestClient

from mpan.bigscreen import bs_conf, create_app, ensure_token
from mpan.bigscreen_pack import BUILT_IN, DEFAULT_THEME_NAME, ensure_factory_theme, list_themes, load_theme
from mpan.config import load_config, save_settings

TOKEN = "test-token-abc"


# ---------------------------------------------------------------- 主题包
def _write_settings(**bigscreen):
    from mpan.config import load_settings
    data = load_settings()
    data["bigscreen"] = bigscreen
    save_settings(data)


@pytest.fixture()
def token_env():
    _write_settings(token=TOKEN)
    return create_app()


def test_builtin_matches_factory_file():
    """内置 BUILT_IN 与出厂 themes/mp-dark.json 归一后必须一致（双源对账，防漂移）。"""
    from mpan.bigscreen_pack import _normalize
    raw = json.loads((PROJECT_ROOT / "themes" / "mp-dark.json").read_text(encoding="utf-8"))
    errors: list = []
    norm = _normalize(raw, errors)
    assert norm is not None, errors
    assert norm == BUILT_IN


def test_load_theme_user_override_and_list():
    """data/themes/<name>.json 优先于出厂文件；list_themes 去重且始终含默认主题。"""
    ensure_factory_theme()
    user = json.loads(json.dumps(BUILT_IN))
    user["tokens"]["accent"] = "#123456"
    from mpan.config import _root
    user_dir = _root() / "data" / "themes"
    user_dir.mkdir(parents=True, exist_ok=True)
    (user_dir / "mp-dark.json").write_text(json.dumps(user, ensure_ascii=False), encoding="utf-8")
    theme, source, _ = load_theme("mp-dark")
    assert source == "user"
    assert theme["tokens"]["accent"] == "#123456"
    names = {t["name"] for t in list_themes()}
    assert "mp-dark" in names


def test_invalid_theme_falls_back_to_builtin():
    _write_settings(token=TOKEN)
    from mpan.config import _root
    bad_dir = _root() / "data" / "themes"
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "bad.json").write_text('{"schema": "wrong", "name": "bad"}', encoding="utf-8")
    theme, source, errors = load_theme("bad")
    assert source == "builtin"
    assert theme["name"] == DEFAULT_THEME_NAME
    assert errors


def test_theme_name_rejects_path_traversal():
    theme, source, _ = load_theme("../../etc/passwd")
    assert source == "builtin"
    theme2, source2, _ = load_theme("mp dark")
    assert source2 == "builtin"


def test_ensure_factory_theme_lands_copy():
    from mpan.config import _root
    target = _root() / "data" / "themes" / "mp-dark.json"
    assert not target.exists()
    ensure_factory_theme()
    assert target.exists()
    data = json.loads(target.read_text(encoding="utf-8"))
    assert data["schema"] == BUILT_IN["schema"]
    ensure_factory_theme()          # 幂等：已存在不覆盖
    assert target.exists()


def test_layout_tiers_sorted_and_lenient():
    from mpan.bigscreen_pack import _normalize_layout
    raw = {"tiers": [
        {"id": "wide", "min_ar": 2.1, "max_ar": 3.7, "grid": "quad"},
        {"id": "squarish", "max_ar": 1.5, "grid": "quad-2x2"},
        {"id": "broken", "min_ar": 9.9, "max_ar": 1.0},      # min>max → 跳过
        "not-a-dict",                                        # 非对象 → 跳过
    ]}
    out = _normalize_layout(raw, [])
    ids = [t["id"] for t in out["tiers"]]
    assert ids == ["squarish", "wide"]


# ---------------------------------------------------------------- 配置合并
def test_bs_conf_defaults_and_merge():
    cfg = load_config()
    conf = bs_conf(cfg)
    assert conf["refresh_seconds"] == 30
    assert conf["carousel_seconds"] == 15
    assert conf["night_dim_start"] == "22:00"
    assert conf["active_theme"] == DEFAULT_THEME_NAME
    # settings.json 覆盖
    _write_settings(refresh_seconds=60)
    conf2 = bs_conf(load_config())
    assert conf2["refresh_seconds"] == 60
    assert conf2["carousel_seconds"] == 15   # 未覆盖键保持默认


# ---------------------------------------------------------------- 服务契约
def test_health_open_and_bad_token_401_contract(token_env):
    with TestClient(token_env) as c:      # 上下文进入触发 lifespan（init_db 建库）
        r = c.get("/api/v1/health")
        assert r.status_code == 200
        assert r.json() == {"status": "ok", "service": "bigscreen"}

        for headers, params in (({}, {}), ({"Authorization": "Bearer wrong"}, {}),
                                ({"Authorization": "Basic x"}, {})):
            r = c.get("/api/v1/bs/data", headers=headers, params=params)
            assert r.status_code == 401
            assert r.json()["error"]["code"] == "unauthorized"


def test_data_and_theme_auth_via_query_and_bearer(token_env):
    with TestClient(token_env) as c:
        r = c.get("/api/v1/bs/data", params={"token": TOKEN})
        assert r.status_code == 200
        body = r.json()
        assert body["empty"] is True          # 空库 → 空载荷
        for key in ("account", "as_of", "generated_at", "kpi", "trend", "lifecycle",
                    "channels", "tops", "ticker", "last_sync", "playback"):
            assert key in body
        pb = body["playback"]
        assert pb["refresh_seconds"] == 30 and pb["carousel_seconds"] == 15
        assert pb["night_dim_start"] == "22:00"

        r2 = c.get("/api/v1/bs/theme", headers={"Authorization": f"Bearer {TOKEN}"})
        assert r2.status_code == 200
        tj = r2.json()
        assert tj["theme"]["schema"] == BUILT_IN["schema"]
        assert tj["name"] == DEFAULT_THEME_NAME


def test_page_served_with_token_and_rejected_without(token_env):
    with TestClient(token_env) as c:
        r = c.get("/bigscreen", params={"token": TOKEN})
        assert r.status_code == 200
        assert "公众号运营数据大屏" in r.text
        assert c.get("/bigscreen").status_code == 401


def test_static_echarts_vendored(token_env):
    """echarts.min.js 必须随包分发（大屏不依赖 CDN）。"""
    with TestClient(token_env) as c:
        r = c.get("/static/lib/echarts.min.js")
        assert r.status_code == 200
        assert len(r.content) > 500000
        assert b"Apache Software Foundation" in r.content[:600]


def test_ensure_token_persists_and_is_stable():
    from mpan.config import load_settings
    t1 = ensure_token()
    assert t1
    assert load_settings()["bigscreen"]["token"] == t1
    assert ensure_token() == t1           # 已有则不覆盖


# ---------------------------------------------------------------- 数据聚合
@pytest.fixture()
def seeded(account):
    run_sync(account, make_client(), start=PUB_START, end=HORIZON)
    return account


def test_collect_shapes(seeded):
    from mpan.bigscreen_data import collect
    from mpan.db import session
    with session() as s:
        payload = collect(s, seeded)
    assert payload["empty"] is False
    assert payload["account"]["id"] == seeded.id
    assert payload["as_of"]  # mock 同步后有快照
    assert len(payload["kpi"]) == 6
    keys = {c["key"] for c in payload["kpi"]}
    assert keys == {"total", "g1", "g7", "posts", "posts30", "finish"}
    assert all(c["value"] >= 0 for c in payload["kpi"])
    assert len(payload["trend"]) == 30
    assert {"date", "reads", "posts"} == set(payload["trend"][0].keys())
    assert {c["name"] for c in payload["channels"]} == {"订阅触达", "社交裂变", "算法与搜索", "其他"}
    assert [b["kind"] for b in payload["tops"]] == ["total", "growth", "finish"]
    for b in payload["tops"]:
        assert len(b["items"]) <= 10
        for it in b["items"]:
            assert "title" in it and "value" in it
    assert len(payload["ticker"]) <= 10
    assert payload["last_sync"].get("status") in {"success", "partial"}


def test_data_endpoint_with_seeded_db(seeded, token_env):
    with TestClient(token_env) as c:
        r = c.get("/api/v1/bs/data", params={"token": TOKEN})
        assert r.status_code == 200
        body = r.json()
        assert body["empty"] is False
        assert body["account"]["name"] == seeded.name
        assert body["kpi"] and body["trend"]


# ---------------------------------------------------------------- 管理面板「大屏」
def test_admin_bigscreen_panel_renders(account, monkeypatch, unlock_admin):
    """选「大屏」任务：面板渲染无异常、有地址与保存按钮（服务未运行时显示提示）。"""
    from conftest import PROJECT_ROOT
    from streamlit.testing.v1 import AppTest
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / "app"))
    app = AppTest.from_string("""
from admin_ui import render_admin_dialog
from mpan.config import load_config
render_admin_dialog("测试号", load_config())
""")
    at = unlock_admin(app.run())
    assert not at.exception, at.exception
    at.radio(key="admin_task").set_value("大屏").run()
    assert not at.exception, at.exception
    body = "\n".join(str(x.value) for x in list(at.markdown) + list(at.subheader) + list(at.caption))
    assert "大屏" in body
    assert at.button(key="bs_reset_token")
    assert any(b.label == "保存大屏配置" for b in at.button)   # 1.50 AppTest 无 .form 访问器


def test_data_endpoint_uses_display_alias(seeded, token_env):
    """页头账号名与看板横幅同口径：settings 别名优先，否则内部名（服务层解析）。"""
    from mpan.config import load_settings
    data = load_settings()
    data["accounts"] = {"测试号": {"display_name": "别名展示"}}
    save_settings(data)
    with TestClient(token_env) as c:
        body = c.get("/api/v1/bs/data", params={"token": TOKEN}).json()
        assert body["account"]["name"] == "别名展示"
        assert body["empty"] is False
        assert body["account"]["id"] == seeded.id


# ---------------------------------------------------------------- 复审修补回归
def test_non_ascii_token_is_401_not_500(token_env):
    """compare_digest 走 bytes：query 带非 ASCII 也必须出 401 契约（P2-5）。"""
    with TestClient(token_env) as c:
        r = c.get("/api/v1/bs/data", params={"token": "测试令牌"})
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "unauthorized"


def test_normalize_layout_rejects_dirty_font_grid_cards():
    """归一输出必须干净：font 白名单重建、grid 枚举、kpi_max_cards 范围（P2-3）。"""
    from mpan.bigscreen_pack import _normalize_layout
    raw = {"tiers": [{"id": "standard", "min_ar": 1.5, "max_ar": 2.1,
                      "grid": "bogus", "kpi_max_cards": 99,
                      "font": {"chart_base_px": 999, "evil": 1}}]}
    errors: list = []
    out = _normalize_layout(raw, errors)
    tier = out["tiers"][0]
    assert tier["grid"] == "three-col"
    assert tier["kpi_max_cards"] == 6
    assert tier["font"] == {}
    assert any("grid" in e for e in errors)


def test_health_urls_default_and_override():
    """探测候选表：缺省 本机→compose 服务名；health_url 非空则只用它（P1-1）。"""
    from mpan.bigscreen import DEFAULT_HEALTH_URLS, bigscreen_health_urls
    assert bigscreen_health_urls({}) == DEFAULT_HEALTH_URLS
    assert len(DEFAULT_HEALTH_URLS) == 2
    assert any("bigscreen:8503" in u for u in DEFAULT_HEALTH_URLS)
    assert bigscreen_health_urls({"bigscreen": {"health_url": "http://probe:9/api"}}) == ("http://probe:9/api",)


def test_ensure_factory_theme_survives_corrupt_factory(tmp_path):
    """出厂主题文件损坏时落地内置默认，服务不崩（P2-4）。"""
    import json as _json

    from mpan.bigscreen_pack import BUILT_IN, DEFAULT_THEME_NAME
    from mpan.config import _root
    factory = _root() / "themes" / f"{DEFAULT_THEME_NAME}.json"
    factory.parent.mkdir(parents=True, exist_ok=True)
    factory.write_text("{ broken json", encoding="utf-8")
    target = _root() / "data" / "themes" / f"{DEFAULT_THEME_NAME}.json"
    if target.exists():
        target.unlink()
    ensure_factory_theme()
    data = _json.loads(target.read_text(encoding="utf-8"))     # 落地的是内置默认的序列化
    assert data["schema"] == BUILT_IN["schema"]
