"""口令哈希与登录限流（P1-11）+ 信任设备令牌（v0.5.3）。

- 优先 Argon2id（argon2-cffi）；未安装时退回 stdlib PBKDF2-HMAC-SHA256（20 万次迭代）。
- 哈希串自带格式前缀，verify 兼容两种格式与旧版 salt$sha256 格式（命中后应升级重哈希）。
- TrustTokens：验证后的分级免验证期（30 分钟 / 3 天 / 30 天，一天不活跃重置），管理员 1 天。
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import secrets
import time
from typing import Dict, List, Optional, Tuple

PBKDF2_ITERATIONS = 200_000
_OLD_SALT_SHA256 = 1  # v0.4 遗留格式：salt$sha256hex


def _argon2() -> Optional[object]:
    try:
        from argon2 import PasswordHasher
        return PasswordHasher()
    except Exception:
        return None


def hash_password(pw: str) -> str:
    ph = _argon2()
    if ph is not None:
        return "argon2:" + ph.hash(pw)
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), PBKDF2_ITERATIONS)
    return f"pbkdf2${PBKDF2_ITERATIONS}${salt}${dk.hex()}"


def needs_upgrade(stored: str) -> bool:
    """旧格式（裸 salt$sha256）需要升级为受控格式。"""
    return bool(stored) and not stored.startswith(("argon2:", "pbkdf2$"))


def verify_password(pw: str, stored: str) -> bool:
    if not stored:
        return False
    if stored.startswith("argon2:"):
        ph = _argon2()
        if ph is None:
            return False
        try:
            ph.verify(stored[len("argon2:"):], pw)
            return True
        except Exception:
            return False
    if stored.startswith("pbkdf2$"):
        try:
            _tag, iters, salt, hexdig = stored.split("$", 3)
            dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), int(iters))
            return hmac.compare_digest(dk.hex(), hexdig)
        except Exception:
            return False
    # v0.4 遗留：salt$sha256
    try:
        salt, digest = stored.split("$", 1)
        return hmac.compare_digest(hashlib.sha256((salt + pw).encode()).hexdigest(), digest)
    except Exception:
        return False


class LoginRateLimiter:
    """进程内滑动窗口限流：window 内超过 max_fail 次失败后拒绝尝试。"""

    def __init__(self, max_fail: int = 5, window_s: int = 900):
        self.max_fail, self.window_s = max_fail, window_s
        self._fails: Dict[str, Tuple[int, float]] = {}

    def check(self, key: str = "default") -> Optional[int]:
        """可尝试返回 None；被限流返回剩余等待秒数。"""
        rec = self._fails.get(key)
        if not rec:
            return None
        count, first_ts = rec
        if time.time() - first_ts > self.window_s:
            self._fails.pop(key, None)
            return None
        return None if count < self.max_fail else int(self.window_s - (time.time() - first_ts)) + 1

    def record_fail(self, key: str = "default") -> None:
        now = time.time()
        count, first_ts = self._fails.get(key, (0, now))
        if now - first_ts > self.window_s:
            count, first_ts = 0, now
        self._fails[key] = (count + 1, first_ts)

    def reset(self, key: str = "default") -> None:
        self._fails.pop(key, None)


# ---------------------------------------------------------------- 信任设备令牌（v0.5.3）
# 验证后的免验证期：第 1 次 30 分钟；同一天第 3 次 → 3 天；5 天内第 5 次 → 30 天。
# 一天不活跃（最近访问超过 INACTIVE_GAP）令牌即失效，且验证计数重新开始。
# 令牌 = base64url(JSON payload) + "." + HMAC-SHA256（密钥从 totp_secret / 访问密码派生，无需额外配置），
# 存在浏览器 localStorage（经隐藏组件读写），服务端每次校验签名与时效。

TRUST_DURATIONS = {0: dt.timedelta(minutes=30), 1: dt.timedelta(days=3), 2: dt.timedelta(days=30)}
ADMIN_TRUST_DURATION = dt.timedelta(days=1)
INACTIVE_GAP = dt.timedelta(hours=36)          # 一天不活跃 + 容差
TRUST_TOUCH_EVERY = dt.timedelta(minutes=10)   # 活跃续期（更新 last）的最小间隔
TRUST_HIST_MAX = 20


def trust_key(conf: dict) -> bytes:
    auth = conf.get("auth") or {}
    base = str(auth.get("totp_secret") or auth.get("password") or auth.get("password_hash") or "")
    return hashlib.sha256(f"mpan-trust-v1|{base}".encode()).digest()


def _iso(t: dt.datetime) -> str:
    return t.isoformat(timespec="seconds")


def _parse(s: str) -> Optional[dt.datetime]:
    try:
        return dt.datetime.fromisoformat(s)
    except Exception:
        return None


class TrustTokens:
    def __init__(self, key: bytes):
        self.key = key

    @classmethod
    def from_conf(cls, conf: dict) -> TrustTokens:
        return cls(trust_key(conf))

    # -- 编解码 --
    def _sign(self, body: str) -> str:
        return hmac.new(self.key, body.encode(), hashlib.sha256).hexdigest()[:32]

    def _pack(self, payload: dict) -> str:
        body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
        return f"{body}.{self._sign(body)}"

    def _unpack(self, token: Optional[str]) -> Optional[dict]:
        if not token or "." not in token:
            return None
        body, sig = token.split(".", 1)
        if not hmac.compare_digest(sig, self._sign(body)):
            return None
        try:
            return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        except Exception:
            return None

    # -- 策略 --
    @staticmethod
    def chain(hist: List[str]) -> List[str]:
        """只保留最近一段连续活跃的验证记录：相邻两次间隔超过 INACTIVE_GAP 即重新开始。"""
        ts = sorted(t for t in (_parse(x) for x in hist) if t)
        keep: List[dt.datetime] = []
        for t in ts:
            if keep and t - keep[-1] > INACTIVE_GAP:
                keep = []
            keep.append(t)
        return [_iso(t) for t in keep]

    @staticmethod
    def level(hist: List[str], now: dt.datetime) -> int:
        ts = [t for t in (_parse(x) for x in hist) if t]
        today = sum(1 for t in ts if t.date() == now.date())
        recent5 = sum(1 for t in ts if now - t <= dt.timedelta(days=5))
        return 2 if recent5 >= 5 else (1 if today >= 3 else 0)

    def mint_trust(self, hist: List[str], now: dt.datetime) -> str:
        eff = self.chain(list(hist or []))
        eff.append(_iso(now))
        lvl = self.level(eff, now)
        return self._pack({"k": "trust", "iat": _iso(now), "last": _iso(now), "lvl": lvl,
                           "hist": eff[-TRUST_HIST_MAX:]})

    def verify_trust(self, token: Optional[str], now: dt.datetime) -> Optional[dict]:
        p = self._unpack(token)
        if not p or p.get("k") != "trust":
            return None
        iat, last = _parse(str(p.get("iat", ""))), _parse(str(p.get("last", "")))
        if not iat or not last:
            return None
        if now - last > INACTIVE_GAP:
            return None                                  # 一天不活跃
        if now < iat or now - iat > TRUST_DURATIONS.get(int(p.get("lvl", 0)), TRUST_DURATIONS[0]):
            return None                                  # 免验证期已过
        return p

    def chain_history(self, token: Optional[str], now: dt.datetime) -> List[str]:
        """重新验证时延续计数：上次令牌因不活跃失效则清零，仅因到期失效则延续。"""
        p = self._unpack(token)
        if not p or p.get("k") != "trust":
            return []
        last = _parse(str(p.get("last", "")))
        if not last or now - last > INACTIVE_GAP:
            return []
        return list(p.get("hist") or [])

    def touch(self, token: str, now: dt.datetime) -> Optional[str]:
        """活跃续期：更新 last（签名重算）；令牌已失效返回 None。"""
        p = self.verify_trust(token, now)
        if not p:
            return None
        p["last"] = _iso(now)
        return self._pack(p)

    def trust_level(self, token: Optional[str], now: dt.datetime) -> Optional[int]:
        p = self.verify_trust(token, now)
        return int(p["lvl"]) if p else None

    # -- 管理员（固定 1 天） --
    def mint_admin(self, now: dt.datetime) -> str:
        return self._pack({"k": "admin", "iat": _iso(now)})

    def verify_admin(self, token: Optional[str], now: dt.datetime) -> bool:
        p = self._unpack(token)
        if not p or p.get("k") != "admin":
            return False
        iat = _parse(str(p.get("iat", "")))
        return bool(iat) and now >= iat and now - iat <= ADMIN_TRUST_DURATION
