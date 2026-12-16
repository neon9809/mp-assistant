import datetime as dt
import multiprocessing
import os
import sys

import pytest
from conftest import PUB_START, make_client, run_sync

from mpan import jobs, worker
from mpan.db import Article, ArticleStat, DailyAccount, SyncShard, ensure_account, session


def test_cron_finishes_round_without_consumer_heartbeat(monkeypatch):
    called = []

    def sync(cfg, trigger):
        called.append((cfg["name"], trigger))
        return "error" if cfg["name"] == "A" else "ok"

    monkeypatch.setattr(worker, "load_config", lambda: {"accounts": [{"name": n} for n in "ABC"]})
    monkeypatch.setattr(worker, "sync_one_account", sync)
    monkeypatch.setattr(sys, "argv", ["worker", "--once"])
    with pytest.raises(SystemExit) as exit_info:
        worker.main()
    assert exit_info.value.code == 1
    assert called == [(n, "cron") for n in "ABC"]
    assert jobs.heartbeat_age_s() is None


def _interrupt_consumer(conn, partial):
    job = jobs.claim_job()
    conn.send(job["id"])
    conn.recv()
    if partial:
        acc = ensure_account(job["account"], mock=True)
        client = make_client(today=PUB_START)
        query = client.get_article_total_detail

        def interrupt(d):
            if d != PUB_START:
                os._exit(33)
            return query(d)

        client.get_article_total_detail = interrupt
        run_sync(acc, client, start=PUB_START, end=PUB_START + dt.timedelta(days=1))
    os._exit(33)


@pytest.mark.parametrize("partial", [False, True])
def test_consumer_process_loss(account, partial):
    job = jobs.enqueue_sync(account.name, full=True)
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    proc = ctx.Process(target=_interrupt_consumer, args=(child, partial))
    proc.start()
    child.close()
    try:
        assert parent.poll(20) and parent.recv() == job["id"]
        assert jobs.claim_job() is None  # A live owner cannot lose its lease.
        parent.send(True)
        proc.join(20)
        assert proc.exitcode == 33
    finally:
        parent.close()
        if proc.is_alive():
            proc.kill()
            proc.join()
    with session() as s:
        assert s.query(DailyAccount).count() == int(partial)
    recovered = jobs.claim_job()
    assert recovered["id"] == job["id"] and recovered["full"]
    end = PUB_START + dt.timedelta(days=1)
    client = make_client(today=end)
    run = run_sync(account, client, start=PUB_START, end=end)
    assert run.status == "success"
    jobs.finish_job(recovered)
    assert jobs.claim_job() is None
    rows = [r for day in (PUB_START, end) for r in client.get_article_total_detail(day)]
    with session() as s:
        assert s.query(Article).count() == len(rows)
        assert s.query(ArticleStat).count() == sum(len(r.detail_list) for r in rows)
        assert s.query(DailyAccount).count() == s.query(SyncShard).count() == 2
