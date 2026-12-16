"""微信数据统计接口客户端。

WeChatClient：真实接口（getarticletotaldetail / getusersummary / getusercumulate），
              结构化 errcode、token 失效自动刷新（P1-9）。
MockClient  ：确定性原始账本（P0-7）——同一日期查询任意次结果一致；
              每篇文章带完整 D0—D30 曲线（查询日截断）、延迟修订、断更与正文缺失；
              粉丝逐日变化且跨客户端窗口稳定。
两个客户端的返回都先过 mpan.contracts 的 Pydantic 契约。

v0.5.1（审计 P0-3 / P1-1 / P0-5）：
- 网络异常、非 JSON 响应、HTTP 5xx 统一包成 APIError(errcode=NETWORK_ERRCODE=-2)，
  与 errcode -1/45009/45011 一样进入 ingest 的指数退避；此前被包成 errcode=0 直接失败；
- 使用 requests.Session 复用连接；
- Mock 账本不再在 D29 永久打 is_delay 标（真实延迟只在窗口未走完时出现，
  窗口走完即定稿），否则「窗口走完且无延迟 → complete」永远达不到；
- Mock 饱和曲线 D0 不再恒为 0（此前掩盖了自然日口径丢 D0 的缺陷）。
"""
from __future__ import annotations

import datetime as dt
import math
import random
import time
from typing import Any, Dict, List, Optional

import requests

from .constants import SCENES, STAT_WINDOW_DAYS, USER_SOURCE
from .contracts import (
    ArticleDetailItem,
    ArticleTotalRow,
    SceneCount,
    UserCumulateRow,
    UserSummaryRow,
    parse_article_rows,
    parse_user_cumulate,
    parse_user_summary,
)

TOKEN_URL = "https://api.weixin.qq.com/cgi-bin/token"
QUOTA_URL = "https://api.weixin.qq.com/cgi-bin/openapi/quota/get"
API_BASE = "https://api.weixin.qq.com/datacube/{name}"

# token 失效类错误：刷新后重试一次
TOKEN_ERRCODES = {40001, 40014, 42001}
# 网络/服务端瞬时错误（本地约定负数区间，与官方 errcode 不冲突）
NETWORK_ERRCODE = -2
TRANSIENT_HTTP = {500, 502, 503, 504}


class APIError(RuntimeError):
    """带 errcode 的接口错误；ingest 按错误类别决定退避/跳过/终止。

    errcode 约定：>0 官方错误码；-1 系统繁忙（官方）；-2 网络/非 JSON/5xx（本地）。
    """

    def __init__(self, message: str, errcode: int = 0):
        super().__init__(message)
        self.errcode = int(errcode or 0)


def _json_or_api_error(resp: requests.Response, what: str) -> Dict[str, Any]:
    """把一次 HTTP 响应转成 JSON；5xx / 非 JSON 都算瞬时网络错误（可退避重试）。"""
    if resp.status_code >= 500:
        raise APIError(f"{what} HTTP {resp.status_code}", errcode=NETWORK_ERRCODE)
    if resp.status_code >= 400:
        raise APIError(f"{what} HTTP {resp.status_code}: {resp.text[:120]}")
    try:
        return resp.json()
    except ValueError as e:
        raise APIError(f"{what} 响应不是 JSON（{resp.text[:80]!r}）", errcode=NETWORK_ERRCODE) from e


class WeChatClient:
    """真实接口客户端（需认证公众号 AppID/AppSecret + IP 白名单）。"""

    def __init__(self, appid: str, secret: str, timeout: int = 30):
        self.appid, self.secret = appid, secret
        self.timeout = timeout
        self._token: Optional[str] = None
        self._token_expire = 0.0
        self._session = requests.Session()

    def close(self) -> None:
        self._session.close()

    def _access_token(self) -> str:
        if self._token and time.time() < self._token_expire - 60:
            return self._token
        try:
            r = self._session.get(TOKEN_URL, params={
                "grant_type": "client_credential", "appid": self.appid, "secret": self.secret,
            }, timeout=15)
        except requests.RequestException as e:
            raise APIError(f"access_token 请求失败: {e}", errcode=NETWORK_ERRCODE) from e
        data = _json_or_api_error(r, "access_token")
        if "access_token" not in data:
            raise APIError(f"获取 access_token 失败: {data}（检查 AppSecret 与 IP 白名单）",
                           errcode=int(data.get("errcode") or 0))
        self._token = data["access_token"]
        self._token_expire = time.time() + int(data.get("expires_in", 7200))
        return self._token

    def _post(self, name: str, payload: Dict[str, Any], _retried: bool = False) -> Dict[str, Any]:
        try:
            r = self._session.post(API_BASE.format(name=name),
                                   params={"access_token": self._access_token()},
                                   json=payload, timeout=self.timeout)
        except requests.RequestException as e:
            raise APIError(f"{name} 请求失败: {e}", errcode=NETWORK_ERRCODE) from e
        data = _json_or_api_error(r, name)
        errcode = int(data.get("errcode") or 0)
        if errcode:
            if errcode in TOKEN_ERRCODES and not _retried:  # token 失效：刷新重试一次
                self._token = None
                return self._post(name, payload, _retried=True)
            raise APIError(f"{name} 失败: {data}", errcode=errcode)
        return data

    def _day_window(self, date: dt.date) -> Dict[str, str]:
        """用户数据接口最大 7 天窗口：取 date-6..date 再按 ref_date 过滤。"""
        return {"begin_date": (date - dt.timedelta(days=6)).isoformat(),
                "end_date": date.isoformat()}

    def get_article_total_detail(self, date: dt.date) -> List[ArticleTotalRow]:
        """逐篇发表详细数据（仅支持查 1 天；2025-11-01 起有数据）。"""
        d = self._post("getarticletotaldetail",
                       {"begin_date": date.isoformat(), "end_date": date.isoformat()})
        rows, _bad = parse_article_rows(d.get("list", []))
        return rows

    def get_user_summary(self, date: dt.date) -> List[UserSummaryRow]:
        d = self._post("getusersummary", self._day_window(date))
        return parse_user_summary(d.get("list", []), ref_date=date)

    def get_user_cumulate(self, date: dt.date) -> List[UserCumulateRow]:
        d = self._post("getusercumulate", self._day_window(date))
        return parse_user_cumulate(d.get("list", []), ref_date=date)


# ---------------------------------------------------------------------------
# Mock：确定性原始账本，结构与真实接口一致（共用 contracts 契约）
# ---------------------------------------------------------------------------

# (月份集合(None=全年), 分类, 标题模板, 摘要, 占位词池)
_TEMPLATES = [
    (None, "通知公告", "关于{}的通知", "各单位、各位师生：现将有关事项通知如下，请遵照执行。",
     ["寒假放假安排", "暑假放假安排", "研究生复试安排", "图书馆考试周延长开放", "春季运动会校园交通管理", "校园招聘会场地调整", "大学生创新创业训练项目申报"]),
    (None, "通知公告", "{}报名即将截止，请同学们按时提交", "有意向的师生请于本周末前完成线上报名。",
     ["大学生英语竞赛", "暑期社会实践团队", "志愿服务西部计划", "校园马拉松"]),
    (None, "会议与党建", "学校召开{}专题工作会议", "会议听取了相关部门工作汇报，部署了下一阶段重点任务。",
     ["就业创业", "安全稳定", "本科教学审核评估", "科研平台建设", "网络安全"]),
    (None, "会议与党建", "我校举办党支部书记培训班", "全校基层党支部书记参加培训，围绕党建重点任务深入学习研讨。", []),
    (None, "科研进展", "我校科研团队在{}研究方面取得重要进展", "相关成果发表于国际权威期刊，获同行专家高度评价。",
     ["人工智能与智能制造", "新材料与新能源", "生物医药与大健康", "数字经济与乡村振兴", "绿色低碳技术"]),
    (None, "科研进展", "重磅！我校{}项目获批立项", "该项目由多学院联合承担，将围绕关键科学问题开展攻关。",
     ["国家自然科学基金重点项目", "国家重点研发计划", "教育部人文社会科学研究项目"]),
    (None, "人物风采", "师者| {}：把论文写在祖国大地上", "从教三十余年，他始终坚守教学科研一线。",
     ["李建国教授", "王雪梅教授", "陈志远教授", "赵青教授"]),
    (None, "人物风采", "优秀！我校{}学子获全国大奖", "他们在赛场上展现了新时代青年的风采。",
     ["电子设计竞赛", "数学建模", "挑战杯", "创新创业大赛"]),
    (None, "活动动态", "直击现场！{}开幕式精彩瞬间", "现场气氛热烈，师生共同见证这一时刻。",
     ["春季运动会", "校园文化艺术节", "科技文化节", "新生辩论赛"]),
    (None, "活动动态", "讲座预告| {}：{}", "欢迎全校师生参加，线上同步直播。",
     ["人工智能前沿", "数字经济与产业变革", "大学生心理健康"]),
    (None, "节日祝福", "{}| 愿所有的美好如期而至", "在这个特别的日子里，把祝福送给每一位师生。",
     ["元宵佳节", "中秋佳节", "端午安康"]),
    (None, "安全提醒", "重要提醒！近期电信网络诈骗高发，请师生注意防范", "请提高警惕，保护好个人财产安全。", []),
    (None, "安全提醒", "实验室安全这些细节，千万别忽视", "安全无小事，实验前请对照检查。", []),
    (None, "科普推文", "校园密码| {}背后的校园故事", "跟着学长的视角，读懂脚下这片校园。",
     ["图书馆的镇馆之宝", "教学楼的名字由来", "校门的百年故事", "食堂招牌菜", "操场上的第一束光"]),
    (None, "科普推文", "为什么{}？老师这样解释", "一分钟科普，带你涨知识。",
     ["天空为什么是蓝的", "猫为什么怕黄瓜", "手机为什么能定位", "打雷为什么先看到闪电"]),
    (None, "校园服务", "收藏！{}使用指南", "新生必备，建议转发给身边的同学。",
     ["图书馆", "校园卡", "体育馆预约", "校医院"]),
    (None, "校园服务", "考试周{}安排来了", "复习座位、开放时间全在这里。",
     ["图书馆通宵自习室", "教学楼自习区"]),
    ({1}, "节日祝福", "新年第一天，写给每一位师生", "2026，我们一起继续奔跑。", []),
    ({3, 9}, "活动动态", "开学第一天，校长在典礼上提出三点希望", "新学期、新起点、新作为。", []),
    ({3, 9}, "人物风采", "迎新直击| 2026级新生辅导员的一天", "从清晨到深夜，他们的身影贯穿整个迎新季。", []),
    ({6}, "节日祝福", "毕业快乐！2026届毕业典礼全记录", "带着母校印记奔赴山海，母校永远是你们的港湾。", []),
    ({6}, "活动动态", "拨穗瞬间| 定格毕业季最动人的一刻", "学位帽抛向天空的那一刻，青春定格。", []),
    ({6, 7}, "招生就业", "2026年招生简章正式发布", "志愿填报进行时，欢迎报考本校，招生办为你答疑解惑。", []),
    ({6, 7}, "招生就业", "报考本校的N个理由，学长学姐说给你听", "志愿填报进行时，欢迎报考本校。", []),
    ({6, 11, 12}, "招生就业", "春季双选会来了！{}余家单位参会", "线上线下同步进行，求职的同学不要错过。",
     ["260", "180", "320"]),
    ({9}, "节日祝福", "教师节| 今天，把最想说的话送给老师", "三尺讲台育桃李，一支粉笔写春秋。", []),
    ({9}, "活动动态", "军训进行时| 飒！2026级新生迷彩青春", "骄阳下的绿茵场，是大学第一课的样子。", []),
    ({5}, "活动动态", "校庆日| 生日快乐，我的大学！", "弦歌不辍，薪火相传。", []),
    ({12}, "招生就业", "考研倒计时| 冲刺吧，追梦人", "愿所有的努力都不被辜负，我们一“研”为定。", []),
    ({12}, "节日祝福", "年度盘点| 2026，我们一起走过的瞬间", "回望这一年，每一帧都值得铭记。", []),
]

# 每个分类的渠道分布画像（内容类型→传播路径差异）
_PROFILES = {
    "通知公告": {"公众号消息": 62, "聊天会话": 6, "朋友圈": 8, "公众号主页": 5, "推荐": 8, "搜一搜": 8, "其他": 3},
    "会议与党建": {"公众号消息": 58, "聊天会话": 5, "朋友圈": 12, "公众号主页": 6, "推荐": 10, "搜一搜": 5, "其他": 4},
    "科研进展": {"公众号消息": 30, "聊天会话": 8, "朋友圈": 18, "公众号主页": 4, "推荐": 34, "搜一搜": 3, "其他": 3},
    "招生就业": {"公众号消息": 38, "聊天会话": 10, "朋友圈": 26, "公众号主页": 6, "推荐": 15, "搜一搜": 4, "其他": 1},
    "人物风采": {"公众号消息": 34, "聊天会话": 10, "朋友圈": 22, "公众号主页": 5, "推荐": 24, "搜一搜": 2, "其他": 3},
    "活动动态": {"公众号消息": 40, "聊天会话": 10, "朋友圈": 22, "公众号主页": 5, "推荐": 22, "搜一搜": 2, "其他": 3},
    "节日祝福": {"公众号消息": 36, "聊天会话": 14, "朋友圈": 32, "公众号主页": 3, "推荐": 10, "搜一搜": 1, "其他": 4},
    "安全提醒": {"公众号消息": 55, "聊天会话": 8, "朋友圈": 15, "公众号主页": 4, "推荐": 10, "搜一搜": 3, "其他": 3},
    "科普推文": {"公众号消息": 28, "聊天会话": 8, "朋友圈": 20, "公众号主页": 4, "推荐": 36, "搜一搜": 2, "其他": 2},
    "校园服务": {"公众号消息": 52, "聊天会话": 6, "朋友圈": 10, "公众号主页": 7, "推荐": 10, "搜一搜": 12, "其他": 3},
}

# 分类基础阅读量（对数正态中位数）
_BASE_READ = {
    "通知公告": 2400, "会议与党建": 1600, "科研进展": 1900, "招生就业": 5200,
    "人物风采": 2800, "活动动态": 3000, "节日祝福": 4200, "安全提醒": 3000,
    "科普推文": 3600, "校园服务": 2600,
}

# 季节系数（月份→阅读放大）
_SEASON = {1: 0.9, 2: 0.9, 3: 1.35, 4: 1.05, 5: 1.0, 6: 1.6, 7: 1.4,
           8: 1.0, 9: 1.45, 10: 1.1, 11: 1.2, 12: 1.15}

# 正文素材（按分类），用于关键词提取演示
_BODY_WORDS = {
    "通知公告": "请各单位通知到每一位师生，按照时间节点完成安排；如有疑问请联系教务处或学工处。",
    "会议与党建": "校党委班子成员出席会议，各二级学院党组织负责人参加，围绕立德树人根本任务部署党建工作重点。",
    "科研进展": "本校科研团队依托重点实验平台与多学科交叉优势，联合攻关前沿科学问题。",
    "招生就业": "招生办公室介绍本科招生政策与专业特色，就业指导中心组织双选会和简历门诊，助力毕业生求职。",
    "人物风采": "这位老师坚守讲台多年，把实践课堂搬到一线现场，深受同学们爱戴。",
    "活动动态": "运动会、艺术节与科技文化节轮番上演，同学们在赛场上展现青春风采，校园文化氛围浓厚。",
    "节日祝福": "值此佳节，学校向全体师生员工和广大校友致以诚挚祝福，愿大家平安喜乐。",
    "安全提醒": "保卫处提醒：不明链接不要点、验证码不要给，遇到可疑情况及时拨打校园报警电话。",
    "科普推文": "科学就在身边：从一次小实验到一次日常观察，读懂生活里的科学道理。",
    "校园服务": "图书馆自习座位预约、校园卡充值、体育馆开放时间等实用信息，建议收藏转发给同学。",
}

FANS_EPOCH = dt.date(2025, 11, 1)   # 粉丝账本锚点（官方逐篇数据起点）
FANS_BASE = 78000                    # 锚点日累计粉丝
MOCK_SEED = 42
D0_PHASE = 0.7                       # 饱和曲线相位：D0 占终值 ≈ 20%–32%


def _title_fill(rng: random.Random, tpl: str, pool: List[str]) -> str:
    while "{}" in tpl and pool:
        tpl = tpl.replace("{}", pool[rng.randrange(len(pool))], 1)
    return tpl


def _day_rng(*parts: Any) -> random.Random:
    """按内容派生的独立随机源：同一天/同一文章永远得到同一串随机数。"""
    return random.Random(f"{MOCK_SEED}-" + "-".join(str(p) for p in parts))


class MockClient:
    """确定性原始账本 Mock：账本一次生成，查询只做截断，不改变任何状态。

    - 同一日期查询任意次、构造任意窗口，返回完全一致（P0-7）；
    - 每篇文章生成完整 D0—D29 逐日累计（D0 非 0），按查询日截断——增量榜/生命周期真正被覆盖；
    - 窗口未走完时，~11% 文章最新一条快照带 is_delay=1 且数值压低 3%，次日重查自然转为修订值；
      窗口走完后 D29 为定稿值、无延迟标记（分片据此判 complete）；
    - ~10% 文章正文缺失（body_text 空、无真实链接），供正文管线走失败路径；
    - 粉丝逐日新增/取关/累计各不相同，账本从 FANS_EPOCH 锚定，跨窗口稳定。
    """

    def __init__(self, start: Optional[dt.date] = None, end: Optional[dt.date] = None,
                 today: Optional[dt.date] = None):
        # v0.5.1：start/end 允许 None（worker 只传 end），此前 None 会在 _build_articles 崩溃
        self.start = start or dt.date(2026, 1, 1)
        self.end = end or dt.date.today()
        self.horizon = today or dt.date.today()  # 数据地平线：detail 只到「今天」为止
        self._articles: Dict[dt.date, List[ArticleTotalRow]] = {}
        self._fans_sources: Dict[dt.date, List[UserSummaryRow]] = {}
        self._fans_cumulate: Dict[dt.date, UserCumulateRow] = {}
        self._build_articles()
        self._build_fans()

    # -- 文章账本 --
    def _build_articles(self) -> None:
        d, idx = self.start, 0
        while d <= self.end:
            rng = _day_rng("pub", d.isoformat())
            prob = 0.85 if d.weekday() < 5 else 0.35
            rows: List[ArticleTotalRow] = []
            if rng.random() < prob:  # 周末常断更（断更回补被真实覆盖）
                for _ in range(rng.choice([1, 1, 1, 2])):
                    idx += 1
                    rows.append(self._make_article(d, idx, rng))
            self._articles[d] = rows
            d += dt.timedelta(days=1)

    def _make_article(self, d: dt.date, idx: int, rng: random.Random) -> ArticleTotalRow:
        cands = [t for t in _TEMPLATES if t[0] is None or d.month in t[0]]
        _months, cat, tpl, digest, pool = rng.choice(cands)
        title = _title_fill(rng, tpl, pool)
        base = _BASE_READ[cat] * _SEASON[d.month]
        total = int(max(300, rng.lognormvariate(math.log(base), 0.45)))
        if rng.random() < 0.07 and cat in ("招生就业", "科普推文", "人物风采", "节日祝福"):
            total = int(total * rng.uniform(3.0, 6.0))  # 爆款
        # D0..D29 累计曲线：饱和曲线 + 抖动，单调不降。
        # v0.5.1：相位偏移 D0_PHASE 让 D0 占终值 20%–32%（真实公众号发表当天就是最大的一天），
        # 再按末值归一；此前 D0 恒为 0，把自然日口径丢 D0 的缺陷完全掩盖了。
        decay = rng.uniform(1.8, 3.2)
        frac, fracs = 0.0, []
        for k in range(STAT_WINDOW_DAYS):
            frac = max(frac, (1 - math.exp(-(k + D0_PHASE) / decay)) * rng.uniform(0.97, 1.05))
            fracs.append(frac)
        top = fracs[-1]
        fracs = [min(1.0, f / top) for f in fracs]
        cum = [int(total * f) for f in fracs]
        profile = _PROFILES[cat]
        tot_w = sum(profile.values())
        rng2 = _day_rng("art", d.isoformat(), idx)
        body_ok = rng2.random() >= 0.10  # ~10% 正文缺失
        detail_items: List[ArticleDetailItem] = []
        for k, c in enumerate(cum):
            src = {s: int(c * w / tot_w) for s, w in profile.items()}
            src["公众号消息"] += c - sum(src.values())  # 余数归订阅
            # 账本本身不带延迟：延迟只在「查询时窗口未走完」由 get_article_total_detail 打标，
            # 这样窗口走完那天拿到的 D29 就是定稿值（与 shard.complete 语义一致）。
            detail_items.append(ArticleDetailItem(
                stat_date=d + dt.timedelta(days=k),
                read_user=c,
                share_user=int(c * rng2.uniform(0.04, 0.16)),
                zaikan_user=int(c * rng2.uniform(0.01, 0.04)),
                like_user=int(c * rng2.uniform(0.01, 0.05)),
                comment_count=rng2.randint(0, max(1, int(c * 0.006))),
                collection_user=int(c * rng2.uniform(0.01, 0.05)),
                read_subscribe_user=int(c * rng2.uniform(0.002, 0.012)),
                read_delivery_rate=round(rng2.uniform(0.72, 0.95), 4),
                read_finish_rate=round(rng2.uniform(0.38, 0.76), 4),
                read_avg_activetime=round(rng2.uniform(0.8, 2.6), 2),
                is_delay=False,
                read_user_source=[SceneCount(scene_desc=s, user_count=src.get(s, 0)) for s in SCENES],
            ))
        extra = " ".join(rng2.sample(
            ["迎新", "毕业", "考研", "双选会", "学科前沿", "科研平台", "校园开放日", "校史",
             "社团招新", "志愿服务", "实验室安全", "奖学金", "讲座", "运动会", "招生"], 5))
        body = ""
        if body_ok:
            body = (f"{title}。{digest}{_BODY_WORDS[cat]}"
                    f"本次推送涉及：{extra}。更多校园动态，请持续关注本校官方公众号。")
        return ArticleTotalRow(
            ref_date=d,
            msgid=f"{d.strftime('%Y%m%d')}{idx:04d}",
            title=title,
            content_url="",  # mock 无真实链接；正文缺失的行 body_text 为空
            author="党委宣传部",
            digest=digest,
            category=cat,
            body_text=body,
            detail_list=detail_items,
        )

    # -- 粉丝账本（从 FANS_EPOCH 锚定，跨窗口稳定） --
    def _build_fans(self) -> None:
        epoch = min(FANS_EPOCH, self.start)
        cum = FANS_BASE
        d = epoch
        weights = {"扫描二维码": 0.55, "公众号搜索": 0.20, "名片分享": 0.08,
                   "文章内账号名称": 0.10, "视频号": 0.07}
        label_to_code = {v: k for k, v in USER_SOURCE.items()}
        while d <= self.end:
            rng = _day_rng("fans", d.isoformat())
            rows = self._articles.get(d, [])
            new_total = int(rng.lognormvariate(3.2, 0.7)) if rows else rng.randint(2, 20)
            if any(r.category in ("招生就业", "节日祝福") for r in rows):
                new_total = int(new_total * 2.2)
            cancel_total = rng.randint(2, max(3, int(new_total * 0.25)))
            cum += new_total - cancel_total
            src_rows, allocated_cancel = [], 0
            src_items = list(weights.items())
            for i, (label, w) in enumerate(src_items):
                n = int(new_total * w) if i < len(src_items) - 1 else new_total - sum(x.new_user for x in src_rows)
                c = int(cancel_total * w) if i < len(src_items) - 1 else max(0, cancel_total - allocated_cancel)
                allocated_cancel += c
                src_rows.append(UserSummaryRow(ref_date=d, user_source=label_to_code[label],
                                               new_user=n, cancel_user=c))
            self._fans_sources[d] = src_rows
            cum_delayed = d.toordinal() % 11 == 2  # 纯日期规则：跨窗口稳定，回补重查可清
            self._fans_cumulate[d] = UserCumulateRow(
                ref_date=d, user_source=0, new_user=new_total, cancel_user=cancel_total,
                cumulate_user=max(0, cum), is_delay=cum_delayed)
            d += dt.timedelta(days=1)

    # -- 与真实客户端一致的接口（查询只读，不改变状态） --
    def _delayed_article(self, msgid: str) -> bool:
        """~11% 文章带「末日数据延迟」特征；固定于 msgid，跨查询稳定。"""
        return int(msgid) % 9 == 4

    def get_article_total_detail(self, date: dt.date) -> List[ArticleTotalRow]:
        """发表日=date 的文章；detail_list 覆盖发表日 → min(地平线, 发表日+29 天)。

        后续日期重查同一发表日会得到更长的快照序列（分片回补依赖这一点）。
        数据延迟：窗口未走完时，最新一条标记 is_delay 并压低数值，次日重查
        自然变为修订后的完整值（P0-4 的重查路径被真实覆盖）。
        """
        limit = min(self.horizon, date + dt.timedelta(days=STAT_WINDOW_DAYS - 1))
        out: List[ArticleTotalRow] = []
        for art in self._articles.get(date, []):
            detail = [di.model_copy() for di in art.detail_list if di.stat_date <= limit]
            if detail:
                last_k = (detail[-1].stat_date - date).days
                if last_k < STAT_WINDOW_DAYS - 1 and self._delayed_article(art.msgid):
                    detail[-1] = detail[-1].model_copy(update={
                        "is_delay": True,
                        "read_user": int(detail[-1].read_user * 0.97),
                    })
            out.append(art.model_copy(update={"detail_list": detail}))
        return out

    def get_user_summary(self, date: dt.date) -> List[UserSummaryRow]:
        if date < self.start or date > self.end:
            return []
        return [r.model_copy() for r in self._fans_sources.get(date, [])]

    def get_user_cumulate(self, date: dt.date) -> List[UserCumulateRow]:
        if date < self.start or date > self.end:
            return []
        row = self._fans_cumulate.get(date)
        return [row.model_copy()] if row else []


def get_api_quota(appid: str, secret: str, cgi_paths: List[str]) -> Dict[str, Dict[str, int]]:
    """查询各接口的当日配额（官方 getApiQuota）：{cgi_path: {daily_limit, used, remain}}。

    查询失败 / 接口不在配额体系（如 getarticletotaldetail，errcode 76021）时该路径不出现
    在返回值里；整体网络异常返回 {}，调用方自行兜底。
    """
    out: Dict[str, Dict[str, int]] = {}
    try:
        tok = requests.get(TOKEN_URL, params={
            "grant_type": "client_credential", "appid": appid, "secret": secret,
        }, timeout=15).json().get("access_token")
        if not tok:
            return out
        for path in cgi_paths:
            r = requests.post(QUOTA_URL, params={"access_token": tok},
                              json={"cgi_path": path}, timeout=15).json()
            if int(r.get("errcode") or 0) == 0 and isinstance(r.get("quota"), dict):
                out[path] = r["quota"]
    except Exception:
        return out
    return out


def make_client(account_name: str, appid: str, secret: str, mock: bool,
                start: Optional[dt.date] = None, end: Optional[dt.date] = None):
    if mock:
        return MockClient(start=start, end=end)
    if not (appid and secret):
        raise APIError(f"账号「{account_name}」未配置 appid/secret，且未开启 mock")
    return WeChatClient(appid, secret)
