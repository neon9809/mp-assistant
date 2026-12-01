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


def test_config_toml_as_directory_falls_back(tmp_path, monkeypatch):
    """Docker 挂载陷阱：config.toml 是目录 → 不抛异常，回退默认 Mock 配置并提示。"""
    monkeypatch.setenv("MPAN_ROOT", str(tmp_path))
    (tmp_path / "config.toml").mkdir()
    from mpan.config import load_config
    conf = load_config()
    assert "目录" in conf["settings_error"]
    assert conf["accounts"] and conf["accounts"][0].get("mock") is True
    assert conf["llm"]["enabled"] is False
