"""中文 NLP：短语感知的关键词提取 + 规则分类（LLM 可覆盖）。

关键词算法（v0.5，P1-8：评分公式显式化，标题加权真实生效）：
  1. 词性过滤 + 领域词表（jieba 用户词必须带词性 tag，否则会被标成 x 而漏掉）；
  2. 候选词 = 3 字以上单词 + 相邻名词二元/三元搭配（由词性保证边界）；
  3. 评分公式（文档集级）：
       score(w) = ln(df(w)+1)                        覆盖面（主序）
                  × (0.9 + 0.1·min(len(w),6)/6)      词长先验
                  × (1 + TITLE_WEIGHT·min(1, df_title(w)/df(w)))
                  × 1.2^(w∈领域词表) × 1.05^(w 是短语)
     其中 df_title 只统计「出现在标题里的文档数」——标题是编辑强化的信号，
     只靠 article_text 复读标题无法影响 df 型排序，故单独成通道；
  4. 单篇内 TF 封顶（CAP_PER_DOC），防条例/名单长文霸榜；
  5. 去重时优先保留长词，避免「地球/地球科学」同时出现。
"""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path
from typing import Iterable, List, Optional, Tuple, Union

import jieba
import jieba.posseg as pseg

STOPWORDS_PATH = Path(__file__).resolve().parent / "stopwords.txt"

TITLE_WEIGHT = 2.0  # 标题通道权重（P1-8：显式可调，golden set 校验）

# 内置领域词表（通用高校词表；必须带词性，否则 pseg 会标成 x，被词性过滤丢掉）。
# 本校专属词（校名、校区、特色项目…）放 data/lexicon.json（管理面板可维护），与内置词表合并生效。
LEXICON = [
    "双一流", "新质生产力", "全国重点实验室", "拔尖创新人才", "思政课",
    "毕业季", "开学季", "招生季", "高质量发展", "教育家精神",
    "暑期社会实践", "大学生艺术团", "志愿服务", "乡村振兴",
    "主题教育", "课程思政", "大思政课", "产教融合", "科教融汇",
    "有组织科研", "学科交叉", "交叉学科", "强基计划", "双选会",
    "校园开放日", "招生就业", "毕业典礼", "开学典礼",
    "国家重点研发计划", "国家自然科学基金", "中国科学院院士", "中国工程院院士",
    "铸牢中华民族共同体意识", "民族团结", "平安校园", "文体赛讯", "国际交流",
    "教育教学审核评估", "校地合作", "校企合作", "创新创业大赛",
]
for _w in LEXICON:
    jieba.add_word(_w, tag="n")


def _lexicon_path() -> Path:
    """自定义领域词表路径：data/lexicon.json（跟随 MPAN_ROOT，开源仓库不含）。"""
    import os
    root = Path(os.environ.get("MPAN_ROOT") or Path(__file__).resolve().parent.parent)
    return root / "data" / "lexicon.json"


def custom_lexicon() -> List[str]:
    """读取管理员维护的自定义领域词（data/lexicon.json，UTF-8 JSON 数组）。"""
    p = _lexicon_path()
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return [w.strip() for w in data if isinstance(w, str) and w.strip()]
    except Exception:
        return []


def apply_lexicon(words: List[str]) -> int:
    """把自定义领域词并入词表并注册到 jieba（清除分词缓存）。返回新增词数。"""
    added = 0
    for w in dict.fromkeys(w.strip() for w in words if w.strip()):
        if w not in LEXICON:
            LEXICON.append(w)
            jieba.add_word(w, tag="n")
            added += 1
    dc = globals().get("_doc_counts")  # 模块导入早期可能尚未定义
    if dc is not None:
        dc.cache_clear()
    return added


def save_custom_lexicon(words: List[str]) -> List[str]:
    """保存自定义领域词表（原子写）并立即生效。返回去重后的词表。"""
    from mpan.config import atomic_write_text
    clean = sorted({w.strip() for w in words if w.strip()})
    atomic_write_text(_lexicon_path(), json.dumps(clean, ensure_ascii=False, indent=2),
                      mode=0o644)
    apply_lexicon(clean)
    return clean


# 启动时合并自定义词表（存在即生效）
apply_lexicon(custom_lexicon())


# 只保留名词性成分
CONTENT_POS = {"n", "nz", "ns", "nt", "vn", "an"}
CJK = re.compile(r"^[\u4e00-\u9fff]{2,}$")
# 正文尾部版权/编辑信息
FOOT_CUT = ["推荐阅读", "主办：党委宣传部", "主办:党委宣传部", "C U G B"]
ROLE = re.compile(r"(责编|编辑|审核|校审|供稿|摄影|来源|排版|版式编排|初审|复审|终审)[:：]\s*[^\s，。；、]{1,14}")
# 行政套话/版式噪声：不单独成词，也不参与搭配
GENERIC = set("""发展 国家 教育 学生 工作 建设 中国 北京 全国 学校 学院 教授 书记 校长 代表
精神 时代 领域 资源 战略 党委 国际 科学 高校 主题 成果 研究 特色 校园 科技 青春 团队
会议 活动 举行 举办 开展 推进 加强 重要 全面 有关 相关 进一步 不断 积极 认真 领导 嘉宾
通讯作者 办理 考试 学员 男子 女子 团体 总分 纪录 赛会 参训 代表队 冠军 亚军 季军
党委书记 副校长 党委副书记 党委常委 部长 主任 院长 处长 老师 教师 同学
壁纸 手机壁纸 主题壁纸 晚安 蓝牙 大图 原图 文末 手机 责编 供稿 校审 初审 复审 终审
版式编排 推荐阅读 主办 版权 转载 来源 编辑 摄影 文字 图片 美编 速递 关注 查看 滑动 左右
负责人 委员会 校领导 工作者 负责同志 总书记 北京市 研究院 一等奖 现代化 科学家
根本任务 决策部署 科学技术 学科优势 深度融合 思想政治 教育部 本科生 研究生 大学生
校党委 党总支 党支部 党员 干部 师生 员工 代表 专家 学者 同仁 情况 问题 方面 方式
水平 能力 质量 效率 作用 意义 影响 关系 过程 结果 目标 任务 举措 办法 措施 要求 标准
机制 体系 格局 基础 条件 环境 氛围 平台 载体 抓手 充分 有效 深入 持续 扎实 有序 稳步
充分肯定 衷心感谢 主持会议 社会主义思想 中国特色 实验室 办公室 主办单位 党组书记
副主席 常务副主席 专委会 科协 中国科协 文化底蕴 负责同志 有关方面 直属单位 常务副 科协工作 老一辈""".split())
ROLE_WORDS = ("党委书记", "校长", "副校长", "副书记", "教授", "院士", "部长", "主任",
              "院长", "处长", "主席", "委员", "书记", "秘书长", "理事长", "馆长", "所长")
CAP_PER_DOC = 3

Doc = Union[str, Tuple[str, str]]

_STOPWORDS: Optional[set] = None


def stopwords() -> set:
    global _STOPWORDS
    if _STOPWORDS is None:
        words = set()
        if STOPWORDS_PATH.exists():
            for ln in STOPWORDS_PATH.read_text(encoding="utf-8").splitlines():
                ln = ln.strip()
                if not ln or ln.startswith("#"):
                    continue
                words.update(ln.split())  # 每行可含空格分隔的多个词
        _STOPWORDS = words
    return _STOPWORDS


def keyword_input(title: str, digest: str = "", body: str = "") -> Tuple[str, str]:
    """关键词提取的标准输入：(标题, 摘要+正文截断)。标题通道单独计分。"""
    rest = f"{(digest or '').strip()}。{(body or '')[:1500]}".strip()
    return (title or "", rest)


def article_text(title: str, digest: str = "", body: str = "") -> str:
    """展示用拼接文本（v0.4 兼容；关键词请用 keyword_input/aggregate_keywords）。"""
    return f"{title}。{(digest or '')}。{(body or '')[:1500]}"


def _clean(text: str) -> str:
    for m in FOOT_CUT:
        i = text.find(m)
        if i > len(text) * 0.5:
            return text[:i]
    return ROLE.sub(" ", text)


def _count(tokens, ok, cap: int = CAP_PER_DOC):
    uni, bi, tri = Counter(), Counter(), Counter()
    for i, (w, _p) in enumerate(tokens):
        if not ok[i]:
            continue
        uni[w] += 1
        if i + 1 < len(tokens) and ok[i + 1]:
            bi[w + tokens[i + 1][0]] += 1
        if i + 2 < len(tokens) and ok[i + 1] and ok[i + 2]:
            tri[w + tokens[i + 1][0] + tokens[i + 2][0]] += 1
    for c in (uni, bi, tri):
        for k in list(c):
            if c[k] > cap:
                c[k] = cap
    return uni, bi, tri


@lru_cache(maxsize=2048)
def _doc_counts(doc: Tuple[str, str]):
    """单篇文本的 uni/bi/tri 计数 + 标题通道计数（均封顶）。"""
    sw = stopwords()
    title, rest = doc
    tks = [(w.strip(), f) for w, f in pseg.cut(_clean(f"{title}。{rest}")) if w.strip()]
    ok = [p in CONTENT_POS and w not in sw and w not in GENERIC and CJK.match(w) is not None
          for w, p in tks]
    uni, bi, tri = _count(tks, ok)
    # 标题通道：只对标题分词
    title_tks = [(w.strip(), f) for w, f in pseg.cut(_clean(title)) if w.strip()]
    tok = [p in CONTENT_POS and w not in sw and w not in GENERIC and CJK.match(w) is not None
           for w, p in title_tks]
    t_uni, t_bi, _t_tri = _count(title_tks, tok)
    return (tuple(uni.items()), tuple(bi.items()), tuple(tri.items()),
            tuple(t_uni.items()), tuple(t_bi.items()))


def _normalize(doc: Doc) -> Tuple[str, str]:
    if isinstance(doc, str):
        return ("", doc)
    return (doc[0] or "", doc[1] or "")


def _score(word: str, df: int, title_df: int, docs: int, is_phrase: bool,
           title_weight: float = TITLE_WEIGHT) -> float:
    """P1-8：显式评分公式，见模块 docstring。"""
    s = math.log(df + 1) * (0.9 + 0.1 * min(len(word), 6) / 6)
    title_share = min(1.0, (title_df / df)) if df else 0.0
    s *= 1.0 + title_weight * title_share
    if word in LEXICON:
        s *= 1.2
    if is_phrase:
        s *= 1.05
    return s


def _rank(docs: int, counters, title_counters, top_k: int,
          title_weight: float = TITLE_WEIGHT) -> List[Tuple[str, float]]:
    """counters = [(tf, df), ...]（uni/bi/tri）；title_counters 对应标题通道 df。"""
    cand: List[Tuple[str, float]] = []
    min_df = 5 if docs >= 20 else (3 if docs >= 10 else (2 if docs >= 5 else 1))
    for idx, (_tf, df) in enumerate(counters):
        is_phrase = idx > 0
        tdf_map = dict(title_counters[idx if idx < 2 else 0])
        for w, d in df.items():
            if d < min_df or len(w) < 3:
                continue
            if any(r in w for r in ROLE_WORDS) or w in GENERIC:
                continue
            cand.append((w, _score(w, d, tdf_map.get(w, 0), docs, is_phrase, title_weight)))
    cand.sort(key=lambda x: -x[1])
    picked: List[Tuple[str, float]] = []
    for w, s in cand:
        if any(w in p or p in w for p, _ in picked):
            continue
        picked.append((w, s))
        if len(picked) >= top_k:
            break
    if not picked:
        return []
    top = picked[0][1]
    return [(w, round(s / top, 4)) for w, s in picked]


def extract_keywords(doc: Doc, top_k: int = 10,
                     allow_pos: Optional[Tuple[str, ...]] = None) -> List[Tuple[str, float]]:
    """单篇关键词（接口兼容：接受 (标题, 正文) 元组或纯字符串）。"""
    u, b, tri, tu, tb = _doc_counts(_normalize(doc))
    uc, bc, tc = Counter(dict(u)), Counter(dict(b)), Counter(dict(tri))
    return _rank(1, [(uc, uc), (bc, bc), (tc, tc)], [tu, tb], top_k)


def aggregate_keywords(docs: Iterable[Doc], top_k: int = 20,
                       title_weight: float = TITLE_WEIGHT) -> List[Tuple[str, float]]:
    """语料级关键词：文档频率主序 + 词长先验 + 标题通道加权（公式见模块 docstring）。"""
    docs = [_normalize(d) for d in docs]
    if not docs:
        return []
    utf, udf, btf, bdf, ttf, tdf = (Counter() for _ in range(6))
    tudf, tbdf = Counter(), Counter()
    for d in docs:
        u, b, tri, tu, tb = _doc_counts(d)
        uc, bc, tc = Counter(dict(u)), Counter(dict(b)), Counter(dict(tri))
        utf.update(uc)
        udf.update(uc.keys())
        btf.update(bc)
        bdf.update(bc.keys())
        ttf.update(tc)
        tdf.update(tc.keys())
        tudf.update(dict(tu).keys())
        tbdf.update(dict(tb).keys())
    return _rank(len(docs), [(utf, udf), (btf, bdf), (ttf, tdf)],
                 [tudf, tbdf], top_k, title_weight)


# 规则分类（无 LLM 时的兜底；顺序即优先级）
_RULES: List[Tuple[str, Tuple[str, ...]]] = [
    ("通知公告", ("通知", "关于", "报名", "截止", "选课", "考试安排", "放假", "调休", "申请")),
    ("会议与党建", ("党委会", "党委", "党支部", "党建", "主题教育", "专题会议", "工作会议", "党代会")),
    ("科研进展", ("科研", "研究", "成果", "论文", "项目获批", "基金", "突破", "期刊", "探明", "发现")),
    ("招生就业", ("招生", "录取", "报考", "考研", "复试", "就业", "招聘", "双选会", "分数线", "简章")),
    ("人物风采", ("教授", "院士", "校友", "获评", "荣获", "名师", "风采", "榜样", "学子")),
    ("活动动态", ("开学", "毕业", "典礼", "举行", "举办", "开幕", "大赛", "运动会", "晚会", "讲座", "论坛", "军训")),
    ("节日祝福", ("教师节", "国庆", "中秋", "端午", "元旦", "春节", "新年", "快乐", "祝福", "妇女节", "青年节")),
    ("安全提醒", ("安全", "防范", "诈骗", "警示", "预警", "提醒", "消防", "反诈")),
    ("科普推文", ("科普", "为什么", "揭秘", "地球", "地质", "矿物", "恐龙", "化石", "知识")),
    ("校园服务", ("食堂", "图书馆", "校车", "宿舍", "报修", "指南", "攻略", "服务", "收藏")),
]


def classify_article(title: str, digest: str = "") -> Tuple[str, float]:
    text = f"{title} {digest}"
    best_cat, best_hits = "其他", 0
    for cat, words in _RULES:
        hits = sum(1 for w in words if w in text)
        if hits > best_hits:
            best_cat, best_hits = cat, hits
    conf = min(1.0, best_hits / 3.0) if best_hits else 0.0
    return best_cat, conf
