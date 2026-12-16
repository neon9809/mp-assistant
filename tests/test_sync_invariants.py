"""v0.5.1 同步引擎不变量（审计 P0-1 / P0-2 / P0-3 / P0-4 / P1-1 / P1-2 / P1-3）。

这些测试按「不变量」而不是「修复项」组织——每条断言描述的是同步引擎必须永远满足的性质。
"""
from __future__ import annotations

import datetime as dt

import pytest
from conftest import PUB_START, make_client, run_sync

HORIZON = PUB_START + dt.timedelta(days=29)


class CountingClient:
    """包装任意客户端，统计 get_article_total_detail 按日期的调用次数。"""

    def __init__(self, base):
        self.base, self.calls = base, []

    def get_article_total_detail(self, d):
        self.calls.append(d)
        return self.base.get_article_total_detail(d)

    def get_user_summary(self, d):
        return self.base.get_user_summary(d)

    def get_user_cumulate(self, d):
        return self.base.get_user_cumulate(d)


# ---------------------------------------------------------------- P0-1：一轮内同一日期只查一次
def test_each_day_queried_exactly_once_per_run(account):
    run_sync(account, make_client(today=PUB_START + dt.timedelta(days=4)),
             start=PUB_START, end=PUB_START + dt.timedelta(days=4))
    c = CountingClient(make_client(today=dt.date(2026, 6, 22)))
    run = run_sync(account, c, start=dt.date(2026, 6, 20), end=dt.date(2026, 6, 22))
    assert run.status == "success"
    assert c.calls, "应有调用"
    dup = {d: c.calls.count(d) for d in set(c.calls)}
    assert all(n == 1 for n in dup.values()), f"存在重复查询：{ {d: n for d, n in dup.items() if n > 1} }"
    # 回补区（6/1..6/19）在计划里，但只出现一次
    assert dt.date(2026, 6, 10) in dup and dup[dt.date(2026, 6, 10)] == 1


# ---------------------------------------------------------------- P0-4：无文章日也落分片
def test_empty_days_get_shards_and_complete_after_grace(account):
    from mpan.db import SyncShard, session
    run_sync(account, make_client(today=HORIZON), start=PUB_START, end=HORIZON)
    s = session()
    try:
        shards = {sh.publish_date: sh for sh in s.query(SyncShard).all()}
        base = make_client(today=HORIZON)
        for i in range(30):
            d = PUB_START + dt.timedelta(days=i)
            assert d in shards, f"{d} 没有分片（空日必须落分片，否则每轮重查）"
            if not base.get_article_total_detail(d):
                assert shards[d].n_articles == 0
                # 宽限期（2 天，相对真实「昨日」）之外的空日判 complete
                assert shards[d].complete is True, d
    finally:
        s.close()


def test_empty_day_within_grace_stays_open(account):
    """最近 2 天内的空日保持 open（防官方索引延迟），下次同步重查。"""
    from mpan.db import SyncShard, session
    from mpan.ingest import yesterday
    y = yesterday()
    base = make_client(start=y - dt.timedelta(days=3), end=y, today=y)
    run_sync(account, base, start=y - dt.timedelta(days=3), end=y)
    s = session()
    try:
        empty = [d for d in (y - dt.timedelta(days=i) for i in range(4))
                 if not base.get_article_total_detail(d)]
        if not empty:
            pytest.skip("窗口内无空日（mock 随机）")
        for d in empty:
            sh = s.query(SyncShard).filter_by(account_id=account.id, publish_date=d).first()
            assert sh is not None and sh.n_articles == 0
            assert sh.complete is ((y - d).days >= 2), d
    finally:
        s.close()


def test_empty_day_not_requeried_once_complete(account):
    """已 complete 的空日不再进入计划（配额可预测：稳态调用 = 天数×3）。"""
    run_sync(account, make_client(today=HORIZON), start=PUB_START, end=HORIZON)
    c = CountingClient(make_client(today=HORIZON))
    run_sync(account, c, start=PUB_START, end=HORIZON)
    from mpan.db import SyncShard, session
    s = session()
    try:
        done_empty = {sh.publish_date for sh in s.query(SyncShard).all()
                      if sh.complete and (sh.n_articles or 0) == 0}
    finally:
        s.close()
    again = done_empty & set(c.calls)
    assert not again, f"已完成的空日又被查询：{sorted(again)}"


# ---------------------------------------------------------------- P0-3：网络类错误走退避
def test_network_error_is_retried(account):
    from mpan.wechat_client import APIError
    base = make_client(today=PUB_START + dt.timedelta(days=2))
    hits = {"n": 0}

    class Flaky:
        def get_article_total_detail(self, d):
            if d == PUB_START:
                hits["n"] += 1
                if hits["n"] == 1:
                    raise APIError("getarticletotaldetail 请求失败: ReadTimeout", errcode=-2)
            return base.get_article_total_detail(d)

        def get_user_summary(self, d):
            return base.get_user_summary(d)

        def get_user_cumulate(self, d):
            return base.get_user_cumulate(d)

    run = run_sync(account, Flaky(), start=PUB_START, end=PUB_START + dt.timedelta(days=2))
    assert run.status == "success"
    assert hits["n"] == 2, "errcode=-2 应退避后重试，而不是直接记失败日"


def test_non_transient_error_not_retried(account):
    from mpan.wechat_client import APIError
    base = make_client(today=PUB_START + dt.timedelta(days=1))
    hits = {"n": 0}

    class RangeErr:
        def get_article_total_detail(self, d):
            hits["n"] += 1
            raise APIError("61501", errcode=61501)

        def get_user_summary(self, d):
            return base.get_user_summary(d)

        def get_user_cumulate(self, d):
            return base.get_user_cumulate(d)

    run = run_sync(account, RangeErr(), start=PUB_START, end=PUB_START + dt.timedelta(days=1))
    assert run.status == "failed"
    assert hits["n"] == 2, "每个失败日只查一次（非瞬时错误不重试）"


# ---------------------------------------------------------------- P1-1：窗口走完但末日带延迟 → 仍 open
def test_delayed_last_snapshot_keeps_shard_open(account):
    base = make_client(today=HORIZON)

    class DelayedLast:
        """窗口走完时，把每篇最后一条快照标成 is_delay（官方未定稿）。"""

        def get_article_total_detail(self, d):
            rows = base.get_article_total_detail(d)
            for r in rows:
                if r.detail_list:
                    last = r.detail_list[-1]
                    if (last.stat_date - d).days >= 29:
                        r.detail_list[-1] = last.model_copy(update={"is_delay": True})
            return rows

        def get_user_summary(self, d):
            return base.get_user_summary(d)

        def get_user_cumulate(self, d):
            return base.get_user_cumulate(d)

    run_sync(account, DelayedLast(), start=PUB_START, end=PUB_START)  # 只看 6/1 发表日
    from mpan.db import SyncShard, session
    s = session()
    try:
        sh = s.query(SyncShard).filter_by(account_id=account.id, publish_date=PUB_START).first()
        assert sh is not None
        assert (sh.last_stat_date - PUB_START).days + 1 >= 30, "前置：窗口已走完"
        assert sh.complete is False, "最新快照带 is_delay 时不得判 complete（README：走完且无延迟）"
        assert sh.delayed is True
    finally:
        s.close()


# ---------------------------------------------------------------- P1-2：水位只看当前区间
@pytest.mark.parametrize("reverse", [False, True])
def test_same_day_all_articles_must_finish(account, reverse):
    from mpan.contracts import ArticleDetailItem, ArticleTotalRow
    from mpan.db import SyncShard, session

    client = make_client()
    rows = [ArticleTotalRow(ref_date=PUB_START, msgid=key, detail_list=[
        ArticleDetailItem(stat_date=HORIZON, is_delay=key == "a")]) for key in "ab"]
    client.get_article_total_detail = lambda d: rows[::-1] if reverse else rows

    def sync_and_check(delayed, complete, attempts):
        run_sync(account, client, start=PUB_START, end=PUB_START, run_bodies=False)
        with session() as s:
            sh = s.query(SyncShard).one()
            assert (sh.delayed, sh.complete, sh.attempts, sh.n_articles) == (
                delayed, complete, attempts, len(rows))

    sync_and_check(True, False, 1)
    rows[0].detail_list[0].is_delay = False
    rows.append(ArticleTotalRow(ref_date=PUB_START, msgid="c", detail_list=[]))
    sync_and_check(False, False, 2)
    rows[-1].detail_list.append(ArticleDetailItem(stat_date=HORIZON))
    sync_and_check(False, True, 3)


@pytest.mark.parametrize("initially_empty", [False, True])
def test_completed_stats_only_day_gets_missing_followers(account, initially_empty):
    from mpan.contracts import UserCumulateRow
    from mpan.db import DailyAccount, SyncShard, session

    later = PUB_START + dt.timedelta(days=40)
    base = make_client(end=later, today=later + dt.timedelta(days=29))
    client = CountingClient(base)
    fan_calls = []

    def summary(day):
        fan_calls.append(("summary", day))
        return [] if day == PUB_START else base.get_user_summary(day)

    def cumulate(day):
        fan_calls.append(("cumulate", day))
        if day == PUB_START:
            return [] if initially_empty else [UserCumulateRow(ref_date=day, cumulate_user=0)]
        return base.get_user_cumulate(day)

    client.get_user_summary = summary
    client.get_user_cumulate = cumulate
    run_sync(account, client, start=PUB_START, end=PUB_START, with_followers=False)
    assert not fan_calls
    with session() as s:
        assert s.query(SyncShard).one().complete
        assert not s.query(DailyAccount).count()
    client.calls.clear()
    run = run_sync(account, client, start=later, end=later)
    assert run.status == "success" and run.api_calls == 5
    assert client.calls == [later]
    assert fan_calls == [(method, day) for day in (PUB_START, later)
                         for method in ("summary", "cumulate")]
    if initially_empty:
        with session() as s:
            assert s.query(DailyAccount).filter_by(ref_date=PUB_START).one_or_none() is None
        initially_empty = False
        fan_calls.clear()
        retry = run_sync(account, client, start=later, end=later)
        assert retry.api_calls == 2 and client.calls == [later]
        assert fan_calls == [("summary", PUB_START), ("cumulate", PUB_START)]
    with session() as s:
        fan = s.query(DailyAccount).filter_by(ref_date=PUB_START).one()
        assert (fan.new_user, fan.cancel_user, fan.cumulate_user) == (0, 0, 0)
        assert s.query(SyncShard).filter_by(publish_date=PUB_START).one().attempts == 1
    assert run_sync(account, client, start=later, end=later).api_calls == 0


def test_follower_backfill_rotates_past_500_empty_days(account):
    from mpan.contracts import UserCumulateRow
    from mpan.db import DailyAccount, SyncShard, session
    from mpan.ingest import FOLLOWER_BACKFILL_DAYS
    from mpan.wechat_client import APIError

    days = [PUB_START - dt.timedelta(days=i) for i in reversed(range(502))]
    target, delayed = days[-2:]
    with session() as s:
        s.add_all(SyncShard(account_id=account.id, publish_date=d, complete=True) for d in days)
        s.add(DailyAccount(account_id=account.id, ref_date=delayed, cumulate_user=5,
                           is_delay=True, ingested_at=dt.datetime.now() - dt.timedelta(days=2)))
        s.commit()

    client = CountingClient(make_client())
    summaries, totals = [], []
    def summary(day):
        summaries.append(day)
        return []

    def cumulate(day):
        totals.append(day)
        if day in (target, delayed):
            return [UserCumulateRow(ref_date=day, cumulate_user=42)]
        if day == days[0] and totals.count(day) > 1:
            # v0.1.12 起 45009=配额耗尽会快速终止整轮，这里用仍是瞬时类的 45011（频控）
            # 触发重试，保持「瞬时错误不占轮转批次」的测试意图。
            raise APIError("rate limit", errcode=45011)
        return []

    client.get_user_summary = summary
    client.get_user_cumulate = cumulate
    for _ in range((len(days) + FOLLOWER_BACKFILL_DAYS - 1) // FOLLOWER_BACKFILL_DAYS):
        before = len(totals)
        run = run_sync(account, client, start=delayed, end=delayed, run_bodies=False)
        batch = totals[before:]
        assert len(set(batch)) == len(batch) == FOLLOWER_BACKFILL_DAYS
        assert run.api_calls == 2 * len(batch)
        assert summaries == totals and not client.calls
        if before + len(batch) <= len(days):
            assert batch == days[before:before + len(batch)]
    assert set(totals) == set(days)
    assert totals.count(days[0]) == 2  # 已绕回开头，瞬时错误不增加本轮请求数
    with session() as s:
        rows = s.query(DailyAccount).all()
        assert {(r.ref_date, r.cumulate_user, r.is_delay) for r in rows} == {
            (target, 42, False), (delayed, 42, False)}


def test_watermark_ignores_backfill_failure(account):
    from mpan.db import SyncState, session
    run_sync(account, make_client(today=dt.date(2026, 6, 5)), start=PUB_START, end=dt.date(2026, 6, 5))
    base = make_client(today=dt.date(2026, 6, 22))

    class FailBackfillDay:
        def get_article_total_detail(self, d):
            from mpan.wechat_client import APIError
            if d == dt.date(2026, 6, 10):
                raise APIError("61501", errcode=61501)
            return base.get_article_total_detail(d)

        def get_user_summary(self, d):
            return base.get_user_summary(d)

        def get_user_cumulate(self, d):
            return base.get_user_cumulate(d)

    run = run_sync(account, FailBackfillDay(), start=dt.date(2026, 6, 20), end=dt.date(2026, 6, 22))
    assert run.status == "partial"
    assert "回补失败" in run.message
    s = session()
    try:
        ss = s.query(SyncState).filter_by(account_id=account.id, kind="stats").first()
        assert ss.last_date == dt.date(2026, 6, 22), "回补区失败不应拖住当前区间水位"
    finally:
        s.close()


# ---------------------------------------------------------------- P1-3：运行记录真实
def test_run_records_planned_days_api_calls_and_attempts(account):
    from mpan.db import SyncRun, SyncShard, session
    c = CountingClient(make_client(today=PUB_START + dt.timedelta(days=3)))
    run = run_sync(account, c, start=PUB_START, end=PUB_START + dt.timedelta(days=3), run_bodies=False)
    s = session()
    try:
        r = s.get(SyncRun, run.id)
        assert r.days == 4
        assert r.api_calls == 4 * 3, "4 天 × （逐篇 + 粉丝增减 + 累计粉丝）"
        shards = s.query(SyncShard).filter_by(account_id=account.id).all()
        assert shards and all(sh.attempts == 1 for sh in shards), "attempts 按天计，不按文章数"
        base = make_client(today=PUB_START + dt.timedelta(days=3))
        multi = [d for d in (PUB_START + dt.timedelta(days=i) for i in range(4))
                 if len(base.get_article_total_detail(d)) >= 2]
        for d in multi:
            assert next(sh for sh in shards if sh.publish_date == d).attempts == 1
            assert next(sh for sh in shards if sh.publish_date == d).n_articles >= 2
    finally:
        s.close()


def test_cli_default_trigger_is_manual(account):
    """CLI 手动运行不应再记成 cron。"""
    from mpan.ingest import TRIGGERS, sync_account
    assert "manual" in TRIGGERS
    run = sync_account(account, make_client(today=PUB_START), start=PUB_START, end=PUB_START,
                       trigger="bogus", sleep_s=0, run_bodies=False)
    assert run.trigger == "manual"


def test_stale_running_records_are_closed(account):
    """上次异常中断遗留的 running（>2h）在下一次同步开始时被标为 failed。"""
    from mpan.db import SyncRun, session
    s = session()
    try:
        s.add(SyncRun(account_id=account.id, started_at=dt.datetime.now() - dt.timedelta(hours=3),
                      status="running", trigger="admin"))
        s.add(SyncRun(account_id=account.id, started_at=dt.datetime.now() - dt.timedelta(minutes=5),
                      status="running", trigger="admin"))  # 刚开始的（另一进程）不动
        s.commit()
    finally:
        s.close()
    run = run_sync(account, make_client(today=PUB_START), start=PUB_START, end=PUB_START, run_bodies=False)
    assert "关闭 1 条中断的运行记录" in run.message
    s = session()
    try:
        runs = s.query(SyncRun).filter_by(account_id=account.id).order_by(SyncRun.started_at).all()
        assert runs[0].status == "failed" and "异常中断" in runs[0].message
        assert runs[1].status == "running"
    finally:
        s.close()


# ---------------------------------------------------------------- P0-2：正文队列退避 + 死信
def _seed_articles(account, n=40, start=PUB_START):
    """手工造 n 篇文章（无正文、有 url），绕过同步，专测抓取队列。"""
    from mpan.db import Article, session
    s = session()
    try:
        for i in range(n):
            s.add(Article(account_id=account.id, msgid=f"q{i:04d}", title=f"t{i}",
                          publish_date=start + dt.timedelta(days=i), url=f"https://mp.weixin.qq.com/s/{i}"))
        s.commit()
    finally:
        s.close()


def test_dead_letters_do_not_starve_batch(account, monkeypatch):
    """最老 35 篇永久失败：第一轮后进死信，第二轮起后面 5 篇能排进批次。"""
    from mpan import article_fetcher
    from mpan.db import Article, session
    from mpan.ingest import run_body_pipeline
    _seed_articles(account, 40)
    ok_urls = {f"https://mp.weixin.qq.com/s/{i}" for i in range(35, 40)}

    def fake_fetch(url, delay=3):
        if url in ok_urls:
            return {"title": "t", "author": "", "body_text": "正文", "n_images": 0}
        raise article_fetcher.FetchError("HTTP 404（文章不存在）", permanent=True)

    monkeypatch.setattr(article_fetcher, "fetch_article", fake_fetch)
    s = session()
    try:
        # 新文章优先：第一轮批次是最新 30 篇（idx 39..10），其中 35..39 成功、10..34 死信
        r1 = run_body_pipeline(s, account, mock=False, limit=30)
        assert r1["fetched"] == 5 and r1["dead"] == 25
        # 第二轮：最老 10 篇进批次并死信——不会被已死的 25 篇挤掉（v0.5 时会永远排队）
        r2 = run_body_pipeline(s, account, mock=False, limit=30)
        assert r2["dead"] == 10
        ok = s.query(Article).filter_by(account_id=account.id, fetch_status="ok").count()
        assert ok == 5
        dead = s.query(Article).filter_by(account_id=account.id, fetch_dead=True).count()
        assert dead == 35
        # 第三轮：没有候选，不浪费任何抓取
        r3 = run_body_pipeline(s, account, mock=False, limit=30)
        assert r3["fetched"] == 0 and r3["failed"] == 0
    finally:
        s.close()


def test_transient_failure_backs_off_and_retries_when_due(account, monkeypatch):
    from mpan import article_fetcher
    from mpan.db import Article, session
    from mpan.ingest import run_body_pipeline
    _seed_articles(account, 1)
    state = {"fail": True}

    def fake_fetch(url, delay=3):
        if state["fail"]:
            raise article_fetcher.FetchError("页面要求验证（可能触发风控）")
        return {"title": "t", "author": "", "body_text": "正文", "n_images": 0}

    monkeypatch.setattr(article_fetcher, "fetch_article", fake_fetch)
    s = session()
    try:
        r1 = run_body_pipeline(s, account, mock=False, limit=5)
        assert r1["failed"] == 1 and r1["dead"] == 0
        a = s.query(Article).filter_by(account_id=account.id).first()
        assert a.fetch_dead is False and a.next_retry_at is not None
        assert a.next_retry_at > dt.datetime.now(), "临时失败应设未来重试时间"
        r2 = run_body_pipeline(s, account, mock=False, limit=5)  # 未到期：跳过
        assert r2["failed"] == 0 and a.fetch_attempts == 1
        a.next_retry_at = dt.datetime.now() - dt.timedelta(minutes=1)
        s.commit()
        state["fail"] = False
        r3 = run_body_pipeline(s, account, mock=False, limit=5)
        assert r3["fetched"] == 1
        s.refresh(a)
        assert a.fetch_status == "ok" and a.next_retry_at is None and a.fetch_dead is False
    finally:
        s.close()


def test_max_attempts_dead_and_reset(account, monkeypatch):
    from mpan import article_fetcher
    from mpan.db import Article, session
    from mpan.ingest import BODY_MAX_ATTEMPTS, reset_dead_letters, run_body_pipeline
    _seed_articles(account, 1)
    monkeypatch.setattr(article_fetcher, "fetch_article",
                        lambda url, delay=3: (_ for _ in ()).throw(RuntimeError("boom")))
    s = session()
    try:
        a = s.query(Article).filter_by(account_id=account.id).first()
        for _ in range(BODY_MAX_ATTEMPTS):
            a.next_retry_at = None
            s.commit()
            run_body_pipeline(s, account, mock=False, limit=5)
        s.refresh(a)
        assert a.fetch_attempts == BODY_MAX_ATTEMPTS and a.fetch_dead is True
        assert reset_dead_letters(s, account.id) == 1
        s.refresh(a)
        assert a.fetch_dead is False and a.fetch_attempts == 0 and a.next_retry_at is None
    finally:
        s.close()


def test_mock_missing_body_is_dead_after_one_attempt(account):
    """Mock 正文缺失是账本事实：一次即死信，不再每轮占名额。"""
    from mpan.db import Article, session
    run_sync(account, make_client(today=PUB_START + dt.timedelta(days=5)),
             start=PUB_START, end=PUB_START + dt.timedelta(days=5))
    s = session()
    try:
        failed = s.query(Article).filter_by(account_id=account.id, fetch_status="failed").all()
        if failed:
            assert all(a.fetch_dead for a in failed)
            assert all(a.fetch_attempts == 1 for a in failed)
    finally:
        s.close()
