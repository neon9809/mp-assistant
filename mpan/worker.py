"""独立同步 worker（P1-9）：页面请求不再跑长任务。

python -m mpan.worker --once   立即跑一轮（cron 也能用这一条）
python -m mpan.worker          常驻：每天 08:10 同步（官方 8 点后出前一日数据），启动时先补一轮

与手动补跑共用 data/sync.lock 文件锁，互斥执行；日期规划/回补/退避都在
ingest.sync_account 里（终点截断到昨日，失败不推进水位）。

v0.5.1（审计 P1-4）：常驻模式增加每 30 秒一次的服务循环——写心跳、领取管理面板投递的
任务（mpan.jobs）并在锁内执行。线程池 2 个线程：日常同步跑几分钟时服务循环仍能刷心跳；
真正的同步互斥由 sync_lock 文件锁保证，撞锁的任务自动放回队列下个周期重试。
"""
from __future__ import annotations

import argparse
import datetime as dt
import logging
import sys
import time

from . import jobs
from .config import load_config
from .db import ensure_account
from .ingest import SyncLocked, sync_account, sync_lock, yesterday
from .wechat_client import APIError, make_client

log = logging.getLogger("mpan.worker")
SERVICE_INTERVAL_S = 30


def sync_one_account(cfg: dict, trigger: str, full: bool = False) -> str:
    """同步一个账号：返回 ok / locked / error（不抛出）。

    full=True（v0.1.2）：从同步起点（[sync].start_date 或 DATA_ORIGIN）全量补齐；
    否则默认最近 31 天增量窗口。
    """
    try:
        acc = ensure_account(cfg["name"], cfg.get("appid", ""), bool(cfg.get("mock", True)))
        client = make_client(cfg["name"], cfg.get("appid", ""), cfg.get("secret", ""),
                             bool(cfg.get("mock", True)), end=yesterday())
        with sync_lock():
            start = None
            if full:
                from .config import sync_start as _sync_start
                start = _sync_start(load_config())
            run = sync_account(acc, client, trigger=trigger, with_followers=True, start=start)
        return "ok" if run.status in ("success", "partial") else "error"
    except SyncLocked as e:
        log.warning("跳过（已有同步在运行）: %s", e)
        return "locked"
    except APIError as e:
        log.error("[%s] 同步失败: %s", cfg["name"], e)
        return "error"
    except Exception as e:
        log.exception("[%s] 同步异常: %s", cfg["name"], e)
        return "error"


def run_once(trigger: str = "worker") -> bool:
    """跑一轮全账号同步；被锁占用或接口失败返回 False（不抛出）。"""
    conf = load_config()
    ok = True
    for cfg in conf["accounts"]:
        if sync_one_account(cfg, trigger) != "ok":
            ok = False
    return ok


def service_jobs() -> str:
    """服务循环（每 30 秒）：刷心跳；有投递任务就领一个执行。返回 none/ok/locked/error。"""
    jobs.heartbeat_touch()
    job = jobs.claim_job()
    if not job:
        return "none"
    try:
        conf = load_config()
        cfg = next((c for c in conf["accounts"] if c["name"] == job.get("account")), None)
        if cfg is None:
            log.warning("任务账号不存在，丢弃: %s", job.get("account"))
            result = "error"
        else:
            result = sync_one_account(cfg, trigger="admin", full=bool(job.get("full")))
    except BaseException:
        jobs.release_job(job)
        raise
    if result == "locked":
        jobs.release_job(job)   # 外部进程（CLI）正持锁：下个周期再试
    else:
        jobs.finish_job(job)
    return result


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="每日同步 worker")
    ap.add_argument("--once", action="store_true", help="只跑一轮就退出（cron 模式）")
    ap.add_argument("--hour", type=int, default=8, help="每日执行时刻（默认 8 点，官方出数后）")
    ap.add_argument("--minute", type=int, default=10)
    args = ap.parse_args()

    if args.once:
        sys.exit(0 if run_once(trigger="cron") else 1)

    try:
        from apscheduler.executors.pool import ThreadPoolExecutor
        from apscheduler.schedulers.blocking import BlockingScheduler
        from apscheduler.triggers.cron import CronTrigger
        from apscheduler.triggers.interval import IntervalTrigger
    except ImportError:
        _plain_loop(args.hour, args.minute)
        return
    sched = BlockingScheduler(executors={"default": ThreadPoolExecutor(2)},
                              timezone="Asia/Shanghai")
    sched.add_job(run_once, CronTrigger(hour=args.hour, minute=args.minute),
                  id="daily-sync", max_instances=1, coalesce=True)
    sched.add_job(service_jobs, IntervalTrigger(seconds=SERVICE_INTERVAL_S),
                  id="service", max_instances=1, coalesce=True, next_run_time=dt.datetime.now())
    log.info("worker 启动：每日 %02d:%02d 同步；每 %ds 服务一次（管理面板任务）；先补一轮历史缺口",
             args.hour, args.minute, SERVICE_INTERVAL_S)
    try:
        run_once(trigger="history")  # 启动补漏：断更/停机期间的缺口自动回补
        sched.start()
    except (KeyboardInterrupt, SystemExit):
        pass


def _plain_loop(hour: int, minute: int) -> None:
    """无 apscheduler 时的兜底循环：按日到点同步；其余时间每 30 秒服务一次任务。"""
    log.info("apscheduler 未安装，使用简单循环：每日 %02d:%02d", hour, minute)
    run_once(trigger="history")
    while True:
        now = dt.datetime.now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += dt.timedelta(days=1)
        log.info("下一次同步：%s", target)
        while dt.datetime.now() < target:
            try:
                service_jobs()
            except Exception as e:  # 服务循环绝不因单次异常退出
                log.warning("服务循环异常: %s", e)
            time.sleep(SERVICE_INTERVAL_S)
        try:
            run_once()
        except Exception as e:
            log.error("每日同步异常: %s", e)


if __name__ == "__main__":
    main()
