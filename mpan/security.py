"""口令哈希与登录限流（P1-11）+ 信任设备令牌（v0.5.3）。

- 优先 Argon2id（argon2-cffi）；未安装时退回 stdlib PBKDF2-HMAC-SHA256（20 万次迭代）。
- 哈希串自带格式前缀，verify 兼容两种格式与旧版 salt$sha256 格式（命中后应升级重哈希）。
- TrustTokens：验证后的分级免验证期（30 分钟 / 3 天 / 30 天，一天不活跃重置），管理员 1 天。
- v0.1.18：rotate_server_key（原子轮换签名密钥，解除 TOTP 时的全实例登录吊销）；
  totp_skip_acknowledged（看板 TOTP 安全引导的永久跳过标记）。
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import secrets
import stat
import sys
import tempfile
import time
from typing import Dict, List, Optional, Tuple

from .config import _root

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
# 令牌 = base64url(JSON payload) + "." + HMAC-SHA256（由服务端独立密钥签名），
# 存在浏览器 localStorage（经隐藏组件读写），服务端每次校验签名与时效。

TRUST_DURATIONS = {0: dt.timedelta(minutes=30), 1: dt.timedelta(days=3), 2: dt.timedelta(days=30)}
ADMIN_TRUST_DURATION = dt.timedelta(days=1)
INACTIVE_GAP = dt.timedelta(hours=36)          # 一天不活跃 + 容差
TRUST_TOUCH_EVERY = dt.timedelta(minutes=10)   # 活跃续期（更新 last）的最小间隔
TRUST_HIST_MAX = 20


def _server_key(name: str) -> bytes:
    path = _root() / "data" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        # Publish a complete 0600 file without replacing a concurrent creator's key.
        with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
            tmp.write(secrets.token_bytes(32))
            tmp.flush()
            os.fsync(tmp.fileno())
            os.chmod(tmp.name, 0o600)  # 显式收紧：不依赖 tempfile 默认模式与 umask
            try:
                os.link(tmp.name, path)
            except FileExistsError:
                pass
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as src:
        fd = src.fileno()
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            raise ValueError(f"{name}: expected a private regular file (0600)")
        if mode & 0o077:
            # 权限过宽（手工 cp 丢模式、挂载卷 ACL 等）：就地收紧，不改密钥值、不吊销已签发令牌。
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            mode = os.fstat(fd).st_mode
            if mode & 0o077:
                # 卷不保存权限位（NTFS/exFAT/CIFS/FUSE 等）：此处本无保密可言，拒绝启动只会让实例
                # 瘫痪，而同一卷上的 settings.json 早已同样暴露。记录警告后继续，由运维决定是否迁回本地文件系统。
                print(
                    f"[security] 警告：{path} 权限 {stat.S_IMODE(mode):04o}，无法收紧为 0600"
                    "（文件系统不支持权限位？）。密钥照常使用；建议将 data 目录迁回本地文件系统。",
                    file=sys.stderr,
                )
        key = src.read(33)
    if len(key) != 32:
        raise ValueError(f"{name}: invalid signing key")
    return key


def rotate_server_key(name: str) -> None:
    """原子轮换服务端签名密钥（v0.1.18）：新 32 字节随机值经「同目录临时文件 + fsync + os.replace」落盘。

    替换是单一原子步骤，不存在「旧密钥已删、新密钥未建」的窗口；完成后旧密钥签发的令牌全部立即失效。
    解除 TOTP 时用它轮换 admin.key，吊销所有设备的管理员登录（看板信任令牌随 totp_secret 变化自行失效）。
    """
    path = _root() / "data" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(secrets.token_bytes(32))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    try:
        # 目录项也落盘：掉电重启后不会退回旧密钥（旧令牌重新有效）。Windows 等不支持打开目录的平台忽略。
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


# ---------------------------------------------------------------- 看板 TOTP 安全引导（v0.1.18）
# 管理员解锁后若既没有当前 TOTP、也没有永久跳过标记，必须「当场绑定 TOTP」或「逐字确认风险声明后永久跳过」。
# 标记落在 settings.json 的 auth.totp_onboarding_skip = {"version": 1, "accepted_at": "ISO 8601"}。
TOTP_ONBOARDING_DECLARATION_VERSION = 1
TOTP_SKIP_KEY = "totp_onboarding_skip"


def totp_skip_acknowledged(conf: dict) -> bool:
    """部署者是否已逐字确认风险声明并永久跳过 TOTP 安全引导。

    只读取当前标记：不看绑定历史、账号数量、是否新装、是否配置访问密码；标记一经写入，不因重启、
    换浏览器、管理员改密、绑定或解除 TOTP 而失效。声明版本仅用于审计，版本变化默认不使旧确认失效。
    """
    mark = (conf.get("auth") or {}).get(TOTP_SKIP_KEY)
    return isinstance(mark, dict) and bool(str(mark.get("accepted_at", "") or "").strip())


def trust_key(conf: dict) -> bytes:
    auth = conf.get("auth") or {}
    # Keep credential changes revoking trust without making credentials signing keys.
    context = json.dumps([auth.get("totp_secret"), auth.get("password")]).encode()
    return hmac.digest(_server_key("trust.key"), context, "sha256")


def _iso(t: dt.datetime) -> str:
    return t.isoformat(timespec="seconds")


def _parse(s: str) -> Optional[dt.datetime]:
    try:
        return dt.datetime.fromisoformat(s)
    except Exception:
        return None


class TrustTokens:
    def __init__(self, key: bytes, admin_key: bytes):
        self.key = key
        self.admin_key = admin_key

    @classmethod
    def from_conf(cls, conf: dict) -> TrustTokens:
        return cls(trust_key(conf), _server_key("admin.key"))

    # -- 编解码 --
    @staticmethod
    def _sign(body: str, key: bytes) -> str:
        return hmac.new(key, body.encode(), hashlib.sha256).hexdigest()[:32]

    def _pack(self, payload: dict, key: bytes) -> str:
        body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
        return f"{body}.{self._sign(body, key)}"

    def _unpack(self, token: Optional[str], key: bytes) -> Optional[dict]:
        if not isinstance(token, str) or not token.isascii() or "." not in token:
            return None
        body, sig = token.split(".", 1)
        if not hmac.compare_digest(sig, self._sign(body, key)):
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
                           "hist": eff[-TRUST_HIST_MAX:]}, self.key)

    def verify_trust(self, token: Optional[str], now: dt.datetime) -> Optional[dict]:
        p = self._unpack(token, self.key)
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
        p = self._unpack(token, self.key)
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
        return self._pack(p, self.key)

    def trust_level(self, token: Optional[str], now: dt.datetime) -> Optional[int]:
        p = self.verify_trust(token, now)
        return int(p["lvl"]) if p else None

    # -- 管理员（固定 1 天） --
    def _admin_signing_key(self, password_hash: str) -> bytes:
        return hmac.digest(self.admin_key, b"admin-v2\0" + password_hash.encode(), "sha256")

    def mint_admin(self, now: dt.datetime, password_hash: str, *, session_only=False) -> str:
        if not password_hash:
            raise ValueError("admin credential required")
        kind = "admin-session" if session_only else "admin"
        return self._pack({"k": kind, "iat": _iso(now)}, self._admin_signing_key(password_hash))

    def verify_admin(self, token: Optional[str], now: dt.datetime, password_hash: str, *, session_only=False) -> bool:
        if not password_hash:
            return False
        p = self._unpack(token, self._admin_signing_key(password_hash))
        if not p or p.get("k") != ("admin-session" if session_only else "admin"):
            return False
        iat = _parse(str(p.get("iat", "")))
        return bool(iat) and now >= iat and (session_only or now - iat <= ADMIN_TRUST_DURATION)
