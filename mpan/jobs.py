"""后台任务投递与 worker 心跳（v0.5.1 / 审计 P1-4）。

此前管理面板「立即补跑」在 Streamlit 请求线程里同步执行 sync_account，页面阻塞数分钟，
浏览器断连后状态不可见——与 README「页面请求不再跑长任务」矛盾。

现在：
- 管理面板只往 data/jobs/ 投递一个任务文件（{"type":"sync","account":...,"at":...}）；
- worker 每 30 秒扫描一次（service_jobs），拿到任务后在文件锁内执行，完成后删除任务文件；
- worker 每次服务循环写 data/worker.heartbeat；心跳超过 HEARTBEAT_STALE_S 秒视为 worker 不在，
  管理面板回退为页面内直接执行（兼容裸 cron --once 的部署方式）。

文件即队列：无需额外依赖；只有一个 worker，用 .claim 改名防止重复领取。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import secrets
from pathlib import Path
from typing import Dict, List, Optional

from .config import _root, audit_log

HEARTBEAT_STALE_S = 90  # 服务循环 30 秒一次，3 个周期没心跳认为 worker 不在


def _jobs_dir() -> Path:
    return _root() / "data" / "jobs"


def _heartbeat_path() -> Path:
    return _root() / "data" / "worker.heartbeat"


def enqueue_sync(account_name: str, by: str = "admin", full: bool = False) -> Dict:
    """投递一次同步任务；full=True 表示从同步起点全量补齐（v0.1.2）。"""
    d = _jobs_dir()
    d.mkdir(parents=True, exist_ok=True)
    job = {"id": dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3),
           "type": "sync", "account": account_name, "at": dt.datetime.now().isoformat(timespec="seconds"),
           "by": by, "full": bool(full)}
    tmp = d / (job["id"] + ".tmp")
    tmp.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, d / (job["id"] + ".json"))
    audit_log("job-enqueue", f"{account_name} by={by} full={bool(full)}")
    return job


def pending_jobs() -> List[Dict]:
    out = []
    for p in sorted(_jobs_dir().glob("*.json")) if _jobs_dir().exists() else []:
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            p.unlink(missing_ok=True)
    return out


def claim_job() -> Optional[Dict]:
    """领取最早的一个任务（.json → .claim）；没有则 None。"""
    d = _jobs_dir()
    if not d.exists():
        return None
    for p in sorted(d.glob("*.json")):
        try:
            job = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            p.unlink(missing_ok=True)
            continue
        claim = p.with_suffix(".claim")
        try:
            os.replace(p, claim)
        except OSError:
            continue
        job["_path"] = str(claim)
        return job
    return None


def finish_job(job: Dict) -> None:
    """任务完成（无论成败）：删除 .claim 文件。"""
    p = Path(job.get("_path", ""))
    if p.name.endswith(".claim"):
        p.unlink(missing_ok=True)


def release_job(job: Dict) -> None:
    """无法执行（例如锁被外部进程占用）：.claim 改回 .json，下个周期再领。"""
    p = Path(job.get("_path", ""))
    if p.name.endswith(".claim"):
        try:
            os.replace(p, p.with_suffix(".json"))
        except OSError:
            pass


def heartbeat_touch() -> None:
    p = _heartbeat_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(dt.datetime.now().isoformat(timespec="seconds"), encoding="utf-8")
    os.replace(tmp, p)


def heartbeat_age_s() -> Optional[float]:
    """最近一次心跳距今秒数；从未有过心跳返回 None。"""
    p = _heartbeat_path()
    if not p.exists():
        return None
    try:
        ts = dt.datetime.fromisoformat(p.read_text(encoding="utf-8").strip())
    except Exception:
        return None
    return (dt.datetime.now() - ts).total_seconds()


def is_worker_alive() -> bool:
    age = heartbeat_age_s()
    return age is not None and age <= HEARTBEAT_STALE_S
