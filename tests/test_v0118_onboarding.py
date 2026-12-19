"""v0.1.18：看板 TOTP 安全引导 + 解除绑定的全实例登录吊销。

背景（应用商店审核意见）：管理员密码未保护看板——仅设管理员密码时业务页面默认公开。
现在管理员解锁后若既无当前 TOTP 也无永久跳过标记，不渲染管理面板（含账号添加），必须
「当场绑定 TOTP」或「逐字输入风险声明后永久跳过」。绑定 / 解除与安全页共用一套逻辑；
解除时轮换 admin.key 并清空 totp_secret，吊销所有设备的看板信任与管理员登录。

注 1：AppTest 不执行自定义组件（逐字输入框、信任令牌存储、验证码输入），相关处用桩代替；
     组件的前端行为（拦截粘贴 / 拖放、输入法组字）在真实浏览器里实测，这里只做静态契约检查。
注 2：Streamlit 1.50 的 AppTest 在页面变短时会残留上一页的尾部控件，同一实例再次 run 会报
     KeyError（控件状态已被清理）。因此每次换页后用同一份会话状态新开实例继续（_go / _continue）。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote_plus

import pyotp
import pytest
from conftest import ONBOARDING_SKIPPED, PROJECT_ROOT, PUB_START, make_client, run_sync
from streamlit.testing.v1 import AppTest

from mpan.config import _root, load_config, load_settings, save_settings
from mpan.ingest import set_admin_password
from mpan.security import TOTP_SKIP_KEY, TrustTokens, totp_skip_acknowledged

PASSWORD = "onboarding-admin-password"
SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"   # 160-bit RFC 测试向量
DECLARATION_HEAD = "我理解，不绑定一次性验证码"
# 管理面板片段：每次运行重新读取配置，与 app.py 的行为一致（绑定 / 解除后门禁状态随之变化）
PANEL = """
from admin_ui import render_admin_dialog, sync_trust
from mpan.config import load_config
conf = load_config()
sync_trust(conf)
render_admin_dialog("测试号", conf)
"""
APP = str(PROJECT_ROOT / "app" / "app.py")
# 换页后需要带走的会话键：登录凭证、引导分页与草稿、待绑定状态、一次性提示
SESSION_KEYS = ("__trust__", "__trust_prev__", "__admin_tok__", "__admin__", "__trust_hold__", "__flash__",
                "show_admin", "admin_task", "__ob_step", "__ob_decl_draft", "__ob_totp_secret", "__ob_totp_code")


# ---------------------------------------------------------------- 辅助
def _admin_ui(monkeypatch):
    monkeypatch.syspath_prepend(str(PROJECT_ROOT / "app"))
    import admin_ui
    return admin_ui


@pytest.fixture(autouse=True)
def _reset_login_rate_limiter(monkeypatch):
    """登录限流器是模块级状态：失败用例不得把「尝试过多」带给后续用例。"""
    ui = _admin_ui(monkeypatch)
    ui.RATE.reset("login")
    ui.RATE.reset("admin")
    yield
    ui.RATE.reset("login")
    ui.RATE.reset("admin")


def _fresh(auth=None):
    """从全新状态起步：去掉夹具预置的永久跳过标记，auth 段按参数写入。"""
    save_settings({"auth": dict(auth or {})})
    set_admin_password(PASSWORD)


def _panel(monkeypatch):
    _admin_ui(monkeypatch)
    return AppTest.from_string(PANEL, default_timeout=30)


def _app(monkeypatch):
    from mpan.db import reset_engine
    reset_engine()
    monkeypatch.chdir(PROJECT_ROOT)
    at = AppTest.from_file(APP, default_timeout=120)
    at.session_state["__trust_raw__"] = "{}"   # AppTest 不执行组件：视为浏览器已回报、无令牌
    return at


def _continue(monkeypatch, at, *, app=False):
    """用同一份会话状态新开一个实例并运行一轮（等价于同一会话里的后续 rerun）。"""
    new = _app(monkeypatch) if app else _panel(monkeypatch)
    for key in SESSION_KEYS:
        if key in at.session_state:
            new.session_state[key] = at.session_state[key]
    return new.run()


def _go(monkeypatch, at, key, *, app=False):
    """点击按钮换页，返回换页后的实例。"""
    at.button(key=key).click().run()
    assert not at.exception, at.exception
    # on_click 回调里只能改状态：回调中的 st.rerun() 是空操作，Streamlit 会在页面顶部弹这条警告
    assert not any("st.rerun()" in (w.value or "") for w in at.warning), "回调里不要调用 st.rerun()"
    return _continue(monkeypatch, at, app=app)


def _unlock(at):
    at.run()                                     # 尚未运行过时先渲染出解锁框
    at.text_input(key="__admin_pw__").set_value(PASSWORD)
    at.button(key="__admin_go__").click().run()
    assert not at.exception, at.exception
    return at


def _tasks(at):
    return any(r.key == "admin_task" for r in at.radio)


def _has(at, kind, key):
    """AppTest 按 key 取不存在的控件会抛 KeyError：存在性判断统一走这里。"""
    return any(e.key == key for e in getattr(at, kind))


def _texts(at):
    return " ".join(e.value for kind in ("markdown", "caption", "info", "warning", "error", "subheader", "header")
                    for e in getattr(at, kind))


def _trust(at):
    """门禁已开时先通过看板验证：AppTest 不执行验证码组件，直接注入签名有效的信任令牌。"""
    token = TrustTokens.from_conf(load_config()).mint_trust([], dt.datetime.now())
    at.session_state["__trust__"] = token
    return token


def _wrong_code(secret: str) -> str:
    totp = pyotp.TOTP(secret)
    now = dt.datetime.now()
    nearby = {totp.at(now + dt.timedelta(seconds=30 * k)) for k in (-1, 0, 1)}
    return next(f"{i:06}" for i in range(10) if f"{i:06}" not in nearby)


def _audit() -> str:
    return (_root() / "data" / "audit.log").read_text(encoding="utf-8")


class _TypedBox:
    """代替「逐字输入框」自定义组件：返回固定文本，并记录每次渲染拿到的草稿。"""

    def __init__(self):
        self.text, self.seen = "", []

    def __call__(self, key, label, value=""):
        self.seen.append(value)
        return self.text


class _TrustStore:
    """代替浏览器信任令牌组件：记录每次送达的写入 / 清除指令。"""

    def __init__(self):
        self.calls = []

    def __call__(self, key, trust=None, admin=None):
        self.calls.append((trust, admin))
        return None


def _ob_labels(at):
    return [b.label for b in at.button if b.key.startswith("__ob_")]


def _no_qr_hint(at):
    return all("请妥善保存本二维码" not in (c.value or "") for c in at.caption)


def _no_skip_mark():
    return not load_config()["auth"].get(TOTP_SKIP_KEY)


def _to_bind_page(monkeypatch, at, *, app=False):
    at = _go(monkeypatch, at, "__ob_next", app=app)        # 分页一 → 分页二
    at = _go(monkeypatch, at, "__ob_to_bind", app=app)     # 分页二 → 二维码页
    return at, at.session_state["__ob_totp_secret"]


def _bind(monkeypatch, at, secret, code=None, *, app=False):
    at.text_input(key="__ob_totp_code").set_value(code or pyotp.TOTP(secret).now()).run()
    assert not at.exception, at.exception
    return _go(monkeypatch, at, "__ob_bind_confirm", app=app)


# ---------------------------------------------------------------- 状态判断（纯逻辑）
def test_onboarding_reads_only_current_totp_and_skip_mark(monkeypatch, account):
    need = _admin_ui(monkeypatch).onboarding_needed
    assert need({"auth": {}}), "无 TOTP、无标记 → 引导；已有公众号不构成豁免"
    assert need({"auth": {"totp_secret": "", "password": "访问密码"}}), "仅配置访问密码不构成豁免"
    assert need({"auth": {"totp_secret": "   "}})
    assert need({"auth": {"totp_onboarding_skip": None}})
    assert need({"auth": {"totp_onboarding_skip": {"version": 1}}}), "标记缺少确认时间不算数"
    assert need({"auth": {"totp_onboarding_skip": "yes"}})
    assert not need({"auth": {"totp_secret": SECRET}})
    assert not need({"auth": {"totp_onboarding_skip": ONBOARDING_SKIPPED}})
    assert not need({"auth": {"totp_secret": SECRET, "totp_onboarding_skip": {}}}), "有当前 TOTP 即可"
    # 声明版本只用于审计：将来的版本变化默认不使旧确认失效
    assert totp_skip_acknowledged({"auth": {"totp_onboarding_skip": {
        "version": 99, "accepted_at": "2030-01-01T00:00:00+08:00"}}})
    assert not totp_skip_acknowledged({"auth": {"totp_onboarding_skip": {"version": 1, "accepted_at": " "}}})


def test_skip_mark_merges_through_config_and_survives_later_settings_writes(monkeypatch):
    ui = _admin_ui(monkeypatch)
    _fresh()
    assert not load_config()["auth"].get(TOTP_SKIP_KEY)
    s = load_settings()
    s["auth"][TOTP_SKIP_KEY] = ONBOARDING_SKIPPED
    save_settings(s)
    assert totp_skip_acknowledged(load_config())
    # 其余面板保存（按页保护、绑定 / 解除、改密）都是读改写，不会抹掉标记
    ui.save_protected_pages({}, ["总览"])
    s = load_settings()
    s["auth"]["totp_secret"] = SECRET
    save_settings(s)
    s = load_settings()
    s["auth"]["totp_secret"] = ""
    save_settings(s)
    set_admin_password("another-admin-password")
    assert totp_skip_acknowledged(load_config())
    assert load_config()["auth"]["totp_pages"] == ["总览"], "按页保护等其他 auth 键照常生效"


def test_declaration_requires_exact_match(monkeypatch):
    ui = _admin_ui(monkeypatch)
    text = ui.TOTP_SKIP_DECLARATION
    assert ui.declaration_matches(text) and ui.declaration_matches(" \n" + text + "\t ")
    for bad in ("", None, "我理解", text[:-1], text + "。",
                text.replace("TOTP 的风险", "TOTP的风险"),       # 少一个空格
                text.replace("并承担", "并 承担"),               # 多一个空格
                text.replace("；", ";").replace("（TOTP）", "(TOTP)"),   # 标点半角化
                text.replace("；我明白", "。我明白")):            # 标点种类错误
        assert not ui.declaration_matches(bad), bad
    assert "\n" not in text


def test_rotate_server_key_is_atomic_private_and_fails_closed(monkeypatch):
    from mpan.security import rotate_server_key
    data = _root() / "data"
    path = data / "admin.key"
    first = TrustTokens.from_conf({"auth": {}}).admin_key
    real_replace = os.replace
    seen = []

    def checked_replace(src, dst):
        if Path(dst) != path:                      # 只检查本次被轮换的密钥文件
            return real_replace(src, dst)
        assert path.exists(), "替换前旧密钥仍在：不存在文件缺失的窗口"
        body = Path(src).read_bytes()
        assert len(body) == 32 and body != path.read_bytes()
        assert stat.S_IMODE(Path(src).stat().st_mode) == 0o600, "新密钥落盘前已是 0600"
        seen.append(body)
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", checked_replace)
    rotate_server_key("admin.key")
    second = path.read_bytes()
    assert seen == [second] and len(second) == 32 and second != first
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(data.glob("*.tmp")), "不留临时文件"
    signer = TrustTokens.from_conf({"auth": {}})
    assert signer.admin_key == second, "新请求只能用新密钥验证管理员令牌"
    rotate_server_key("trust.key")
    signer = TrustTokens.from_conf({"auth": {}})
    assert signer.admin_key == second and signer.key != first, "各密钥文件互不影响"

    # 写入中途失败：旧密钥原样保留（拒绝半完成状态），不留临时文件
    def disk_full(fd):
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(os, "fsync", disk_full)
        with pytest.raises(OSError, match="disk full"):
            rotate_server_key("admin.key")
    assert path.read_bytes() == second and not list(data.glob("*.tmp"))
    # 密钥文件缺失时轮换即重建（没有旧密钥可查，恢复正常 replace）
    monkeypatch.setattr(os, "replace", real_replace)
    path.unlink()
    rotate_server_key("admin.key")
    assert len(path.read_bytes()) == 32 and stat.S_IMODE(path.stat().st_mode) == 0o600


def test_typed_declaration_component_contract(monkeypatch):
    """组件静态契约：拦截粘贴 / 拖放 / 对应 beforeinput；不干扰输入法组字；草稿只在首次渲染回填。"""
    html = (PROJECT_ROOT / "app" / "components" / "typed_declaration" / "index.html").read_text(encoding="utf-8")
    for needle in ('addEventListener("paste"', 'addEventListener("drop"', 'addEventListener("beforeinput"',
                   "insertFromPaste:", "insertFromDrop:", 'addEventListener("compositionstart"',
                   'addEventListener("compositionend"', "e.isComposing", "firstRender"):
        assert needle in html, needle
    assert html.count("e.preventDefault()") >= 3 and "请逐字输入，不能复制粘贴" in html
    assert 'addEventListener("cut"' not in html, "不拦截剪切 / 删除等编辑操作"
    # 二维码是合法 PNG；otpauth URI 含待绑定密钥
    ui = _admin_ui(monkeypatch)
    png = ui.totp_qr_png(ui.totp_provisioning_uri(SECRET, "测试号"))
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    uri = ui.totp_provisioning_uri(SECRET, "测试号")
    assert uri.startswith("otpauth://totp/mp-assistant:") and f"secret={SECRET}" in uri
    # 全新安装先做引导、还没有账号：条目名回落为应用名，而不是 pyotp 的默认「Secret」
    assert ":Secret" not in ui.totp_provisioning_uri(SECRET, "")
    assert quote_plus(ui.APP_NAME) in ui.totp_provisioning_uri(SECRET, "  ")


# ---------------------------------------------------------------- 状态判断（真实面板）
def test_locked_admin_does_not_see_onboarding(monkeypatch):
    _fresh()
    at = _panel(monkeypatch).run()
    assert not at.exception
    assert at.button(key="__admin_go__") and not _has(at, "button", "__ob_next")
    assert not _has(at, "button", "acc_new_go") and not _tasks(at)


@pytest.mark.parametrize("auth", [{}, {"password": "访问密码"}, {"totp_secret": ""}],
                         ids=["fresh", "password-only", "previously-unbound"])
def test_unlock_without_totp_or_skip_shows_onboarding_not_tasks(monkeypatch, account, auth):
    _fresh(auth)
    at = _panel(monkeypatch)
    if auth.get("password"):
        _trust(at)
    _unlock(at)
    assert at.button(key="__ob_next"), "两者都没有 → 安全引导"
    assert not _tasks(at) and not _has(at, "button", "acc_new_go"), "正常管理任务与账号添加不渲染"


def test_onboarding_precedes_first_account_setup(monkeypatch):
    (Path(os.environ["MPAN_ROOT"]) / "config.toml").write_text("accounts = []\n", encoding="utf-8")
    _fresh()
    at = _unlock(_panel(monkeypatch))
    assert at.button(key="__ob_next") and not _tasks(at)
    assert not _has(at, "text_input", "acc_new_name"), "完成引导前不能新增第一个账号"


@pytest.mark.parametrize("state", ["totp", "skip"])
def test_configured_totp_or_skip_mark_opens_panel_directly(monkeypatch, account, state):
    if state == "totp":
        _fresh({"totp_secret": SECRET})
    else:
        set_admin_password(PASSWORD)          # 夹具预置的永久跳过标记
    for _ in range(2):                        # 两个会话：重新打开浏览器 / 应用重启后重新读盘
        at = _panel(monkeypatch)
        if state == "totp":
            _trust(at)
        _unlock(at)
        assert _tasks(at) and not _has(at, "button", "__ob_next")


# ---------------------------------------------------------------- 分页导航
def test_onboarding_pages_navigation_and_draft(monkeypatch, account):
    ui = _admin_ui(monkeypatch)
    typed = _TypedBox()
    monkeypatch.setattr(ui, "_typed_declaration_component", typed)
    _fresh()
    at = _unlock(_panel(monkeypatch))

    # 分页一：先讲管理员密码，再讲 TOTP；只提供「下一步」
    heads = [m.value for m in at.markdown]
    assert heads.index("**管理员密码：保护管理操作**") < heads.index("**TOTP 动态验证码：保护业务页面的查看权限**")
    page1 = _texts(at)
    for needle in ("管理员密码是必须初始化的管理凭据", "管理公众号凭据", "创建或吊销 API 密钥", "调整安全设置",
                   "管理员密码只负责保护管理操作", "仅设置管理员密码，不会限制其他访问者查看业务页面",
                   "TOTP 用于保护业务页面的查看权限", "六位动态码", "保护范围可以按页面配置",
                   "由每位成员在自己的验证器中添加同一绑定二维码"):
        assert needle in page1, needle
    assert _ob_labels(at) == ["下一步"] and _no_qr_hint(at)

    # 分页二：什么是 TOTP、苹果 / 安卓怎么加；三个按钮按顺序；不展示二维码与保管提示
    at = _go(monkeypatch, at, "__ob_next")
    page2 = _texts(at)
    for needle in ("什么是 TOTP", "每隔约 30 秒自动更换", "不需要接收短信", "iOS 18", "“密码”App",
                   "“编辑 → 设置验证码”", "Aegis Authenticator", "不要安装来源不明的修改版 APK"):
        assert needle in page2, needle
    links = " ".join(m.value for m in at.markdown)
    for url in ("[查看苹果官方操作说明](https://support.apple.com/zh-cn/guide/iphone/ipha6173c19f/ios)",
                "https://getaegis.app/", "https://github.com/beemdevelopment/Aegis",
                "https://f-droid.org/packages/com.beemdevelopment.aegis/"):
        assert url in links, url
    assert _ob_labels(at) == ["上一步", "绑定 TOTP", ui.OB_SKIP_LABEL] and _no_qr_hint(at)
    assert not at.code and "__ob_totp_secret" not in at.session_state

    # 上一步 → 分页一；再前进 → 分页二；往返不写永久跳过标记
    at = _go(monkeypatch, at, "__ob_back_guide")
    assert _ob_labels(at) == ["下一步"]
    at = _go(monkeypatch, at, "__ob_next")
    assert _ob_labels(at) == ["上一步", "绑定 TOTP", ui.OB_SKIP_LABEL] and _no_skip_mark()

    # 绑定 TOTP → 二维码页：二维码材料、保管提示、动态码输入、确认绑定；没有风险声明
    at = _go(monkeypatch, at, "__ob_to_bind")
    secret = at.session_state["__ob_totp_secret"]
    assert any(c.value == secret for c in at.code), "展示手动输入密钥"
    assert any(c.value == ui.totp_provisioning_uri(secret, "测试号") for c in at.code), "展示 otpauth URI"
    assert all(any(c.value == hint for c in at.caption) for hint in ui.TOTP_SHARED_HINTS), "完整展示保管 / 团队共享 / 泄露提示"
    assert _has(at, "text_input", "__ob_totp_code") and _ob_labels(at) == ["上一步", "确认绑定"]
    assert DECLARATION_HEAD not in _texts(at) and _no_skip_mark()
    at = _go(monkeypatch, at, "__ob_bind_back")
    assert "__ob_totp_secret" not in at.session_state and not at.code, "离开即清理待绑定密钥与二维码材料"
    assert _ob_labels(at) == ["上一步", "绑定 TOTP", ui.OB_SKIP_LABEL] and _no_skip_mark()

    # 选择暂不绑定 → 分页三：只读声明 + 逐字输入 + 两个按钮；此刻仍未写标记
    at = _go(monkeypatch, at, "__ob_to_declare")
    assert any(ui.TOTP_SKIP_DECLARATION in m.value for m in at.markdown)
    assert any("请逐字输入上述声明，不能复制粘贴" in (i.value or "") for i in at.info)
    assert _ob_labels(at) == ["上一步", "确认并永久跳过"] and _no_skip_mark()
    typed.text = "我理解，不绑定"
    at.run()
    # 上一步 → 分页二 → 再进分页三：声明草稿保留在会话里，但不落盘
    at = _go(monkeypatch, at, "__ob_back_declare")
    assert _ob_labels(at) == ["上一步", "绑定 TOTP", ui.OB_SKIP_LABEL]
    at = _go(monkeypatch, at, "__ob_to_declare")
    assert typed.seen[-1] == "我理解，不绑定"
    assert DECLARATION_HEAD not in json.dumps(load_settings(), ensure_ascii=False)


# ---------------------------------------------------------------- 互斥完成路径
def test_bind_completes_without_declaration_or_skip_mark(monkeypatch, account):
    ui = _admin_ui(monkeypatch)
    typed = _TypedBox()
    monkeypatch.setattr(ui, "_typed_declaration_component", typed)
    _fresh()
    at = _unlock(_panel(monkeypatch))
    at, secret = _to_bind_page(monkeypatch, at)

    # 错误动态码不能完成绑定
    at.text_input(key="__ob_totp_code").set_value(_wrong_code(secret)).run()
    at.button(key="__ob_bind_confirm").click().run()
    assert not at.exception and any("验证码不对或已过期" in e.value for e in at.error)
    assert not load_config()["auth"]["totp_secret"] and not totp_skip_acknowledged(load_config())
    assert at.session_state["__ob_totp_secret"] == secret, "失败后仍用同一密钥重试"
    at = _continue(monkeypatch, at)

    at.text_input(key="__ob_totp_code").set_value(pyotp.TOTP(secret).now()).run()
    at.button(key="__ob_bind_confirm").click().run()
    assert not at.exception, at.exception
    at = _continue(monkeypatch, at)
    conf = load_config()
    assert conf["auth"]["totp_secret"] == secret
    assert not conf["auth"].get(TOTP_SKIP_KEY), "绑定成功不写永久跳过标记"
    assert not typed.seen and DECLARATION_HEAD not in _texts(at), "绑定成功后不显示风险声明"
    assert _tasks(at), "直接进入正常管理面板"
    assert not any(c.value in (secret, ui.totp_provisioning_uri(secret, "测试号")) for c in at.code) \
        and _no_qr_hint(at), "绑定成功后不再展示二维码和完整密钥"
    for k in ("__ob_step", "__ob_totp_secret", "__ob_totp_code", "__ob_decl_draft"):
        assert k not in at.session_state, k
    audit = _audit()
    assert "\tbind-totp\t" in audit and secret not in audit
    assert not ui.onboarding_needed(conf)


def test_skip_requires_typed_declaration_then_persists(monkeypatch, account):
    ui = _admin_ui(monkeypatch)
    typed = _TypedBox()
    monkeypatch.setattr(ui, "_typed_declaration_component", typed)
    _fresh()
    at = _unlock(_panel(monkeypatch))
    at = _go(monkeypatch, at, "__ob_next")
    at = _go(monkeypatch, at, "__ob_to_declare")
    assert at.button(key="__ob_skip_confirm").disabled, "点击「选择暂不绑定」不立即写标记，也不能直接确认"
    assert _no_skip_mark()

    for bad in ("", "我理解", ui.TOTP_SKIP_DECLARATION[:-1],
                ui.TOTP_SKIP_DECLARATION.replace("TOTP 的风险", "TOTP的风险"),
                ui.TOTP_SKIP_DECLARATION.replace("，", ", ", 1),
                ui.TOTP_SKIP_DECLARATION.replace("并承担", "并 承担")):
        typed.text = bad
        at.run()
        assert at.button(key="__ob_skip_confirm").disabled, bad
    assert _no_skip_mark(), "未最终确认前不得写入跳过状态"

    typed.text = "\n " + ui.TOTP_SKIP_DECLARATION + "　"   # 首尾空白（含全角空格）允许
    at.run()
    assert not at.button(key="__ob_skip_confirm").disabled
    at = _go(monkeypatch, at, "__ob_skip_confirm")
    saved = load_settings()["auth"][TOTP_SKIP_KEY]
    assert saved["version"] == 1 and dt.datetime.fromisoformat(saved["accepted_at"]).tzinfo is not None
    assert _tasks(at) and not _has(at, "button", "__ob_next")
    assert DECLARATION_HEAD not in json.dumps(load_settings(), ensure_ascii=False), "不保存输入的声明正文"
    assert "totp-onboarding-skip" in _audit() and "version=1" in _audit()
    assert load_config()["auth"]["totp_secret"] == "", "跳过路径不绑定 TOTP"
    # 新会话（重新打开浏览器 / 重启后）直接进入管理面板
    fresh = _panel(monkeypatch).run()
    assert fresh.button(key="__admin_go__") and not _has(fresh, "button", "__ob_next"), "未解锁不显示安全引导"
    assert _tasks(_unlock(fresh)) and not _has(fresh, "button", "__ob_next")


# ---------------------------------------------------------------- 全实例吊销
def test_unbind_revokes_every_dashboard_and_admin_session(monkeypatch, account):
    ui = _admin_ui(monkeypatch)
    store = _TrustStore()
    monkeypatch.setattr(ui, "_trust_component", store)
    secret = pyotp.random_base32()
    _fresh({"totp_secret": secret})
    before = TrustTokens.from_conf(load_config())
    pw_hash = load_config()["admin"]["password_hash"]
    now = dt.datetime.now()
    # 两个浏览器各自的看板信任令牌；其他设备记住的持久管理员令牌；
    # 以及更早无门禁时留在某个服务端会话里的 session_only 管理员令牌。
    trust_a, trust_b = before.mint_trust([], now), before.mint_trust(["2026-01-01T09:00:00"], now)
    admin_other = before.mint_admin(now, pw_hash)
    admin_session = before.mint_admin(now, pw_hash, session_only=True)
    assert before.verify_trust(trust_a, now) and before.verify_trust(trust_b, now)
    assert before.verify_admin(admin_other, now, pw_hash)
    assert before.verify_admin(admin_session, now, pw_hash, session_only=True)
    key_path = _root() / "data" / "admin.key"
    old_key = key_path.read_bytes()

    # 当前设备：门禁已开，已通过看板验证并记住管理员登录；页面上还有各种临时状态
    at = _panel(monkeypatch)
    at.session_state["admin_task"] = "安全"
    at.session_state["__trust__"] = trust_a
    at.session_state["__admin_tok__"] = admin_other
    for k, v in {"__ob_step": "declare", "__ob_decl_draft": "我理解", "__ob_totp_secret": "stale-onboarding",
                 "totp_new_secret": "stale-security", "totp_code": "123456", "__admin_pw__": PASSWORD}.items():
        at.session_state[k] = v
    at.run()
    assert not at.exception and at.button(key="totp_unbind")
    store.calls.clear()

    at.button(key="totp_unbind").click().run()
    assert not at.exception, at.exception
    after_conf = load_config()
    after = TrustTokens.from_conf(after_conf)
    assert after_conf["auth"]["totp_secret"] == "" and after_conf["admin"]["password_hash"] == pw_hash
    assert not after.verify_trust(trust_a, now) and not after.verify_trust(trust_b, now), "两个浏览器的看板令牌均失效"
    assert not after.verify_admin(admin_other, now, pw_hash), "其他设备记住的管理员令牌失效"
    assert not after.verify_admin(admin_session, now, pw_hash, session_only=True), "无门禁时的会话管理员令牌失效"
    new_key = key_path.read_bytes()
    assert len(new_key) == 32 and new_key != old_key and stat.S_IMODE(key_path.stat().st_mode) == 0o600
    assert not list((_root() / "data").glob("*.tmp")), "密钥替换不留半写入状态"

    # 当前设备立即退出：会话令牌与所有临时状态清除
    assert at.session_state["show_admin"] is False
    for k in ("__trust__", "__trust_prev__", "__admin_tok__", "__admin__",
              "__ob_step", "__ob_decl_draft", "__ob_totp_secret", "__ob_totp_code",
              "totp_new_secret", "totp_code"):
        assert k not in at.session_state, k
    assert at.session_state["__admin_pw__"] == "", "已输入的管理员密码不再留在会话里"
    # 门禁随解除关闭：无门禁的这一轮也要把「清除浏览器令牌」送达，并多保留一轮再卸载组件
    assert store.calls[-1] == ("", "") and at.session_state["__trust_hold__"] is True
    at = _continue(monkeypatch, at)                  # 同一会话的后续 rerun
    assert store.calls[-1] == (None, None) and "__trust_hold__" not in at.session_state
    calls = len(store.calls)
    at.run()
    assert len(store.calls) == calls
    audit = _audit()
    assert "unbind-totp" in audit and "全实例登录吊销" in audit and secret not in audit

    # 新进程重新读取配置后，旧令牌仍不能通过验证
    check = """
import datetime, json, sys
from mpan.config import load_config
from mpan.security import TrustTokens
trust_a, trust_b, admin_other, admin_session = json.load(sys.stdin)
conf = load_config()
signer = TrustTokens.from_conf(conf)
now = datetime.datetime.now()
h = conf["admin"]["password_hash"]
assert conf["auth"]["totp_secret"] == ""
assert signer.verify_trust(trust_a, now) is None and signer.verify_trust(trust_b, now) is None
assert not signer.verify_admin(admin_other, now, h)
assert not signer.verify_admin(admin_session, now, h, session_only=True)
"""
    subprocess.run([sys.executable, "-c", check], cwd=PROJECT_ROOT, check=True, timeout=60,
                   input=json.dumps([trust_a, trust_b, admin_other, admin_session]), text=True)

    # 管理面板不能继续操作：回到解锁框。没有永久跳过标记 → 重新解锁回到分页一
    assert at.button(key="__admin_go__") and not _tasks(at) and not _has(at, "button", "totp_unbind")
    assert at.session_state["__flash__"][0].startswith("已解除 TOTP 绑定")
    at = _unlock(at)
    assert at.button(key="__ob_next") and not _tasks(at)
    # 重新绑定后新令牌正常签发和使用；旧令牌依旧无效
    at, new_secret = _to_bind_page(monkeypatch, at)
    at = _bind(monkeypatch, at, new_secret)
    assert _tasks(at)
    rebound = TrustTokens.from_conf(load_config())
    now = dt.datetime.now()
    assert not rebound.verify_trust(trust_a, now) and not rebound.verify_admin(admin_other, now, pw_hash)
    assert rebound.verify_trust(at.session_state["__trust__"], now)
    assert rebound.verify_admin(at.session_state["__admin_tok__"], now, pw_hash)


def test_unbind_keeps_skip_mark_and_unrelated_credentials(monkeypatch, account):
    from mpan.api_keys import authenticate, create_api_key
    ui = _admin_ui(monkeypatch)
    monkeypatch.setattr(ui, "_trust_component", _TrustStore())
    secret = pyotp.random_base32()
    _fresh({"totp_secret": secret, TOTP_SKIP_KEY: ONBOARDING_SKIPPED, "password": "看板访问密码"})
    s = load_settings()
    s["bigscreen"] = {"token": "bigscreen-readonly-token"}
    s["accounts"] = {"测试号": {"appid": "wx-appid", "secret": "app-secret", "mock": True}}
    save_settings(s)
    _row, api_token = create_api_key("公文系统", [account.id])
    at = _panel(monkeypatch)
    at.session_state["admin_task"] = "安全"
    before = TrustTokens.from_conf(load_config())
    now = dt.datetime.now()
    old_trust = at.session_state["__trust__"] = before.mint_trust([], now)
    at.session_state["__admin_tok__"] = before.mint_admin(now, load_config()["admin"]["password_hash"])
    at.run()
    assert at.button(key="totp_unbind")
    at.button(key="totp_unbind").click().run()
    assert not at.exception, at.exception
    conf = load_config()
    assert conf["auth"]["totp_secret"] == "" and conf["auth"]["password"] == "看板访问密码", "访问密码不受影响"
    assert conf["auth"][TOTP_SKIP_KEY] == ONBOARDING_SKIPPED, "永久跳过标记不受吊销影响"
    assert conf["bigscreen"]["token"] == "bigscreen-readonly-token"
    assert conf["accounts"][0]["secret"] == "app-secret", "公众号凭据不受影响"
    assert authenticate(api_token), "检索 API Key 不被误吊销"
    assert not TrustTokens.from_conf(conf).verify_trust(old_trust, now)
    # 门禁仍在（访问密码）：当前设备同样回到登录门，不能继续操作管理面板
    at = _continue(monkeypatch, at)
    assert not _tasks(at) and not _has(at, "button", "totp_unbind")
    # 重新通过看板验证并解锁后，直接进入管理面板，不再安全引导
    _trust(at)
    at.run()
    assert at.button(key="__admin_go__")
    _unlock(at)
    assert _tasks(at) and not _has(at, "button", "__ob_next")
    audit = _audit()
    assert "\tbind-totp\t" not in audit and "totp-onboarding-skip" not in audit, "解除与重新登录不改动绑定 / 标记"


# ---------------------------------------------------------------- 整应用：绑定后的会话切换与第二台设备
def test_app_bind_keeps_admin_signed_in_and_opens_dashboard(monkeypatch, account):
    from mpan.db import reset_engine
    store = _TrustStore()
    monkeypatch.setattr(_admin_ui(monkeypatch), "_trust_component", store)
    monkeypatch.setattr("streamlit.segmented_control", lambda *a, **k: None)   # 见 test_app_unbind 的说明
    run_sync(account, make_client(), start=PUB_START, end=PUB_START + dt.timedelta(days=6))
    reset_engine()
    _fresh()
    at = _app(monkeypatch)
    at.session_state["show_admin"] = True
    at.run()
    assert not at.exception, at.exception
    assert at.button(key="__admin_go__") and not _has(at, "button", "__ob_next"), "未解锁不显示安全引导"
    _unlock(at)
    assert at.button(key="__ob_next") and not _tasks(at)
    at, secret = _to_bind_page(monkeypatch, at, app=True)
    at.text_input(key="__ob_totp_code").set_value(pyotp.TOTP(secret).now()).run()
    at.button(key="__ob_bind_confirm").click().run()
    assert not at.exception, at.exception
    # 门禁即刻启用，但当前管理员平滑续接：仍在管理工作区，没有被登录门或解锁框挡住
    assert _tasks(at) and not _has(at, "button", "__admin_go__") and not _has(at, "button", "force_login_form")
    assert any("TOTP 绑定成功" in s.value for s in at.success), "明确告知结果"
    at = _continue(monkeypatch, at, app=True)
    assert _tasks(at) and not _has(at, "button", "__admin_go__") and not _has(at, "button", "force_login_form")
    conf = load_config()
    tk = TrustTokens.from_conf(conf)
    now = dt.datetime.now()
    assert tk.verify_trust(at.session_state["__trust__"], now), "看板信任令牌已按新密钥签发"
    assert tk.verify_admin(at.session_state["__admin_tok__"], now, conf["admin"]["password_hash"])
    assert "__admin__" not in at.session_state, "session_only 凭证已换发"
    assert any(admin == at.session_state["__admin_tok__"] for _, admin in store.calls), "新管理员令牌已交给浏览器保存"
    assert secret not in _audit()

    # 返回分析看板：不再被整站登录门拦住
    at = _go(monkeypatch, at, "back_to_analysis", app=True)
    assert len(at.metric) >= 3 and not _has(at, "button", "force_login_form")


def test_app_second_browser_authenticates_with_same_totp(monkeypatch, account):
    ui = _admin_ui(monkeypatch)
    secret = pyotp.random_base32()
    _fresh({"totp_secret": secret})
    # 另一台设备没有信任令牌：验证器给出同一个动态码即可通过整站登录门
    monkeypatch.setattr(ui, "_totp_component", lambda key, label: pyotp.TOTP(secret).now())
    at = _app(monkeypatch).run()
    assert not at.exception, at.exception
    assert at.session_state["__trust__"] and not _has(at, "button", "force_login_form")
    # 错误的动态码进不来
    codes = iter([_wrong_code(secret)])
    monkeypatch.setattr(ui, "_totp_component", lambda key, label: next(codes, None))
    stranger = _app(monkeypatch).run()
    assert not stranger.exception and "__trust__" not in stranger.session_state
    assert any("验证码错误" in e.value for e in stranger.error)


def test_app_unbind_logs_out_and_returns_to_entry(monkeypatch, account):
    # Streamlit 1.50 的 AppTest 无法把 segmented_control 的状态带回下一轮（会抛 ValueError），而看板页之后
    # 还要继续点击；这里把导航控件打成空桩（回落到默认的「总览」），只验证门禁与吊销行为。
    monkeypatch.setattr("streamlit.segmented_control", lambda *a, **k: None)
    _fresh({"totp_secret": pyotp.random_base32()})
    at = _app(monkeypatch)
    at.session_state["show_admin"] = True
    _trust(at)                                     # 门禁已开：先通过看板验证才能看到管理员解锁框
    _unlock(at)
    assert _tasks(at), "已配置 TOTP：不需要安全引导"
    at.radio(key="admin_task").set_value("安全").run()
    assert any("解除会立即吊销所有设备的看板信任" in (c.value or "") for c in at.caption)
    at.button(key="totp_unbind").click().run()
    assert not at.exception, at.exception
    assert not at.session_state["show_admin"]
    assert any("已解除 TOTP 绑定" in s.value for s in at.success)
    assert load_config()["auth"]["totp_secret"] == ""
    # 当前设备退出，回到应用入口（看板页）
    at = _continue(monkeypatch, at, app=True)
    assert [h.value for h in at.header] == ["总览"]
    # 结果提示带时效：令牌组件回报触发的自动 rerun 不会把它冲掉，到期后才消失
    assert any("已解除 TOTP 绑定" in s.value for s in at.success)
    at.run()
    assert any("已解除 TOTP 绑定" in s.value for s in at.success)
    msg, _set_at = at.session_state["__flash__"]
    at.session_state["__flash__"] = (msg, time.time() - 60)
    at.run()
    assert not at.success and "__flash__" not in at.session_state
    # 没有永久跳过标记：再次进入管理需要重新解锁，并重新回到安全引导分页一
    at = _go(monkeypatch, at, "open_manage", app=True)
    assert at.button(key="__admin_go__") and not _tasks(at)
    _unlock(at)
    assert at.button(key="__ob_next") and not _tasks(at)
