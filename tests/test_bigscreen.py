"""大屏（v0.1.14）：主题包加载/校验/回退、服务鉴权契约、数据聚合口径、行为配置合并。

TestClient 走完整 ASGI 栈；数据用确定性 Mock 同步灌入，口径断言对齐看板既有函数。
"""
from __future__ import annotations

import datetime as dt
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


def test_all_factory_themes_valid_and_named():
    """出厂 themes/*.json 全部可归一（新主题省略 layout 时继承内置档位/字号）。"""
    from mpan.bigscreen_pack import _normalize
    expected = {"mp-dark", "mp-obsidian", "mp-violet", "mp-warm", "mp-wechat"}
    names = {p.stem for p in (PROJECT_ROOT / "themes").glob("*.json")}
    assert expected <= names
    for path in sorted((PROJECT_ROOT / "themes").glob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        errors: list = []
        norm = _normalize(raw, errors)
        assert norm is not None, (path.name, errors)
        assert not errors, (path.name, errors)
        assert norm["name"] == path.stem
        assert norm["layout"] == BUILT_IN["layout"], path.name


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
    # 无 single-col 档时自动补出厂 portrait，并把旧的开放低端档下界收到 0.9（P2-12）
    assert ids == ["portrait", "squarish", "wide"]
    sq = [t for t in out["tiers"] if t["id"] == "squarish"][0]
    assert sq["min_ar"] == 0.9


# ---------------------------------------------------------------- 配置合并
def test_bs_conf_defaults_and_merge():
    cfg = load_config()
    conf = bs_conf(cfg)
    assert conf["refresh_seconds"] == 300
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
        for key in ("account", "as_of", "generated_at", "empty", "status", "kpi",
                    "secondary", "trend", "trend_meta", "lifecycle", "lifecycle_early",
                    "channels", "channels_previous", "channels_trend", "categories",
                    "keywords", "month_keywords", "tops", "ticker", "last_sync", "playback"):
            assert key in body
        assert "scenes_note" not in body
        pb = body["playback"]
        assert pb["refresh_seconds"] == 300 and pb["carousel_seconds"] == 15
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
    assert "scenes_note" not in payload

    # 页头状态区：累计阅读 / 发文总数 / 延迟 / 同步
    st = payload["status"]
    assert set(st.keys()) == {"total_reads", "total_posts", "delay_days",
                              "sync_status", "sync_at"}
    assert st["total_reads"] >= 0 and st["total_posts"] > 0

    # KPI 6 张：g1 / g7 / r30 / finish / fans / engage
    assert len(payload["kpi"]) == 6
    assert [c["key"] for c in payload["kpi"]] == ["g1", "g7", "r30",
                                                   "finish", "fans", "engage"]
    for c in payload["kpi"]:
        assert c["value"] is None or c["value"] >= 0
        assert c.get("subtitle")
    by_key = {c["key"]: c for c in payload["kpi"]}
    assert by_key["g7"]["compare"]["prev"] >= 0
    assert by_key["finish"]["n"] >= 0 and "n=" in by_key["finish"]["subtitle"]
    assert "发文" in by_key["r30"]["subtitle"] and "篇均" in by_key["r30"]["subtitle"]

    # 次级指标条
    sec = {x["key"]: x for x in payload["secondary"]}
    assert set(sec.keys()) == {"delivery", "activetime", "subscribe", "fans_source"}

    # 趋势：30 天，含每日净增粉丝
    assert len(payload["trend"]) == 30
    assert {"date", "reads", "posts", "fans"} == set(payload["trend"][0].keys())
    assert "negative_revisions" in payload["trend_meta"]

    # 渠道：本期 / 上期 / 近 12 个月
    names = {"订阅触达", "社交裂变", "算法与搜索", "其他"}
    assert {c["name"] for c in payload["channels"]} == names
    assert {c["name"] for c in payload["channels_previous"]} == names
    assert isinstance(payload["channels_trend"], list)
    for row in payload["channels_trend"]:
        assert {"month", "items"} <= set(row.keys())

    # 分类效能 + 热词
    assert isinstance(payload["categories"], list)
    for c in payload["categories"]:
        assert {"name", "posts", "reads", "finish_median", "n"} <= set(c.keys())
    assert isinstance(payload["keywords"], list)
    assert isinstance(payload["month_keywords"], list)

    # 生命周期：样本数 + 分位；未成熟脚注
    for p in payload["lifecycle"]:
        assert {"day", "pct", "n", "p25", "p75"} == set(p.keys())
        assert p["p25"] <= p["pct"] <= p["p75"]
    assert "n_immature" in payload["lifecycle_early"]
    assert "at_days" in payload["lifecycle_early"]
    assert [d["day"] for d in payload["lifecycle_early"]["at_days"]] == [1, 3, 7]

    # 榜单 5 个且顺序固定
    assert [b["kind"] for b in payload["tops"]] == ["growth", "finish", "total",
                                                    "gain", "share"]
    for b in payload["tops"]:
        assert len(b["items"]) <= 10
        for it in b["items"]:
            assert {"title", "value", "url", "date", "unit"} <= set(it.keys())
    finish_note = payload["tops"][1]["note"]
    assert "近 30 天" in finish_note and "阅读≥50" in finish_note
    for it in payload["tops"][1]["items"]:
        assert "base" in it
    for it in payload["tops"][3]["items"]:      # 涨幅榜：最小基数门槛 当前阅读≥500
        assert (it.get("extra") or 0) >= 500

    # 滚动条：最新 10 篇 + 72h 增量 + url + 窗口文案
    assert len(payload["ticker"]) <= 10
    for it in payload["ticker"]:
        assert {"title", "date", "category", "url", "delta_72h", "window"} <= set(it.keys())
    assert payload["last_sync"].get("status") in {"success", "partial"}


def test_collect_aggregates_with_three_target_queries(seeded, monkeypatch):
    """6.2：latest 直接用 rows_all 求和；as_of−1 / −7 / −14 各一次 _totals_at（3 次而非 4 次）。"""
    from mpan import bigscreen_data
    from mpan.db import session
    calls = []
    orig = bigscreen_data._totals_at

    def spy(s, account_id, target):
        calls.append(target)
        return orig(s, account_id, target)

    monkeypatch.setattr(bigscreen_data, "_totals_at", spy)
    with session() as s:
        payload = bigscreen_data.collect(s, seeded)
    assert len(calls) == 3
    as_of = dt.date.fromisoformat(payload["as_of"])
    assert calls == [as_of - dt.timedelta(days=d) for d in (1, 7, 14)]


def test_safe_url_only_http_https():
    from mpan.bigscreen_data import _safe_url
    assert _safe_url("https://mp.weixin.qq.com/s/x") == "https://mp.weixin.qq.com/s/x"
    assert _safe_url("http://example.com/a") == "http://example.com/a"
    assert _safe_url("javascript:alert(1)") == ""
    assert _safe_url("data:text/html,x") == ""
    assert _safe_url("") == ""
    assert _safe_url(None) == ""


def test_fans_window_empty_returns_none():
    """P2-3：daily_account 有历史行但近 7 天窗口为空 → 净增 None（前端显示 —），总粉仍取最近一条。"""
    from mpan.bigscreen_data import _fans_payload
    from mpan.db import DailyAccount, ensure_account, session
    acc = ensure_account("测试号", mock=True)
    s = session()
    try:
        s.add(DailyAccount(account_id=acc.id, ref_date=dt.date(2026, 1, 5),
                           new_user=10, cancel_user=2, cumulate_user=1234))
        s.add(DailyAccount(account_id=acc.id, ref_date=dt.date(2026, 1, 6),
                           new_user=8, cancel_user=1, cumulate_user=1241))
        s.commit()
        res = _fans_payload(s, acc.id, dt.date(2026, 6, 30))
        assert res["has"] is True and res["win_has"] is False
        assert res["net7"] is None and res["new7"] is None and res["cancel7"] is None
        assert res["total"] == 1241
        # 窗口内有数据时正常给出
        res2 = _fans_payload(s, acc.id, dt.date(2026, 1, 6))
        assert res2["win_has"] is True and res2["net7"] == 15
    finally:
        s.close()


def test_daily_read_diff_negative_revisions_in_window():
    """P2-4：meta 区分全查询范围负修订数与展示窗口内负修订数。"""
    from mpan.analysis import daily_read_diff
    from mpan.db import Article, ArticleStat, ensure_account, session
    acc = ensure_account("测试号", mock=True)
    s = session()
    try:
        art = Article(account_id=acc.id, msgid="neg001", title="负修订测试",
                      publish_date=dt.date(2026, 1, 1))
        s.add(art)
        s.flush()
        for d, ru in ((dt.date(2026, 1, 5), 180), (dt.date(2026, 1, 10), 150),
                      (dt.date(2026, 1, 20), 160), (dt.date(2026, 2, 10), 140)):
            s.add(ArticleStat(article_id=art.id, stat_date=d, read_user=ru))
        s.commit()
        _df, meta = daily_read_diff(s, acc.id, dt.date(2026, 2, 1), dt.date(2026, 2, 28))
        assert meta["negative_revisions"] == 2
        assert meta["negative_revisions_in_window"] == 1
    finally:
        s.close()


def test_category_other_name_collision():
    """P2-11：真实分类「其他」已进前 8 时，合并项换名避免重名。"""
    from mpan.bigscreen_data import _category_payload
    from mpan.db import Article, ArticleStat
    rows = []
    for i in range(10):
        name = "其他" if i == 0 else f"分类{i}"
        art = Article(account_id=1, msgid=f"c{i}", title=f"文章{i}",
                      publish_date=dt.date(2026, 6, 1), category=name)
        st = ArticleStat(article_id=i + 1, stat_date=dt.date(2026, 6, 2),
                         read_user=1000 - i * 50, read_finish_rate=0.5)
        rows.append((art, st))
    cats = _category_payload(rows)
    names = [c["name"] for c in cats]
    assert len(cats) == 9
    assert names.count("其他") == 1
    assert names[-1].startswith("其余")


def test_keywords_cached_by_as_of(seeded, monkeypatch):
    """P2-9：同一数据版本第二次调用走缓存，不重复跑关键词聚合。"""
    from mpan import bigscreen_data
    from mpan.analysis import latest_stats
    from mpan.db import session
    calls = {"kw": 0, "month": 0}
    orig_kw = bigscreen_data._keywords_payload
    orig_month = bigscreen_data._month_keywords

    def spy_kw(rows):
        calls["kw"] += 1
        return orig_kw(rows)

    def spy_month(rows, as_of):
        calls["month"] += 1
        return orig_month(rows, as_of)

    monkeypatch.setattr(bigscreen_data, "_keywords_payload", spy_kw)
    monkeypatch.setattr(bigscreen_data, "_month_keywords", spy_month)
    with session() as s:
        rows = latest_stats(s, seeded.id, dt.date(2000, 1, 1), dt.date.today())
        r30 = [r for r in rows if r[0].publish_date >= dt.date(2026, 6, 1)]
        as_of = dt.date(2026, 6, 30)
        a = bigscreen_data._keywords_cached(s, seeded.id, rows, r30, as_of)
        b = bigscreen_data._keywords_cached(s, seeded.id, rows, r30, as_of)
    assert a == b
    assert calls == {"kw": 1, "month": 1}


def test_lifecycle_bundle_matches_wrappers(seeded):
    """P2-9：合并扫描结果与 lifecycle_curve / early_lifecycle 完全一致。"""
    from mpan.analysis import early_lifecycle, lifecycle_bundle, lifecycle_curve
    from mpan.db import session
    with session() as s:
        lc, el = lifecycle_bundle(s, seeded.id, lookback_days=45)
        lc2 = lifecycle_curve(s, seeded.id, lookback_days=45)
        el2 = early_lifecycle(s, seeded.id, lookback_days=45)
    assert lc.equals(lc2)
    assert el.equals(el2)
    assert el.attrs["未成熟文章数"] == el2.attrs["未成熟文章数"]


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
    assert at.number_input(key="bs_font_scale")          # v0.1.16：全局字号倍率输入框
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
    """归一输出必须干净：font 白名单重建、grid 枚举；死键不再穿透（P2-3 / 5.1）。"""
    from mpan.bigscreen_pack import _normalize_layout
    raw = {"tiers": [{"id": "standard", "min_ar": 1.5, "max_ar": 2.1,
                      "grid": "bogus", "kpi_max_cards": 99,
                      "font": {"chart_base_px": 999, "evil": 1}}],
           "chart_font": {"min_px": 10, "max_px": 22, "formula": "container_w / 64"},
           "pie_label_min_width": 420}
    errors: list = []
    out = _normalize_layout(raw, errors)
    tier = [t for t in out["tiers"] if t["id"] == "standard"][0]
    assert tier["grid"] == "three-col"
    assert "kpi_max_cards" not in tier
    assert tier["font"] == {}
    assert "chart_font" not in out
    assert "pie_label_min_width" not in out
    assert out["chart_label_min_width"] == 420      # 出厂默认（旧键不生效）
    assert any("grid" in e for e in errors)


def test_theme_layout_keys_are_wired():
    """主题包 layout 全部键可读（5.1/5.2/5.4/5.5）：grid 枚举、portrait 档、短屏阈值、label 阈值。"""
    from mpan.bigscreen_pack import _normalize_layout
    raw = {"tiers": [
        {"id": "portrait", "max_ar": 0.9, "grid": "single-col", "font": {"chart_base_px": 14}},
        {"id": "standard", "min_ar": 1.5, "max_ar": 2.1, "grid": "three-col",
         "font": {"chart_base_px": 18, "kpi_value_px": 44}},
    ], "short": {"compact_max_height_px": 700, "low_max_height_px": 560},
       "chart_label_min_width": 500,
       "strip": {"trigger": {"min_ar": 3.5, "max_height_px": 480},
                 "keep_modules": ["header", "kpi"]}}
    errors: list = []
    out = _normalize_layout(raw, errors)
    assert not errors, errors
    assert out["tiers"][0]["grid"] == "single-col"
    assert out["short"] == {"compact_max_height_px": 700, "low_max_height_px": 560}
    assert out["chart_label_min_width"] == 500
    assert out["strip"]["trigger"] == {"min_ar": 3.5, "max_height_px": 480}
    assert out["strip"]["keep_modules"] == ["header", "kpi", "ticker"]   # ticker 恒保留
    # 出厂主题必含 portrait 档与全部档位边界
    ids = [t["id"] for t in BUILT_IN["layout"]["tiers"]]
    assert ids == ["portrait", "squarish", "standard", "wide", "band"]
    # keep_modules 未知模块名记告警并忽略（P2-13）
    errs2: list = []
    out2 = _normalize_layout(
        {"strip": {"keep_modules": ["kpi", "kpis", "header ", "  "], }}, errs2)
    assert out2["strip"]["keep_modules"] == ["kpi", "header", "ticker"]
    assert any("kpis" in e for e in errs2)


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


# ---------------------------------------------------------------- v0.1.16 全局字号倍率与同类修补
def test_font_scale_clamp_float():
    """_clamp_float：bool 先拒（int(True)=1 穿透是 _clamp_int 的既有坑），非法回默认，越界钳制。"""
    from mpan.bigscreen import _clamp_float
    assert _clamp_float(None, 1.0, 0.5, 2.0) == 1.0
    assert _clamp_float(True, 1.0, 0.5, 2.0) == 1.0
    assert _clamp_float(False, 1.0, 0.5, 2.0) == 1.0
    assert _clamp_float("abc", 1.0, 0.5, 2.0) == 1.0
    assert _clamp_float(1.25, 1.0, 0.5, 2.0) == 1.25
    assert _clamp_float("1.3", 1.0, 0.5, 2.0) == 1.3
    assert _clamp_float(0.4, 1.0, 0.5, 2.0) == 0.5
    assert _clamp_float(2.5, 1.0, 0.5, 2.0) == 2.0


def test_bs_conf_font_scale_default_and_merge():
    """[bigscreen].font_scale：默认 1.0，settings 覆盖；合并层透传，越界钳制在 playback 层。"""
    assert bs_conf(load_config())["font_scale"] == 1.0
    _write_settings(token=TOKEN, font_scale=1.6)
    assert bs_conf(load_config())["font_scale"] == 1.6
    _write_settings(token=TOKEN, font_scale=9)
    assert bs_conf(load_config())["font_scale"] == 9


def test_playback_carries_clamped_font_scale(seeded, token_env):
    """playback.font_scale 随 payload 下发且经 _clamp_float 钳制（前端唯一来源）。"""
    _write_settings(token=TOKEN, font_scale=5)
    with TestClient(token_env) as c:
        body = c.get("/api/v1/bs/data", params={"token": TOKEN}).json()
        assert body["playback"]["font_scale"] == 2.0
    _write_settings(token=TOKEN, font_scale=1.25)
    with TestClient(token_env) as c:
        body = c.get("/api/v1/bs/data", params={"token": TOKEN}).json()
        assert body["playback"]["font_scale"] == 1.25


def test_channels_trend_color_is_fixed_semantic(seeded):
    """L2：channels_trend.items[].color 下发 BIG_COLORS 固定渠道语义色（additive 字段）。"""
    from mpan.bigscreen_data import collect
    from mpan.constants import BIG_COLORS
    from mpan.db import session
    with session() as s:
        payload = collect(s, seeded)
    assert payload["channels_trend"]
    for row in payload["channels_trend"]:
        for it in row["items"]:
            assert it["color"] == BIG_COLORS.get(it["name"])


def test_engage_subtitle_reconciles_with_value(seeded):
    """N1：engage 副行补分享/在看（与主值同源可对账），赞/收藏/评论保留。"""
    from mpan.bigscreen_data import collect
    from mpan.db import session
    with session() as s:
        payload = collect(s, seeded)
    eng = {c["key"]: c for c in payload["kpi"]}["engage"]
    assert "分享" in eng["subtitle"] and "在看" in eng["subtitle"]
    assert "赞" in eng["subtitle"] and "收藏" in eng["subtitle"] and "评论" in eng["subtitle"]


def test_r30_subtitle_notes_snapshot_scope(seeded):
    """L3：r30 副行注明发文数按有快照文章计（与页头全部文章口径不同）。"""
    from mpan.bigscreen_data import collect
    from mpan.db import session
    with session() as s:
        payload = collect(s, seeded)
    r30 = {c["key"]: c for c in payload["kpi"]}["r30"]
    assert "有快照" in r30["subtitle"]
