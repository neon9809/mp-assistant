"""正文抓取：公众号文章页是公开网页，拿到 URL 直接抓取解析。

v0.5（P1-12）：域名白名单（mp.weixin.qq.com 及其子域）+ 逐跳重定向校验，
跳到白名单外的一律拒绝；https 强制。

v0.5.1（审计 P0-2）：FetchError 带 permanent 标志——无效链接 / 白名单外 / 404 / 文章已删除
为永久失败（调用方直接进死信，不再重试）；风控验证 / 5xx / 超时为临时失败（退避后重试）。
"""
from __future__ import annotations

import re
import time
from typing import Any, Dict
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
}
WHITELIST_SUFFIX = ("mp.weixin.qq.com", "weixin.qq.com")
MAX_REDIRECTS = 5
# 页面出现这些文案 = 文章已删除/不可见：再抓也不会变，按永久失败处理
GONE_MARKERS = ("该内容已被发布者删除", "此内容因违规无法查看", "该内容已删除", "无法查看")


class FetchError(RuntimeError):
    def __init__(self, msg: str, permanent: bool = False):
        super().__init__(msg)
        self.permanent = permanent


def _host_allowed(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in WHITELIST_SUFFIX)


def fetch_article(url: str, delay: int = 3) -> Dict[str, Any]:
    """抓取并解析一篇公众号正文。失败抛 FetchError（permanent=True 表示不必再试）。

    微信接口返回的文章链接多为 http://mp.weixin.qq.com/...，先升级为 https 再过
    域名白名单（v0.5.3 修复：此前强制 https 会把合法的 http 链接误判为永久死信）。
    """
    if not url or not url.startswith(("http://", "https://")):
        raise FetchError(f"无效链接: {url}", permanent=True)
    if url.startswith("http://"):
        url = "https://" + url[len("http://"):]
    if not _host_allowed(url):
        raise FetchError(f"域名不在白名单（仅允许 {'/'.join(WHITELIST_SUFFIX)}）: {url}", permanent=True)
    time.sleep(delay)  # 对 mp 服务器友好
    # 手动逐跳重定向：每一跳都要在白名单内（P1-12）
    target, hops = url, 0
    try:
        with requests.Session() as sess:
            while True:
                resp = sess.get(target, headers=HEADERS, timeout=25, allow_redirects=False)
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location", "")
                    if not loc:
                        raise FetchError("重定向缺少 Location", permanent=True)
                    target = requests.compat.urljoin(target, loc)
                    hops += 1
                    if hops > MAX_REDIRECTS:
                        raise FetchError(f"重定向超过 {MAX_REDIRECTS} 次", permanent=True)
                    if not _host_allowed(target):
                        raise FetchError(f"重定向跳出白名单: {target}", permanent=True)
                    continue
                break
    except requests.RequestException as e:
        raise FetchError(f"网络错误: {e}") from e
    if resp.status_code in (404, 410):
        raise FetchError(f"HTTP {resp.status_code}（文章不存在）", permanent=True)
    if resp.status_code >= 500 or resp.status_code in (403, 429):
        raise FetchError(f"HTTP {resp.status_code}")
    if resp.status_code != 200:
        raise FetchError(f"HTTP {resp.status_code}", permanent=resp.status_code in (401, 402))
    html = resp.text
    if any(m in html for m in GONE_MARKERS):
        raise FetchError("文章已删除或不可见", permanent=True)
    if "环境异常" in html or "验证" in html[:3000]:
        raise FetchError("页面要求验证（可能触发风控），请降低频率或稍后再试")
    soup = BeautifulSoup(html, "lxml")

    title_el = soup.select_one("#activity-name")
    if title_el is None:
        # 页面 200 但没有正文节点：多为风控降级变体页（间歇性），按临时失败退避重试；
        # 真删除/不可见由 GONE_MARKERS 命中并判 permanent。重试超限仍会进死信。
        raise FetchError("未找到正文标题（页面异常或触发风控，稍后重试）")
    title = title_el.get_text(strip=True)

    author_el = soup.select_one("#js_author_name") or soup.select_one("meta[name=author]")
    author = author_el.get_text(strip=True) if author_el and author_el.name != "meta" else ""
    if not author and author_el is not None:
        author = author_el.get("content", "")

    content_el = soup.select_one("#js_content")
    body = ""
    if content_el is not None:
        lines = [ln.strip() for ln in content_el.get_text("\n").splitlines()]
        body = "\n".join(ln for ln in lines if ln)
    else:
        m = re.search(r'id="js_content"(.*?)</div>', html, re.S)
        if m:
            body = BeautifulSoup(m.group(1), "lxml").get_text("\n").strip()

    n_images = len(soup.select("#js_content img"))
    return {"title": title, "author": author, "body_text": body, "n_images": n_images}
