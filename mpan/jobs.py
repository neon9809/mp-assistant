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
import fcntl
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
        except (OSError, ValueError):
            continue
    return out


def claim_job() -> Optional[Dict]:
    """任务 inode 上的独占租约随进程退出而释放；无主的 .claim 可直接续领。"""
    d = _jobs_dir()
    if not d.exists():
        return None
    for p in sorted([*d.glob("*.json"), *d.glob("*.claim")]):
        try:
            lease = p.open(encoding="utf-8")
        except FileNotFoundError:
            continue
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Between open and flock the previous owner may have finished or released it.
            if not os.path.samestat(os.fstat(lease.fileno()), p.stat()):
                lease.close()
                continue
            job = json.load(lease)
            if not isinstance(job, dict):
                raise ValueError("expected job object")
            claim = p.with_suffix(".claim")
            if p != claim:
                p.rename(claim)
            job.update(_path=str(claim), _lease=lease)
            return job
        except (BlockingIOError, FileNotFoundError):
            lease.close()
        except ValueError:
            p.rename(p.with_suffix(".invalid"))
            lease.close()
        except BaseException:
            lease.close()
            raise
    return None


def finish_job(job: Dict) -> None:
    """任务完成（无论成败）：删除 .claim 文件。"""
    lease = job.pop("_lease", None)
    if lease is not None and not lease.closed:
        with lease:
            Path(job["_path"]).unlink()


def release_job(job: Dict) -> None:
    """无法执行（例如锁被外部进程占用）：.claim 改回 .json，下个周期再领。"""
    lease = job.pop("_lease", None)
    if lease is not None and not lease.closed:
        with lease:
            p = Path(job["_path"])
            p.rename(p.with_suffix(".json"))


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
