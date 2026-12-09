"""全局常量收敛（P2-4）：渠道、颜色、口径、版本号原先散落在 wechat_client/analysis/app 三处。"""
from __future__ import annotations

import datetime as dt
from collections import OrderedDict

APP_NAME = "公众号分析助手"
APP_EN = "mp-assistant"
APP_VER = "v0.1.13"

# 官方逐篇数据起点（getarticletotaldetail）
DATA_ORIGIN = "2025-11-01"
# 官方逐篇累计统计窗口：只统计发表后 30 天内（D0..D29）
STAT_WINDOW_DAYS = 30

# 官方 scene_desc（getarticletotaldetail.read_user_source）+ getuserread 的 7 渠道
SCENES = ["公众号消息", "聊天会话", "朋友圈", "公众号主页", "推荐", "搜一搜", "其他"]

# 粉丝关注来源（getusersummary.user_source）
USER_SOURCE = {
    0: "其他", 1: "公众号搜索", 17: "名片分享", 30: "扫描二维码",
    57: "文章内账号名称", 100: "微信广告", 161: "他人转载",
    149: "小程序关注", 200: "视频号", 201: "直播",
}

SCENE_COLORS = {"公众号消息": "#1D5FAD", "聊天会话": "#7EA6E0", "朋友圈": "#E8A33D",
                "公众号主页": "#8FA8C9", "推荐": "#3CA353", "搜一搜": "#7FC8A9", "其他": "#AEBDD3"}

# 渠道大类映射（可按口径调整）
BIG_MAP: OrderedDict[str, list] = OrderedDict([
    ("订阅触达", ["公众号消息", "公众号主页"]),
    ("社交裂变", ["聊天会话", "朋友圈"]),
    ("算法与搜索", ["推荐", "搜一搜"]),
    ("其他", ["其他"]),
])

BIG_COLORS = {"订阅触达": "#1D5FAD", "社交裂变": "#E8A33D", "算法与搜索": "#3CA353", "其他": "#AEBDD3"}

# 品牌色（图表用）
BRAND_BLUE = "#1D5FAD"
BRAND_GREEN = "#3CA353"
BRAND_AMBER = "#E8A33D"

# 统计口径说明（展示层引用，保证口径文案全局一致）
CALIBER_QUEUE_NOTE = "内容队列口径：按发表日期选文章，每篇取其最新一条累计快照；近期文章未走完 30 天窗口，数值会继续增长。"
CALIBER_DAILY_NOTE = ("自然日口径：按文章累计值逐日差分，发表当天的累计值计入当日；"
                      "跨文章不做用户去重；负数为平台数据修订，保留记录不计入合计。")
CALIBER_D30_NOTE = "D30 生命周期口径：只使用完整走完 30 天窗口的成熟文章；未成熟文章另行展示 D1/D3/D7 曲线。"

# 看板页面（v0.5.2）：前 5 个是导航页，「管理」是管理面板入口；哪些需要验证可见由 auth.totp_pages 配置
# v0.1.12：页名常量——页面分支一律按常量判断，禁止再用 PAGES/NAV 的数字下标，
# 否则往中间插页会让下标整体错位（检索页插入时踩过的坑）。
PAGE_OVERVIEW = "总览"
PAGE_RANK = "榜单"
PAGE_KEYWORDS = "关键词"
PAGE_TOPICS = "选题助手"
PAGE_BOARDS = "专题榜单"
PAGE_SEARCH = "检索"
PAGE_STATUS = "系统状态"
PAGE_ADMIN = "管理"

PAGES = [PAGE_OVERVIEW, PAGE_RANK, PAGE_KEYWORDS, PAGE_TOPICS, PAGE_BOARDS,
         PAGE_SEARCH, PAGE_STATUS, PAGE_ADMIN]

# 学期默认表（config.toml [periods] / 管理员面板未配置时的回退；v0.5.1 从 analysis 移入）
DEFAULT_SEMESTERS = [
    ("2026春季学期", dt.date(2026, 2, 23), dt.date(2026, 7, 17)),
    ("2026-2027秋季学期", dt.date(2026, 9, 7), dt.date(2027, 1, 15)),
]
