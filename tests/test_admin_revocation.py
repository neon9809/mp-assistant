import datetime as dt
import json
import subprocess
import sys

import pytest
from conftest import ONBOARDING_SKIPPED, PROJECT_ROOT
from streamlit.testing.v1 import AppTest

from mpan.config import _root, load_config, save_settings
from mpan.ingest import set_admin_password
from mpan.security import TrustTokens


@pytest.mark.parametrize("gated", [False, True])
@pytest.mark.parametrize("writer", ["cli", "ui"])
def test_password_change_revokes_sessions(account, monkeypatch, gated, writer):
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / "app"))
    import admin_ui

    if gated:  # v0.1.18：本用例只验证改密吊销，保留永久跳过标记以免停在安全引导
        save_settings({"auth": {"password": "dashboard", "totp_pages": [],
                                "totp_onboarding_skip": ONBOARDING_SKIPPED}})
    set_admin_password("before-change")
    cached = load_config()

    def panel():
        import streamlit as st
        from admin_ui import render_admin_dialog, sync_trust

        conf = st.session_state["cached"]
        sync_trust(conf)
        render_admin_dialog("测试号", conf)

    def start():
        at = AppTest.from_function(panel, default_timeout=30)
        at.session_state["cached"] = cached
        at.session_state["admin_task"] = "安全"
        return at

    def unlock(at, password):
        at.text_input(key="__admin_pw__").set_value(password)
        at.button(key="__admin_go__").click().run()
        assert not at.exception

    slot = "__admin_tok__" if gated else "__admin__"
    owner = start()
    owner.session_state["__admin__"] = True  # Pre-upgrade marker must never grant access.
    owner.run()
    unlock(owner, "before-change")
    old = owner.session_state[slot]
    assert owner.button(key="save_pw")
    peer = start()
    peer.session_state[slot] = old
    peer.run()
    assert peer.button(key="save_pw")
    key_path = _root() / "data" / "admin.key"
    original_key = key_path.read_bytes()
    now = dt.datetime.now()
    dashboard_token = TrustTokens.from_conf(cached).mint_trust([], now)

    if writer == "cli":
        subprocess.run([sys.executable, "-m", "mpan.ingest", "admin-passwd"],
                       input="after-change\nafter-change\n", text=True, check=True,
                       cwd=PROJECT_ROOT, capture_output=True, start_new_session=True, timeout=30)
        owner.run()
    else:
        owner.text_input(key="np1").set_value("after-change")
        owner.text_input(key="np2").set_value("after-change")
        owner.button(key="save_pw").click().run()
    assert not owner.exception and owner.button(key="__admin_go__")
    peer.run()
    assert not peer.exception and peer.button(key="__admin_go__")
    assert original_key == key_path.read_bytes()
    assert TrustTokens.from_conf(load_config()).verify_trust(dashboard_token, now)

    # A new session (no in-memory revocation list) gets the old browser credential.
    monkeypatch.setattr(admin_ui, "_trust_component", lambda *a, **kw: json.dumps({"admin": old}))
    fresh = start().run()
    assert not fresh.exception and fresh.button(key="__admin_go__")
    unlock(fresh, "before-change")
    assert fresh.button(key="__admin_go__")
    unlock(fresh, "after-change")
    assert fresh.button(key="save_pw") and fresh.session_state[slot] != old

    check = """
import datetime, json, sys
from mpan.config import load_config
from mpan.security import TrustTokens
old, new, session_only = json.load(sys.stdin)
conf = load_config()
signer = TrustTokens.from_conf(conf)
for token, expected in [(old, False), (new, True)]:
    assert signer.verify_admin(token, datetime.datetime.now(), conf["admin"]["password_hash"],
                               session_only=session_only) == expected
"""
    subprocess.run([sys.executable, "-c", check], cwd=PROJECT_ROOT, check=True, timeout=30,
                   input=json.dumps([old, fresh.session_state[slot], not gated]), text=True)
