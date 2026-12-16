"""v0.5.1：settings.json 损坏显式处理（审计 P1-7）、任务投递与 worker 心跳（P1-4）、幂等迁移（P1-6）。"""
from __future__ import annotations

import datetime as dt
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from alembic.script import ScriptDirectory
from conftest import PROJECT_ROOT


# ---------------------------------------------------------------- P1-7
def test_corrupt_settings_is_flagged_not_silently_dropped():
    from mpan import config as cfg
    root = Path(os.environ["MPAN_ROOT"])
    (root / "data" / "settings.json").write_text('{"admin": {"password_hash": "x"', encoding="utf-8")
    conf = cfg.load_config()
    assert conf["settings_error"], "损坏必须可见"
    assert "settings.json 已损坏" in conf["settings_error"]
    leftover = list((root / "data").glob("settings.json.corrupt-*"))
    assert len(leftover) == 1, "坏文件应改名保留证据"
    assert not (root / "data" / "settings.json").exists()
    assert "settings-corrupt" in (root / "data" / "audit.log").read_text(encoding="utf-8")
    conf2 = cfg.load_config()
    assert not conf2["settings_error"], "恢复后不再报错"


def test_load_settings_raises_settings_corrupted():
    import pytest

    from mpan import config as cfg
    root = Path(os.environ["MPAN_ROOT"])
    (root / "data" / "settings.json").write_text("not json", encoding="utf-8")
    with pytest.raises(cfg.SettingsCorrupted):
        cfg.load_settings()


def test_sync_start_default_is_data_origin():
    from mpan.config import sync_start
    from mpan.constants import DATA_ORIGIN
    assert sync_start({}) == dt.date.fromisoformat(DATA_ORIGIN)


def test_audit_log_rotates_when_large():
    from mpan import config as cfg
    root = Path(os.environ["MPAN_ROOT"])
    p = root / "data" / "audit.log"
    p.write_text("x" * (cfg.AUDIT_LOG_MAX_BYTES + 10), encoding="utf-8")
    cfg.audit_log("after-rotate", "1")
    assert (root / "data" / "audit.log.1").exists()
    assert "after-rotate" in p.read_text(encoding="utf-8")


# ---------------------------------------------------------------- P1-4
def test_job_queue_lifecycle(account):
    from mpan import jobs
    assert jobs.heartbeat_age_s() is None and not jobs.is_worker_alive()
    jobs.heartbeat_touch()
    assert jobs.is_worker_alive()
    job = jobs.enqueue_sync("测试号", by="admin")
    assert [j["id"] for j in jobs.pending_jobs()] == [job["id"]]
    got = jobs.claim_job()
    assert got["id"] == job["id"] and jobs.pending_jobs() == []
    jobs.release_job(got)
    assert [j["id"] for j in jobs.pending_jobs()] == [job["id"]]
    got = jobs.claim_job()
    jobs.finish_job(got)
    assert jobs.pending_jobs() == [] and jobs.claim_job() is None


def test_service_jobs_runs_enqueued_sync(account, monkeypatch):
    from functools import partial

    from mpan import jobs, worker
    from mpan.db import SyncRun, session
    monkeypatch.setattr("mpan.ingest.RETRY_BACKOFF", (0, 0, 0))
    # 生产默认每天间隔 0.4s 对接口友好；测试里归零（否则 31 天 × 0.4s）
    monkeypatch.setattr(worker, "sync_account", partial(worker.sync_account, sleep_s=0))
    jobs.enqueue_sync("测试号", by="admin")
    result = worker.service_jobs()
    assert result == "ok"
    assert jobs.pending_jobs() == []
    s = session()
    try:
        r = s.query(SyncRun).filter_by(account_id=account.id, trigger="admin").order_by(
            SyncRun.started_at.desc()).first()
    finally:
        s.close()
    assert r is not None and r.status == "success"
    assert jobs.is_worker_alive(), "服务循环应刷心跳"


def test_service_jobs_releases_when_locked(account):
    from mpan import jobs, worker
    from mpan.ingest import sync_lock
    jobs.enqueue_sync("测试号", by="admin")
    with sync_lock():                       # 模拟外部 CLI 正在同步
        assert worker.service_jobs() == "locked"
    assert len(jobs.pending_jobs()) == 1, "撞锁的任务应放回队列"
    assert jobs.claim_job() is not None


def test_worker_alive_false_when_heartbeat_stale(monkeypatch):
    from mpan import jobs
    jobs.heartbeat_touch()
    monkeypatch.setattr(jobs, "HEARTBEAT_STALE_S", 0)
    import time
    time.sleep(0.01)
    assert not jobs.is_worker_alive()


# ---------------------------------------------------------------- P1-6
def test_migrate_script_handles_fresh_and_legacy_db(tmp_path):
    """空库：建全表；v0.5 旧库（有表无版本表）：先 stamp 再补列，旧数据保留。"""
    root = tmp_path / "proj"
    (root / "data").mkdir(parents=True)
    (root / "config.toml").write_text('[app]\ndb_url="unused"\n[[accounts]]\nname="T"\nappid=""\n'
                                      'secret=""\nmock=true\n', encoding="utf-8")
    env = dict(os.environ, MPAN_ROOT=str(root), MPAN_DB_URL=f"sqlite:///{root}/data/mpan.db")
    head = ScriptDirectory(str(PROJECT_ROOT / "alembic")).get_current_head()

    def migrate():
        r = subprocess.run([sys.executable, str(PROJECT_ROOT / "scripts/migrate.py")],
                           env=env, cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stdout + r.stderr
        with closing(sqlite3.connect(root / "data/mpan.db")) as con:
            assert con.execute("SELECT version_num FROM alembic_version").fetchall() == [(head,)]

    migrate()
    # 回到 v0.5 形态：删库，手工建旧 schema 并塞一行
    (root / "data/mpan.db").unlink()
    con = sqlite3.connect(str(root / "data/mpan.db"))
    con.executescript("""
    CREATE TABLE accounts (id INTEGER PRIMARY KEY, name VARCHAR(128) NOT NULL UNIQUE, appid VARCHAR(64), mock BOOLEAN, created_at DATETIME);
    CREATE TABLE articles (id INTEGER PRIMARY KEY, account_id INTEGER, msgid VARCHAR(64), title TEXT, url TEXT, publish_date DATE, author VARCHAR(64), digest TEXT, body_text TEXT, n_images INTEGER, body_fetched_at DATETIME, body_hash VARCHAR(64), fetch_status VARCHAR(16), fetch_error TEXT, fetch_attempts INTEGER, category VARCHAR(32), cat_source VARCHAR(16));
    INSERT INTO articles VALUES (1,1,'m','t','u','2026-06-01','a','d','b',1,NULL,'h','ok','',1,'','');
    """)
    con.commit()
    con.close()
    migrate()
    con = sqlite3.connect(str(root / "data/mpan.db"))
    cols = {r[1] for r in con.execute("pragma table_info(articles)")}
    assert {"next_retry_at", "fetch_dead"} <= cols
    assert con.execute("select count(*) from articles").fetchone()[0] == 1
    con.close()
    migrate()  # 重复执行仍应到达同一个 head


def test_backup_script_verifies_restore(tmp_path):
    root = tmp_path / "proj"
    (root / "data").mkdir(parents=True)
    (root / "config.toml").write_text('[app]\ndb_url="sqlite:///data/mpan.db"\n[[accounts]]\nname="T"\n'
                                      'appid=""\nsecret=""\nmock=true\n', encoding="utf-8")
    env = dict(os.environ, MPAN_ROOT=str(root), MPAN_DB_URL=f"sqlite:///{root}/data/mpan.db")
    code = ("import sys, datetime as dt; sys.path.insert(0, '.'); "
            "from mpan.db import ensure_account; from mpan.ingest import sync_account; "
            "from mpan.wechat_client import MockClient; "
            "a = ensure_account('T', mock=True); "
            "sync_account(a, MockClient(start=dt.date(2026,6,1), end=dt.date(2026,6,5), today=dt.date(2026,6,5)), "
            "start=dt.date(2026,6,1), end=dt.date(2026,6,5), sleep_s=0, run_bodies=False)")
    r = subprocess.run([sys.executable, "-c", code], env=env, cwd=str(PROJECT_ROOT),
                       capture_output=True, text=True, timeout=180)
    assert r.returncode == 0, r.stderr
    r = subprocess.run([sys.executable, str(PROJECT_ROOT / "scripts/backup_db.py"), "7"],
                       env=env, cwd=str(PROJECT_ROOT), capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "校验通过" in r.stdout
    assert len(list((root / "data/backups").glob("mpan-*.db.gz"))) == 1
