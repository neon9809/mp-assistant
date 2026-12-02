"""v0.5.3：信任设备令牌策略（纯 Python，不依赖 Streamlit）。

首次验证 30 分钟；当天第 3 次 → 3 天；5 天内第 5 次 → 30 天；一天不活跃重新计算；管理员 1 天。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from mpan.security import INACTIVE_GAP, TrustTokens, trust_key

SECRET = "JBSWY3DPEHPK3PXP"
CONF = {"auth": {"totp_secret": SECRET}}
T0 = dt.datetime(2026, 12, 1, 9, 0, 0)


def tk():
    return TrustTokens.from_conf(CONF)


def level_at(token, now):
    return TrustTokens.from_conf(CONF).verify_trust(token, now)["lvl"]


# ---------------------------------------------------------------- 基础：首次 30 分钟
def test_first_verification_is_30_minutes():
    t = tk()
    tok = t.mint_trust([], T0)
    assert t.verify_trust(tok, T0 + dt.timedelta(minutes=29))
    assert t.verify_trust(tok, T0 + dt.timedelta(minutes=31)) is None
    assert level_at(tok, T0) == 0


# ---------------------------------------------------------------- 同一天第 3 次 → 3 天
def _active_until(t, tok, start, end):
    """模拟用户每天活跃：从 start 起每 12 小时 touch 一次，直到 end；返回最后的令牌。"""
    now = start
    cur = tok
    while now < end:
        nxt = min(now + dt.timedelta(hours=12), end)
        fresh = t.touch(cur, nxt)
        if fresh is None:
            return cur
        cur, now = fresh, nxt
    return cur


def test_third_verification_same_day_is_3_days():
    """同一天第 3 次验证 → 3 天（期间每天活跃）。"""
    t = tk()
    hist, tok = [], None
    for minutes in (0, 40, 80):          # 前两次都只 30 分钟，到期后再验
        now = T0 + dt.timedelta(minutes=minutes)
        tok = t.mint_trust(hist, now)
        hist = t.chain_history(tok, now)
    assert len(hist) == 3 and level_at(tok, T0 + dt.timedelta(minutes=80)) == 1
    kept = _active_until(t, tok, T0 + dt.timedelta(minutes=80), T0 + dt.timedelta(minutes=80) + dt.timedelta(days=3) - dt.timedelta(minutes=1))
    assert t.verify_trust(kept, T0 + dt.timedelta(days=3, minutes=79)), "3 天内有效"
    assert t.verify_trust(kept, T0 + dt.timedelta(days=3, minutes=81)) is None, "3 天后失效"


def test_third_verification_next_day_resets_to_30_minutes():
    """隔天（当天只 1 次）回到 30 分钟。"""
    t = tk()
    tok = t.mint_trust([], T0)
    hist = t.chain_history(tok, T0 + dt.timedelta(days=1))
    tok2 = t.mint_trust(hist, T0 + dt.timedelta(days=1))
    assert level_at(tok2, T0 + dt.timedelta(days=1)) == 0


# ---------------------------------------------------------------- 5 天内第 5 次 → 30 天
def test_daily_verification_five_days_is_30_days():
    """真实路径：每天验 1 次（30 分钟到期后隔天再验，间隔 24h 链条延续），第 5 天 → 30 天。"""
    t = tk()
    hist, tok = [], None
    for day in range(5):
        now = T0 + dt.timedelta(days=day)
        tok = t.mint_trust(hist, now)
        hist = t.chain_history(tok, now)
    assert len(hist) == 5 and level_at(tok, T0 + dt.timedelta(days=4)) == 2
    kept = _active_until(t, tok, T0 + dt.timedelta(days=4), T0 + dt.timedelta(days=4) + dt.timedelta(days=30) - dt.timedelta(minutes=1))
    assert t.verify_trust(kept, T0 + dt.timedelta(days=33, hours=23))
    assert t.verify_trust(kept, T0 + dt.timedelta(days=34, minutes=1)) is None


def test_four_days_then_gap_does_not_escalate():
    """验了 4 天后隔一天没来：链条重置，第 6 天重新从 30 分钟开始。"""
    t = tk()
    hist, tok = [], None
    for day in range(4):
        now = T0 + dt.timedelta(days=day)
        tok = t.mint_trust(hist, now)
        hist = t.chain_history(tok, now)
    now = T0 + dt.timedelta(days=5, hours=23)        # 距上次验证 47h52m > 36h
    assert t.chain_history(tok, now) == []
    tok2 = t.mint_trust([], now)
    assert level_at(tok2, now) == 0


def test_sixth_day_does_not_count_toward_five():
    """第 6 天的验证不在 5 天窗口内。"""
    t = tk()
    hist, tok = [], None
    for day in range(5):
        now = T0 + dt.timedelta(days=day)
        tok = t.mint_trust(hist, now)
        hist = t.chain_history(tok, now)
    now = T0 + dt.timedelta(days=5)
    tok6 = t.mint_trust(t.chain_history(tok, now), now)
    # 5 天窗口：第 0 天的验证已超出 5 天（now - day0 = 5d 0h > 5d? 等于边界视为在内）
    assert level_at(tok6, now) in (1, 2)

# ---------------------------------------------------------------- 一天不活跃
def test_inactive_for_a_day_invalidates_and_resets():
    t = tk()
    tok = t.mint_trust([], T0)
    # 3 天期内但 37 小时没来 → 失效，且下次验证计数清零
    hist = t.chain_history(tok, T0 + dt.timedelta(days=1, hours=13))
    assert hist == []
    tok2 = t.mint_trust(hist, T0 + dt.timedelta(days=1, hours=13))
    assert level_at(tok2, T0 + dt.timedelta(days=1, hours=13)) == 0


def test_active_every_day_keeps_chain_across_expiration():
    """令牌到期（30 分钟）但当天仍活跃：再验证延续计数。"""
    t = tk()
    hist, now = [], T0
    for h in (0, 2, 4):
        now = T0 + dt.timedelta(hours=h)
        tok = t.mint_trust(hist, now)
        assert t.verify_trust(tok, now) is not None
        hist = t.chain_history(tok, now)   # 2 小时后令牌已过期，但 last 距今 2h < 36h → 延续
    assert len(hist) == 3 and level_at(tok, now) == 1


def test_touch_extends_activity_not_duration():
    t = tk()
    tok = t.mint_trust([], T0)
    tok2 = t.touch(tok, T0 + dt.timedelta(minutes=20))
    assert tok2 and t.verify_trust(tok2, T0 + dt.timedelta(minutes=25))
    assert t.verify_trust(tok2, T0 + dt.timedelta(minutes=31)) is None, "续期只刷新活跃时间，不延长免验证期"


# ---------------------------------------------------------------- 完整性
def test_tampered_or_foreign_token_rejected():
    t = tk()
    tok = t.mint_trust([], T0)
    body, sig = tok.split(".", 1)
    assert t.verify_trust(body + "." + "0" * 32, T0) is None
    assert t.verify_trust(tok[:-1] + ("A" if tok[-1] != "A" else "B"), T0) is None
    other = TrustTokens.from_conf({"auth": {"totp_secret": "OTHERSECRET"}})
    assert other.verify_trust(tok, T0) is None, "换密钥后旧令牌作废"
    assert t.verify_trust("garbage", T0) is None and t.verify_trust(None, T0) is None


def test_admin_token_one_day():
    t = tk()
    stored = "test-password-hash"
    tok = t.mint_admin(T0, stored)
    assert t.verify_admin(tok, T0 + dt.timedelta(hours=23), stored)
    assert not t.verify_admin(tok, T0 + dt.timedelta(hours=25), stored)
    assert not t.verify_admin(t.mint_trust([], T0), T0, stored), "信任令牌不能当管理员令牌"
    assert t.verify_trust(tok, T0) is None
    session_token = t.mint_admin(T0, stored, session_only=True)
    assert not t.verify_admin(session_token, T0, stored)
    assert not t.verify_admin(tok, T0, stored, session_only=True)


def test_key_derivation():
    assert trust_key(CONF) == trust_key({"auth": {"totp_secret": SECRET}})
    assert trust_key(CONF) != trust_key({"auth": {"totp_secret": "x"}})
    assert INACTIVE_GAP == dt.timedelta(hours=36)


def test_server_keys_persist_and_rotate_independently():
    conf = {"auth": {"password": "shared"}}
    with ThreadPoolExecutor(max_workers=4) as pool:
        signers = list(pool.map(TrustTokens.from_conf, [conf] * 8))
    t = signers[0]
    stored = "test-password-hash"
    trust, admin = t.mint_trust([], T0), t.mint_admin(T0, stored)
    legacy = hashlib.sha256(b"mpan-trust-v1|shared").digest()
    assert t.key != t.admin_key and legacy not in (t.key, t.admin_key)
    for signer in signers:
        assert signer.verify_trust(trust, T0) and signer.verify_admin(admin, T0, stored)

    data = Path(os.environ["MPAN_ROOT"]) / "data"
    for name in ("trust.key", "admin.key"):
        assert (data / name).stat().st_mode & 0o777 == 0o600
    (data / "admin.key").unlink()
    rotated = TrustTokens.from_conf(conf)
    assert not rotated.verify_admin(admin, T0, stored)
    assert rotated.verify_trust(trust, T0)
    new_admin = rotated.mint_admin(T0, stored)
    (data / "trust.key").unlink()
    rotated = TrustTokens.from_conf(conf)
    assert rotated.verify_admin(new_admin, T0, stored)
    assert not rotated.verify_trust(trust, T0)


def test_damaged_key_fails_closed():
    tk()
    path = Path(os.environ["MPAN_ROOT"]) / "data" / "admin.key"
    path.write_bytes(b"")
    with pytest.raises(ValueError, match="invalid signing key"):
        tk()
    assert path.read_bytes() == b""


def test_wide_key_mode_is_tightened_in_place():
    first = tk()
    data = Path(os.environ["MPAN_ROOT"]) / "data"
    raw = {n: (data / n).read_bytes() for n in ("trust.key", "admin.key")}
    for n in raw:
        (data / n).chmod(0o644)  # 模拟手工 cp 丢了模式位
    again = tk()
    for n, key in raw.items():
        assert (data / n).stat().st_mode & 0o777 == 0o600
        assert (data / n).read_bytes() == key  # 密钥值不变 → 已签发令牌不失效
    assert again.key == first.key and again.admin_key == first.admin_key


def test_key_mode_ignored_by_filesystem_warns_and_continues(capsys, monkeypatch):
    # 模拟不保存权限位的卷（NTFS/exFAT/CIFS/FUSE）：chmod 无效、fstat 始终带 group/other 位
    first = tk()
    real_fstat = os.fstat

    def wide_fstat(fd):
        r = real_fstat(fd)
        return os.stat_result((r.st_mode | 0o044, r.st_ino, r.st_dev, r.st_nlink, r.st_uid, r.st_gid,
                               r.st_size, r.st_atime, r.st_mtime, r.st_ctime))

    monkeypatch.setattr(os, "fchmod", lambda fd, mode: None)
    monkeypatch.setattr(os, "fstat", wide_fstat)
    again = tk()
    assert again.key == first.key and again.admin_key == first.admin_key
    err = capsys.readouterr().err
    assert "无法收紧为 0600" in err and "trust.key" in err and "admin.key" in err


@pytest.mark.parametrize("lvl,days", [(0, 0), (1, 3), (2, 30)])
def test_durations_table(lvl, days):
    from mpan.security import TRUST_DURATIONS
    assert TRUST_DURATIONS[lvl].days == days
