"""配置加载：读取项目根目录 config.toml；不存在时全部回退为 mock 默认值。

v0.5 变更：
- settings.json / 排除词等写操作改为同目录临时文件 + os.replace 原子落盘，权限 0600（P1-12）；
- 管理员敏感操作统一走 audit_log() 留痕（P1-12）；
- MPAN_DB_URL / MPAN_ROOT 环境变量可覆盖库与项目根（测试、多部署）。

v0.5.1（审计 P1-7 / P2）：
- settings.json 解析失败不再静默返回 {}（那会让管理员密码「消失」、起点回退到硬编码默认），
  而是把坏文件改名为 settings.json.corrupt-<时间戳> 保留证据、写审计日志，并通过
  load_config()["settings_error"] 告知看板亮红；
- sync_start 默认起点改为 constants.DATA_ORIGIN（2025-11-01，官方逐篇数据起点），不再是孤立的 2026-01-01；
- audit.log 超过 5 MB 自动轮转为 audit.log.1（只保留一代）。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List

from .constants import DATA_ORIGIN, PAGES

try:
    import tomllib  # Python >= 3.11
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore

ROOT = Path(os.environ.get("MPAN_ROOT") or Path(__file__).resolve().parent.parent)
AUDIT_LOG_MAX_BYTES = 5 * 1024 * 1024


class SettingsCorrupted(RuntimeError):
    """settings.json 不是合法 JSON；坏文件已改名保留，调用方应提示用户。"""


def _root() -> Path:
    """动态项目根：MPAN_ROOT 每次读取（测试进程内切换环境安全）。"""
    return Path(os.environ.get("MPAN_ROOT") or Path(__file__).resolve().parent.parent)


def _settings_path() -> Path:
    return _root() / "data" / "settings.json"


def _audit_path() -> Path:
    return _root() / "data" / "audit.log"


_DEFAULTS: Dict[str, Any] = {
    "app": {"db_url": "sqlite:///data/mpan.db"},
    "accounts": [],
    "llm": {"enabled": False, "base_url": "", "api_key": "", "model": ""},
    "fetch": {"body_delay_seconds": 3},
    "periods": {},
    "auth": {"totp_secret": "", "password": "", "debug_noauth": False,
             "totp_pages": list(PAGES),   # v0.5.2：需要验证才可见的页面，默认全部；v0.5.3：session_hours 由信任令牌策略取代
             "totp_onboarding_skip": None},  # v0.1.18：已逐字确认风险声明并永久跳过安全引导时为 {"version", "accepted_at"}
    # v0.1.14：大屏行为配置（视觉在主题包 themes/*.json；这里只管行为与暴露面）
    "bigscreen": {
        "token": "",                # 空 = 大屏服务首启自动生成并回写 settings.json
        "health_url": "",           # 健康探测地址；空 = 依次尝试 本机 → compose 服务名
        "account_name": "",         # 大屏展示的公众号；空 = 第一个账号
        "active_theme": "mp-dark",
        "refresh_seconds": 300,     # 数据轮询间隔（数据日更，300s 足够）
        "carousel_seconds": 15,     # TOP 榜轮播间隔
        "font_scale": 1.0,          # 大屏全局字号倍率（0.5–2.0；视觉参数唯一放行为面的一项，跨 DPI/观看距离统一调字号）
        "night_dim_enabled": True,
        "night_dim_start": "22:00",
        "night_dim_end": "07:00",
        "public_host": "",          # 管理面板拼大屏完整地址用；空 = 只显示路径
        "perf_dpr_1": False,        # 低配降载：canvas devicePixelRatio 限 1
        "perf_svg": False,          # 低配降载：SVG 渲染器
        "perf_no_animation": True,  # 数据更新不做过渡动画
    },
}


def load_settings() -> Dict[str, Any]:
    """管理员在页面上改的配置，落在 data/settings.json（优先于 config.toml）。

    文件损坏时抛 SettingsCorrupted（坏文件已改名保留）。调用方若希望「容错继续」，
    用 load_config()——它会把错误放进 conf["settings_error"]。
    """
    path = _settings_path()
    if not path.exists():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        bad = path.with_name(f"{path.name}.corrupt-{dt.datetime.now():%Y%m%d-%H%M%S}")
        try:
            os.replace(path, bad)
        except OSError:
            pass
        audit_log("settings-corrupt", f"settings.json 解析失败，已改名保留为 {bad.name}: {e}")
        raise SettingsCorrupted(f"settings.json 已损坏（{e}），原文件保留为 {bad.name}；"
                                "当前按 config.toml 运行，请到管理面板重新保存凭据/起点") from e


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    """同目录临时文件 + fsync + os.replace：写坏一半不会丢旧配置（P1-12）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_settings(data: Dict[str, Any]) -> None:
    atomic_write_text(_settings_path(), json.dumps(data, ensure_ascii=False, indent=2))


def audit_log(action: str, detail: str = "") -> None:
    """管理员敏感操作留痕：一行一事件，含本地时间。失败不影响主流程。超过 5 MB 轮转。"""
    try:
        path = _audit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > AUDIT_LOG_MAX_BYTES:
            os.replace(path, path.with_name(path.name + ".1"))
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{dt.datetime.now().isoformat(timespec='seconds')}\t{action}\t{detail}\n")
    except Exception:
        pass


def load_config() -> Dict[str, Any]:
    conf: Dict[str, Any] = {k: dict(v) if isinstance(v, dict) else v for k, v in _DEFAULTS.items()}
    conf["accounts"] = []
    conf["periods"] = {}
    conf["settings_error"] = ""
    # v0.1.5：config.toml 可选化——依次探测项目根 config.toml 与 config/config.toml（Docker
    # 推荐挂载 ./config:/app/config:ro，宿主机目录不存在时 Docker 自动建空目录，天然回退默认）。
    candidates = [_root() / "config.toml", _root() / "config" / "config.toml"]
    cfg_path = next((p for p in candidates if p.is_file()), None)
    if cfg_path is not None:
        user = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        for key, val in user.items():
            conf[key] = val
    elif (_root() / "config.toml").exists():
        # Docker 单文件挂载陷阱的兜底：宿主机没先创建文件时挂载点被建成同名目录。
        # 视为未配置：用默认 Mock 配置开箱启动，并给出可操作的提示（推荐改用 ./config/ 目录挂载）。
        conf["settings_error"] = (
            "config.toml 是目录而非文件（宿主机未创建该文件时 Docker 挂载的典型产物）。"
            "已使用默认模拟配置启动；config.toml 现已可选——管理面板可完成全部日常配置，"
            "手动配置请改挂载 ./config 目录并把文件放 config/config.toml。"
        )
    # settings.json 覆盖（凭据 / 同步起点 / 管理员密码）
    try:
        over = load_settings()
    except SettingsCorrupted as e:
        over = {}
        conf["settings_error"] = str(e)
    for name, ov in (over.get("accounts") or {}).items():
        for cfg in conf["accounts"]:
            if cfg.get("name") == name:
                cfg.update(ov)
                break
        else:
            # v0.1.4 多账号 UI：管理面板新增的账号（settings.json 来源，config.toml 没有）
            # 注入生效——凭据、显示名、mock 全部以 settings 为准。
            acc = {"name": name, "appid": "", "secret": "", "mock": False}
            if isinstance(ov, dict):
                acc.update(ov)
            conf["accounts"].append(acc)
    # v0.1.2：sync/admin/llm 改为「config.toml 为底、settings.json 覆盖」的三段合并，
    # 此前 sync 整体替换会抹掉 config.toml 里的 [sync]，llm 则完全不被合并（面板保存刷新即丢）。
    conf["sync"] = {**(conf.get("sync") or {}), **(over.get("sync") or {})}
    conf["admin"] = {**(conf.get("admin") or {}), **(over.get("admin") or {})}
    conf["llm"] = {**_DEFAULTS["llm"], **(conf.get("llm") or {}), **(over.get("llm") or {})}
    # v0.1.14：大屏行为配置三段合并（默认 ← config.toml ← settings.json）
    conf["bigscreen"] = {**_DEFAULTS["bigscreen"],
                         **(conf.get("bigscreen") or {}), **(over.get("bigscreen") or {})}
    if over.get("periods"):
        conf["periods"] = over["periods"]  # 学期起止：管理员面板维护，覆盖 config.toml
    # v0.5.2：[auth] 三段合并 默认值 ← config.toml ← settings.json。
    # 此前 settings.json 一旦有 auth 段（如管理面板保存受保护页面）就会整体替换，
    # 把 config.toml 里的 totp_secret 丢掉、门禁被静默关闭。
    conf["auth"] = {**_DEFAULTS["auth"], **(conf.get("auth") or {}), **(over.get("auth") or {})}
    # v0.1.6：不再注入内置模拟账号——无账号即空列表，看板与面板引导用户在面板新增。
    return conf


def toml_account_names() -> set:
    """config.toml 里 [[accounts]] 定义的账号名集合（区别于面板新增的 settings 来源账号）。"""
    path = _root() / "config.toml"
    try:
        if path.is_file():
            user = tomllib.loads(path.read_text(encoding="utf-8"))
            return {str(a.get("name", "")).strip() for a in user.get("accounts", [])
                    if str(a.get("name", "")).strip()}
    except Exception:
        pass
    return set()


def sync_start(conf: Dict[str, Any]) -> dt.date:
    """同步起点：管理员配置优先；否则取官方逐篇数据起点 DATA_ORIGIN。"""
    raw = str((conf.get("sync") or {}).get("start_date", "") or "")
    try:
        return dt.date.fromisoformat(raw)
    except Exception:
        return dt.date.fromisoformat(DATA_ORIGIN)


def db_url(conf: Dict[str, Any], *, for_restore: bool = False) -> str:
    """数据库 URL。

    v0.5.1：相对路径的 SQLite URL（sqlite:///data/mpan.db）按配置根 _root() 解析成绝对路径，
    不再依赖进程 CWD——否则 MPAN_ROOT 指向别处时仍会打开项目目录下的库
    （engine / Alembic / migrate.py / backup_db.py 全部经此函数，口径一致）。
    """
    raw = os.environ.get("MPAN_DB_URL") or conf["app"].get("db_url", _DEFAULTS["app"]["db_url"])
    if raw.startswith("sqlite:///") and not raw.startswith("sqlite:////"):
        p = _root() / raw[len("sqlite:///"):]
        if for_restore:
            # Keep the configured components (even before "..") for link checks before any write.
            return "sqlite:///" + str(p.absolute())
        p = p.resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        return "sqlite:///" + str(p)  # str(p) 以 / 开头 → sqlite:////abs/path
    return raw


def llm_conf(conf: Dict[str, Any]) -> Dict[str, Any]:
    return conf.get("llm", _DEFAULTS["llm"])


def fetch_delay(conf: Dict[str, Any]) -> int:
    return int(conf.get("fetch", {}).get("body_delay_seconds", 3))


def periods(conf: Dict[str, Any]) -> List[tuple]:
    """返回 [(名称, 起始date, 结束date)]，按起始日期排序。"""
    out = []
    for name, span in (conf.get("periods") or {}).items():
        try:
            out.append((name, dt.date.fromisoformat(span[0]), dt.date.fromisoformat(span[1])))
        except Exception:
            continue
    out.sort(key=lambda x: x[1])
    return out
