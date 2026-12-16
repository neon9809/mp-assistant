"""检索 API 密钥的生成与校验（v0.1.12 PR-3）。

令牌形态 `mpa_<key_id>_<secret>`：
- key_id 10 字符 hex，唯一约束 O(1) 定位；
- secret 为 32 字节 urlsafe 随机数（43 字符，可含 `-`/`_`——解析必须 partition）；
- 库里只存 HMAC-SHA256(server_key, secret) 的 hex，明文仅创建时返回一次。

不使用 Argon2：API Key 是高熵随机数，离线爆破不可行；逐条 Argon2 校验
（实测 33 ms/次）会把未认证请求变成 CPU DoS 入口。HMAC + 常时比较单次纳秒级。

使用统计（last_used_at / call_count）按定稿不逐请求写库——UsageBuffer 在进程内
聚合，定期批量 UPDATE，避免与 worker 争 WAL 写锁。
"""
from __future__ import annotations

import datetime as dt
import hmac
import secrets
import time
from typing import Dict, List, Optional, Sequence, Tuple

from .db import Account, ApiAudit, ApiKey, ApiKeyAccount, init_db, session
from .security import _server_key

TOKEN_PREFIX = "mpa_"
SERVER_KEY_FILE = "api_keys.key"
_KEY_ID_LEN = 5          # token_hex(5) = 10 字符


def _server_key_bytes() -> bytes:
    return _server_key(SERVER_KEY_FILE)


def key_hmac(secret: str) -> str:
    """secret 的 HMAC-SHA256 hex（服务端密钥派生）。"""
    return hmac.new(_server_key_bytes(), secret.encode(), "sha256").hexdigest()


def parse_token(token: str) -> Optional[Tuple[str, str]]:
    """`mpa_<key_id>_<secret>` → (key_id, secret)；形态不对返回 None。

    secret 可能含下划线（urlsafe 字母表），只能 partition、不能 split('_')。
    """
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
        return None
    rest = token[len(TOKEN_PREFIX):]
    key_id, sep, secret = rest.partition("_")
    if not sep or not key_id or not secret:
        return None
    return key_id, secret


def create_api_key(label: str, account_ids: Sequence[int],
                   quota_exempt: bool = False) -> Tuple[ApiKey, str]:
    """创建 Key。返回 (行, 明文令牌)——明文此后不可再取。作用域至少 1 个账号。"""
    label = (label or "").strip()
    ids = sorted({int(a) for a in (account_ids or [])})
    if not label:
        raise ValueError("备注不能为空")
    if not ids:
        raise ValueError("至少选择一个检索范围账号")
    init_db()
    s = session()
    try:
        valid = {a.id for a in s.query(Account).filter(Account.id.in_(ids))}
        unknown = set(ids) - valid
        if unknown:
            raise ValueError(f"账号不存在: {sorted(unknown)}")
        while True:
            key_id = secrets.token_hex(_KEY_ID_LEN)
            if not s.query(ApiKey).filter_by(key_id=key_id).first():
                break
        secret = secrets.token_urlsafe(32)
        row = ApiKey(key_id=key_id, secret_hash=key_hmac(secret), label=label,
                     quota_exempt=bool(quota_exempt))
        s.add(row)
        s.flush()
        s.add_all(ApiKeyAccount(api_key_id=row.id, account_id=aid) for aid in ids)
        s.commit()
        s.refresh(row)
        return row, f"{TOKEN_PREFIX}{key_id}_{secret}"
    finally:
        s.close()


def authenticate(token: str) -> Optional[Tuple[ApiKey, List[int]]]:
    """校验令牌，返回 (行, 作用域账号列表)；任何失败一律 None（不区分失败原因，
    避免 key_id 枚举探测）。空作用域由调用方转 403。"""
    parsed = parse_token(token)
    if parsed is None:
        return None
    key_id, secret = parsed
    s = session()
    try:
        row = s.query(ApiKey).filter_by(key_id=key_id).first()
        if row is None:
            return None
        if not hmac.compare_digest(row.secret_hash, key_hmac(secret)):
            return None
        if row.revoked_at is not None:
            return None
        scope = [r[0] for r in s.query(ApiKeyAccount.account_id)
                 .filter_by(api_key_id=row.id).order_by(ApiKeyAccount.account_id)]
        s.expunge(row)      # 脱离会话后已加载属性仍可读（本路径无 commit，不会过期）
        return row, scope
    finally:
        s.close()


def set_api_key_accounts(key_id: str, account_ids: Sequence[int]) -> List[int]:
    """改作用域（即时生效，无需重发 Key）。返回生效后的账号列表。"""
    ids = sorted({int(a) for a in (account_ids or [])})
    s = session()
    try:
        row = s.query(ApiKey).filter_by(key_id=key_id).first()
        if row is None:
            raise ValueError(f"Key 不存在: {key_id}")
        if ids:
            valid = {a.id for a in s.query(Account).filter(Account.id.in_(ids))}
            unknown = set(ids) - valid
            if unknown:
                raise ValueError(f"账号不存在: {sorted(unknown)}")
        s.query(ApiKeyAccount).filter_by(api_key_id=row.id) \
            .delete(synchronize_session=False)
        if ids:
            s.add_all(ApiKeyAccount(api_key_id=row.id, account_id=aid) for aid in ids)
        s.commit()
        return ids
    finally:
        s.close()


def revoke_api_key(key_id: str) -> None:
    """吊销（幂等；保留行供审计）。未知 key_id 静默忽略。"""
    s = session()
    try:
        row = s.query(ApiKey).filter_by(key_id=key_id).first()
        if row is not None and row.revoked_at is None:
            row.revoked_at = dt.datetime.now()
            s.commit()
    finally:
        s.close()


class UsageBuffer:
    """进程内聚合调用计数，批量落库（写放大控制，定稿 §7.5）。

    record() 只改内存；should_flush() 到期（period_s）或行满（max_rows）时为真；
    flush() 把 {key_id: (次数, 最后使用时间)} 批量 UPDATE 后清空，返回落库 Key 数。
    """

    def __init__(self, period_s: float = 30.0, max_rows: int = 200):
        self.period_s = float(period_s)
        self.max_rows = int(max_rows)
        self._pending: Dict[str, List] = {}   # key_id -> [count, last_used_at]
        self._started = time.monotonic()
        self._lock = __import__("threading").Lock()

    def record(self, key_id: str, now: Optional[dt.datetime] = None) -> None:
        with self._lock:
            slot = self._pending.setdefault(key_id, [0, None])
            slot[0] += 1
            slot[1] = now or dt.datetime.now()

    def should_flush(self, now: Optional[float] = None) -> bool:
        with self._lock:
            if not self._pending:
                return False
            if len(self._pending) >= self.max_rows:
                return True
            return (now or time.monotonic()) - self._started >= self.period_s

    def flush(self) -> int:
        """批量落库并清空缓冲。失败时把 pending 与失败期间新 record 的数据
        **合并**放回（复审 P2-4：整体覆盖会丢失败期间并发 record 的计数）。"""
        with self._lock:
            if not self._pending:
                return 0
            pending, self._pending = self._pending, {}
        s = None
        try:
            s = session()
            for key_id, (count, last) in pending.items():
                row = s.query(ApiKey).filter_by(key_id=key_id).first()
                if row is None:
                    continue
                row.call_count = (row.call_count or 0) + count
                row.last_used_at = max(row.last_used_at, last) if row.last_used_at else last
            s.commit()
            return len(pending)
        except Exception:
            with self._lock:                  # 失败期间新数据在新 dict 里，合并回去
                for k, v in self._pending.items():
                    old = pending.get(k)
                    if old is None:
                        pending[k] = v
                    else:
                        pending[k] = [old[0] + v[0], max(old[1], v[1])]
                self._pending = pending
            raise
        finally:
            if s is not None:
                s.close()


def _hour_key(now: Optional[dt.datetime] = None) -> str:
    """自然小时聚合键："YYYY-MM-DD HH:00"。"""
    t = now or dt.datetime.now()
    return t.strftime("%Y-%m-%d %H:00")


class AuditBuffer:
    """(key_id, 自然小时) → (调用数, full 篇数) 的内存聚合，批量 upsert。

    不记录搜索词；吊销/删 Key 后历史行保留（无外键）。
    """

    def __init__(self):
        self._pending: Dict[Tuple[str, str], List[int]] = {}
        self._lock = __import__("threading").Lock()

    def record(self, key_id: str, full_articles: int = 0,
               now: Optional[dt.datetime] = None) -> None:
        with self._lock:
            slot = self._pending.setdefault((key_id, _hour_key(now)), [0, 0])
            slot[0] += 1
            slot[1] += int(full_articles)

    def __len__(self) -> int:
        with self._lock:
            return len(self._pending)

    def flush(self) -> int:
        """批量 upsert。失败时 pending 与失败期间新 record **合并**放回。"""
        with self._lock:
            if not self._pending:
                return 0
            pending, self._pending = self._pending, {}
        s = None
        try:
            s = session()
            for (key_id, hour), (calls, fulls) in pending.items():
                row = s.query(ApiAudit).filter_by(key_id=key_id, hour=hour).first()
                if row is None:
                    row = ApiAudit(key_id=key_id, hour=hour, calls=calls,
                                   full_articles=fulls)
                    s.add(row)
                else:
                    row.calls += calls
                    row.full_articles += fulls
            s.commit()
            return len(pending)
        except Exception:
            with self._lock:
                for k, v in self._pending.items():
                    old = pending.get(k)
                    if old is None:
                        pending[k] = v
                    else:
                        pending[k] = [old[0] + v[0], old[1] + v[1]]
                self._pending = pending
            raise
        finally:
            if s is not None:
                s.close()


class StatsFlusher:
    """后台线程：每 interval_s 把 UsageBuffer/AuditBuffer 批量落库。

    单 worker 设计（定稿 §7.2）：多进程会导致内存限流与统计各自为政。
    """

    def __init__(self, usage: UsageBuffer, audit: AuditBuffer, interval_s: float = 30.0):
        self.usage = usage
        self.audit = audit
        self.interval_s = float(interval_s)
        self._stop = None

    def start(self):
        import threading
        self._stop = threading.Event()
        t = threading.Thread(target=self._loop, daemon=True, name="mpan-api-flush")
        t.start()
        return t

    def stop(self, timeout: float = 5.0):
        if self._stop is not None:
            self._stop.set()
        self.flush_now()                      # 关停前清空缓冲，不丢统计

    def _loop(self):
        while not self._stop.wait(self.interval_s):
            try:
                self.flush_now()
            except Exception:
                continue                      # 单次失败不致死；缓冲已回滚重试

    def flush_now(self) -> Tuple[int, int]:
        return self.usage.flush(), self.audit.flush()


# ---------------------------------------------------------------- 全局配置与面板取数
DEFAULT_RATE_LIMIT_PER_MINUTE = 150     # 定稿 §五：面板可调，不写死
DEFAULT_FULL_HOURLY_QUOTA = 500


def api_limits() -> Dict[str, int]:
    """读取 settings.json 的 api 段，缺省回落到定稿默认值。

    settings.json 损坏（SettingsCorrupted）时同样回落默认并继续服务——
    限流/配额是防护参数，不能因为配置文件损坏把整个检索 API 打成 500（复审 P2-5）。
    """
    from .config import SettingsCorrupted, load_settings
    try:
        api = load_settings().get("api") or {}
    except SettingsCorrupted:
        api = {}
    try:
        rate = int(api.get("rate_limit_per_minute", DEFAULT_RATE_LIMIT_PER_MINUTE))
        quota = int(api.get("full_hourly_quota", DEFAULT_FULL_HOURLY_QUOTA))
    except (TypeError, ValueError):
        rate = DEFAULT_RATE_LIMIT_PER_MINUTE
        quota = DEFAULT_FULL_HOURLY_QUOTA
    return {"rate_limit_per_minute": rate, "full_hourly_quota": quota}


def save_api_limits(*, rate_limit_per_minute: Optional[int] = None,
                    full_hourly_quota: Optional[int] = None) -> Dict[str, int]:
    """局部更新限流/配额（None 的项保持原值）。非法值抛 ValueError 且不落盘。"""
    from .config import load_settings, save_settings
    cur = api_limits()
    out = {}
    for name, val in (("rate_limit_per_minute", rate_limit_per_minute),
                      ("full_hourly_quota", full_hourly_quota)):
        if val is None:
            out[name] = cur[name]
            continue
        if isinstance(val, float) or not isinstance(val, int) or isinstance(val, bool) or val < 1:
            raise ValueError(f"{name} 必须是不小于 1 的整数，收到 {val!r}")
        out[name] = val
    s = load_settings()
    s.setdefault("api", {}).update(out)
    save_settings(s)
    return out


def list_api_keys() -> List[Dict[str, object]]:
    """管理面板列表：不含 secret_hash/token 等敏感材料；作用域账号已删的显示空。"""
    init_db()
    s = session()
    try:
        names = {a.id: a.name for a in s.query(Account)}
        rows = []
        for k in s.query(ApiKey).order_by(ApiKey.id).all():
            scope = [r[0] for r in s.query(ApiKeyAccount.account_id)
                     .filter_by(api_key_id=k.id).order_by(ApiKeyAccount.account_id)]
            rows.append({
                "id": k.id,
                "key_id": k.key_id,
                "label": k.label,
                "accounts": [names[aid] for aid in scope if aid in names],
                "account_ids": scope,
                "quota_exempt": bool(k.quota_exempt),
                "created_at": k.created_at,
                "revoked": k.revoked_at is not None,
                "revoked_at": k.revoked_at,
                "last_used_at": k.last_used_at,
                "call_count": k.call_count or 0,
            })
        return rows
    finally:
        s.close()
