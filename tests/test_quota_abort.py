"""errcode 45009（官方接口配额耗尽）快速终止整轮同步（v0.1.12）。

旧行为：45009 在 TRANSIENT_ERRCODES 里，单日退避重试 3 次、然后按失败日
continue 逐日烧完剩余全部计划天——配额已耗尽还把请求全部打满。
新行为：立即终止本轮，剩余日期的分片保持未完成，留给下轮；run 明确告警。
"""
import datetime as dt

from conftest import run_sync

from mpan.ingest import APIError
from mpan.wechat_client import MockClient

QUOTA_DAY = dt.date(2026, 6, 10)


class QuotaClient:
    """6 月 10 日起所有接口都报 45009（配额耗尽）。"""

    def __init__(self):
        self.base = MockClient(start=dt.date(2026, 6, 1), end=dt.date(2026, 6, 30))
        self.detail_calls = []

    def get_article_total_detail(self, d):
        self.detail_calls.append(d)
        if d >= QUOTA_DAY:
            raise APIError("getarticletotaldetail 失败: errcode 45009", errcode=45009)
        return self.base.get_article_total_detail(d)

    def get_user_summary(self, d):
        if d >= QUOTA_DAY:
            raise APIError("getusersummary 失败: errcode 45009", errcode=45009)
        return self.base.get_user_summary(d)

    def get_user_cumulate(self, d):
        if d >= QUOTA_DAY:
            raise APIError("getusercumulate 失败: errcode 45009", errcode=45009)
        return self.base.get_user_cumulate(d)


def test_quota_45009_aborts_round_quickly(account):
    client = QuotaClient()
    run = run_sync(account, client, start=dt.date(2026, 6, 1),
                   end=dt.date(2026, 6, 30), run_bodies=False)
    # 只重试到认出 45009 就终止：耗尽当天不再走 3 次退避（mock 退避为 0 也只应 1 次）
    exhausted_calls = [d for d in client.detail_calls if d >= QUOTA_DAY]
    assert exhausted_calls == [QUOTA_DAY]
    assert client.detail_calls[-1] == QUOTA_DAY          # 之后的天不再调用
    assert run.status == "failed"
    assert "45009" in run.message
    assert "配额" in run.message
    # 9 个成功日各 3 次调用（detail+summary+cumulate）+ 耗尽日 1 次 detail
    assert run.api_calls == 3 * 9 + 1


def test_quota_45009_leaves_remaining_days_for_next_round(account):
    client = QuotaClient()
    run_sync(account, client, start=dt.date(2026, 6, 1),
             end=dt.date(2026, 6, 30), run_bodies=False)
    from mpan.db import SyncShard, session
    with session() as s:
        later = s.query(SyncShard).filter(SyncShard.publish_date > QUOTA_DAY,
                                          SyncShard.account_id == account.id).all()
        assert later == [], "耗尽日之后不应有任何分片行（下轮才会规划它们）"
        shards = s.query(SyncShard).filter_by(account_id=account.id).all()
        assert {sh.publish_date for sh in shards} <= {dt.date(2026, 6, d) for d in range(1, 11)}
        # 耗尽当天（含）之后没有任何完成分片；此前成功日正常完成
        assert all(not sh.complete for sh in shards if sh.publish_date >= QUOTA_DAY)
        assert any(sh.complete for sh in shards if sh.publish_date < QUOTA_DAY)
    # 下轮配额恢复（真客户端）能接着把缺口补上
    run2 = run_sync(account, client.base, start=dt.date(2026, 6, 1),
                    end=dt.date(2026, 6, 30), run_bodies=False)
    assert run2.status == "success"
