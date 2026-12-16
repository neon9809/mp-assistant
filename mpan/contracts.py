"""系统边界的响应契约（P0-7 / P1-6）：真实客户端与 Mock 共用同一套 Pydantic 模型。

所有外部输入（微信官方接口响应、Mock 生成数据）入库前先过这里：
字段名、类型、默认值在此固定，下游（ingest/analysis/LLM 输入）只依赖契约字段。

v0.5.1：parse_* 三个宽容解析函数成为唯一入口（WeChatClient 不再内联 model_validate）；
__all__ 只导出契约本身。
"""
from __future__ import annotations

import datetime as dt
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field, ValidationError


class SceneCount(BaseModel):
    """read_user_source 里的一条渠道计数。"""

    model_config = ConfigDict(extra="ignore")

    scene_desc: str = ""
    user_count: int = 0


class ArticleDetailItem(BaseModel):
    """detail_list 的一项：某篇文章在 stat_date 的累计快照。

    is_delay：官方数据延迟标志（延迟数据后续会修订，分片保持未完成以便重查）。
    """

    model_config = ConfigDict(extra="ignore")

    stat_date: dt.date
    read_user: int = 0
    share_user: int = 0
    like_user: int = 0
    zaikan_user: int = 0
    comment_count: int = 0
    collection_user: int = 0
    read_subscribe_user: int = 0
    read_delivery_rate: float = 0.0
    read_finish_rate: float = 0.0
    read_avg_activetime: float = 0.0
    is_delay: bool = False
    read_user_source: List[SceneCount] = Field(default_factory=list)


class ArticleTotalRow(BaseModel):
    """getarticletotaldetail 返回的一篇文章（含发表日与快照序列）。

    category / body_text 为 Mock 专属扩展（真实接口没有，正文走独立抓取管线）。
    """

    model_config = ConfigDict(extra="ignore")

    ref_date: dt.date
    msgid: str
    title: str = ""
    content_url: str = ""
    author: str = ""
    digest: str = ""
    publish_type: int = 0
    category: str = ""
    body_text: str = ""
    detail_list: List[ArticleDetailItem] = Field(default_factory=list)


class UserSummaryRow(BaseModel):
    """getusersummary 的一行（按关注渠道拆分的当日增粉）。"""

    model_config = ConfigDict(extra="ignore")

    ref_date: dt.date
    user_source: int
    new_user: int = 0
    cancel_user: int = 0


class UserCumulateRow(BaseModel):
    """getusercumulate 的一行（当日累计粉丝）。"""

    model_config = ConfigDict(extra="ignore")

    ref_date: dt.date
    user_source: int = 0
    new_user: int = 0
    cancel_user: int = 0
    cumulate_user: int = 0
    is_delay: bool = False


def parse_article_rows(raw: List[dict]) -> tuple:
    """宽容解析逐篇响应：坏行跳过并计数，不让单行脏数据拖垮整天同步。

    返回 (解析成功的行, 坏行数)。
    """
    out, bad = [], 0
    for item in raw or []:
        try:
            out.append(ArticleTotalRow.model_validate(item))
        except ValidationError:
            bad += 1
    return out, bad


def parse_user_summary(raw: List[dict], ref_date: Optional[dt.date] = None) -> List[UserSummaryRow]:
    """解析 getusersummary；给定 ref_date 时只保留该日（接口按最多 7 天窗口返回）。"""
    out = []
    for item in raw or []:
        try:
            row = UserSummaryRow.model_validate(item)
        except ValidationError:
            continue
        if ref_date is None or row.ref_date == ref_date:
            out.append(row)
    return out


def parse_user_cumulate(raw: List[dict], ref_date: Optional[dt.date] = None) -> List[UserCumulateRow]:
    out = []
    for item in raw or []:
        try:
            row = UserCumulateRow.model_validate(item)
        except ValidationError:
            continue
        if ref_date is None or row.ref_date == ref_date:
            out.append(row)
    return out


__all__ = ["SceneCount", "ArticleDetailItem", "ArticleTotalRow", "UserSummaryRow",
           "UserCumulateRow", "parse_article_rows", "parse_user_summary", "parse_user_cumulate"]
