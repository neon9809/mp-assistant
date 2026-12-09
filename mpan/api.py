"""检索 HTTP API 服务（v0.1.12 PR-5）：GET /api/v1/search + /api/v1/health。

形态（定稿 §七）：
- FastAPI 单进程单 worker；端点全部同步 def（自动线程池，不在 async 里调 SQLite）。
- 检索走只读连接（db.session_ro，mode=ro）；鉴权/统计写独立连接 + 批量落库。
- 统一错误体 {"error": {code, message[, limit]}}：覆盖 FastAPI 默认 422/{"detail"}。
- 明文 HTTP（需求方决策）；绑定 0.0.0.0，鉴权只靠 Key，禁止 ?key= 传参。
- access log 默认关闭——uvicorn 默认会把含搜索词的完整 URL 写盘。
- 限流：分钟按 Key（api.rate_limit_per_minute 默认 150，面板可调，热生效）；
  失败认证按 IP+key_id（10 次/分，固定）；content=full 受自然小时配额
  （api.full_hourly_quota 默认 500），quota_exempt Key 跳过配额但受分钟限流。
- 多实例/多 worker 部署时内存限流各自计数、限额按进程数放大——文档已写明。

运行：python -m mpan.api --host 0.0.0.0 --port 8502 [--access-log]
"""
from __future__ import annotations

import datetime as dt
import logging
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import Dict, Optional, Tuple

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .api_keys import (
    AuditBuffer,
    StatsFlusher,
    UsageBuffer,
    api_limits,
    authenticate,
    parse_token,
)
from .db import Account, init_db, session_ro
from .search import CONTENTS, MODES, SORTS, search, split_terms

log = logging.getLogger("mpan.api")

FAILURE_LIMIT_PER_MINUTE = 10        # 失败认证限速：IP+key_id 双维度，固定值（定稿 §7.5）
UNAUTHORIZED_DELAY_S = 0.2           # 401 统一延迟，防时序探测
MAX_TERMS = 10
FULL_LIMIT_MAX = 20
SNIPPET_LIMIT_MAX = 100


class ApiError(Exception):
    """携带契约错误体的业务异常。"""

    def __init__(self, status: int, code: str, message: str, *,
                 retry_after: Optional[int] = None, limit: Optional[int] = None):
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after
        self.limit = limit


def _err(status: int, code: str, message: str, *, retry_after=None, limit=None):
    return ApiError(status, code, message, retry_after=retry_after, limit=limit)


class _Window:
    """进程内滑动窗口计数器（分钟限流 / 失败限速共用）。"""

    def __init__(self, window_s: float = 60.0):
        self.window_s = window_s
        self._hits: Dict[str, deque] = {}

    def _prune(self, key: str, now: float) -> deque:
        dq = self._hits.setdefault(key, deque())
        while dq and now - dq[0] >= self.window_s:
            dq.popleft()
        return dq

    def peek(self, key: str, limit: int) -> Optional[int]:
        """只读检查：超限返回剩余等待秒数，否则 None（不记账）。"""
        dq = self._prune(key, time.monotonic())
        if len(dq) >= limit:
            return int(self.window_s - (time.monotonic() - dq[0])) + 1
        return None

    def record(self, key: str) -> None:
        self._prune(key, time.monotonic()).append(time.monotonic())

    def check(self, key: str, limit: int) -> Optional[int]:
        """未超限则记账并返回 None；超限返回还需等待的秒数（至少 1）。"""
        wait = self.peek(key, limit)
        if wait is None:
            self.record(key)
        return wait


class _HourQuota:
    """content=full 的自然小时配额（quota_exempt 由调用方判断跳过）。"""

    def __init__(self):
        self._counts: Dict[str, Tuple[str, int]] = {}
        self._lock = __import__("threading").Lock()

    def blocked(self, key_id: str, limit: int) -> Optional[int]:
        with self._lock:
            hk = dt.datetime.now().strftime("%Y-%m-%d %H:00")
            slot = self._counts.get(key_id) or (hk, 0)
            if slot[0] != hk:
                slot = (hk, 0)
            if slot[1] >= limit:
                now = dt.datetime.now()
                nxt = (now.replace(minute=0, second=0, microsecond=0)
                       + dt.timedelta(hours=1))
                return int((nxt - now).total_seconds()) + 1
            return None

    def add(self, key_id: str, articles: int) -> None:
        with self._lock:
            hk = dt.datetime.now().strftime("%Y-%m-%d %H:00")
            slot = self._counts.get(key_id) or (hk, 0)
            if slot[0] != hk:
                slot = (hk, 0)
            self._counts[key_id] = (hk, slot[1] + articles)


def _parse_date(raw: str, name: str) -> dt.date:
    try:
        return dt.date.fromisoformat(str(raw))
    except ValueError as e:
        raise _err(400, "invalid_argument",
                   f"{name} 需为 ISO 日期（YYYY-MM-DD），收到 {raw!r}") from e


def _int_param(qp, name: str, default: int, low: int, high: Optional[int] = None) -> int:
    raw = qp.get(name)
    if raw is None:
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError) as e:
        raise _err(400, "invalid_argument", f"{name} 需为整数，收到 {raw!r}") from e
    if val < low or (high is not None and val > high):
        span = f"{low}-{high}" if high is not None else f">= {low}"
        raise _err(400, "invalid_argument", f"{name} 必须在 {span} 之间")
    return val


def create_app(*, flush_interval: float = 30.0, usage_max_rows: int = 200) -> FastAPI:
    """构建服务实例。flush_interval/usage_max_rows 测试可调；生产用默认。"""
    usage = UsageBuffer(period_s=flush_interval, max_rows=usage_max_rows)
    audit = AuditBuffer()
    flusher = StatsFlusher(usage, audit, interval_s=flush_interval)
    minute = _Window()
    failures = _Window()
    quota = _HourQuota()

    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        init_db()
        flusher.start()
        log.info("mp-assistant 检索 API 启动（单 worker；access log=%s）",
                 "on" if app.state.access_log else "off")
        try:
            yield
        finally:
            flusher.stop()

    app = FastAPI(title="mp-assistant 检索 API", version="1",
                  docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=_lifespan)
    app.state.usage = usage
    app.state.audit = audit
    app.state.flusher = flusher
    app.state.minute = minute
    app.state.failures = failures
    app.state.quota = quota
    app.state.access_log = False

    # ------------------------------------------------------------ 统一错误出口
    def _error_body(exc: ApiError) -> JSONResponse:
        err: Dict[str, object] = {"code": exc.code, "message": exc.message}
        if exc.limit is not None:
            err["limit"] = exc.limit
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
        return JSONResponse(status_code=exc.status,
                            content={"error": err}, headers=headers)

    @app.exception_handler(ApiError)
    async def _api_error_handler(_request: Request, exc: ApiError):
        return _error_body(exc)

    @app.exception_handler(RequestValidationError)
    async def _validation_handler(_request: Request, exc: RequestValidationError):
        detail = "; ".join(
            f"{'.'.join(str(x) for x in e.get('loc', []))}: {e.get('msg', '')}"
            for e in exc.errors()[:5])
        return JSONResponse(status_code=400, content={
            "error": {"code": "invalid_argument", "message": f"参数不合法：{detail}"}})

    _HTTP_CODES = {404: "not_found", 405: "method_not_allowed", 403: "forbidden"}

    @app.exception_handler(StarletteHTTPException)
    async def _http_handler(_request: Request, exc: StarletteHTTPException):
        code = _HTTP_CODES.get(exc.status_code, "http_error")
        return JSONResponse(status_code=exc.status_code,
                            content={"error": {"code": code,
                                               "message": str(exc.detail)}})

    @app.exception_handler(Exception)
    async def _unhandled_handler(request: Request, exc: Exception):
        log.exception("未捕获异常 %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={
            "error": {"code": "internal_error", "message": "服务内部错误"}})

    # ------------------------------------------------------------ 鉴权
    def _authorize(request: Request):
        """解析 Bearer 令牌 → 校验 → 返回 (Key 行, 作用域账号列表)。

        失败限速按 IP+key_id 记账（成功请求不占失败窗口）；401 统一加延迟。
        """
        auth = request.headers.get("authorization", "")
        ip = request.client.host if request.client else "?"
        token = auth[len("Bearer "):].strip() if auth.startswith("Bearer ") else ""
        parsed = parse_token(token)
        fail_key = f"{ip}|{parsed[0] if parsed else '-'}"
        wait = failures.peek(fail_key, FAILURE_LIMIT_PER_MINUTE)
        if wait is not None:
            raise _err(429, "rate_limited", "认证失败次数过多，请稍后再试",
                       retry_after=wait)
        result = authenticate(token) if parsed else None
        if result is None:
            failures.record(fail_key)
            time.sleep(UNAUTHORIZED_DELAY_S)
            if not auth.startswith("Bearer "):
                raise _err(401, "unauthorized", "缺少 API 密钥：请求头需为 "
                                                "Authorization: Bearer mpa_<key_id>_<secret>")
            raise _err(401, "unauthorized", "API 密钥无效或已吊销")
        row, scope = result
        if not scope:
            raise _err(403, "scope_empty",
                       "该密钥的检索范围为空：请在管理面板为其配置可检索的账号")
        return row, scope

    # ------------------------------------------------------------ 端点
    @app.get("/api/v1/health")
    def health():
        return {"status": "ok"}

    @app.get("/api/v1/search")
    def do_search(request: Request):
        qp = request.query_params
        if "key" in qp:
            raise _err(400, "invalid_argument",
                       "密钥必须放在 Authorization: Bearer 请求头；禁止 ?key= 传参（会落进日志）")
        row, scope = _authorize(request)

        terms = split_terms(qp.getlist("q"))
        if not terms:
            raise _err(400, "invalid_argument", "缺少检索词：用 q= 提供（可重复多个词）")
        if len(terms) > MAX_TERMS:
            raise _err(400, "invalid_argument",
                       f"检索词最多 {MAX_TERMS} 个，收到 {len(terms)} 个")

        match = qp.get("match", "all")
        if match not in MODES:
            raise _err(400, "invalid_argument", f"match 仅支持 {MODES}")
        sort = qp.get("sort", "relevance" if match == "any" else "date")
        if sort not in SORTS:
            raise _err(400, "invalid_argument", f"sort 仅支持 {SORTS}")
        content = qp.get("content", "snippet")
        if content not in CONTENTS:
            raise _err(400, "invalid_argument", f"content 仅支持 {CONTENTS}")

        limit = _int_param(qp, "limit", 20, 1, SNIPPET_LIMIT_MAX)
        if content == "full" and limit > FULL_LIMIT_MAX:
            raise _err(400, "invalid_argument",
                       f"content=full 时 limit 上限 {FULL_LIMIT_MAX}（防止整库拖取）")
        offset = _int_param(qp, "offset", 0, 0)
        snippet_chars = _int_param(qp, "snippet_chars", 40, 1, 200)
        category = qp.get("category") or None
        date_from = _parse_date(qp["date_from"], "date_from") if "date_from" in qp else None
        date_to = _parse_date(qp["date_to"], "date_to") if "date_to" in qp else None
        if date_from and date_to and date_from > date_to:
            raise _err(400, "invalid_argument", "date_from 晚于 date_to")

        limits = api_limits()
        if content == "full" and not row.quota_exempt:
            wait = quota.blocked(row.key_id, limits["full_hourly_quota"])
            if wait is not None:
                raise _err(429, "rate_limited",
                           "全文返回小时配额已用完（每自然小时 "
                           f"{limits['full_hourly_quota']} 篇）",
                           retry_after=wait, limit=limits["full_hourly_quota"])
        wait = minute.check(row.key_id, limits["rate_limit_per_minute"])
        if wait is not None:
            raise _err(429, "rate_limited",
                       f"分钟限流（{limits['rate_limit_per_minute']} 次/分钟）已到顶",
                       retry_after=wait, limit=limits["rate_limit_per_minute"])

        try:
            result = search(scope, terms, mode=match, sort=sort,
                            date_from=date_from, date_to=date_to,
                            category=category, content=content,
                            snippet_chars=snippet_chars, limit=limit, offset=offset,
                            session_factory=session_ro)
        except ValueError as e:
            raise _err(400, "invalid_argument", str(e)) from e

        full_articles = len(result["items"]) if content == "full" else 0
        if content == "full":
            quota.add(row.key_id, full_articles)
        usage.record(row.key_id)
        audit.record(row.key_id, full_articles)

        names = {}
        s = session_ro()
        try:
            names = {a.id: a.name for a in s.query(Account)
                     .filter(Account.id.in_(scope))}
        finally:
            s.close()

        return {
            "total": result["total"],
            "limit": limit,
            "offset": offset,
            "query": {"terms": terms, "match": match, "sort": sort, "content": content},
            "accounts": [{"id": aid, "name": names.get(aid, f"#{aid}")} for aid in scope],
            "matched_terms": result["matched_terms"],
            "items": result["items"],
        }

    return app


app = create_app()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="mp-assistant 检索 API")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8502)
    parser.add_argument("--access-log", action="store_true",
                        help="开启访问日志（默认关闭：uvicorn 会把含搜索词的 URL 写盘）")
    args = parser.parse_args()
    import uvicorn

    app.state.access_log = args.access_log
    uvicorn.run(app, host=args.host, port=args.port,
                access_log=args.access_log, workers=1)
