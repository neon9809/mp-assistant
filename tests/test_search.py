"""检索内核单测（v0.1.12 PR-2）：AND/OR 语义、字段契约、片段高亮、稳定分页。

夹具沿用 conftest 的临时库（每用例独立，账号 id 由 ensure_account 决定）。
"""
import datetime as dt

import pytest

from mpan.db import Article, ArticleStat, session


def _add(account, title, body="", *, days_ago=0, read_user=None, fetch_status="ok",
         category="科研进展", author="", url=None):
    day = dt.date(2026, 6, 30) - dt.timedelta(days=days_ago)
    with session() as s:
        art = Article(account_id=account.id, msgid=f"m-{title}-{days_ago}", title=title,
                      body_text=body, publish_date=day, category=category, author=author,
                      fetch_status=fetch_status,
                      url=url or f"https://mp.weixin.qq.com/s/{title}")
        s.add(art)
        s.flush()
        aid = art.id
        if read_user is not None:
            s.add(ArticleStat(article_id=aid, stat_date=day, read_user=read_user))
        s.commit()
    return aid


def _search(account, terms, **kw):
    from mpan.search import search
    return search([account.id], terms, **kw)


# ---------------------------------------------------------------- 基础 AND
def test_and_requires_all_terms(account):
    _add(account, "校园科研成果", "正文谈科研")
    _add(account, "只有校园", "正文没有另一个词")
    _add(account, "只有科研", "别的内容")
    r = _search(account, ["校园", "科研"])
    assert r["total"] == 1
    item = r["items"][0]
    assert item["title"] == "校园科研成果"
    assert item["account_id"] == account.id
    assert item["account_name"] == account.name
    assert item["has_body"] is True
    assert item["fetch_status"] == "ok"
    assert item["read_user"] is None          # 无快照也保留（LEFT JOIN）
    assert item["url"].startswith("https://mp.weixin.qq.com/")
    assert "snippet" in item and "body_text" not in item


def test_or_returns_any_hit_with_matched_terms(account):
    _add(account, "校园", "科研")
    _add(account, "只有校园", "x")
    _add(account, "只有科研", "x")
    r = _search(account, ["校园", "科研"], mode="any")
    assert r["total"] == 3
    assert r["matched_terms"] == {"校园": 2, "科研": 2}


def test_no_term_matches_returns_empty(account):
    _add(account, "校园", "科研")
    r = _search(account, ["不存在的词"])
    assert r["total"] == 0 and r["items"] == []
    assert r["matched_terms"] == {"不存在的词": 0}


# ---------------------------------------------------------------- 片段与高亮
def test_snippet_context_and_highlight_offsets(account):
    body = "甲" * 100 + "科研" + "乙" * 100
    _add(account, "标题", body)
    item = _search(account, ["科研"], snippet_chars=40)["items"][0]
    snip, (s, e), = item["snippet"], item["highlights"][0]
    assert snip.startswith("…") and snip.endswith("…")
    assert snip[s:e] == "科研"
    assert len(snip) == 1 + 40 + 2 + 40 + 1          # 省略号 + 前 40 + 词 + 后 40 + 省略号


def test_snippet_uses_earliest_hit_of_multiple_terms(account):
    body = "科研" + "甲" * 200 + "校园"
    _add(account, "标题", body)
    item = _search(account, ["校园", "科研"])["items"][0]
    assert item["snippet"].startswith("科研")
    assert "校园" not in item["snippet"]              # 窗口取最早的「科研」，不含 200 字后的「校园」


def test_snippet_falls_back_to_head_when_only_title_hits(account):
    _add(account, "科研标题", "正文与关键词无关" * 10)
    item = _search(account, ["科研"])["items"][0]
    assert item["snippet"] == ("正文与关键词无关" * 10)[:40] + "…"
    assert item["highlights"] == []


def test_full_content_returns_body_and_marks_missing_body(account):
    body = "校园科研正文"
    _add(account, "有正文", body)
    _add(account, "无正文", "", fetch_status="failed")
    items = _search(account, ["校园"], content="full")["items"]
    assert items[0]["body_text"] == body and items[0]["highlights"] == []
    empty = _search(account, ["无正文"], content="full")["items"][0]
    assert empty["has_body"] is False and empty["fetch_status"] == "failed"
    assert empty["body_text"] == ""


# ---------------------------------------------------------------- 排序与分页
def test_reads_sort_puts_missing_snapshot_last(account):
    _add(account, "中", "校园", read_user=100)
    _add(account, "无快照", "校园", read_user=None)
    _add(account, "高", "校园", read_user=300)
    items = _search(account, ["校园"], sort="reads")["items"]
    assert [i["title"] for i in items] == ["高", "中", "无快照"]
    assert items[-1]["read_user"] is None


def test_pagination_is_stable_on_same_day(account):
    for i in range(5):
        _add(account, f"同日{i}", "校园")
    seen, offset = [], 0
    while True:
        r = _search(account, ["校园"], limit=2, offset=offset)
        seen += [i["id"] for i in r["items"]]
        offset += 2
        if offset >= r["total"]:
            break
    assert len(seen) == len(set(seen)) == 5


def test_relevance_prefers_title_hits(account):
    _add(account, "校园", "毫无关系的内容")
    _add(account, "无关标题", "校园" * 30)            # 正文命中 30 次也不应压过标题命中
    items = _search(account, ["校园"], sort="relevance")["items"]
    assert items[0]["title"] == "校园"
    assert items[0]["score"] > items[1]["score"]


# ---------------------------------------------------------------- 筛选与作用域
def test_date_and_category_filters(account):
    _add(account, "新", "校园", days_ago=0, category="科研进展")
    _add(account, "旧", "校园", days_ago=60, category="人物风采")
    r = _search(account, ["校园"], date_from=dt.date(2026, 6, 1), category="科研进展")
    assert [i["title"] for i in r["items"]] == ["新"]
    r2 = _search(account, ["校园"], date_to=dt.date(2026, 5, 1))
    assert [i["title"] for i in r2["items"]] == ["旧"]


def test_scope_limits_to_given_accounts(account):
    from mpan.db import ensure_account
    other = ensure_account("另一个号", mock=True)
    _add(account, "本号", "校园")
    _add(other, "他号", "校园")
    only = _search(account, ["校园"])
    assert [i["title"] for i in only["items"]] == ["本号"]
    from mpan.search import search
    both = search([account.id, other.id], ["校园"])
    assert both["total"] == 2
    assert {i["account_name"] for i in both["items"]} == {account.name, other.name}
    assert search([], ["校园"])["total"] == 0


# ---------------------------------------------------------------- 边界
def test_blank_terms_never_match_everything(account):
    _add(account, "校园", "科研")
    r = _search(account, ["", "   "])
    assert r["total"] == 0 and r["matched_terms"] == {}


def test_terms_split_on_whitespace_and_dedup(account):
    from mpan.search import split_terms
    assert split_terms(["校园 科研", "校园", "书院，人物、会议"]) == ["校园", "科研", "书院", "人物", "会议"]
    assert split_terms("校园 科研") == ["校园", "科研"]


@pytest.mark.parametrize("term", ["%", "_", "'", "&", "<", "校园%", '"'])
def test_special_characters_are_literal(account, term):
    _add(account, f"含{term}字符", f"正文也有{term}")
    r = _search(account, [term])
    assert r["total"] == 1


@pytest.mark.parametrize("kw", [dict(mode="fuzzy"), dict(sort="relevance2"),
                                dict(content="excerpt"), dict(limit=0), dict(offset=-1)])
def test_invalid_params_raise(account, kw):
    with pytest.raises(ValueError):
        _search(account, ["校园"], **kw)
