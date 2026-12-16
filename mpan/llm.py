"""LLM 辅助分析（可选）：OpenAI 兼容接口，自行配置 base_url/api_key/model。

v0.5：board_summary 改收英文字段记录（P1-6，跨层契约见 analysis.board_records）；
调用失败记录结构化日志与 LAST_ERROR，不再静默吞掉（P1-7）。
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional

import requests

log = logging.getLogger("mpan.llm")

SYSTEM_BASE = (
    "你是高校党委宣传部的新媒体数据分析助手。回答用简体中文，简洁、结论先行、"
    "给出可执行的运营建议，不要空话套话。"
)

_CONF: Dict[str, Any] = {"enabled": False, "base_url": "", "api_key": "", "model": ""}
LAST_ERROR: Optional[str] = None  # 最近一次调用失败的可见原因（P1-7）


def _conf() -> Dict[str, Any]:
    return _CONF


def configure(conf: Dict[str, Any]) -> None:
    """由调用方注入 config.toml 的 [llm] 配置。"""
    global _CONF, LAST_ERROR
    _CONF = conf or _CONF
    LAST_ERROR = None


def _chat(conf: Dict[str, Any], messages: List[Dict[str, str]], timeout: int = 60) -> Optional[str]:
    global LAST_ERROR
    if not conf.get("enabled") or not conf.get("api_key"):
        LAST_ERROR = "LLM 未启用或未配置 api_key"
        return None
    try:
        url = conf["base_url"].rstrip("/") + "/chat/completions"
        r = requests.post(url, headers={"Authorization": f"Bearer {conf['api_key']}"},
                          json={"model": conf["model"], "temperature": 0.4, "messages": messages},
                          timeout=timeout)
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"]
        LAST_ERROR = None
        return content
    except Exception as e:
        LAST_ERROR = f"{type(e).__name__}: {e}"[:300]
        log.warning("LLM 调用失败: %s", LAST_ERROR)
        return None


def board_summary(label: str, records: List[Dict], feats: Dict) -> Optional[str]:
    """给一个榜单写特征总结。records 为 analysis.board_records 的英文字段记录。"""
    rows = [{"title": r["title"], "read_user": int(r["read_user"]),
             "share_user": int(r.get("share_user", 0)),
             "finish_rate_pct": r.get("finish_rate_pct"),
             "maturity": r.get("maturity", ""),
             "channels": r.get("channels", {})}
            for r in records]
    user = (
        f"以下是公众号「{label}」阅读量前10的推文及其渠道构成和统计特征。"
        f"字段说明：read_user=阅读人数，finish_rate_pct=完读率(%)，"
        f"maturity=mature 表示已走完30天统计窗口（终值），growing 表示数值还会增长。\\n"
        f"统计特征：{json.dumps(feats, ensure_ascii=False, default=str)[:600]}\\n"
        f"榜单数据：{json.dumps(rows, ensure_ascii=False)[:2400]}\\n"
        "请总结：1) 高阅读推文的共同特征（标题风格/主题类型/发布节点）；"
        "2) 渠道构成的规律（订阅/朋友圈/算法推荐哪类占优、什么内容更容易被推荐）；"
        "3) 给宣传部门 2-3 条具体建议。控制在 250 字内。"
    )
    return _chat(_conf(), [{"role": "system", "content": SYSTEM_BASE}, {"role": "user", "content": user}])


def topic_suggestion(node_name: str, node_note: str, hist_text: str, keywords_text: str) -> Optional[str]:
    """结合节点和历史表现给出选题建议。"""
    user = (
        f"即将到来的内容节点：「{node_name}」（{node_note}）。\\n"
        f"往年同期表现：{hist_text[:800]}\\n"
        f"往期高阅读内容高频词：{keywords_text}\\n"
        "请给出 4 个具体选题（每条含：标题示例 + 体裁 + 预期主打渠道），结合当下时间和高校语境，"
        "避免套路化。总长 220 字内。"
    )
    return _chat(_conf(), [{"role": "system", "content": SYSTEM_BASE}, {"role": "user", "content": user}])


def test_connection(base_url: str, api_key: str, model: str, timeout: int = 20):
    """管理面板「测试连接」：用最小请求验证 调用地址 / API Key / 模型 三项。返回 (ok, 说明)。"""
    if not (base_url and api_key and model):
        return False, "调用地址、API Key、模型 三项都需要填写"
    try:
        r = requests.post(base_url.rstrip("/") + "/chat/completions",
                          headers={"Authorization": f"Bearer {api_key}"},
                          json={"model": model,
                                "messages": [{"role": "user", "content": "只回复：OK"}],
                                "max_tokens": 8, "temperature": 0},
                          timeout=timeout)
        r.raise_for_status()
        text = r.json()["choices"][0]["message"]["content"]
        return True, f"连接正常，{model} 已响应（返回：{str(text)[:20]}）"
    except requests.RequestException as e:
        return False, f"网络或接口错误：{e}"[:220]
    except Exception as e:
        return False, f"响应异常：{e}"[:220]


def classify_articles(items: List[Dict[str, str]], existing_categories: List[str],
                      timeout: int = 90) -> Optional[Dict[str, str]]:
    """LLM 批量分类（v0.5.5）：items=[{id,title,digest,excerpt}] → {id: 类别}。

    - 候选类别 = existing_categories；LLM 可新建类别（2-12 字，由调用方再校验）；
    - 输出解析失败 / 调用失败返回 None（调用方降级规则分类器）。
    """
    global LAST_ERROR
    if not items:
        return {}
    cats = "、".join(dict.fromkeys(existing_categories))
    user = (
        "给下面每篇高校公众号推文分配一个最贴切的内容类别。\n"
        f"现有类别：{cats}\n"
        "若现有类别都不贴切，可以新建一个类别：2-8 个汉字、概括内容主题、"
        "不得与现有类别重复或同义（例如「文体赛讯」「国际交流」「平安校园」）。\n"
        '只输出 JSON，不要任何多余文字：{"结果": [{"id": "…", "类别": "…"}]}，'
        f"共 {len(items)} 项，id 原样返回、不要遗漏。\n\n"
        + "\n".join(
            f'{it["id"]} | {it.get("title", "")[:60]} | {(it.get("digest") or "")[:60]} | '
            f'{(it.get("excerpt") or "")[:150]}'
            for it in items)
    )
    text = _chat(_conf(), [{"role": "system", "content": SYSTEM_BASE},
                           {"role": "user", "content": user}], timeout=timeout)
    if not text:
        return None
    try:
        start, end = text.find("{"), text.rfind("}")
        data = json.loads(text[start:end + 1])
        out: Dict[str, str] = {}
        for row in data.get("结果", []):
            i, cat = str(row.get("id", "")).strip(), str(row.get("类别", "")).strip()
            if i and cat:
                out[i] = cat
        if not out:
            LAST_ERROR = "LLM 分类输出为空"
            return None
        return out
    except Exception as e:
        LAST_ERROR = f"LLM 分类输出解析失败: {e}"[:200]
        return None


def classify_titles(titles: List[str]) -> Optional[Dict[str, str]]:
    """批量给标题分类（规则分类的 LLM 升级版）。"""
    if not titles:
        return None
    user = (
        "给下面的高校公众号推文标题各分配一个内容类型，类型限定："
        "通知公告/会议与党建/科研进展/招生就业/人物风采/活动动态/节日祝福/安全提醒/科普推文/校园服务。"
        '只输出 JSON：{"标题前缀": "类型"}。\n标题：\n' + "\n".join(titles[:80])
    )
    text = _chat(_conf(), [{"role": "system", "content": SYSTEM_BASE}, {"role": "user", "content": user}])
    if not text:
        return None
    try:
        start, end = text.find("{"), text.rfind("}")
        return json.loads(text[start:end + 1])
    except Exception as e:
        global LAST_ERROR  # noqa: F841
        LAST_ERROR = f"LLM 分类输出解析失败: {e}"[:200]
        return None


def suggest_lexicon(samples: List[Dict[str, str]], current_words: List[str],
                    timeout: int = 90) -> Optional[List[str]]:
    """LLM 分析文章样本 → 建议补充的领域词表（本校专属词，供中文分词使用）。

    samples=[{title, excerpt}]；current_words 为现有词表（避免重复建议）。
    返回清洗后的新词列表（≤40 词）；调用 / 解析失败返回 None（LAST_ERROR 说明原因）。
    """
    global LAST_ERROR
    if not samples:
        LAST_ERROR = "没有可分析的文章样本"
        return None
    cur = "、".join(dict.fromkeys(current_words))[:600]
    user = (
        "下面是某高校公众号的推文样本（标题｜正文片段）。请提炼「本校专属领域词」：\n"
        "校名与简称、校区/地标名、特色学科方向、校内机构与平台名、品牌活动与栏目名、"
        "高频专有名词等，供中文分词器使用，保证这些词不被切碎。\n"
        "要求：每词 2-8 个汉字、名词性、具体专有（不要「毕业」「学习」这类通用词）；\n"
        f"不要与现有词表重复：{cur}\n"
        "最多 40 词，按重要性排序。只输出 JSON，不要任何多余文字：{\"词\": [\"…\", \"…\"]}\n\n"
        + "\n".join(f"· {s['title'][:60]}｜{(s.get('excerpt') or '')[:100]}" for s in samples)
    )
    text = _chat(_conf(), [{"role": "system", "content": SYSTEM_BASE},
                           {"role": "user", "content": user}], timeout=timeout)
    if not text:
        return None
    try:
        start, end = text.find("{"), text.rfind("}")
        data = json.loads(text[start:end + 1])
        raw = [str(w).strip() for w in data.get("词", [])]
    except Exception as e:
        LAST_ERROR = f"输出解析失败: {e}"[:200]
        return None
    cjk = re.compile(r"^[\u4e00-\u9fff]{2,8}$")
    generic = {"毕业", "学习", "活动", "老师", "同学", "学校", "大学", "开展",
               "举行", "顺利", "工作", "学生", "新生", "本次", "相关"}
    out: List[str] = []
    for w in raw:
        if cjk.match(w) and w not in current_words and w not in generic and w not in out:
            out.append(w)
        if len(out) >= 40:
            break
    if not out:
        LAST_ERROR = "LLM 未给出有效新词"
        return None
    return out
