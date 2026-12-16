"""数据接入 CLI / 同步流水线。

python -m mpan.ingest sync [--from 2026-01-01] [--to 2026-11-30]   同步（终点自动截断到昨日）
python -m mpan.ingest sync --full                                   从配置起点全量补
python -m mpan.ingest bodies [--limit 50] [--account NAME]         补抓正文（含到期重试，死信不进批次）
python -m mpan.ingest status                                       同步/分片/死信状态
python -m mpan.ingest admin-passwd                                 设置管理员密码（Argon2）

v0.5（对应审计 P0-1..P0-4、P1-9）：
- 同步终点统一截断到昨日（官方 end_date 最大为昨日）；失败日期不推进完成水位；
- 按「账号×发表日」维护 SyncShard 分片水位，自动计算缺口并回补，延迟分片进入重查；
- is_delay / ingested_at / 原始响应入库；正文抓取与分类作为统计后的独立阶段，失败单独记录；
- 按日事务提交、瞬时错误指数退避、文件锁互斥（管理员补跑与 worker 不会并发写库）。

v0.5.1（审计修复）：
- P0-1 回补日不再被重复查询（计划列表本身就是完整计划，一轮内同一日期只查一次）；
- P0-2 正文抓取改为带退避的队列：失败文章按 1h/6h/24h/3d/7d 退避，永久失败（无效链接/白名单外/
     404/已删除）或超过 8 次进死信（fetch_dead），死信不占批次；新文章优先；
- P0-3 网络异常 / 非 JSON / 5xx（errcode=-2）与 -1/45011 一样走指数退避（带抖动）；
  v0.1.12：45009 配额耗尽改为立即终止整轮（QuotaExhausted），剩余日期留给下轮；
- P0-4 无文章日也落分片（n_articles=0，宽限 2 天后 complete），不再每轮重查；
- P1-1 分片 complete = 窗口走完 **且** 最新快照无 is_delay（与 README 一致）；
- P1-2 完成水位只由当前区间 [start, end] 的失败决定，回补区失败单独记录；
- P1-3 SyncRun.days 记实际计划天数、新增 api_calls、分片 attempts 按天计；CLI 手动运行 trigger=manual。
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import random
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session

from . import article_fetcher
from . import llm as mpan_llm
from .config import _root, audit_log, fetch_delay, load_config, load_settings, save_settings, sync_start
from .constants import STAT_WINDOW_DAYS, USER_SOURCE
from .contracts import ArticleTotalRow, UserCumulateRow, UserSummaryRow
from .db import (
    Account,
    Article,
    ArticleStat,
    DailyAccount,
    FollowersDaily,
    SyncRun,
    SyncShard,
    SyncState,
    ensure_account,
    init_db,
    session,
)
from .nlp import classify_article
from .security import hash_password
from .wechat_client import APIError, make_client

# 瞬时错误（官方系统繁忙 / 本地网络类 -2 / 配额 / 频控）→ 指数退避重试
TRANSIENT_ERRCODES = {-1, -2, 45011}   # 45009 配额耗尽单独快速终止（v0.1.12），不进退避
RETRY_BACKOFF = (2, 4, 8)              # 秒；测试里 monkeypatch 为 (0, 0, 0)
BODY_BATCH_PER_RUN = 30                 # 单次同步最多处理的正文条数（限速保护）
BODY_MAX_ATTEMPTS = 8                   # 超过即进死信（fetch_dead），管理面板可重置
BODY_RETRY_BACKOFF_H = (1, 6, 24, 72, 168, 168, 168)  # 第 n 次失败后等待的小时数
PLAN_DAYS_CAP = 500                     # 单轮最多回补的天数（剩余缺口后续轮次继续）
FOLLOWER_BACKFILL_DAYS = 10             # 额外粉丝补查：每个日期最多两次接口调用
EMPTY_DAY_GRACE_DAYS = 2                # 无文章日：再宽限 N 天仍为空才判 complete（防索引延迟）
TRIGGERS = ("manual", "cron", "admin", "worker", "history")


class SyncLocked(RuntimeError):
    pass


def yesterday(today: Optional[dt.date] = None) -> dt.date:
    """官方统计接口的数据终点：昨天（今天的数据 8 点后才可用，且当日不完整）。"""
    return (today or dt.date.today()) - dt.timedelta(days=1)


def _lock_path() -> Path:
    """锁文件与库同目录（跟随 MPAN_ROOT / data 目录，不再用 import 时固定的 ROOT）。"""
    return _root() / "data" / "sync.lock"


@contextmanager
def sync_lock(timeout_s: int = 0):
    """跨进程互斥（P1-9）：管理员补跑与 worker/cron 共用一把文件锁。"""
    path = _lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise SyncLocked("已有同步任务在运行（data/sync.lock 被占用）") from e
        try:
            yield
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


# ---------------------------------------------------------------- 重试与查询
class QuotaExhausted(RuntimeError):
    """官方接口当日配额耗尽（errcode 45009）。

    配额耗尽在当日内不会恢复，重试只是空耗；由 sync 循环捕获后立即终止本轮，
    剩余日期的分片保持未完成，留给下一轮（数据不丢，水位不推进）。
    """


def _query_day(client, d: dt.date, with_followers: bool, sleep_s: float,
               api: Dict[str, int], with_articles: bool = True
               ) -> Tuple[List[ArticleTotalRow], List[UserSummaryRow], List[UserCumulateRow]]:
    """带指数退避的单日查询；非瞬时错误直接抛出，由调用方记为失败日。

    v0.5.1：网络类错误（errcode=-2）也进入退避；退避时长乘以 1~2 的随机抖动，
    避免多账号/多部署齐步重试；api 计数器记录真实接口调用次数（配额可观测）。
    v0.1.12：errcode 45009（配额耗尽）立即抛 QuotaExhausted——当日配额不会恢复，
    退避重试与逐日继续只会把剩余请求全部打水漂。
    """
    last_exc: Optional[Exception] = None
    # 纯粉丝补查失败留到下次轮转，避免瞬时错误耗尽其他日期的接口配额。
    backoff = RETRY_BACKOFF if with_articles else ()
    for attempt in range(len(backoff) + 1):
        try:
            day_rows = []
            if with_articles:
                api["n"] += 1
                day_rows = client.get_article_total_detail(d)
            sum_rows: List[UserSummaryRow] = []
            cum_rows: List[UserCumulateRow] = []
            if with_followers:
                api["n"] += 1
                sum_rows = list(client.get_user_summary(d))
                api["n"] += 1
                cum_rows = list(client.get_user_cumulate(d))
            if sleep_s:
                time.sleep(sleep_s)
            return day_rows, sum_rows, cum_rows
        except APIError as e:
            if e.errcode == 45009:
                raise QuotaExhausted(
                    f"{d} 接口配额耗尽（errcode 45009）：本轮终止") from e
            if e.errcode not in TRANSIENT_ERRCODES:
                raise
            last_exc = e
        except OSError as e:  # 自定义/测试客户端直接抛出的网络类异常
            last_exc = e
        if attempt < len(backoff):
            base = backoff[attempt]
            if base:
                time.sleep(base * (1 + random.random()))
    raise last_exc if last_exc else APIError("未知同步错误")  # pragma: no cover


# ---------------------------------------------------------------- 入库
def _upsert_article(s: Session, account_id: int, row: ArticleTotalRow) -> Article:
    art = s.query(Article).filter_by(account_id=account_id, msgid=row.msgid).first()
    if art is None:
        art = Article(account_id=account_id, msgid=row.msgid, publish_date=row.ref_date)
        s.add(art)
    if row.title:
        art.title = row.title
    if row.content_url:
        art.url = row.content_url
    art.publish_date = row.ref_date
    if row.author:
        art.author = row.author
    if row.digest:
        art.digest = row.digest
    return art


def _ingest_stat(s: Session, art: Article, detail, now: dt.datetime) -> None:
    sd = detail.stat_date
    st = s.query(ArticleStat).filter_by(article_id=art.id, stat_date=sd).first()
    if st is None:
        st = ArticleStat(article_id=art.id, stat_date=sd)
        s.add(st)
    st.read_user = int(detail.read_user)
    st.share_user = int(detail.share_user)
    st.like_user = int(detail.like_user)
    st.zaikan_user = int(detail.zaikan_user)
    st.comment_count = int(detail.comment_count)
    st.collection_user = int(detail.collection_user)
    st.read_subscribe_user = int(detail.read_subscribe_user)
    st.read_delivery_rate = float(detail.read_delivery_rate)
    st.read_finish_rate = float(detail.read_finish_rate)
    st.read_avg_activetime = float(detail.read_avg_activetime)
    st.sources_json = json.dumps({x.scene_desc: int(x.user_count)
                                  for x in detail.read_user_source
                                  if x.scene_desc and x.scene_desc != "全部"},
                                 ensure_ascii=False)
    st.is_delay = bool(detail.is_delay)          # P0-4：延迟标志入库
    st.ingested_at = now
    st.raw_json = detail.model_dump_json()       # P0-4：原始响应留档


def _ingest_shard(s: Session, account_id: int, d: dt.date, hard_end: dt.date,
                  now: dt.datetime) -> SyncShard:
    """按已入库的全部文章归并，部分响应或无快照的文章不能提前关闭分片。"""
    shard = s.query(SyncShard).filter_by(account_id=account_id, publish_date=d).first()
    if shard is None:
        shard = SyncShard(account_id=account_id, publish_date=d)
        s.add(shard)
    articles = (s.query(func.max(ArticleStat.stat_date),
                        func.max(case((ArticleStat.is_delay.is_(True), 1), else_=0)))
                .select_from(Article).outerjoin(ArticleStat, ArticleStat.article_id == Article.id)
                .filter(Article.account_id == account_id, Article.publish_date == d)
                .group_by(Article.id).all())
    shard.n_articles = len(articles)
    shard.last_stat_date = max((last for last, _ in articles if last), default=None)
    shard.delayed = any(delay for _, delay in articles)
    last_needed = d + dt.timedelta(days=STAT_WINDOW_DAYS - 1)
    shard.complete = (not shard.delayed and all(last and last >= last_needed for last, _ in articles)
                      if articles else (hard_end - d).days >= EMPTY_DAY_GRACE_DAYS)
    shard.attempts = (shard.attempts or 0) + 1
    shard.last_error = ""
    shard.updated_at = now
    return shard


def _mark_day_failed(s: Session, account_id: int, d: dt.date, msg: str) -> None:
    """失败日：已有分片记错误并计一次尝试（未推进 complete）。"""
    shard = s.query(SyncShard).filter_by(account_id=account_id, publish_date=d).first()
    if shard is not None:
        shard.attempts += 1
        shard.last_error = msg[:300]
        s.commit()


def _ingest_followers(s: Session, account_id: int, d: dt.date,
                      sum_rows: List[UserSummaryRow], cum_rows: List[UserCumulateRow],
                      now: dt.datetime) -> None:
    new = cancel = 0
    for row in sum_rows:
        label = USER_SOURCE.get(int(row.user_source), str(row.user_source))
        fr = s.query(FollowersDaily).filter_by(account_id=account_id, ref_date=d,
                                               source=label).first()
        if fr is None:
            fr = FollowersDaily(account_id=account_id, ref_date=d, source=label)
            s.add(fr)
        fr.new_user = int(row.new_user)
        fr.cancel_user = int(row.cancel_user)
        new += fr.new_user
        cancel += fr.cancel_user
    for row in cum_rows:
        if int(row.user_source) != 0:
            continue
        da = s.query(DailyAccount).filter_by(account_id=account_id, ref_date=d).first()
        if da is None:
            da = DailyAccount(account_id=account_id, ref_date=d)
            s.add(da)
        da.new_user, da.cancel_user = new, cancel
        da.cumulate_user = int(row.cumulate_user)
        da.is_delay = bool(row.is_delay)          # P0-4
        da.ingested_at = now
        da.raw_json = row.model_dump_json()


# ---------------------------------------------------------------- 正文/分类阶段（P0-2）
def _existing_categories(s: Session) -> List[str]:
    """库里已使用的全部类别（去重排序），作为 LLM 分类的候选集。"""
    rows = s.query(Article.category).filter(Article.category != "").distinct().all()
    return sorted({r[0] for r in rows})


def _classify_articles_rule(articles: List[Article], stats: Dict) -> None:
    """规则分类器降级路径（LLM 未启用 / 调用失败 / 单篇输出无效时）。"""
    for art in articles:
        cat, _conf = classify_article(art.title, art.digest or art.body_text[:200])
        art.category, art.cat_source = cat, "rule"
        stats["classified"] += 1


def _classify_articles_llm(s: Session, acc: Account, articles: List[Article],
                           conf_llm: Dict, stats: Dict, max_batches: int = 10) -> None:
    """LLM 批量分类（v0.5.5）：20 篇一次请求，允许 LLM 新建类别；失败降级规则分类器。

    - cat_source='llm'（可追溯）；LLM 漏掉/输出无效的单篇降级为 rule；
    - 新类别须 2-12 字且非空，入审计日志（audit.log 的 llm-new-category）；
    - max_batches 限制单次流水线的 LLM 请求次数（防止历史批量失控）。
    """
    mpan_llm.configure(conf_llm or {"enabled": False})
    existing = _existing_categories(s)
    stats.setdefault("classified_llm", 0)
    batches = [articles[i:i + 20] for i in range(0, len(articles), 20)][:max_batches]
    overflow = articles[20 * max_batches:]
    if overflow:
        _classify_articles_rule(overflow, stats)  # 超出批数上限的走规则，不丢
    for chunk in batches:
        res = mpan_llm.classify_articles(
            [{"id": a.msgid, "title": a.title, "digest": a.digest,
              "excerpt": a.body_text[:300]} for a in chunk],
            existing_categories=existing)
        fallback: List[Article] = []
        for art in chunk:
            cat = (res or {}).get(art.msgid, "").strip()
            if res and 2 <= len(cat) <= 12:
                if cat not in existing:
                    audit_log("llm-new-category", f"{art.msgid} → {cat}")
                    existing.append(cat)
                art.category, art.cat_source = cat, "llm"
                stats["classified_llm"] += 1
            else:
                fallback.append(art)
        if res is None:
            fallback = chunk  # LLM 未启用/整体失败：整批降级规则
        if fallback:
            _classify_articles_rule(fallback, stats)


def llm_reclassify_scope(s: Session, acc: Account, conf_llm: Dict,
                         batch: int = 20, max_batches: int = 25) -> Dict:
    """管理面板「LLM 分类复核」：把非 LLM 来源（规则/空）且有正文的全部文章交 LLM 重分。"""
    stats: Dict = {"llm": 0, "classified": 0, "total": 0}
    articles = (s.query(Article)
                .filter(Article.account_id == acc.id,
                        Article.body_text != "",
                        Article.cat_source != "llm")
                .order_by(Article.publish_date.desc())
                .all())
    stats["total"] = len(articles)
    if articles:
        _classify_articles_llm(s, acc, articles, conf_llm, stats, max_batches=max_batches)
    s.commit()
    return stats


def _body_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()


def _body_retry_delay(attempts: int) -> dt.timedelta:
    idx = min(max(attempts, 1), len(BODY_RETRY_BACKOFF_H)) - 1
    return dt.timedelta(hours=BODY_RETRY_BACKOFF_H[idx])


def _mark_body_failure(art: Article, err: str, permanent: bool, now: dt.datetime,
                       stats: Dict[str, int]) -> None:
    art.fetch_status = "failed"
    art.fetch_error = err[:300]
    stats["failed"] += 1
    if permanent or art.fetch_attempts >= BODY_MAX_ATTEMPTS:
        art.fetch_dead = True
        art.next_retry_at = None
        stats["dead"] += 1
    else:
        art.next_retry_at = now + _body_retry_delay(art.fetch_attempts)


def pending_body_query(s: Session, account_id: int, now: dt.datetime):
    """正文候选集（P0-2）：未成功、非死信、退避到期；从未尝试的优先，其次新文章优先。"""
    return (s.query(Article)
            .filter(Article.account_id == account_id,
                    Article.fetch_status != "ok",
                    Article.fetch_dead == False,  # noqa: E712
                    or_(Article.next_retry_at == None,  # noqa: E711
                        Article.next_retry_at <= now))
            .order_by(case((Article.fetch_attempts == 0, 0), else_=1),
                      Article.publish_date.desc()))


def run_body_pipeline(s: Session, acc: Account, mock: bool, limit: int) -> dict:
    """统计入库后的独立阶段：补正文 → 规则分类。失败只记在文章上，不影响统计。

    v0.5.1：失败文章按退避表延后重试，永久失败/超次进死信（fetch_dead），都不再占用后续批次。
    """
    conf = load_config()
    delay = fetch_delay(conf)
    now = dt.datetime.now()
    stats = {"fetched": 0, "failed": 0, "dead": 0, "classified": 0}
    for art in pending_body_query(s, acc.id, now).limit(limit).all():
        if mock:
            art.fetch_attempts += 1
            if art.body_text:
                art.fetch_status, art.body_hash = "ok", _body_hash(art.body_text)
                art.body_fetched_at = now
                art.fetch_error, art.next_retry_at, art.fetch_dead = "", None, False
                stats["fetched"] += 1
            else:
                # Mock 正文缺失是账本事实，不会变：直接死信，避免每轮占名额
                _mark_body_failure(art, "mock: 正文缺失（模拟失败路径）", permanent=True,
                                   now=now, stats=stats)
            continue
        art.fetch_attempts += 1
        try:
            data = article_fetcher.fetch_article(art.url, delay=delay)
            art.body_text = data["body_text"]
            art.n_images = data["n_images"]
            art.body_fetched_at = now
            art.body_hash = _body_hash(art.body_text)
            art.fetch_status = "ok"
            art.fetch_error, art.next_retry_at, art.fetch_dead = "", None, False
            stats["fetched"] += 1
        except article_fetcher.FetchError as e:
            _mark_body_failure(art, str(e), permanent=e.permanent, now=now, stats=stats)
        except Exception as e:  # 解析异常等：按临时失败退避
            _mark_body_failure(art, f"{type(e).__name__}: {e}", permanent=False, now=now, stats=stats)
    # 分类（v0.5.5）：优先 LLM 批量分类（允许新建类别），未启用/失败降级规则分类器；
    # 分类来源记 cat_source（llm/rule）可追溯。
    uncategorized = (s.query(Article)
                     .filter(Article.account_id == acc.id,
                             Article.body_text != "", Article.category == "")
                     .order_by(Article.publish_date.desc())
                     .all())
    if uncategorized:
        conf_llm = conf.get("llm", {}) or {}
        if conf_llm.get("enabled") and conf_llm.get("api_key"):
            _classify_articles_llm(s, acc, uncategorized, conf_llm, stats,
                                   max_batches=max(1, limit // 20 + 1))
        else:
            _classify_articles_rule(uncategorized, stats)
    s.commit()
    return stats


def reset_dead_letters(s: Session, account_id: int) -> int:
    """管理面板：把死信重新排队（attempts 清零、清死信标记）。返回重置篇数。"""
    n = (s.query(Article)
         .filter(Article.account_id == account_id, Article.fetch_dead == True)  # noqa: E712
         .update({"fetch_dead": False, "next_retry_at": None, "fetch_attempts": 0},
                 synchronize_session=False))
    s.commit()
    return int(n or 0)


# ---------------------------------------------------------------- 主流程
def _plan_follower_backfill(s: Session, account_id: int, end: dt.date,
                            article_days: set[dt.date]) -> List[dt.date]:
    """缺失和延迟共用轮转额度。游标记录已分配的批次，不是完成水位。"""
    has_fans = (s.query(DailyAccount.id)
                .filter(DailyAccount.account_id == account_id,
                        DailyAccount.ref_date == SyncShard.publish_date).exists())
    missing = (s.query(SyncShard.publish_date.label("day"))
               .filter(SyncShard.account_id == account_id, SyncShard.complete.is_(True), ~has_fans))
    delayed = (s.query(DailyAccount.ref_date.label("day"))
               .filter(DailyAccount.account_id == account_id, DailyAccount.is_delay.is_(True),
                       DailyAccount.ingested_at < dt.datetime.combine(dt.date.today(), dt.time.min)))
    candidates = missing.union(delayed).subquery()
    day = candidates.c.day
    query = s.query(day).filter(day <= end, day.notin_(article_days))
    cursor = s.query(SyncState).filter_by(account_id=account_id, kind="fan_backfill_cursor").one_or_none()
    if cursor is not None:
        query = query.order_by(case((day > cursor.last_date, 0), else_=1))
    batch = [d for d, in query.order_by(day).limit(FOLLOWER_BACKFILL_DAYS)]
    if batch:
        if cursor is None:
            cursor = SyncState(account_id=account_id, kind="fan_backfill_cursor")
            s.add(cursor)
        cursor.last_date = batch[-1]
    return batch


def sync_account(acc: Account, client, start: Optional[dt.date] = None,
                 end: Optional[dt.date] = None, trigger: str = "cron",
                 with_followers: bool = True, run_bodies: Optional[bool] = None,
                 sleep_s: float = 0.4) -> SyncRun:
    """同步一个账号：统计 → 分片水位 → 正文/分类。

    end 会被截断到昨天；失败日期不推进水位；分片缺失/未完成的发表日自动回补。
    """
    from .config import sync_start as _sync_start
    conf = load_config()
    hard_end = yesterday()
    if end is None:
        end = hard_end
    clamped = end > hard_end
    end = min(end, hard_end)
    if start is None:
        start = max(_sync_start(conf), end - dt.timedelta(days=30))
    if start > end:
        start = end
    mock = bool(getattr(acc, "mock", True))
    if run_bodies is None:
        run_bodies = True
    if trigger not in TRIGGERS:
        trigger = "manual"

    init_db()
    s = session()
    # v0.5.1：把上次异常中断（进程退出 / 页面断连）遗留的 running 记录关掉，状态页不再显示假「进行中」
    stale = (s.query(SyncRun).filter(SyncRun.account_id == acc.id, SyncRun.status == "running",
                                      SyncRun.finished_at == None,  # noqa: E711
                                      SyncRun.started_at < dt.datetime.now() - dt.timedelta(hours=2))
             .all())
    for r in stale:
        r.status, r.finished_at = "failed", r.started_at
        r.message = (r.message or "") + "；异常中断（未在 2 小时内结束），由后续同步标记"
    run = SyncRun(account_id=acc.id, started_at=dt.datetime.now(), status="running",
                  trigger=trigger, days=(end - start).days + 1)
    s.add(run)
    s.commit()
    run_id = run.id
    msgs: List[str] = [f"关闭 {len(stale)} 条中断的运行记录"] if stale else []
    if clamped:
        msgs.append(f"终点已从请求值截断到昨日 {end}")
    try:
        # 计划：缺口自动计算（P0-3）——从未同步过的日期 + 未完成分片的日期；
        # 起点向前扩展到最早的未完成分片，断更后的真空缺一并补上；单轮上限 500 天。
        # v0.5.1（P0-1）：plan_days 即完整计划，同一日期只出现一次。
        oldest_open = (s.query(func.min(SyncShard.publish_date))
                       .filter(SyncShard.account_id == acc.id,
                               SyncShard.complete == False)  # noqa: E712
                       .scalar())
        plan_start = min(start, oldest_open) if oldest_open else start
        if (end - plan_start).days > PLAN_DAYS_CAP:
            plan_start = end - dt.timedelta(days=PLAN_DAYS_CAP)
        plan_days: List[dt.date] = []
        d = plan_start
        while d <= end:
            shard = s.query(SyncShard).filter_by(account_id=acc.id, publish_date=d).first()
            if shard is None or not shard.complete:
                plan_days.append(d)
            d += dt.timedelta(days=1)
        article_days = set(plan_days)
        if with_followers:
            plan_days = sorted(plan_days + _plan_follower_backfill(s, acc.id, end, article_days))
        backfill_days = [x for x in plan_days if x < start]
        run = s.get(SyncRun, run_id)
        run.days = len(plan_days)                      # P1-3：记实际计划天数
        s.commit()

        done_articles = 0
        failed_days: List[Tuple[dt.date, str]] = []
        delayed_days: List[dt.date] = []
        quota_exhausted: Optional[Tuple[dt.date, int]] = None
        now = dt.datetime.now()
        api: Dict[str, int] = {"n": 0}

        for d in plan_days:
            try:
                day_rows, sum_rows, cum_rows = _query_day(client, d, with_followers, sleep_s, api,
                                                          with_articles=d in article_days)
            except QuotaExhausted as e:
                # v0.1.12：配额耗尽立即终止整轮——剩余天数不消耗任何调用，
                # 分片保持未完成，水位不推进，下轮自动接着补。
                failed_days.append((d, str(e)))
                if d in article_days:
                    _mark_day_failed(s, acc.id, d, str(e))
                remaining = len(plan_days) - plan_days.index(d) - 1
                quota_exhausted = (d, remaining)
                break
            except APIError as e:
                failed_days.append((d, f"errcode={e.errcode} {str(e)[:120]}"))
                if d in article_days:
                    _mark_day_failed(s, acc.id, d, str(e))
                continue
            except Exception as e:  # 网络等异常同样不推进水位
                failed_days.append((d, str(e)[:160]))
                if d in article_days:
                    _mark_day_failed(s, acc.id, d, str(e))
                continue
            with s.begin_nested():
                for row in day_rows:
                    art = _upsert_article(s, acc.id, row)
                    if row.body_text and not art.body_text:
                        art.body_text = row.body_text
                    # Mock 契约行自带分类：仅首次入库时写入，不覆盖已有分类（重同步幂等）
                    if row.category and not art.category:
                        art.category, art.cat_source = row.category, "mock"
                    s.flush()
                    for detail in row.detail_list:
                        _ingest_stat(s, art, detail, now)
                    done_articles += 1
                if d in article_days:
                    for pub_date in {d} | {row.ref_date for row in day_rows}:
                        if _ingest_shard(s, acc.id, pub_date, hard_end, now).delayed:
                            delayed_days.append(pub_date)
                if with_followers:
                    _ingest_followers(s, acc.id, d, sum_rows, cum_rows, now)
            s.commit()  # P1-9：按日事务，断点可续

        # 正文与分类阶段（失败不回滚统计）
        body_stats = {"fetched": 0, "failed": 0, "dead": 0, "classified": 0}
        if run_bodies:
            body_stats = run_body_pipeline(s, acc, mock, BODY_BATCH_PER_RUN)

        # 水位（P0-1 + P1-2）：只看当前区间 [start, end] 内的失败——任何失败日期之前的
        # 连续区间才算完成；回补区的失败单独记录，不影响当前水位。
        cur_fail = [d for d, _ in failed_days if start <= d <= end]
        if cur_fail:
            watermark = min(end, min(cur_fail) - dt.timedelta(days=1))
        else:
            watermark = end
        ss = s.query(SyncState).filter_by(account_id=acc.id, kind="stats").first()
        if ss is None:
            ss = SyncState(account_id=acc.id, kind="stats")
            s.add(ss)
        if ss.last_date is None or watermark > ss.last_date:
            ss.last_date = watermark

        run = s.get(SyncRun, run_id)
        run.finished_at = dt.datetime.now()
        run.articles = done_articles
        run.api_calls = api["n"]
        if quota_exhausted:
            run.status = "failed"
        elif failed_days and done_articles == 0:
            run.status = "failed"
        elif failed_days:
            run.status = "partial"
        else:
            run.status = "success"
        if quota_exhausted:
            qd, remaining = quota_exhausted
            msgs.insert(0, f"接口配额耗尽（errcode 45009）：本轮在 {qd} 终止，"
                           f"剩余 {remaining} 天未执行（分片未完成，下轮自动补）")
        if cur_fail:
            det = "；".join(f"{d}:{m}" for d, m in [(d, m) for d, m in failed_days if d in cur_fail][:6])
            msgs.append(f"失败 {len(cur_fail)} 天（未推进水位，超过 6 天略）：{det}")
        back_fail = [(d, m) for d, m in failed_days if d < start]
        if back_fail:
            msgs.append(f"回补失败 {len(back_fail)} 天（不影响当前水位，下轮继续）")
        if delayed_days:
            msgs.append(f"{len(delayed_days)} 天含延迟数据（is_delay，待重查修订）")
        if backfill_days:
            msgs.append(f"回补历史分片 {len(backfill_days)} 天")
        msgs.append(f"计划 {len(plan_days)} 天 / 接口调用 {api['n']} 次")
        msgs.append(f"正文 ok={body_stats['fetched']} 失败={body_stats['failed']}"
                    f"（其中死信 +{body_stats['dead']}）分类={body_stats['classified']}")
        msgs.append(f"水位推进至 {watermark}")
        run.message = f"{start} ~ {end}；" + "；".join(msgs)
        s.commit()
        print(f"[{acc.name}] 同步完成（{run.status}）：{start} ~ {end}（{done_articles} 篇次，"
              f"{len(plan_days)} 天，{api['n']} 次调用）")
        return run
    except Exception as e:
        s.rollback()
        run = s.get(SyncRun, run_id)
        if run is not None:
            run.status = "failed"
            run.finished_at = dt.datetime.now()
            run.message = str(e)[:500]
            s.commit()
        raise
    finally:
        s.close()


def fetch_bodies(account_name: Optional[str] = None, limit: int = 50) -> None:
    init_db()
    s = session()
    try:
        accs = s.query(Account).all()
        if account_name:
            accs = [a for a in accs if a.name == account_name]
        for acc in accs:
            stats = run_body_pipeline(s, acc, acc.mock, limit)
            print(f"[{acc.name}] 正文 ok={stats['fetched']} 失败={stats['failed']}"
                  f"（死信 +{stats['dead']}）分类={stats['classified']}")
    finally:
        s.close()


def show_status() -> None:
    init_db()
    s = session()
    try:
        for acc in s.query(Account).all():
            n_art = s.query(Article).filter_by(account_id=acc.id).count()
            n_body = s.query(Article).filter_by(account_id=acc.id) \
                      .filter(Article.body_text != "").count()
            n_cat = s.query(Article).filter_by(account_id=acc.id) \
                     .filter(Article.category != "").count()
            n_failed_body = s.query(Article).filter_by(account_id=acc.id) \
                             .filter(Article.fetch_status == "failed").count()
            n_dead = s.query(Article).filter_by(account_id=acc.id) \
                      .filter(Article.fetch_dead == True).count()  # noqa: E712
            ss = s.query(SyncState).filter_by(account_id=acc.id, kind="stats").first()
            shards = s.query(SyncShard).filter_by(account_id=acc.id).all()
            open_shards = [sh for sh in shards if not sh.complete]
            delayed = [sh for sh in open_shards if sh.delayed]
            empty = [sh for sh in shards if sh.last_stat_date is None]  # 空日：从未有快照
            last_run = (s.query(SyncRun).filter_by(account_id=acc.id)
                        .order_by(SyncRun.started_at.desc()).first())
            print(f"[{acc.name}] mock={acc.mock} 文章={n_art} 有正文={n_body}"
                  f"（失败 {n_failed_body} / 死信 {n_dead}）已分类={n_cat}")
            print(f"  数据截至={ss.last_date if ss else '未同步'}；分片：总 {len(shards)}"
                  f"（空日 {len(empty)}）/ 未完成 {len(open_shards)} / 含延迟 {len(delayed)}")
            if last_run:
                print(f"  最近同步：{last_run.started_at:%Y-%m-%d %H:%M} {last_run.status}"
                      f"  {last_run.message[:160]}")
    finally:
        s.close()


def set_admin_password(pw: str) -> None:
    """独立的管理员凭据（P1-11）：Argon2 哈希入 settings.json。"""
    s = load_settings()
    s.setdefault("admin", {})["password_hash"] = hash_password(pw)
    save_settings(s)
    audit_log("admin-passwd", "管理员密码已更新")


def main() -> None:
    ap = argparse.ArgumentParser(description="微信公众号数据同步")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_sync = sub.add_parser("sync")
    p_sync.add_argument("--from", dest="start", default=None,
                        help="起始日期；缺省为最近 31 天（--full 从配置起点补）")
    p_sync.add_argument("--to", dest="end", default=None,
                        help=f"结束日期；缺省且最大为昨日 {yesterday().isoformat()}")
    p_sync.add_argument("--full", action="store_true", help="从管理员配置的数据起点开始全量补")
    p_sync.add_argument("--stats-only", action="store_true", help="只拉阅读统计，不拉粉丝数据")
    p_sync.add_argument("--force-real", action="store_true", help="忽略 mock 配置，用真实接口")
    p_sync.add_argument("--no-bodies", action="store_true", help="跳过正文抓取与分类阶段")
    p_sync.add_argument("--account", default=None, help="只同步指定名称的账号")
    p_sync.add_argument("--trigger", default="manual", choices=TRIGGERS,
                        help="运行记录里的触发来源（手动 CLI 默认 manual）")
    p_body = sub.add_parser("bodies")
    p_body.add_argument("--limit", type=int, default=50)
    p_body.add_argument("--account", default=None)
    sub.add_parser("status")
    sub.add_parser("admin-passwd")
    args = ap.parse_args()

    conf = load_config()
    if args.cmd == "sync":
        end = dt.date.fromisoformat(args.end) if args.end else yesterday()
        if args.full:
            start = sync_start(conf)
        elif args.start:
            start = dt.date.fromisoformat(args.start)
        else:
            start = max(sync_start(conf), yesterday() - dt.timedelta(days=30))
        accounts = [c for c in conf["accounts"] if not args.account or c["name"] == args.account]
        for cfg in accounts:
            mock = bool(cfg.get("mock", True)) and not args.force_real
            acc = ensure_account(cfg["name"], cfg.get("appid", ""), mock)
            client = make_client(cfg["name"], cfg.get("appid", ""), cfg.get("secret", ""),
                                 mock, start=start, end=end)
            try:
                with sync_lock():
                    sync_account(acc, client, start, end, trigger=args.trigger,
                                 with_followers=not args.stats_only,
                                 run_bodies=not args.no_bodies)
            except APIError as e:
                print(f"[{cfg['name']}] 同步失败：{e}")
                if e.errcode == 40164:
                    print("→ 出口 IP 不在公众号后台白名单：让管理员在 基本配置-IP白名单 加入报错里的 invalid ip 地址")
                sys.exit(2)
            except SyncLocked as e:
                print(f"[{cfg['name']}] 跳过：{e}")
    elif args.cmd == "bodies":
        with sync_lock():
            fetch_bodies(args.account, args.limit)
    elif args.cmd == "admin-passwd":
        import getpass
        pw1 = getpass.getpass("设置管理员密码（至少 8 位）：")
        pw2 = getpass.getpass("再输入一次：")
        if len(pw1) < 8 or pw1 != pw2:
            print("两次输入不一致或不足 8 位，未保存")
            sys.exit(2)
        set_admin_password(pw1)
        print("已保存（data/settings.json，Argon2 哈希）")
    else:
        show_status()


if __name__ == "__main__":
    main()
