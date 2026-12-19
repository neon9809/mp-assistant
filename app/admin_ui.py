"""登录门与管理员面板（从 app.py 拆出；P1-11/P1-12 安全加固）。

- 口令：Argon2id（无 argon2-cffi 时 PBKDF2）；v0.4 的单次 SHA-256 遗留格式
  验证通过后自动升级重哈希；管理员凭据独立，不再回退访问密码；
- 登录限流：15 分钟窗口内错 5 次锁定；成功/失败都写审计日志；
- MPAN_NOAUTH=1 仅在 auth.debug_noauth=true 时生效（生产禁用）；
- settings.json / 排除词全部原子写入 + 0600；管理员操作留痕 audit.log。

v0.5.1：「立即补跑」改为向 worker 投递任务；新增死信重置；静态密码常量时间比较。
v0.5.2：按页门禁（auth.totp_pages）；TOTP 输满自动提交。
v0.5.3：信任设备令牌（mpan.security.TrustTokens）——验证后 30 分钟免验证，当天第 3 次 → 3 天，
        5 天内第 5 次 → 30 天，一天不活跃重新计算；管理员密码记住 1 天。
        令牌经 1px 隐藏组件 components/trust_store 存在浏览器 localStorage，服务端签名校验。
v0.1.18：看板 TOTP 安全引导——管理员解锁后若既无当前 TOTP 也无永久跳过标记，必须当场绑定 TOTP、
        或逐字输入风险声明后永久跳过，才会渲染管理面板（含账号添加）。安全页与安全引导共用一套
        TOTP 绑定逻辑；绑定后当前会话平滑切到门禁启用态；解除 TOTP 时轮换 admin.key 并清空
        totp_secret，执行全实例登录吊销。防粘贴输入框是 components/typed_declaration。
"""
from __future__ import annotations

import datetime as dt
import hmac
import html
import json
import time
from pathlib import Path
from typing import Optional

import pandas as pd
import streamlit as st

from mpan import jobs
from mpan import llm as mpan_llm
from mpan.config import audit_log, load_config, load_settings, save_settings, sync_start
from mpan.constants import APP_NAME, DATA_ORIGIN, PAGES
from mpan.db import Article, SyncRun, session
from mpan.ingest import SyncLocked, reset_dead_letters, sync_account, sync_lock, yesterday
from mpan.report import export_monthly
from mpan.security import (
    TOTP_ONBOARDING_DECLARATION_VERSION,
    TOTP_SKIP_KEY,
    TRUST_TOUCH_EVERY,
    LoginRateLimiter,
    TrustTokens,
    hash_password,
    needs_upgrade,
    rotate_server_key,
    totp_skip_acknowledged,
    verify_password,
)

RATE = LoginRateLimiter(max_fail=5, window_s=900)


# ---------------------------------------------------------------- 门禁判定
def gate_configured(conf: dict) -> bool:
    """是否配置了任何验证方式（TOTP / 访问密码）。"""
    auth = conf.get("auth", {}) or {}
    return bool(str(auth.get("totp_secret", "") or "").replace(" ", "") or auth.get("password"))


def protected_pages(conf: dict) -> set:
    """需要验证才可见的页面集合。未配置 = 全部（与 v0.5 整站门禁一致）；忽略未知页面名。"""
    raw = (conf.get("auth") or {}).get("totp_pages")
    if raw is None:
        return set(PAGES)
    return set(PAGES) & {str(x).strip() for x in raw}


def save_protected_pages(conf: dict, pages) -> list:
    """管理面板保存受保护页面 → settings.json auth.totp_pages（按 PAGES 顺序）。"""
    chosen = [p for p in PAGES if p in set(pages)]
    s = load_settings()
    s.setdefault("auth", {})["totp_pages"] = chosen
    save_settings(s)
    audit_log("save-totp-pages", ",".join(chosen) or "(无)")
    st.cache_data.clear()
    return chosen


def noauth_allowed(conf: dict) -> bool:
    """MPAN_NOAUTH 调试后门：必须显式 debug_noauth=true 才生效（生产禁用）。"""
    import os
    if os.environ.get("MPAN_NOAUTH") != "1":
        return False
    return bool((conf.get("auth", {}) or {}).get("debug_noauth"))


def _has_totp(conf: dict) -> bool:
    return bool(str((conf.get("auth") or {}).get("totp_secret", "") or "").replace(" ", ""))


def verify_totp(secret: str, code: str) -> bool:
    """TOTP 校验（允许 ±1 个 30 秒窗口）。异常一律视为失败。"""
    try:
        import pyotp
        return bool(code) and bool(pyotp.TOTP(secret).verify(str(code).strip(), valid_window=1))
    except Exception:
        return False


# ---------------------------------------------------------------- TOTP 绑定（v0.1.18：安全页与安全引导共用）
# 待绑定密钥只存会话、确认前不落盘；两个场景各用一套会话键，互不串状态。
TOTP_PENDING_KEY = {"security": "totp_new_secret", "onboarding": "__ob_totp_secret"}
TOTP_CODE_KEY = {"security": "totp_code", "onboarding": "__ob_totp_code"}

# 团队共享与二维码保管提示：只出现在真正生成二维码的绑定页，不在前置说明页重复展示。
TOTP_SHARED_HINTS = (
    "请妥善保存本二维码。如有多位团队成员需要访问，请由每位成员在自己的验证器中扫描同一二维码添加。"
    "绑定完成后，本页面不再显示二维码和完整密钥；未保存时，需要由 NAS 管理员查询服务端配置，"
    "或解除绑定后重新生成。重新绑定后，所有团队成员均须改用新二维码。",
    "该二维码等同于团队共享的看板登录凭据，请仅通过可信渠道分发。成员退出团队或二维码疑似泄露时，"
    "应及时重新绑定，并向保留访问权限的成员分发新二维码。",
)


def totp_provisioning_uri(secret: str, account: str) -> str:
    """验证器里的条目显示为「mp-assistant:<账号>」；全新安装先做引导、还没有账号时用应用名
    （pyotp 对空名字会写成「Secret」）。"""
    import pyotp
    return pyotp.TOTP(secret).provisioning_uri(name=str(account or "").strip() or APP_NAME,
                                               issuer_name="mp-assistant")


def totp_qr_png(uri: str) -> bytes:
    import io

    import qrcode
    qr = qrcode.QRCode(box_size=4, border=2)
    qr.add_data(uri)
    qr.make()
    buf = io.BytesIO()
    qr.make_image().save(buf, format="PNG")
    return buf.getvalue()


def totp_start_binding(ctx: str) -> str:
    """生成新的待绑定密钥（只存会话，确认前不落盘）；重新生成会替换上一个未确认的密钥。"""
    import pyotp
    secret = pyotp.random_base32()
    st.session_state[TOTP_PENDING_KEY[ctx]] = secret
    st.session_state.pop(TOTP_CODE_KEY[ctx], None)
    return secret


def totp_clear_pending(ctx: str) -> None:
    """清理待绑定状态：待绑定密钥与已输入的动态码。"""
    st.session_state.pop(TOTP_PENDING_KEY[ctx], None)
    st.session_state.pop(TOTP_CODE_KEY[ctx], None)


def totp_bind(ctx: str, code: str, acc_name: str) -> bool:
    """校验动态码并落盘绑定；成功返回 True（配置缓存与待绑定状态已清理）。错误动态码不能完成绑定。"""
    secret = str(st.session_state.get(TOTP_PENDING_KEY[ctx], "") or "")
    if not secret or not verify_totp(secret, code):
        return False
    s = load_settings()
    s.setdefault("auth", {})["totp_secret"] = secret
    save_settings(s)
    audit_log("bind-totp", acc_name)
    st.cache_data.clear()
    totp_clear_pending(ctx)
    return True


def render_totp_binding(ctx: str, acc_name: str) -> str:
    """实际二维码绑定页的共用部分：二维码、手动密钥、otpauth URI、团队共享与二维码保管提示、动态码输入框。

    返回当前输入的动态码；「确认绑定 / 取消 / 上一步」由调用方按场景摆放。
    """
    secret = str(st.session_state.get(TOTP_PENDING_KEY[ctx], "") or "")
    if not secret:
        return ""
    uri = totp_provisioning_uri(secret, acc_name)
    c_qr, c_key = st.columns([1, 1.4])
    with c_qr:
        st.image(totp_qr_png(uri), caption="验证器 App 扫码")
    with c_key:
        st.caption("无法扫码时手动录入密钥：")
        st.code(secret)
        st.caption("otpauth URI：")
        st.code(uri)
    with st.container(border=True):
        for hint in TOTP_SHARED_HINTS:
            st.caption(hint)
    return str(st.text_input("输入 App 当前显示的 6 位动态码确认绑定", max_chars=6,
                             key=TOTP_CODE_KEY[ctx]) or "")


# ---------------------------------------------------------------- 信任令牌（v0.5.3）
def trust_tokens(conf: dict):
    return TrustTokens.from_conf(conf) if gate_configured(conf) else None


def is_authed(conf: dict) -> bool:
    """已验证 = 会话里有签名有效、未过期、一天内活跃的信任令牌。"""
    if not gate_configured(conf):
        return True
    tok = st.session_state.get("__trust__")
    p = trust_tokens(conf).verify_trust(tok, dt.datetime.now()) if tok else None
    if p:
        return True
    if tok:
        st.session_state["__trust_prev__"] = tok   # 留给下次验证延续计数
        st.session_state.pop("__trust__", None)
    return False


def is_admin_authed(conf: dict) -> bool:
    """无门禁的凭证只存在服务端会话中，不接受浏览器令牌。"""
    session_only = not gate_configured(conf)
    slot = "__admin__" if session_only else "__admin_tok__"
    tok = st.session_state.get(slot)
    if isinstance(tok, str) and TrustTokens.from_conf(conf).verify_admin(
        tok, dt.datetime.now(), _current_admin_hash(), session_only=session_only
    ):
        return True
    st.session_state.pop(slot, None)
    return False


def _trust_component(key: str, trust=None, admin=None):
    """1px 隐藏组件：把待存令牌交给浏览器，并取回 localStorage 里的令牌（JSON 字符串）。"""
    try:
        import streamlit.components.v1 as components
        path = Path(__file__).resolve().parent / "components" / "trust_store"
        if not (path / "index.html").exists():
            raise FileNotFoundError(str(path))
        comp = components.declare_component("trust_store", path=str(path))
        return comp(key=key, trust=trust, admin=admin, default=None)
    except Exception:
        return None


def sync_trust(conf: dict) -> None:
    """每次运行：读回浏览器令牌并校验入会话；有待写入的令牌交给组件保存；活跃续期（≤ 每 10 分钟）。"""
    tk = trust_tokens(conf)
    if tk is None:
        st.session_state.setdefault("__trust_raw__", "{}")
        _flush_token_writes_without_gate()
        return
    st.session_state.pop("__trust_hold__", None)
    now = dt.datetime.now()
    tok = st.session_state.get("__trust__")
    if tok:
        p = tk.verify_trust(tok, now)
        if p and now - dt.datetime.fromisoformat(p["last"]) >= TRUST_TOUCH_EVERY:
            fresh = tk.touch(tok, now)
            if fresh:
                st.session_state["__trust__"] = fresh
                st.session_state["__trust_out__"] = fresh
    out_t = st.session_state.get("__trust_out__")
    out_a = st.session_state.get("__admin_out__")
    raw = _trust_component("__trust_store__", trust=out_t, admin=out_a)
    if out_t is not None or out_a is not None:
        st.session_state.pop("__trust_out__", None)
        st.session_state.pop("__admin_out__", None)
    if raw and raw != st.session_state.get("__trust_raw__"):
        st.session_state["__trust_raw__"] = raw
        try:
            data = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except Exception:
            data = {}
        changed = False
        t = str(data.get("trust") or "")
        if t and tk.verify_trust(t, now) and st.session_state.get("__trust__") != t:
            st.session_state["__trust__"] = t
            changed = True
        elif t:
            st.session_state["__trust_prev__"] = t    # 过期但可能仍活跃：留给下次验证延续计数
        a = str(data.get("admin") or "")
        if a and tk.verify_admin(a, now, _current_admin_hash()) and not st.session_state.get("__admin_tok__"):
            st.session_state["__admin_tok__"] = a
            changed = True
        if changed:
            st.rerun()


def trust_waited() -> bool:
    """浏览器组件是否已回报过（首次加载前先不画登录门，避免闪一下）。"""
    return "__trust_raw__" in st.session_state


def _flush_token_writes_without_gate() -> None:
    """无看板门禁时没有令牌要读回，但「写入 / 清除浏览器令牌」的指令仍须送达（v0.1.18）。

    解除 TOTP 后门禁可能随之关闭，残留的旧令牌要在这一轮交给 trust_store 从 localStorage 清掉。
    组件若只渲染一轮，可能在 iframe 处理完写入前就被下一次 rerun 卸载，所以再多保留一轮。
    """
    sending = ("__trust_out__" in st.session_state) or ("__admin_out__" in st.session_state)
    hold = st.session_state.pop("__trust_hold__", False)
    if not sending and not hold:
        return
    if sending:
        st.session_state["__trust_hold__"] = True
    _trust_component("__trust_store__",
                     trust=st.session_state.pop("__trust_out__", None) if sending else None,
                     admin=st.session_state.pop("__admin_out__", None) if sending else None)


_FLASH_KEY = "__flash__"
_FLASH_TTL_S = 8


def set_flash(msg: str) -> None:
    """跨 rerun 的结果提示：设置后 8 秒内的每一轮都显示，到期自动消失。

    不能只显示一轮——绑定 / 解除后浏览器令牌组件写完 localStorage 会回报并触发一次自动 rerun，
    只显示一轮的提示会在不到一秒内被冲掉。
    """
    st.session_state[_FLASH_KEY] = (msg, time.time())


def current_flash() -> str:
    """取出仍在有效期内的提示；已过期的顺手清除。"""
    item = st.session_state.get(_FLASH_KEY)
    if not item:
        return ""
    if time.time() - item[1] > _FLASH_TTL_S:
        st.session_state.pop(_FLASH_KEY, None)
        return ""
    return str(item[0])


def _mark_authed(conf: dict) -> None:
    now = dt.datetime.now()
    tk = trust_tokens(conf)
    if tk is not None:
        prev = st.session_state.get("__trust__") or st.session_state.get("__trust_prev__")
        token = tk.mint_trust(tk.chain_history(prev, now), now)
        st.session_state["__trust__"] = token
        st.session_state["__trust_out__"] = token
        st.session_state.pop("__trust_prev__", None)
        audit_log("login", f"ok level={tk.verify_trust(token, now)['lvl']}")
    else:
        audit_log("login", "ok")
    RATE.reset("login")


def logout(conf: dict, acc_name: str = "") -> None:
    st.session_state.pop("__trust__", None)
    st.session_state.pop("__trust_prev__", None)
    st.session_state.pop("__admin_tok__", None)
    st.session_state.pop("__admin__", None)
    if gate_configured(conf):
        st.session_state["__trust_out__"] = ""
        st.session_state["__admin_out__"] = ""
    audit_log("logout", acc_name)
    st.rerun()


# ---------------------------------------------------------------- 验证表单
def _totp_component(key: str, label: str):
    """输满 6 位自动提交的验证码输入框；组件不可用时退回普通输入框。"""
    try:
        import streamlit.components.v1 as components
        path = Path(__file__).resolve().parent / "components" / "totp_input"
        if not (path / "index.html").exists():
            raise FileNotFoundError(str(path))
        comp = components.declare_component("totp_input", path=str(path))
        return comp(key=key, label=label, default=None)
    except Exception:
        code = st.text_input(label, max_chars=6, key=key + "_fallback",
                             help="输入 6 位数字后按回车提交")
        return code if len(code) == 6 and code.isascii() and code.isdigit() else None


def _verify_password_input(conf: dict, pw: str) -> bool:
    plain_password = str((conf.get("auth") or {}).get("password", "") or "")
    return bool(plain_password) and hmac.compare_digest(pw.encode(), plain_password.encode())


def _fail(ctx: str, msg: str) -> None:
    RATE.record_fail("login")
    audit_log("login", "failed")
    time.sleep(1.2)
    if ctx:
        st.session_state[f"__totp_error_{ctx}"] = msg
        st.session_state[f"__totp_try_{ctx}"] = st.session_state.get(f"__totp_try_{ctx}", 0) + 1
        st.rerun()
    st.error(msg)


def _rate_locked() -> bool:
    wait = RATE.check("login")
    if wait:
        st.error(f"尝试过多，{wait // 60 + 1} 分钟后再试")
    return bool(wait)


def totp_form(conf: dict, ctx: str = "login") -> None:
    secret = str((conf.get("auth") or {}).get("totp_secret", "") or "").replace(" ", "")
    err = st.session_state.pop(f"__totp_error_{ctx}", None)
    if err:
        st.error(err)
    if _rate_locked():
        return
    code = _totp_component(f"__totp_{ctx}_{st.session_state.get(f'__totp_try_{ctx}', 0)}", "动态验证码")
    if not code:
        return
    if verify_totp(secret, code):
        _mark_authed(conf)
        st.rerun()
    _fail(ctx, "验证码错误")


def password_form(conf: dict, ctx: str = "login") -> None:
    if _rate_locked():
        return
    pw = st.text_input("访问密码", type="password", key=f"__login_pw_{ctx}")
    if st.button("进入", type="primary", key=f"__login_btn_{ctx}"):
        if _verify_password_input(conf, pw or ""):
            _mark_authed(conf)
            st.rerun()
        _fail("", "密码错误")


def login_gate(conf: dict, app_name: str):
    """整站登录门（所有页面都受保护时）；返回 True 表示已通过（含 debug 后门）。"""
    if noauth_allowed(conf):
        st.warning("MPAN_NOAUTH 调试模式：鉴权已跳过（仅限本机调试）")
        return True
    _l, mid, _r = st.columns([1.2, 2.2, 1.2])
    with mid:
        st.markdown(f'<div style="text-align:center;margin:6vh 0 10px;">'
                    f'<div style="display:inline-flex;width:64px;height:64px;border-radius:16px;'
                    f'background:linear-gradient(135deg,#1D5FAD,#3CA353);color:#fff;font-weight:800;'
                    f'font-size:26px;align-items:center;justify-content:center;margin-bottom:10px;">析</div>'
                    f'<div style="font-size:24px;font-weight:800;color:#12294E;">{app_name}</div></div>',
                    unsafe_allow_html=True)
        with st.container(border=True):
            if _has_totp(conf):
                totp_form(conf, ctx="login")
            else:
                password_form(conf, ctx="login")
    return False


def locked_page(conf: dict, label: str) -> None:
    """页内锁卡：该页面受保护且尚未验证。"""
    st.markdown(f'<div style="text-align:center;margin:7vh 0 8px;">'
                f'<div style="display:inline-flex;width:56px;height:56px;border-radius:16px;'
                f'background:#EEF3F8;color:#1D5FAD;font-size:24px;align-items:center;justify-content:center;'
                f'margin-bottom:10px;">&#128274;</div>'
                f'<div style="font-size:20px;font-weight:800;color:#12294E;">「{label}」需要验证</div></div>',
                unsafe_allow_html=True)
    _l, mid, _r = st.columns([1.4, 1.6, 1.4])
    with mid:
        if _has_totp(conf):
            totp_form(conf, ctx=f"page_{label}")
        elif gate_configured(conf):
            password_form(conf, ctx=f"page_{label}")
        else:
            st.info("未配置验证方式")


# ---------------------------------------------------------------- 管理员
def _current_admin_hash() -> str:
    # CLI password changes cannot clear Streamlit's cached dashboard configuration.
    conf = load_config()
    return str((conf.get("admin") or {}).get("password_hash") or "")


def _verified_admin_hash(pw: str) -> str:
    stored = _current_admin_hash()
    if verify_password(pw, stored):
        if needs_upgrade(stored):
            s = load_settings()
            if (s.get("admin") or {}).get("password_hash", stored) != stored:
                return ""
            stored = hash_password(pw)
            s.setdefault("admin", {})["password_hash"] = stored
            save_settings(s)
            audit_log("admin-passwd", "遗留哈希已升级为 Argon2/PBKDF2")
        return stored
    return ""


def admin_verify(pw: str) -> bool:
    return bool(_verified_admin_hash(pw))


def _merge_account_settings(name: str, **vals) -> None:
    s = load_settings()
    s.setdefault("accounts", {}).setdefault(name, {}).update(vals)
    save_settings(s)


def _accounts_lookup() -> list:
    try:
        from data_access import accounts
        return accounts()
    except Exception:
        from mpan.db import Account
        sx = session()
        try:
            return [(a.id, a.name, a.mock) for a in sx.query(Account).all()]
        finally:
            sx.close()


def _admin_init(acc_name: str) -> None:
    st.warning("尚未初始化管理员。请部署者在可信主机的终端设置管理员密码，然后刷新页面。")
    st.code("docker compose exec app python -m mpan.ingest admin-passwd")


def _admin_unlock(conf: dict, acc_name: str) -> None:
    st.text_input("管理员密码", type="password", key="__admin_pw__")
    if st.button("解锁", type="primary", key="__admin_go__"):
        wait = RATE.check("admin")
        if wait:
            st.error(f"尝试过多，{wait // 60 + 1} 分钟后再试")
        elif stored := _verified_admin_hash(st.session_state.get("__admin_pw__", "")):
            RATE.reset("admin")
            session_only = not gate_configured(conf)
            tok = TrustTokens.from_conf(conf).mint_admin(dt.datetime.now(), stored, session_only=session_only)
            if not session_only:
                st.session_state["__admin_tok__"] = tok
                st.session_state["__admin_out__"] = tok
            else:
                st.session_state["__admin__"] = tok
            audit_log("admin-unlock", acc_name)
            st.rerun()
        else:
            RATE.record_fail("admin")
            st.error("密码错误")


def _accounts_manage_panel(conf: dict) -> None:
    """账号清单 + 新增 + 删除（v0.1.4 多账号管理；v0.1.6 无账号引导复用）。"""
    st.caption("账号来自 config.toml 的 [[accounts]]，或在下方新增（保存到 settings.json）。"
               "数据按账号隔离；顶部账号切换器在多账号时出现。")
    accounts_all = load_config().get("accounts", [])
    for a in accounts_all:
        flags = []
        if a.get("mock"):
            flags.append("模拟")
        if str(a.get("secret", "") or "").strip():
            flags.append("Secret 已配置")
        if str(a.get("appid", "") or "").strip():
            flags.append("AppID 已配置")
        st.caption(f"• **{a['name']}**" + (f"（{'，'.join(flags)}）" if flags else ""))
    st.divider()
    st.subheader("新增账号")
    n_name = st.text_input("内部名（唯一标识；凭据/任务按它匹配，建议用英文或拼音）",
                           key="acc_new_name")
    n_disp = st.text_input("显示名称（看板显示的别名，可留空）", key="acc_new_disp")
    nc1, nc2 = st.columns(2)
    with nc1:
        n_appid = st.text_input("AppID", key="acc_new_appid")
    with nc2:
        n_secret = st.text_input("AppSecret", type="password", key="acc_new_secret")
    n_mock = st.toggle("使用模拟数据", value=False, key="acc_new_mock",
                       help="开启后不调用微信接口、使用确定性模拟数据")
    if st.button("新增账号", type="primary", key="acc_new_go"):
        nm = n_name.strip()
        if not nm:
            st.error("请填写内部名")
        elif nm in {a["name"] for a in accounts_all}:
            st.error("内部名已存在")
        else:
            acc_vals = {"appid": n_appid.strip(), "mock": n_mock,
                        "display_name": n_disp.strip()}
            if n_secret.strip():
                acc_vals["secret"] = n_secret.strip()
            s = load_settings()
            s.setdefault("accounts", {})[nm] = acc_vals
            save_settings(s)
            from mpan.db import ensure_account
            ensure_account(nm, n_appid.strip(), n_mock)  # 建 DB 行，账号立即出现在看板下拉
            audit_log("account-create", f"{nm} mock={n_mock}")
            st.cache_data.clear()
            st.success(f"已新增账号「{nm}」。切到该账号后，在「数据起点与同步」页拉取数据。")
            st.rerun()
    st.divider()
    st.subheader("删除账号")
    st.caption("仅可删除在面板新增（settings.json 来源）且没有文章数据的账号；"
               "config.toml 里定义的账号请在配置文件中管理。")
    from mpan.config import toml_account_names
    deletable = sorted(set(load_settings().get("accounts") or {}) - toml_account_names())
    if deletable:
        del_name = st.selectbox("选择要删除的账号", deletable, key="acc_del_pick")
        from mpan.db import Account as _Ad
        from mpan.db import Article as _Ard
        s_del = session()
        try:
            row_del = s_del.query(_Ad).filter_by(name=del_name).first()
            n_art_del = (s_del.query(_Ard).filter_by(account_id=row_del.id).count()
                         if row_del else 0)
        finally:
            s_del.close()
        if n_art_del:
            st.caption(f"该账号已有 {n_art_del} 篇文章数据，不能删除（防止误删历史）")
        elif st.button("删除账号", key="acc_del_go"):
            s = load_settings()
            s.setdefault("accounts", {}).pop(del_name, None)
            save_settings(s)
            db_removed = True
            if row_del:
                s_del = session()
                try:
                    s_del.query(_Ad).filter_by(id=row_del.id).delete()
                    s_del.commit()
                except Exception as e:
                    s_del.rollback()
                    db_removed = False
                    st.error(f"配置已移除，但数据库账号存在关联数据（粉丝/分片/同步记录等），"
                             f"账号行未能删除：{e}")
                finally:
                    s_del.close()
            if db_removed:
                audit_log("account-delete", del_name)
                st.cache_data.clear()
                st.success(f"已删除账号「{del_name}」")
            else:
                audit_log("account-delete-partial", del_name)
            st.rerun()
    else:
        st.caption("暂无可删除的账号")


def _as_date(v) -> dt.date | None:
    """data_editor 的日期列返回值不一定是 date：已有行是 date/Timestamp，**空表新增行是 ISO 字符串**
    （Streamlit 把无类型空列当作 EMPTY，原样回传前端值）。统一归一；空值返回 None，无法识别抛 ValueError。"""
    if v is None or (not isinstance(v, str) and pd.isna(v)):
        return None
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    s = str(v).strip()
    if not s:
        return None
    return dt.date.fromisoformat(s[:10])


def _periods_frame(base: list) -> pd.DataFrame:
    """学期编辑器的初始表：空表也标明日期列类型，否则新增行日期会以字符串返回（见 _as_date）。"""
    frame = pd.DataFrame(base, columns=["学期", "开始", "结束"])
    if frame.empty:
        frame = frame.astype({"开始": "date32[pyarrow]", "结束": "date32[pyarrow]"})
    return frame


def _periods_from_frame(edited: pd.DataFrame):
    """编辑器表格 → (periods 字典, 错误说明列表)。忽略未填完整的行；开始晚于结束或日期无法识别的行进 errors。"""
    periods, errors = {}, []
    for _, r in edited.iterrows():
        nm = str(r["学期"]).strip() if pd.notna(r["学期"]) else ""
        try:
            sd, ed = _as_date(r["开始"]), _as_date(r["结束"])
        except ValueError:
            if nm:
                errors.append(f"{nm}（日期无法识别）")
            continue
        if not nm or sd is None or ed is None:
            continue
        if sd > ed:
            errors.append(f"{nm}（开始晚于结束）")
            continue
        periods[nm] = [sd.isoformat(), ed.isoformat()]
    return periods, errors


def _api_keys_panel() -> None:
    """检索 API 密钥管理（v0.1.12）：全局限流配置 / 生成 / 列表 / 改作用域 / 吊销。

    明文令牌只在创建后显示一次（清除前驻留会话，刷新即消失）；审计只记
    key_id 与备注，绝不含令牌或搜索词。
    """
    from mpan.api_keys import (
        api_limits,
        create_api_key,
        list_api_keys,
        revoke_api_key,
        save_api_limits,
        set_api_key_accounts,
    )
    from mpan.db import init_db
    init_db()      # 幂等：AppTest/独立调用路径下 app.py 的启动建表不保证已发生
    accounts = _accounts_lookup()
    acc_names = {a[0]: a[1] for a in accounts}
    st.caption("密钥供检索 API（GET /api/v1/search）使用：明文只在生成时显示一次，"
               "泄露即刻吊销；检索范围决定该 Key 能查到哪些账号的文章，改动即时生效、无需重发。")

    st.subheader("全局限流与配额")
    st.caption("对所有 Key 生效，改后即时生效（写进 settings.json）。重启后分钟限流窗口清零；"
               "多进程部署时各进程独立计数。当前单机压测基线约 200–250 QPS，"
               "调高限流前请自行评估设备能力。")
    lim = api_limits()
    n_rate = st.number_input("分钟限流（次 / 分钟 / Key）", min_value=1, step=10,
                             value=int(lim["rate_limit_per_minute"]), key="api_rate_limit")
    n_quota = st.number_input("全文返回小时配额（篇 / 小时 / Key）", min_value=1, step=50,
                              value=int(lim["full_hourly_quota"]), key="api_full_quota")
    if st.button("保存限流配置", type="primary", key="api_limits_save"):
        try:
            save_api_limits(rate_limit_per_minute=int(n_rate),
                            full_hourly_quota=int(n_quota))
            audit_log("save-api-limits", f"rate={int(n_rate)}/min quota={int(n_quota)}/h")
            st.success("已保存，即时生效")
        except ValueError as e:
            st.error(str(e))

    st.divider()
    st.subheader("生成密钥")
    n_label = st.text_input("备注（必填，方便泄露时识别与吊销）", key="api_key_label",
                            placeholder="如：公文写作系统 / Agent-B")
    n_scope = st.multiselect("检索范围（可多选；清空 = 该 Key 无法检索）",
                             list(acc_names), format_func=acc_names.get,
                             default=list(acc_names), key="api_key_scope_ms")
    n_exempt = st.toggle("不受全文配额限制（仍受分钟限流）", value=False, key="api_key_exempt",
                         help="给可信调用方（如公文写作系统）用：跳过全文小时配额")
    if st.button("生成密钥", type="primary", key="api_key_create"):
        try:
            _row, token = create_api_key(n_label.strip(), n_scope, quota_exempt=n_exempt)
            st.session_state["api_new_token"] = token
            audit_log("api-key-create",
                      f"{n_label.strip()} key_id={_row.key_id} scope={len(n_scope)} "
                      f"exempt={n_exempt}")
            st.rerun()
        except ValueError as e:
            st.error(str(e))

    token = st.session_state.get("api_new_token")
    if token:
        st.warning("请立即复制保存——明文仅此一次显示，清除或刷新后无法再查看。")
        st.code(token, language=None)
        if st.button("我已保存，清除显示", key="api_token_dismiss"):
            st.session_state.pop("api_new_token", None)
            st.rerun()

    st.divider()
    st.subheader("已有密钥")
    rows = list_api_keys()
    if not rows:
        st.caption("还没有密钥，先在上面生成一个。")
    for r in rows:
        status = "已吊销" if r["revoked"] else "启用中"
        head = f"{r['label'] or '(无备注)'} · {r['key_id']} · {status}"
        with st.expander(head):
            scope_txt = "、".join(r["accounts"]) or "（空）"
            used = r["last_used_at"].strftime("%Y-%m-%d %H:%M") if r["last_used_at"] else "从未使用"
            st.caption(f"作用域：{scope_txt}　|　调用 {r['call_count']} 次，最近 {used}　|　"
                       f"创建 {r['created_at'].strftime('%Y-%m-%d %H:%M')}"
                       + ("　|　不受全文配额" if r["quota_exempt"] else "")
                       + (f"　|　吊销于 {r['revoked_at'].strftime('%Y-%m-%d %H:%M')}"
                          if r["revoked_at"] else ""))
            new_scope = st.multiselect("检索范围", list(acc_names), format_func=acc_names.get,
                                       default=r["account_ids"],
                                       key=f"api_scope_ms_{r['key_id']}")
            c1, c2 = st.columns([1, 1])
            with c1:
                if st.button("保存作用域", key=f"api_scope_save_{r['key_id']}",
                             disabled=r["revoked"]):
                    set_api_key_accounts(r["key_id"], new_scope)
                    audit_log("api-key-scope-edit",
                              f"{r['key_id']} → {len(new_scope)} 账号")
                    st.rerun()
            with c2:
                if st.button("吊销", key=f"api_revoke_{r['key_id']}",
                             disabled=r["revoked"], type="primary"):
                    revoke_api_key(r["key_id"])
                    audit_log("api-key-revoke", f"{r['key_id']} {r['label']}")
                    st.rerun()


def _bigscreen_panel(conf: dict) -> None:
    """大屏配置（v0.1.14）：地址与令牌 / 展示账号 / 主题 / 行为节奏 / 低配降载。

    视觉在主题包（data/themes/*.json），行为在 settings.json [bigscreen]；
    保存即时生效——大屏端轮询 /api/v1/bs/theme 发现主题变化即重建，行为参数随
    下一次 /api/v1/bs/data 下发；全局字号倍率 font_scale 是唯一放行为面的视觉
    参数（免改主题文件），随 playback 下发，下一轮询或刷新页面生效。
    """
    import urllib.request

    from mpan.bigscreen import bs_conf
    from mpan.bigscreen_pack import DEFAULT_THEME_NAME, list_themes

    cfg = bs_conf(conf)
    st.subheader("大屏看板")
    st.caption("大屏服务随 compose 的 bigscreen 服务运行（端口 8503）；本页只写配置，"
               "改动保存后由大屏端自行生效，无需重启服务。全局字号倍率是唯一放在"
               "本页的视觉参数（免改主题文件），下一轮询或刷新页面生效。")

    # ---- 服务状态 ----
    # compose 下 app 容器的 127.0.0.1 不可达 bigscreen 容器：按候选表依次探测

    from mpan.bigscreen import bigscreen_health_urls

    ok = False
    for _url in bigscreen_health_urls(conf):
        try:
            with urllib.request.urlopen(_url, timeout=2) as r:
                ok = r.status == 200
        except Exception:
            ok = False
        if ok:
            break
    if ok:
        st.success("大屏服务运行中（端口 8503，只读令牌鉴权）")
    else:
        st.warning("未探测到大屏服务：compose 部署请确认 bigscreen 服务已启动；"
                   "本地开发请运行 python -m mpan.bigscreen")

    # ---- 地址与令牌 ----
    st.markdown("**大屏地址**（浏览器打开后全屏 F11，或 kiosk 模式常驻）")
    host = str(cfg.get("public_host") or "").strip()
    token = str(cfg.get("token") or "")
    path = f"/bigscreen?token={token}"
    if host:
        st.code(f"http://{host}:8503{path}", language=None)
    else:
        st.code(f"http://<服务器地址>:8503{path}", language=None)
        st.caption("把 <服务器地址> 换成部署机的内网 IP 或域名；也可在下方填入"
                   "「对外地址」后生成完整链接。token 只读、仅能看大屏数据，"
                   "泄露后在下方一键重置。")

    col1, col2 = st.columns([1, 3])
    with col1:
        if st.button("重置令牌", key="bs_reset_token"):
            import secrets
            data = load_settings()
            bs = data.get("bigscreen") or {}
            bs["token"] = secrets.token_urlsafe(24)
            data["bigscreen"] = bs
            save_settings(data)
            audit_log("bigscreen-config", "重置大屏只读令牌（旧令牌立即失效）")
            st.success("令牌已重置，旧地址立即失效；请复制新地址重新打开大屏。")
            st.rerun()
    with col2:
        st.caption("提示：重置后所有已打开的大屏页面会在下次拉数（默认 5 分钟内）时收到 401，"
                   "需换用新地址。")

    # ---- 表单 ----
    account_names = [a.get("name", "") for a in conf.get("accounts", [])]
    with st.form("bs_form"):
        st.markdown("**展示账号**")
        acc_choice = st.selectbox(
            "大屏展示的公众号",
            ["（默认第一个账号）"] + account_names,
            index=(["（默认第一个账号）"] + account_names).index(
                cfg.get("account_name") or "（默认第一个账号）")
            if (cfg.get("account_name") or "（默认第一个账号）") in
            (["（默认第一个账号）"] + account_names) else 0,
            key="bs_account")
        st.markdown("**主题**")
        names = [t["name"] for t in list_themes()]
        theme_choice = st.selectbox(
            "主题包（data/themes/ 下的文件；切换保存后刷新大屏页面生效）",
            names,
            index=names.index(cfg.get("active_theme") or DEFAULT_THEME_NAME)
            if (cfg.get("active_theme") or DEFAULT_THEME_NAME) in names else 0,
            key="bs_theme")
        st.markdown("**节奏**")
        c1, c2 = st.columns(2)
        refresh = c1.number_input("数据刷新间隔（秒）", min_value=5, max_value=3600,
                                  value=int(cfg.get("refresh_seconds") or 300), key="bs_refresh")
        carousel = c2.number_input("榜单轮播间隔（秒）", min_value=3, max_value=600,
                                   value=int(cfg.get("carousel_seconds") or 15), key="bs_carousel")
        fscale = c2.number_input(
            "全局字号倍率（0.5–2.0）",
            min_value=0.5, max_value=2.0, step=0.05,
            value=float(cfg.get("font_scale") or 1.0), key="bs_font_scale",
            help="跨 DPI/观看距离统一缩放大屏全部文字（CSS/KPI/图表/tooltip）。"
                 "常用 0.8–1.4；极端值可能拥挤。视觉参数唯一放此处的一项：免改主题文件，"
                 "保存后大屏端下一轮询（默认 300s）或刷新页面生效。")
        st.markdown("**夜间降亮度**")
        c3, c4, c5 = st.columns([1, 1, 1])
        night_on = c3.checkbox("启用（到点自动降低亮度，防夜间刺眼）",
                               value=bool(cfg.get("night_dim_enabled", True)), key="bs_night_on")
        night_start = c4.text_input("开始", value=str(cfg.get("night_dim_start") or "22:00"),
                                    key="bs_night_start")
        night_end = c5.text_input("结束", value=str(cfg.get("night_dim_end") or "07:00"),
                                  key="bs_night_end")
        st.markdown("**低配降载（默认关闭；大屏机出现卡顿再逐项打开）**")
        c6, c7, c8 = st.columns(3)
        dpr1 = c6.checkbox("限 1 倍像素密度", value=bool(cfg.get("perf_dpr_1")), key="bs_dpr1")
        svg = c7.checkbox("SVG 渲染器", value=bool(cfg.get("perf_svg")), key="bs_svg")
        noanim = c8.checkbox("关闭过渡动画", value=bool(cfg.get("perf_no_animation", True)),
                             key="bs_noanim")
        public_host = st.text_input("对外地址（仅用于拼接上方完整链接，如 192.168.1.10 或 bs.example.edu.cn）",
                                    value=host, key="bs_host")
        saved = st.form_submit_button("保存大屏配置")

    if saved:
        acc_name_save = "" if acc_choice == "（默认第一个账号）" else acc_choice
        import re as _re
        valid = True
        for label, val, pat in (("夜间开始", night_start, r"^([01]?\d|2[0-3]):[0-5]\d$"),
                                ("夜间结束", night_end, r"^([01]?\d|2[0-3]):[0-5]\d$")):
            if not _re.match(pat, val.strip()):
                st.error(f"{label} 需为 HH:MM 格式，收到 {val!r}；未保存")
                valid = False
        if not valid:
            return
        data = load_settings()
        bs = data.get("bigscreen") or {}
        bs.update({
            "account_name": acc_name_save,
            "active_theme": theme_choice,
            "refresh_seconds": int(refresh),
            "carousel_seconds": int(carousel),
            "font_scale": float(fscale),
            "night_dim_enabled": bool(night_on),
            "night_dim_start": night_start.strip(),
            "night_dim_end": night_end.strip(),
            "perf_dpr_1": bool(dpr1),
            "perf_svg": bool(svg),
            "perf_no_animation": bool(noanim),
            "public_host": public_host.strip(),
        })
        data["bigscreen"] = bs
        save_settings(data)
        audit_log("bigscreen-config",
                  f"更新大屏配置：账号={acc_name_save or '默认'} 主题={theme_choice} "
                  f"刷新={int(refresh)}s 轮播={int(carousel)}s 字号倍率={float(fscale):.2f} "
                  f"夜间={'开' if night_on else '关'}")
        st.success("已保存；大屏端下一次拉数（按刷新间隔）自动生效。")


# ---------------------------------------------------------------- 看板 TOTP 安全引导（v0.1.18）
OB_STEP = "__ob_step"                # explain → guide → bind / declare
OB_DECL_DRAFT = "__ob_decl_draft"    # 声明输入草稿：只存会话（返回上一页不丢），不落盘
OB_SKIP_LABEL = "我已理解该项目的安全门禁机制，选择暂不绑定"

# 永久跳过前必须逐字输入的风险声明。页面展示与服务端校验共用这一个常量，保证「所见即所输」。
TOTP_SKIP_DECLARATION = (
    "我理解，不绑定一次性验证码（TOTP）并将服务端口直接映射到公网，相关页面展示的数据将不受访问密码限制，"
    "互联网上的任何访问者都有权查看这些数据。我已认识到不绑定 TOTP 的风险。"
    "我确认，本部署实例仅在安全、可信的内部网络中使用；"
    "我明白，该内部网络中的任何设备均有权访问相关页面并查看其中数据。"
    "我决定不绑定一次性验证码TOTP，并承担由此风险产生的后果。"
)


def onboarding_needed(conf: dict) -> bool:
    """安全引导判定：有当前 TOTP 或永久跳过标记 → 正常管理面板；两者都没有 → 安全引导。

    不看是否已有公众号、是否第一个账号、是否新装、是否配置访问密码、历史上是否绑定过——
    新实例、老实例、解除过 TOTP 的实例用同一判断。
    """
    return not (_has_totp(conf) or totp_skip_acknowledged(conf))


def declaration_matches(typed: str) -> bool:
    """声明的服务端权威校验：仅允许去除首尾空白，中间文字、空格、标点必须完全一致。"""
    return str(typed or "").strip() == TOTP_SKIP_DECLARATION


def accept_totp_onboarding_skip(acc_name: str = "") -> None:
    """写入永久跳过标记：原子写入 0600；只存声明版本与确认时间，不保存用户输入的声明正文。"""
    s = load_settings()
    s.setdefault("auth", {})[TOTP_SKIP_KEY] = {
        "version": TOTP_ONBOARDING_DECLARATION_VERSION,
        "accepted_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    save_settings(s)
    audit_log("totp-onboarding-skip", f"version={TOTP_ONBOARDING_DECLARATION_VERSION} account={acc_name or '-'}")
    st.cache_data.clear()


def _ob_reset() -> None:
    for k in (OB_STEP, OB_DECL_DRAFT):
        st.session_state.pop(k, None)


def _ob_set_step(step: str) -> None:
    """on_click 回调只改状态：回调里 st.rerun() 是空操作并会弹出警告，脚本在回调后本来就会重跑。"""
    st.session_state[OB_STEP] = step


def _ob_go(step: str) -> None:
    """非回调路径（按钮点击后 inline 处理）：改状态并立即重跑。"""
    _ob_set_step(step)
    st.rerun()


def _ob_start_bind() -> None:
    """进入二维码页即生成新的待绑定密钥（每次进入换一个，未确认的旧密钥作废）。"""
    st.session_state[OB_STEP] = "bind"
    totp_start_binding("onboarding")


def _adopt_gate_enabled_session(conf: dict) -> None:
    """绑定 TOTP 后门禁即刻启用，当前会话的类型随之改变——这里做平滑切换，不让管理员被锁在外面。

    conf 须为绑定后重新读取的配置。
    - 看板：旧信任令牌按新密钥签名必已失效；刚核对过动态码即已证明持有验证器，直接签发新的看板信任令牌；
    - 管理员：无门禁时的管理员凭证只存在服务端会话（session_only），门禁启用后不再被接受——该会话本身
      已验证过管理员密码，换发门禁启用后的管理员令牌（与其他设备一样记住 1 天）。
    """
    _mark_authed(conf)
    if not st.session_state.get("__admin_tok__"):
        tok = TrustTokens.from_conf(conf).mint_admin(dt.datetime.now(), _current_admin_hash())
        st.session_state["__admin_tok__"] = tok
        st.session_state["__admin_out__"] = tok
    st.session_state.pop("__admin__", None)


def unbind_totp(acc_name: str = "") -> None:
    """解除 TOTP 并执行全实例登录吊销（v0.1.18）。

    1. 先原子轮换 data/admin.key：所有旧管理员令牌失效——本浏览器与其他设备记住的 1 天令牌，以及无看板
       门禁时保存在各服务端会话里的 session_only 令牌。先吊销再解除：中途失败时 TOTP 仍在，不会留下
       「已解除但未吊销」的半完成状态；
    2. 清空 auth.totp_secret：看板派生签名密钥随之变化，所有浏览器持有的旧看板信任令牌自动失效；
    3. 当前设备立即退出：清会话令牌，并通知浏览器清 localStorage 与本页临时状态。
    不影响大屏只读 token、检索 API Key、公众号凭据；永久跳过标记不受影响。
    """
    rotate_server_key("admin.key")
    s = load_settings()
    s.setdefault("auth", {})["totp_secret"] = ""
    save_settings(s)
    audit_log("unbind-totp", f"{acc_name or '-'}（已执行全实例登录吊销：看板信任令牌 + 管理员令牌）")
    st.cache_data.clear()
    for k in ("__trust__", "__trust_prev__", "__admin_tok__", "__admin__", "__admin_pw__"):
        st.session_state.pop(k, None)
    st.session_state["__trust_out__"] = ""
    st.session_state["__admin_out__"] = ""
    totp_clear_pending("security")
    totp_clear_pending("onboarding")
    _ob_reset()
    st.session_state["show_admin"] = False
    set_flash("已解除 TOTP 绑定。所有设备的看板信任与管理员登录均已失效，本设备已退出。")
    st.rerun()


def _ob_stepper(step: str) -> None:
    """页眉进度：① 安全机制说明 → ② TOTP 使用方法 → ③ 二选一：绑定 TOTP / 逐字风险确认。"""
    current = {"explain": 1, "guide": 2}.get(step, 3)
    names = ["① 安全机制说明", "② 什么是 TOTP、如何添加", "③ 二选一：绑定 TOTP / 逐字风险确认"]
    cells = [f'<span style="{"font-weight:700;color:#1D5FAD;" if i == current else "color:#7A89A0;"}">{n}</span>'
             for i, n in enumerate(names, 1)]
    st.markdown('<div style="display:flex;gap:18px;flex-wrap:wrap;font-size:13px;padding:4px 0 10px;">'
                + "".join(cells) + "</div>", unsafe_allow_html=True)


def _ob_page_explain() -> None:
    """分页一：两种保护各自负责什么。本页只提供「下一步」。"""
    with st.container(border=True):
        st.markdown("**管理员密码：保护管理操作**")
        st.write("管理员密码是必须初始化的管理凭据，用于保护管理工作区。只有持有管理员密码，才能管理公众号凭据、"
                 "执行数据同步、创建或吊销 API 密钥、修改大屏配置以及调整安全设置。")
        st.warning("管理员密码只负责保护管理操作。仅设置管理员密码，不会限制其他访问者查看业务页面。")
    with st.container(border=True):
        st.markdown("**TOTP 动态验证码：保护业务页面的查看权限**")
        st.write("TOTP 用于保护业务页面的查看权限。启用后，访问受保护的总览、榜单、检索、系统状态等页面，"
                 "需要输入验证器当前显示的六位动态码。保护范围可以按页面配置。")
        st.write("团队多人使用时，由每位成员在自己的验证器中添加同一绑定二维码。")
    st.info("接下来二选一：当场绑定 TOTP；或逐字输入风险声明，确认后跳过。两条路选其一即可，不需要先后完成。")
    st.button("下一步", type="primary", key="__ob_next", on_click=_ob_set_step, args=("guide",))


def _ob_page_guide() -> None:
    """分页二：什么是 TOTP、怎么往验证器里加。本页不展示二维码及保管提示。"""
    st.markdown("**什么是 TOTP？**")
    st.write("简单说，就是手机验证器中每隔约 30 秒自动更换的六位动态码。首次使用时，用验证器扫描二维码完成绑定；"
             "以后访问受保护页面时，打开手机验证器，把当前显示的六位数字填入即可，不需要接收短信。")
    st.divider()
    st.markdown("**苹果用户**")
    st.write("iOS 18 及以上版本可使用 iPhone 自带的“密码”App，无需安装其他应用。")
    st.write("首次绑定时，可使用 iPhone 相机扫描绑定页面显示的二维码并按提示添加；也可以打开“密码”App，"
             "选择本项目条目，轻点“编辑 → 设置验证码”，手动输入设置密钥。以后需要验证时，打开该项目即可查看"
             "当前验证码。")
    st.markdown("[查看苹果官方操作说明](https://support.apple.com/zh-cn/guide/iphone/ipha6173c19f/ios)")
    st.caption("苹果官方文档包含相机扫码、手动输入设置密钥和查看验证码的操作步骤。")
    st.divider()
    st.markdown("**安卓用户**")
    st.write("推荐使用 Aegis Authenticator。它免费开源，支持 TOTP、二维码添加、本地加密存储与备份。")
    st.write("安装并打开 Aegis，首次使用按提示设置保险库密码。点击右下角“＋”，选择“扫描二维码”，扫描绑定页面"
             "显示的二维码。添加完成后，点击本项目条目即可查看或复制当前六位动态码。以后访问受保护页面时，"
             "打开 Aegis 查看即可，无需重复扫码。")
    st.markdown("[Aegis 官方网站](https://getaegis.app/)　｜　[源代码](https://github.com/beemdevelopment/Aegis)"
                "　｜　[F-Droid 安装页](https://f-droid.org/packages/com.beemdevelopment.aegis/)")
    st.caption("请仅从上述官方渠道下载，不要安装来源不明的修改版 APK。换手机前请使用加密备份功能。")
    b1, b2, b3 = st.columns([1, 1, 2.4])
    with b1:
        st.button("上一步", key="__ob_back_guide", on_click=_ob_set_step, args=("explain",))
    with b2:
        st.button("绑定 TOTP", type="primary", key="__ob_to_bind", on_click=_ob_start_bind)
    with b3:
        st.button(OB_SKIP_LABEL, key="__ob_to_declare", on_click=_ob_set_step, args=("declare",))


def _ob_page_bind(acc_name: str) -> None:
    """实际二维码绑定页：验证成功即完成，不出现风险声明、不写跳过标记。"""
    if not st.session_state.get(TOTP_PENDING_KEY["onboarding"]):
        totp_start_binding("onboarding")          # 没有待绑定密钥却停在本页（如刷新后）：重新生成
    st.write("用验证器扫描下方二维码（或手动录入密钥），再输入验证器当前显示的六位动态码完成绑定。")
    code_in = render_totp_binding("onboarding", acc_name)
    b1, b2, _ = st.columns([1, 1.6, 3])
    with b1:
        if st.button("上一步", key="__ob_bind_back"):
            totp_clear_pending("onboarding")
            _ob_go("guide")
    with b2:
        if st.button("确认绑定", type="primary", key="__ob_bind_confirm"):
            if totp_bind("onboarding", code_in, acc_name):
                _adopt_gate_enabled_session(load_config())
                set_flash("TOTP 绑定成功，看板门禁已生效：受保护页面现在需要输入动态码。")
                _ob_reset()
                st.rerun()
            st.error("验证码不对或已过期，请重试")


def _ob_page_declare(acc_name: str) -> None:
    """分页三：逐字风险确认。只有输入与声明完全一致并最终确认，才写入永久跳过标记。"""
    st.write("选择暂不绑定前，请完整阅读以下声明，并在下方逐字输入：")
    st.markdown('<div style="color:#B3261E;font-weight:700;line-height:1.9;background:#FFF7F6;'
                'border:1px solid #F0C4C0;border-radius:10px;padding:12px 16px;">'
                + html.escape(TOTP_SKIP_DECLARATION) + "</div>", unsafe_allow_html=True)
    st.info("请逐字输入上述声明，不能复制粘贴。")
    draft = str(st.session_state.get(OB_DECL_DRAFT, "") or "")
    typed = _typed_declaration_component("__ob_decl_input", "逐字输入上述声明", value=draft)
    if typed is not None and str(typed) != draft:
        draft = st.session_state[OB_DECL_DRAFT] = str(typed)   # 草稿只留在会话里，不落盘
    matched = declaration_matches(draft)
    b1, b2, _ = st.columns([1, 1.6, 3])
    with b1:
        st.button("上一步", key="__ob_back_declare", on_click=_ob_set_step, args=("guide",))
    with b2:
        if st.button("确认并永久跳过", type="primary", key="__ob_skip_confirm", disabled=not matched):
            if declaration_matches(draft):                    # 服务端权威校验，不依赖前端限制
                accept_totp_onboarding_skip(acc_name)
                set_flash("已记录你的选择：暂不绑定 TOTP。之后可随时在「安全」页绑定，绑定立即生效。")
                _ob_reset()
                st.rerun()


def render_security_onboarding(acc_name: str) -> None:
    """管理员解锁后的安全引导：没有当前 TOTP 也没有永久跳过标记时，代替管理面板渲染。"""
    step = st.session_state.get(OB_STEP) or "explain"
    st.subheader("看板安全设置")
    st.caption("管理员密码已经保护了管理操作；业务页面（总览、榜单等）的查看权限需要 TOTP 动态验证码来保护。"
               "请选择绑定 TOTP，或确认风险后跳过。")
    _ob_stepper(step)
    if step == "bind":
        _ob_page_bind(acc_name)
    elif step == "declare":
        _ob_page_declare(acc_name)
    elif step == "guide":
        _ob_page_guide()
    else:
        _ob_page_explain()


def _typed_declaration_component(key: str, label: str, value: str = "") -> Optional[str]:
    """禁止粘贴 / 拖放的逐字输入框（自定义组件 typed_declaration）；组件不可用时退回普通多行输入。

    前端拦截只用于保证正常的知情确认交互，浏览器开发者工具仍可绕过——服务端始终执行完整字符串校验。
    """
    try:
        import streamlit.components.v1 as components
        path = Path(__file__).resolve().parent / "components" / "typed_declaration"
        if not (path / "index.html").exists():
            raise FileNotFoundError(str(path))
        comp = components.declare_component("typed_declaration", path=str(path))
        return comp(key=key, label=label, value=value, default=None)
    except Exception:
        return st.text_area(label, value=value, key=key + "_fallback", max_chars=len(TOTP_SKIP_DECLARATION) + 2,
                            placeholder="请手动逐字输入")


def render_admin_dialog(acc_name: str, conf: dict):
    """通过门禁后，仅执行选中的管理任务。"""
    # v0.1.2：加了 gate_configured 条件——fresh start（未配置任何认证）时不再出现
    # 永远验证失败的「访问密码」框，否则首次初始化会死锁。
    if ("管理" in protected_pages(conf) and not is_authed(conf)
            and not noauth_allowed(conf) and gate_configured(conf)):
        if _has_totp(conf):
            totp_form(conf, ctx="admin")
        else:
            password_form(conf, ctx="admin")
        if st.button("关闭", key="close_admin_locked"):
            st.session_state["show_admin"] = False
            st.rerun()
        return

    if not is_admin_authed(conf):
        # v0.1.2 fresh-start：还没有管理员密码时引导完成初始化（此前解锁框
        # 对空哈希永远失败，而设置入口恰好在面板内，形成死锁）。
        if not str((load_config().get("admin") or {}).get("password_hash", "") or "").strip():
            _admin_init(acc_name)
        else:
            _admin_unlock(conf, acc_name)
        return

    # v0.1.18 安全引导：没有当前 TOTP 也没有永久跳过标记时，不渲染管理任务和账号添加界面
    if onboarding_needed(conf):
        render_security_onboarding(acc_name)
        return

    # v0.1.6：无任何账号时只显示账号管理（新增/删除），引导用户创建第一个账号；
    # 其余面板功能在有账号前无意义。
    if not conf["accounts"]:
        st.info("还没有任何公众号账号：在下方新增（可选模拟数据或真实凭据），"
                "保存后即可在「数据起点与同步」拉取数据。")
        _accounts_manage_panel(conf)
        return

    cfg = next((a for a in conf["accounts"] if a["name"] == acc_name),
               conf["accounts"][0] if conf["accounts"] else {"name": acc_name, "mock": True})
    with st.expander("首次使用指南"):
        st.write("1. 在「公众号凭据」新增账号，或先用模拟数据试用。\n"
                 "2. 切到目标账号，在「数据起点与同步」设置起点并立即补跑。\n"
                 "3. 同步完成后查看看板，在「专题榜单」整理文章，或在「报告导出」下载月报。")
    task = st.radio("选择管理任务", ["公众号凭据", "数据起点与同步", "关键词排除", "学期起止",
                                   "专题榜单", "API 密钥", "报告导出", "LLM 配置", "大屏", "安全"],
                    horizontal=True, key="admin_task")

    if task == "公众号凭据":
        _accounts_manage_panel(conf)

        st.divider()
        st.subheader("编辑当前账号（" + acc_name + "）")
        disp = st.text_input("显示名称（看板各处显示的别名，留空则显示内部名）",
                             value=str(cfg.get("display_name", "") or ""), key="acc_disp")
        appid = st.text_input("AppID", value=str(cfg.get("appid", "")))
        secret = st.text_input("AppSecret", value="", type="password",
                               placeholder="已配置，留空保持不变" if cfg.get("secret") else "")
        mock = st.toggle("使用模拟数据", value=bool(cfg.get("mock", True)),
                         help="开启后不调用微信接口、使用确定性模拟数据；接入真实公众号请关闭")
        if st.button("保存凭据", type="primary", key="save_creds"):
            vals = {"appid": appid.strip(), "mock": mock,
                    "display_name": disp.strip()}
            if secret.strip():
                vals["secret"] = secret.strip()
            _merge_account_settings(acc_name, **vals)
            audit_log("save-credentials", f"{acc_name} disp={disp.strip() or '-'} mock={mock}")
            st.cache_data.clear()
            st.success("已保存")

    elif task == "关键词排除":
        stop = Path(__file__).resolve().parent.parent / "data" / "keyword_stoplist.json"
        try:
            words = json.loads(stop.read_text(encoding="utf-8")) if stop.exists() else []
        except Exception:
            words = []
        txt = st.text_area("排除词（每行一个）", value="\n".join(words), height=220)
        if st.button("保存排除列表", type="primary", key="save_stop"):
            from mpan.config import atomic_write_text
            ws = sorted({w.strip() for w in txt.splitlines() if w.strip()})
            atomic_write_text(stop, json.dumps(ws, ensure_ascii=False), mode=0o644)
            st.session_state.pop("kw_excl_ms", None)
            st.cache_data.clear()
            audit_log("save-stoplist", f"{len(ws)} 词")
            st.success(f"已保存 {len(ws)} 个词")

        st.divider()
        st.subheader("领域词表（分词白名单）")
        st.caption("本校专属词汇（校名、校区、特色项目等）加入后，关键词提取更准确；"
                   "与内置通用高校词表合并生效，保存到 data/lexicon.json，每行一个。")
        from mpan.nlp import custom_lexicon, save_custom_lexicon
        cur_words = custom_lexicon()
        lex_txt = st.text_area("自定义领域词（每行一个）", value="\n".join(cur_words),
                               height=140, key="lex_ta",
                               placeholder="如：示例账号、某某校区、特色项目名")
        if st.button("保存领域词表", type="primary", key="save_lex"):
            ws = save_custom_lexicon([w for w in lex_txt.splitlines()])
            audit_log("save-lexicon", f"{len(ws)} 词")
            st.cache_data.clear()
            st.success(f"已保存 {len(ws)} 个自定义词（与内置通用词表合并生效）")

        # LLM 优化词表：凭据与 LLM 都配置好后显示；手动触发一次，
        # 由 LLM 分析库内文章提炼本校专属词（后续每日同步/分类自动沿用，无需重复生成）。
        llm_cfg = load_config().get("llm", {}) or {}
        creds_ok = (bool(str(cfg.get("appid", "") or "").strip())
                    and bool(str(cfg.get("secret", "") or "").strip()))
        llm_ok = bool(llm_cfg.get("enabled") and llm_cfg.get("api_key"))
        if creds_ok and llm_ok:
            st.divider()
            if st.button("使用 LLM 优化关键词表", type="primary", key="llm_lex_go"):
                import mpan.llm as _mllm
                from mpan.db import Account as _A2
                from mpan.db import Article as _Art2
                from mpan.db import session as _sess
                from mpan.llm import configure as _llmconf
                from mpan.llm import suggest_lexicon
                s_x = _sess()
                try:
                    acc_row_x = s_x.query(_A2).filter_by(name=acc_name).first()
                    n_x = (s_x.query(_Art2).filter_by(account_id=acc_row_x.id).count()
                           if acc_row_x else 0)
                finally:
                    s_x.close()
                if n_x < 10:
                    st.warning(f"等待初始拉取文章完成（当前 {n_x} 篇）——同步完成后再来生成词表")
                else:
                    with st.spinner(f"LLM 正在分析最近 {min(n_x, 120)} 篇文章…"):
                        s_x = _sess()
                        try:
                            arts_x = (s_x.query(_Art2)
                                      .filter_by(account_id=acc_row_x.id)
                                      .order_by(_Art2.publish_date.desc())
                                      .limit(120).all())
                        finally:
                            s_x.close()
                        samples = [{"title": a.title, "excerpt": (a.body_text or "")[:100]}
                                   for a in arts_x]
                        _llmconf(llm_cfg)
                        words_x = suggest_lexicon(samples, custom_lexicon())
                    if words_x:
                        save_custom_lexicon(list(dict.fromkeys(custom_lexicon() + words_x)))
                        audit_log("llm-lexicon", f"+{len(words_x)} 词")
                        st.cache_data.clear()
                        st.success("已合并生效，新增 "
                                   + f"{len(words_x)} 词：" + "、".join(words_x))
                    else:
                        st.error(f"LLM 调用失败：{_mllm.LAST_ERROR}")

    elif task == "数据起点与同步":
        start = st.date_input("数据拉取起点", value=sync_start(conf))
        if st.button("保存起点", key="save_start"):
            s = load_settings()
            s.setdefault("sync", {})["start_date"] = start.isoformat()
            save_settings(s)
            audit_log("save-sync-start", start.isoformat())
            st.success("已保存")
        st.divider()
        alive = jobs.is_worker_alive()
        pending = [j for j in jobs.pending_jobs() if j.get("account") == acc_name]
        st.caption("worker 在线，由其执行" if alive else "worker 未运行，页面内执行")
        if st.button("立即补跑", type="primary", key="run_sync", disabled=bool(pending)):
            if alive:
                jobs.enqueue_sync(acc_name, by="admin")
                st.session_state["_last_job_at"] = dt.datetime.now().isoformat(timespec="seconds")
                st.success("已投递（最近 31 天增量窗口）")
            else:
                from mpan.db import ensure_account
                from mpan.wechat_client import make_client
                try:
                    with st.spinner("同步中…"):
                        c = load_config()
                        ccfg = next(a for a in c["accounts"] if a["name"] == acc_name)
                        acc = ensure_account(ccfg["name"], ccfg.get("appid", ""), ccfg.get("mock", True))
                        cl = make_client(ccfg["name"], ccfg.get("appid", ""), ccfg.get("secret", ""),
                                         ccfg.get("mock", True), end=yesterday())
                        with sync_lock():
                            run = sync_account(acc, cl, trigger="admin", with_followers=True)
                        audit_log("admin-resync", f"{acc_name}: {run.status}")
                    st.cache_data.clear()
                    st.success(f"同步完成：{run.status}")
                except SyncLocked:
                    st.error("已有同步在运行")
                except Exception as e:
                    st.error(f"同步失败：{e}")
        st.caption(f"当前同步起点：{sync_start(conf).isoformat()}（官方逐篇数据起点 "
                   f"{DATA_ORIGIN}；官方对超出可查窗口的日期无法返回数据）")
        if st.button("从起点全量补齐", key="run_full", disabled=bool(pending),
                     help="从同步起点回补到昨天的全部缺口（单轮上限 500 天，超出部分后续轮次自动接续）"):
            if alive:
                jobs.enqueue_sync(acc_name, by="admin", full=True)
                st.session_state["_last_job_at"] = dt.datetime.now().isoformat(timespec="seconds")
                st.success("已投递全量补齐（从起点回补，worker 执行，可离开页面）")
            else:
                from mpan.db import ensure_account
                from mpan.wechat_client import make_client
                try:
                    with st.spinner("全量补齐中（可能需要数分钟）…"):
                        c = load_config()
                        ccfg = next(a for a in c["accounts"] if a["name"] == acc_name)
                        acc = ensure_account(ccfg["name"], ccfg.get("appid", ""), ccfg.get("mock", True))
                        cl = make_client(ccfg["name"], ccfg.get("appid", ""), ccfg.get("secret", ""),
                                         ccfg.get("mock", True), end=yesterday())
                        with sync_lock():
                            run = sync_account(acc, cl, trigger="admin", with_followers=True,
                                               start=sync_start(conf))
                        audit_log("admin-full-sync", f"{acc_name}: {run.status}")
                    st.cache_data.clear()
                    st.success(f"全量补齐完成：{run.status}")
                except SyncLocked:
                    st.error("已有同步在运行")
                except Exception as e:
                    st.error(f"全量补齐失败：{e}")
        if pending:
            st.info("等待 worker 执行…")
        if "_last_job_at" in st.session_state or alive:
            _account_id = next((a[0] for a in _accounts_lookup() if a[1] == acc_name), None)

            @st.fragment(run_every=5)
            def _run_progress():
                if _account_id is None:
                    return
                sx = session()
                try:
                    r = (sx.query(SyncRun).filter_by(account_id=_account_id)
                         .order_by(SyncRun.started_at.desc()).first())
                finally:
                    sx.close()
                if r is None:
                    return
                status_cn = {"success": "成功", "failed": "失败", "partial": "部分成功",
                             "running": "进行中"}.get(r.status, r.status)
                st.caption(f"最近一次 {r.started_at:%m-%d %H:%M} · {status_cn} · "
                           f"{r.days} 天 / {r.api_calls or 0} 次调用")

            _run_progress()
        st.divider()
        _aid = next((a[0] for a in _accounts_lookup() if a[1] == acc_name), None)
        sx = session()
        try:
            n_dead = (sx.query(Article).filter(Article.account_id == _aid,
                                               Article.fetch_dead == True).count()  # noqa: E712
                      if _aid is not None else 0)
            n_retrying = (sx.query(Article)
                          .filter(Article.account_id == _aid, Article.fetch_status == "failed",
                                  Article.fetch_dead == False).count()  # noqa: E712
                          if _aid is not None else 0)
        finally:
            sx.close()
        if n_dead or n_retrying:
            st.caption(f"正文抓取：重试中 {n_retrying} 篇，死信 {n_dead} 篇")
        if n_dead and st.button("重置死信", key="reset_dead"):
            sx = session()
            try:
                n = reset_dead_letters(sx, _aid)
            finally:
                sx.close()
            audit_log("reset-dead-letters", f"{acc_name}: {n}")
            st.success(f"已重置 {n} 篇")
            st.rerun()

    elif task == "学期起止":
        base = [{"学期": nm, "开始": dt.date.fromisoformat(sp[0]), "结束": dt.date.fromisoformat(sp[1])}
                for nm, sp in (conf.get("periods") or {}).items()]
        edited = st.data_editor(
            _periods_frame(base),
            num_rows="dynamic", width="stretch", hide_index=True, key="periods_editor",
            column_config={
                "学期": st.column_config.TextColumn("学期名称", width="medium"),
                "开始": st.column_config.DateColumn("开始日期", default=dt.date.today()),
                "结束": st.column_config.DateColumn("结束日期", default=dt.date.today()),
            },
        )
        if st.button("保存学期起止", type="primary", key="save_periods"):
            periods_new, bad = _periods_from_frame(edited)
            if bad:
                st.error(f"未保存，请修正：{'、'.join(bad)}")
            else:
                s = load_settings()
                s["periods"] = periods_new
                save_settings(s)
                conf["periods"] = periods_new
                st.cache_data.clear()
                audit_log("save-periods", f"{len(periods_new)} 学期")
                st.success(f"已保存 {len(periods_new)} 个学期")

    elif task == "安全":
        np1 = st.text_input("新管理员密码", type="password", key="np1")
        np2 = st.text_input("确认新密码", type="password", key="np2")
        if st.button("设置管理员密码", type="primary", key="save_pw"):
            if len(np1) < 8:
                st.error("至少 8 位")
            elif np1 != np2:
                st.error("两次输入不一致")
            else:
                from mpan.ingest import set_admin_password
                set_admin_password(np1)
                st.session_state.pop("__admin__", None)
                st.session_state.pop("__admin_tok__", None)
                if gate_configured(conf):
                    st.session_state["__admin_out__"] = ""
                st.rerun()

        st.divider()
        st.subheader("需要验证的页面")
        st.caption("首次验证 30 分钟免验证；当天第 3 次验证 3 天；5 天内第 5 次 30 天；一天不活跃重新计算。"
                   "管理员密码记住 1 天。新页面（如「检索」）上线时默认不受保护——"
                   "发布后必须在这里手动勾选保存，否则该页公开访问。")
        cur = [p for p in PAGES if p in protected_pages(conf)]
        picked = st.multiselect("受保护页面", PAGES, default=cur, key="totp_pages_ms")
        c1, c2, c3 = st.columns([1, 1, 1])
        with c1:
            if st.button("保存", type="primary", key="save_pages"):
                chosen = save_protected_pages(conf, picked)
                st.success("已保存：" + ("、".join(chosen) if chosen else "全部公开"))
        with c2:
            if st.button("恢复默认", key="reset_pages"):
                save_protected_pages(conf, list(PAGES))
                st.rerun()
        with c3:
            if gate_configured(conf) and is_authed(conf):
                if st.button("退出登录", key="logout"):
                    logout(conf, acc_name)
        if not gate_configured(conf):
            st.caption("未配置验证方式，暂不生效")

        st.divider()
        st.subheader("TOTP 动态验证码")
        cur_totp = str((conf.get("auth") or {}).get("totp_secret", "") or "").replace(" ", "")
        if cur_totp:
            st.caption("已绑定：看板登录需输入验证器 App 的 6 位动态码。换手机请先解除再重新绑定。")
            st.caption("解除后若没有设置访问密码，看板将处于无保护状态；解除会立即吊销所有设备的看板信任"
                       "与管理员登录，本设备将退出。请确认后再操作。")
            if st.button("解除绑定", key="totp_unbind"):
                unbind_totp(acc_name)
        else:
            if totp_skip_acknowledged(conf):
                accepted = str(((conf.get("auth") or {}).get(TOTP_SKIP_KEY) or {}).get("accepted_at", "") or "")
                st.caption("已选择永久跳过首次安全引导"
                           + (f"（{accepted[:10]}）" if accepted else "")
                           + "：业务页面不再提示绑定，仍可随时在下方绑定 TOTP，绑定立即生效。")
            st.caption("未绑定。建议先设置管理员密码，再绑定 TOTP。绑定后看板登录需输入"
                       "验证器 App（Google Authenticator / 1Password 等）的 6 位动态码，立即生效。")
            if st.button("生成绑定密钥", type="primary", key="totp_gen"):
                totp_start_binding("security")
                st.rerun()
            code_in = render_totp_binding("security", acc_name)
            if st.session_state.get(TOTP_PENDING_KEY["security"]):
                cb1, cb2 = st.columns([1, 1])
                with cb1:
                    if st.button("确认绑定", type="primary", key="totp_confirm"):
                        if totp_bind("security", code_in, acc_name):
                            _adopt_gate_enabled_session(load_config())
                            set_flash("绑定成功，立即生效：看板登录需输入动态码。")
                            st.rerun()
                        st.error("验证码不对或已过期，请重试")
                with cb2:
                    if st.button("取消", key="totp_cancel"):
                        totp_clear_pending("security")
                        st.rerun()

    # ---------------------------------------------------------------- LLM 配置（v0.5.4）
    elif task == "LLM 配置":
        st.caption("OpenAI 兼容接口（智谱 / DeepSeek 等，自配 Key）。LLM 只在两个显式按钮处被调用"
                   "（榜单总结、选题建议，每日限额）；同步与全部统计指标均为本地计算，不依赖 LLM。")
        cur_llm = load_config().get("llm", {}) or {}
        e_on = st.toggle("启用 LLM 辅助", value=bool(cur_llm.get("enabled")), key="llm_on")
        e_url = st.text_input("调用地址 base_url", value=str(cur_llm.get("base_url", "") or ""),
                              key="llm_url", placeholder="https://open.bigmodel.cn/api/paas/v4")
        e_model = st.text_input("模型", value=str(cur_llm.get("model", "") or ""), key="llm_model",
                                placeholder="glm-4-flash / deepseek-chat …")
        e_key = st.text_input("API Key", value="", type="password", key="llm_key",
                              placeholder="已配置，留空保持不变" if cur_llm.get("api_key") else "sk-…")
        c_test, c_save = st.columns(2)
        with c_test:
            if st.button("测试连接", key="llm_test"):
                key_for_test = e_key.strip() or str(cur_llm.get("api_key", "") or "")
                with st.spinner("连接中…"):
                    ok, detail = mpan_llm.test_connection(e_url.strip(), key_for_test, e_model.strip())
                (st.success if ok else st.error)(detail)
        with c_save:
            if st.button("保存 LLM 配置", type="primary", key="llm_save"):
                vals = {"enabled": e_on, "base_url": e_url.strip(), "model": e_model.strip()}
                if e_key.strip():
                    vals["api_key"] = e_key.strip()
                s = load_settings()
                s["llm"] = {**(s.get("llm") or {}), **vals}
                save_settings(s)
                st.cache_data.clear()
                audit_log("save-llm", f"enabled={e_on} model={e_model.strip()}")
                st.success("已保存，立即生效")

        st.divider()
        st.subheader("LLM 分类复核")
        st.caption("把规则分类与未分类、且有正文的文章全部交给 LLM 重分；LLM 可新建类别"
                   "（2-12 字，写入审计日志），来源记录 cat_source（llm/rule）可追溯。20 篇一次请求。")
        if not (cur_llm.get("enabled") and cur_llm.get("api_key")):
            st.caption("启用并保存 LLM 配置后可用。")
        else:
            from mpan.db import Account
            from mpan.ingest import llm_reclassify_scope
            s = session()
            try:
                acc_row = s.query(Account).filter_by(name=acc_name).first()
                n_scope = (s.query(Article)
                           .filter(Article.account_id == acc_row.id,
                                   Article.body_text != "", Article.cat_source != "llm")
                           .count()) if acc_row else 0
            finally:
                s.close()
            if st.button(f"复核 {n_scope} 篇文章分类", type="primary", key="llm_recls",
                         disabled=n_scope == 0):
                with st.spinner("LLM 分类复核中（每 20 篇一次请求，请稍候）…"):
                    from mpan.ingest import ensure_account
                    acc = ensure_account(acc_name)
                    s2 = session()
                    try:
                        stats = llm_reclassify_scope(s2, acc, load_config().get("llm", {}))
                    finally:
                        s2.close()
                audit_log("llm-reclassify",
                          f"total={stats['total']} llm={stats.get('classified_llm', 0)} "
                          f"rule={stats.get('classified', 0)}")
                st.cache_data.clear()
                st.success(f"复核完成：共 {stats['total']} 篇 → LLM 分类 "
                           f"{stats.get('classified_llm', 0)}，降级规则 {stats.get('classified', 0)}。"
                           "新类别已生效（审计日志可查）。")

    # ---------------------------------------------------------------- 专题榜单（v0.5.6）
    elif task == "专题榜单":
        from mpan.db import (
            Account,
            add_topic_items,
            create_topic_board,
            delete_topic_board,
            list_topic_boards,
            remove_topic_items,
            search_articles_by_title,
            topic_board_members,
        )
        st.caption("创建专题榜单（自选文章集合），在看板「专题榜单」页查看；子榜口径与「榜单」页一致。"
                   "删除榜单会同时移除成员关系（文章本身不受影响）。")
        s_tb = session()
        try:
            acc_row = s_tb.query(Account).filter_by(name=acc_name).first()
            acc_id_tb = acc_row.id if acc_row else None
        finally:
            s_tb.close()
        if acc_id_tb is None:
            st.warning("找不到当前账号，请重新选择账号。")
            return
        new_name = st.text_input("新榜单名称", key="tb_new", placeholder="如：开学季专题")
        if st.button("创建榜单", type="primary", key="tb_create"):
            if not new_name.strip():
                st.error("请输入榜单名称")
            else:
                try:
                    b = create_topic_board(new_name.strip(), acc_id_tb)
                    audit_log("topic-create", new_name.strip())
                    st.cache_data.clear()
                    st.success(f"已创建：{b.name}")
                except ValueError as e:
                    st.error(str(e))
        st.divider()
        boards = list_topic_boards(acc_id_tb)
        if not boards:
            st.caption("还没有专题榜单，先在上面创建一个。")
        else:
            names = {bid: name for bid, name, _ in boards}
            board_id = st.selectbox("选择要管理的榜单", list(names), format_func=names.get,
                                    key=f"tb_pick_{acc_id_tb}")
            pick = names[board_id]
            scope = f"{acc_id_tb}_{board_id}"
            st.subheader("添加成员")
            q = st.text_input("搜索推文标题关键词（留空 = 最新 30 篇）", key=f"tb_q_{scope}")
            if st.button("搜索推文", key=f"tb_search_{scope}"):
                st.session_state["tb_search_result"] = (scope, search_articles_by_title(acc_id_tb, q.strip()))
            hit_scope, hits = st.session_state.get("tb_search_result", (None, []))
            hits = hits if hit_scope == scope else []
            if hits:
                labels = {aid: f"{d}｜{t[:36]} (#{aid})" for aid, _mid, t, d in hits}
                chosen = st.multiselect("勾选要加入的推文", list(labels), format_func=labels.get,
                                        key=f"tb_ms_{scope}", placeholder="搜索后勾选加入")
                if st.button("加入所选推文", type="primary", key=f"tb_add_{scope}", disabled=not chosen):
                    n = add_topic_items(board_id, chosen)
                    audit_log("topic-add", f"{pick}: +{n} 篇")
                    st.session_state.pop("tb_search_result", None)
                    st.cache_data.clear()
                    st.success(f"已加入 {n} 篇")
            st.subheader("移除成员")
            members = topic_board_members(board_id)
            member_labels = {aid: f"{d}｜{t[:36]} (#{aid})" for aid, t, d in members}
            st.caption(f"当前成员 {len(members)} 篇")
            if members:
                rm = st.multiselect("勾选要移除的文章", list(member_labels), format_func=member_labels.get,
                                    key=f"tb_rm_{scope}")
                if st.button("移除所选", key=f"tb_rm_go_{scope}", disabled=not rm):
                    n = remove_topic_items(board_id, rm)
                    audit_log("topic-remove", f"{pick}: -{n} 篇")
                    st.cache_data.clear()
                    st.success(f"已移除 {n} 篇")
            st.divider()
            confirm = st.checkbox(f"我确认删除「{pick}」及其全部成员关系", key=f"tb_del_ck_{scope}")
            if st.button("删除榜单", key=f"tb_del_go_{scope}", disabled=not confirm):
                n = delete_topic_board(board_id)
                audit_log("topic-delete", f"{acc_name}/{pick} #{board_id}（成员 {n}）")
                st.session_state.pop("tb_search_result", None)
                st.cache_data.clear()
                st.success(f"已删除「{pick}」")

    elif task == "API 密钥":
        _api_keys_panel()

    elif task == "大屏":
        _bigscreen_panel(conf)

    # ---------------------------------------------------------------- 报告导出（v0.5.4）
    elif task == "报告导出":
        _report_panel(acc_name)

    st.divider()
    if st.button("关闭", key="close_admin"):
        st.session_state["show_admin"] = False
        st.rerun()


def _report_panel(acc_name: str):
    from mpan.report import report_history, report_months

    account_id = next((a[0] for a in _accounts_lookup() if a[1] == acc_name), None)
    if account_id is None:
        st.warning("找不到当前账号，请重新选择账号。")
        return
    st.caption(f"当前账号：{acc_name}。报告使用各篇最新快照的阅读人数。")
    mode = st.radio("月报操作", ["生成月报", "下载历史报告"], horizontal=True)
    if mode == "生成月报":
        try:
            months = report_months(account_id, account_name=acc_name)
        except ValueError as e:
            st.warning(str(e))
            return
        if not months:
            st.info("当前账号暂无文章，请先在「数据起点与同步」拉取数据。")
            return
        pick = st.selectbox("报告月份", months, index=len(months) - 1, key=f"rep_month_{account_id}")
        if not st.button("生成 Word 月报", type="primary", key="rep_go"):
            return
        y, m = map(int, pick.split("-"))
        try:
            file = Path(export_monthly(y, m, account_id=account_id, account_name=acc_name))
        except Exception as e:
            st.error(f"导出失败：{e}")
            return
        audit_log("export-report", f"{acc_name} #{account_id} {pick}")
    else:
        try:
            files = report_history(account_id, acc_name)
        except ValueError as e:
            st.warning(str(e))
            return
        if not files:
            st.info("当前账号暂无历史报告。")
            return
        file = st.selectbox("最近 12 份历史报告", files, format_func=lambda f: f.name,
                            index=None, key=f"rep_history_{account_id}")
        if file not in files:
            return
    try:
        st.download_button("下载 Word 月报", file.read_bytes(), file_name=file.name,
                           mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                           key=f"rep_dl_{file.name}", on_click="ignore")
    except OSError as e:
        st.error(f"无法读取报告：{e}")
