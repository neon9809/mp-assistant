"""大屏服务（v0.1.14）：静态页 + 主题包 + 数据聚合，端口 8503。

形态（调研报告 2026-12-11 路径 B 定稿）：
- 与检索 API 同款骨架：FastAPI 单 worker、同步 def 端点（SQLite 不进 async）、
  统一错误体 {"error": {code, message}}、只读连接（session_ro）。
- 鉴权：URL 只读 token（settings.json [bigscreen].token，首启自动生成）。
  页面书签带 ?token=，程序调用可用 Authorization: Bearer；401 统一 0.2s 延迟。
  /api/v1/health 不鉴权（compose healthcheck 用，不含任何数据）。
- 端点：GET /bigscreen（页面）、/static/*（echarts.min.js 等）、
  GET /api/v1/bs/theme、GET /api/v1/bs/data。
- token 是「看 URL 拿到什么」的唯一闸门：端点全部只读、载荷不含 AppSecret/
  正文/凭据；token 泄露的最坏后果 = 数据可见，管理面板可一键重置。
- access log 默认关闭：uvicorn 会把带 token 的 URL 写盘（与检索 API 同决策）。

运行：python -m mpan.bigscreen --host 0.0.0.0 --port 8503 [--access-log]
"""
from __future__ import annotations

import hmac
import logging
import secrets
import time
from typing import Any, Dict

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.staticfiles import StaticFiles

from . import bigscreen_data, bigscreen_pack
from .config import load_config, load_settings, save_settings
from .db import init_db, session_ro

log = logging.getLogger("mpan.bigscreen")

UNAUTHORIZED_DELAY_S = 0.2
STATIC_DIR = __import__("pathlib").Path(__file__).resolve().parent / "static" / "bigscreen"


def bs_conf(conf: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """[bigscreen] 配置段（load_config 已完成三段合并与默认填充）。"""
    if conf is None:
        conf = load_config()
    return conf.get("bigscreen") or {}


# 健康探测候选：本机直连 → compose 服务名（app 容器内 127.0.0.1 不可达 bigscreen 容器）
DEFAULT_HEALTH_URLS = ("http://127.0.0.1:8503/api/v1/health",
                       "http://bigscreen:8503/api/v1/health")


def bigscreen_health_urls(conf: Dict[str, Any] | None = None) -> tuple:
    """健康探测地址列表。settings [bigscreen].health_url 非空则只用它。"""
    url = str(bs_conf(conf).get("health_url") or "").strip()
    return (url,) if url else DEFAULT_HEALTH_URLS


def ensure_token(conf: Dict[str, Any] | None = None) -> str:
    """token 空缺时生成并落盘 settings.json（幂等；并发写由原子替换兜底）。"""
    cfg = bs_conf(conf)
    token = str(cfg.get("token") or "")
    if token:
        return token
    token = secrets.token_urlsafe(24)
    try:
        data = load_settings()
        bs = data.get("bigscreen") or {}
        if bs.get("token"):
            return str(bs["token"])               # 别处已生成，避免覆盖
        bs["token"] = token
        data["bigscreen"] = bs
        save_settings(data)
    except Exception as e:                        # settings 损坏等：进程内仍可用
        log.warning("token 落盘失败（本次进程内有效）：%s", e)
    return token


def create_app() -> FastAPI:
    @__import__("contextlib").asynccontextmanager
    async def _lifespan(app: FastAPI):
        init_db()
        bigscreen_pack.ensure_factory_theme()
        ensure_token()
        log.info("mp-assistant 大屏服务启动（端口见启动参数；access log=%s）",
                 "on" if app.state.access_log else "off")
        yield

    app = FastAPI(title="mp-assistant 大屏服务", version="1",
                  docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=_lifespan)
    app.state.access_log = False

    # ------------------------------------------------------------ 统一错误出口（与检索 API 同契约）
    @app.exception_handler(RequestValidationError)
    async def _validation_handler(_request: Request, exc: RequestValidationError):
        detail = "; ".join(
            f"{'.'.join(str(x) for x in e.get('loc', []))}: {e.get('msg', '')}"
            for e in exc.errors()[:5])
        return JSONResponse(status_code=400, content={
            "error": {"code": "invalid_argument", "message": f"参数不合法：{detail}"}})

    _HTTP_CODES = {404: "not_found", 405: "method_not_allowed"}

    @app.exception_handler(StarletteHTTPException)
    async def _http_handler(_request: Request, exc: StarletteHTTPException):
        code = _HTTP_CODES.get(exc.status_code, "http_error")
        return JSONResponse(status_code=exc.status_code,
                            content={"error": {"code": code, "message": str(exc.detail)}})

    @app.exception_handler(Exception)
    async def _unhandled_handler(request: Request, exc: Exception):
        log.exception("未捕获异常 %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={
            "error": {"code": "internal_error", "message": "服务内部错误"}})

    # ------------------------------------------------------------ 鉴权
    def _authorize(request: Request) -> None:
        cfg = bs_conf()
        expect = str(cfg.get("token") or "")
        auth = request.headers.get("authorization", "")
        supplied = ""
        if auth.startswith("Bearer "):
            supplied = auth[len("Bearer "):].strip()
        qp_token = request.query_params.get("token")
        if qp_token:
            supplied = supplied or qp_token.strip()
        # bytes 比较：str 版 compare_digest 对非 ASCII 抛 TypeError（500 旁路 401 契约）
        if not expect or not supplied or \
                not hmac.compare_digest(supplied.encode("utf-8"), expect.encode("utf-8")):
            time.sleep(UNAUTHORIZED_DELAY_S)
            raise _BsError(401, "unauthorized",
                           "大屏令牌无效：在管理面板「大屏」获取带 token 的大屏地址")

    class _BsError(Exception):
        def __init__(self, status: int, code: str, message: str):
            self.status = status
            self.code = code
            self.message = message

    @app.exception_handler(_BsError)
    async def _bs_error_handler(_request: Request, exc: _BsError):
        return JSONResponse(status_code=exc.status,
                            content={"error": {"code": exc.code, "message": exc.message}})

    # ------------------------------------------------------------ 端点
    @app.get("/api/v1/health")
    def health():
        return {"status": "ok", "service": "bigscreen"}

    @app.get("/api/v1/bs/theme")
    def get_theme(request: Request):
        _authorize(request)
        cfg = bs_conf()
        name = str(cfg.get("active_theme") or bigscreen_pack.DEFAULT_THEME_NAME)
        theme, source, warnings = bigscreen_pack.load_theme(name, audit=False)
        return {"name": theme.get("name", name), "requested": name, "source": source,
                "theme": theme, "warnings": warnings}

    @app.get("/api/v1/bs/data")
    def get_data(request: Request):
        _authorize(request)
        cfg = bs_conf()
        s = session_ro()
        try:
            acc = bigscreen_data.resolve_account(s, str(cfg.get("account_name") or ""))
            if acc is None:
                payload = bigscreen_data.empty_payload(None)
            else:
                # 显示名与看板横幅同口径（app._disp）：settings 别名优先，否则内部名
                disp = acc.name
                for a in load_config().get("accounts", []):
                    if a.get("name") == acc.name and str(a.get("display_name", "") or "").strip():
                        disp = str(a["display_name"]).strip()
                        break
                payload = bigscreen_data.collect(s, acc, display_name=disp)
        finally:
            s.close()
        payload["playback"] = {
            "refresh_seconds": _clamp_int(cfg.get("refresh_seconds"), 300, 5, 3600),
            "carousel_seconds": _clamp_int(cfg.get("carousel_seconds"), 15, 3, 600),
            "font_scale": _clamp_float(cfg.get("font_scale"), 1.0, 0.5, 2.0),
            "night_dim_enabled": bool(cfg.get("night_dim_enabled", True)),
            "night_dim_start": str(cfg.get("night_dim_start") or "22:00"),
            "night_dim_end": str(cfg.get("night_dim_end") or "07:00"),
            "perf": {"dpr_1": bool(cfg.get("perf_dpr_1")),
                     "svg": bool(cfg.get("perf_svg")),
                     "no_animation": bool(cfg.get("perf_no_animation", True))},
        }
        return payload

    index_path = STATIC_DIR / "index.html"
    if index_path.is_file():
        @app.get("/bigscreen")
        def page(request: Request):
            _authorize(request)
            return FileResponse(index_path, media_type="text/html",
                                headers={"Cache-Control": "no-store"})
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    return app


def _clamp_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, v))


def _clamp_float(value: Any, default: float, low: float, high: float) -> float:
    """浮点配置钳制；bool 先拒（bool 是 int 子类，int(True)=1 会穿透——复审 P2-3）。"""
    if isinstance(value, bool):
        return default
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, v))


app = create_app()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="mp-assistant 大屏服务")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8503)
    parser.add_argument("--access-log", action="store_true",
                        help="开启访问日志（默认关闭：URL 带 token 会落盘）")
    args = parser.parse_args()
    import uvicorn

    app.state.access_log = args.access_log
    uvicorn.run(app, host=args.host, port=args.port,
                access_log=args.access_log, workers=1)
