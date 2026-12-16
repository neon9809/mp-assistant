"""v0.1.2 配置合并顺序修复：llm/sync/admin 三段合并 + config.toml 目录化容错。"""
from __future__ import annotations

import json


def test_settings_llm_and_sync_merge(tmp_path, monkeypatch):
    """settings.json 的 llm 段必须并入生效（面板保存不再刷新即丢）；sync 以 config.toml 为底。"""
    monkeypatch.setenv("MPAN_ROOT", str(tmp_path))
    root = tmp_path
    (root / "config.toml").write_text(
        '[llm]\nenabled = false\nmodel = "cfg-model"\n\n'
        '[sync]\nstart_date = "2025-11-01"\n', encoding="utf-8")
    d = root / "data"
    d.mkdir(exist_ok=True)
    (d / "settings.json").write_text(json.dumps({
        "llm": {"enabled": True, "api_key": "sk-test", "model": "panel-model"},
        "sync": {"start_date": "2026-01-15"},
    }, ensure_ascii=False), encoding="utf-8")
    from mpan.config import load_config, sync_start
    conf = load_config()
    # llm：面板保存的 enabled/api_key 覆盖 config.toml
    assert conf["llm"]["enabled"] is True
    assert conf["llm"]["api_key"] == "sk-test"
    # sync：settings 覆盖 config.toml
    assert sync_start(conf).isoformat() == "2026-01-15"

    # settings 无 sync 段时不得抹掉 config.toml 的 [sync]（此前整体替换的回归）
    (d / "settings.json").write_text(json.dumps({"admin": {}}, ensure_ascii=False),
                                     encoding="utf-8")
    conf2 = load_config()
    assert sync_start(conf2).isoformat() == "2025-11-01"
    # llm：settings 没有时回落 config.toml
    assert conf2["llm"]["model"] == "cfg-model"
    assert conf2["llm"]["enabled"] is False


def test_settings_only_account_injected(tmp_path, monkeypatch):
    """面板新增的账号（settings 来源，config.toml 没有）注入 conf["accounts"]。"""
    monkeypatch.setenv("MPAN_ROOT", str(tmp_path))
    (tmp_path / "config.toml").write_text(
        '[[accounts]]\nname = "示例账号"\nmock = true\n', encoding="utf-8")
    d = tmp_path / "data"
    d.mkdir(exist_ok=True)
    (d / "settings.json").write_text(json.dumps({
        "accounts": {"二号机": {"appid": "wx9", "mock": False, "display_name": "二号公众号"}},
    }, ensure_ascii=False), encoding="utf-8")
    from mpan.config import load_config
    conf = load_config()
    names = [a["name"] for a in conf["accounts"]]
    assert names == ["示例账号", "二号机"]  # config.toml 账号在前，settings 注入在后
    inj = conf["accounts"][1]
    assert inj["appid"] == "wx9" and inj["mock"] is False
    assert inj["display_name"] == "二号公众号"


def test_config_toml_as_directory_falls_back(tmp_path, monkeypatch):
    """Docker 挂载陷阱：config.toml 是目录 → 不抛异常，回退默认 Mock 配置并提示。"""
    monkeypatch.setenv("MPAN_ROOT", str(tmp_path))
    (tmp_path / "config.toml").mkdir()
    from mpan.config import load_config
    conf = load_config()
    assert "目录" in conf["settings_error"]
    # v0.1.6：不注入内置模拟账号，无配置即无账号（看板/面板引导新增）
    assert conf["accounts"] == []
    assert conf["llm"]["enabled"] is False


def test_config_subdirectory_probe(tmp_path, monkeypatch):
    """config/config.toml 子目录探测（Docker ./config 目录挂载的推荐位置）。"""
    monkeypatch.setenv("MPAN_ROOT", str(tmp_path))
    sub = tmp_path / "config"
    sub.mkdir(exist_ok=True)
    (sub / "config.toml").write_text(
        '[llm]\nenabled = true\nmodel = "sub-model"\n', encoding="utf-8")
    from mpan.config import load_config
    conf = load_config()
    assert conf["llm"]["enabled"] is True
    assert conf["llm"]["model"] == "sub-model"
    assert not conf["settings_error"]
