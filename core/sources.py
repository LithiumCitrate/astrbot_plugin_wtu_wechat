from __future__ import annotations

import html as html_lib
import re
from datetime import datetime, timezone
from difflib import SequenceMatcher
from typing import Any, Iterable
from urllib.parse import urljoin

import aiohttp
from bs4 import BeautifulSoup

from .models import Article, SourceResult, build_article_key, canonicalize_url

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)

WTU_NEWS_URL = "https://news.wtu.edu.cn/"

WTU_NEWS_CATEGORIES: dict[str, str] = {
    "xxxw.htm": "学校新闻",
    "zhxw1.htm": "综合新闻",
    "xsdt.htm": "学术动态",
    "xsxz.htm": "学生学者",
    "mtbd.htm": "媒体报道",
    "fdxy.htm": "纺大校友",
    "index.htm": "首页",
}

DEFAULT_WTU_NEWS_CATEGORIES: tuple[str, ...] = (
    "xxxw.htm",
    "zhxw1.htm",
    "xsdt.htm",
    "mtbd.htm",
)

_WTU_INFO_CAT_RE = re.compile(r"/info/(\d+)/(\d+)\.htm", re.I)
_WTU_PUB_DATE_RE = re.compile(r"发布时间[：:]\s*(\d{4}[-./]\d{1,2}[-./]\d{1,2}(?:\s+\d{1,2}:\d{2})?)")
_ISO_DATE_RE = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MEDIA_PREFIX_RE = re.compile(r"^\s*〖[^〗]{1,20}〗")
_BRACKET_PREFIX_RE = re.compile(r"^\s*(?:〖[^〗]{1,20}〗|【[^】]{1,24}】\s*(?:\d{4}年第\d+期[：:])?)")
_TITLE_STRIP_RE = re.compile(r"[\s\W_]+", re.UNICODE)
_BOILERPLATE_TOKENS = (
    "武汉纺织大学",
    "武纺大",
    "我校",
    "学校",
    "湖北高校唯一",
    "纺大",
)


def is_media_repost_title(title: str) -> bool:
    """Return True if a title starts with an external media repost tag like 〖长江日报〗."""
    return bool(_MEDIA_PREFIX_RE.match(title or ""))


def _normalize_title_for_dedup(title: str) -> str:
    s = _BRACKET_PREFIX_RE.sub("", (title or "").strip())
    s = _TITLE_STRIP_RE.sub("", s).lower()
    for tok in _BOILERPLATE_TOKENS:
        s = s.replace(tok, "")
    return s


def find_similar_title(
    title: str,
    existing_titles: Iterable[str],
    *,
    min_common_len: int = 8,
    min_ratio: float = 0.58,
) -> str | None:
    """Return the first recent title that describes the same event, or None."""
    norm_a = _normalize_title_for_dedup(title)
    if len(norm_a) < 8:
        return None
    for other in existing_titles:
        norm_b = _normalize_title_for_dedup(other)
        if len(norm_b) < 8:
            continue
        if norm_a == norm_b:
            return other
        sm = SequenceMatcher(None, norm_a, norm_b)
        match = sm.find_longest_match(0, len(norm_a), 0, len(norm_b))
        if match.size >= 9 or (
            match.size >= min_common_len and match.size / max(1, min(len(norm_a), len(norm_b))) >= 0.45
        ):
            return other
        if sm.ratio() >= min_ratio:
            return other
    return None


def _clean_text(raw: str, max_len: int = 240) -> str:
    if not raw:
        return ""
    text = html_lib.unescape(_HTML_TAG_RE.sub(" ", raw))
    text = re.sub(r"\s+", " ", text).strip()
    if max_len > 0 and len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def _parse_date(value: str | None) -> int | None:
    s = (value or "").strip()
    if not s:
        return None
    m = _ISO_DATE_RE.search(s)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            return None
    return None


def parse_wtu_news_list(
    html_text: str,
    *,
    category_page: str = "xxxw.htm",
    source_id: str = "wtu_news",
    account_name: str = "武汉纺织大学新闻文化网",
    base_url: str = WTU_NEWS_URL,
) -> list[Article]:
    """Parse an article listing page on news.wtu.edu.cn (e.g. xxxw.htm, zhxw1.htm, xsdt.htm)."""
    soup = BeautifulSoup(html_text, "html.parser")
    cat_label = WTU_NEWS_CATEGORIES.get(category_page, "校园新闻")
    by_key: dict[str, Article] = {}

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if "info/" not in href:
            continue
        full_url = canonicalize_url(href, base_url)
        if not full_url or "news.wtu.edu.cn" not in full_url:
            continue
        m_cat = _WTU_INFO_CAT_RE.search(full_url)
        if not m_cat:
            continue
        cat_id = m_cat.group(1)
        # Skip 1052 (static media matrix entries like "官方微信")
        if cat_id == "1052":
            continue

        title = _clean_text(a.get_text(" ", strip=True), 180)
        if not title or len(title) < 4:
            continue

        published_at: int | None = None
        parent = a.parent
        for _ in range(2):
            if parent is None:
                break
            pt = _clean_text(parent.get_text(" ", strip=True), 200)
            m_date = _ISO_DATE_RE.search(pt)
            if m_date:
                published_at = _parse_date(m_date.group(0))
                break
            parent = parent.parent

        key = build_article_key(full_url, title)
        if key in by_key:
            continue

        by_key[key] = Article(
            key=key,
            title=title,
            url=full_url,
            source_id=source_id,
            source_name=cat_label,
            account_name=account_name,
            published_at=published_at,
            extra={"category_page": category_page, "category_id": cat_id},
        )

    articles = list(by_key.values())
    articles.sort(key=lambda x: (x.published_at or 0, x.key), reverse=True)
    return articles


def parse_wtu_news_detail(html_text: str, article_url: str) -> dict[str, Any]:
    """Extract full title, publish date, summary lead, and cover image from a news.wtu.edu.cn article page."""
    soup = BeautifulSoup(html_text, "html.parser")

    h1 = soup.select_one("h1")
    title = _clean_text(h1.get_text(" ", strip=True), 180) if h1 else ""

    content_el = soup.select_one(".v_news_content, #vsb_content")
    summary = ""
    cover_url = ""
    if content_el is not None:
        paragraphs: list[str] = []
        for p in content_el.find_all("p"):
            txt = _clean_text(p.get_text(" ", strip=True), 300)
            if len(txt) >= 12:
                paragraphs.append(txt)
                if sum(len(x) for x in paragraphs) >= 140 or len(paragraphs) >= 2:
                    break
        if paragraphs:
            summary = _clean_text(" ".join(paragraphs), 220)
        else:
            summary = _clean_text(content_el.get_text(" ", strip=True), 220)

        for img in content_el.find_all("img"):
            src = (img.get("src") or img.get("data-src") or "").strip()
            if src and not src.startswith("data:"):
                cover_url = urljoin(article_url, src)
                break

    page_text = soup.get_text(" ", strip=True)
    published_at: int | None = None
    m_pub = _WTU_PUB_DATE_RE.search(page_text)
    if m_pub:
        raw_dt = m_pub.group(1)
        if ":" in raw_dt:
            try:
                norm_dt = raw_dt.replace(".", "-").replace("/", "-")
                dt = datetime.strptime(norm_dt, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
                # WTU timestamps are Beijing time (UTC+8)
                published_at = int(dt.timestamp()) - 8 * 3600
            except ValueError:
                published_at = _parse_date(raw_dt)
        else:
            published_at = _parse_date(raw_dt)

    return {
        "title": title,
        "summary": summary,
        "cover_url": cover_url,
        "published_at": published_at,
    }


async def enrich_wtu_news_article(
    session: aiohttp.ClientSession,
    article: Article,
    *,
    proxy: str | None = None,
) -> Article:
    """Fetch a news.wtu.edu.cn detail page to populate full title, summary, and cover image."""
    if "news.wtu.edu.cn/info/" not in (article.url or ""):
        return article
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    try:
        async with session.get(article.url, headers=headers, proxy=proxy) as resp:
            if resp.status >= 400:
                return article
            html_text = await resp.text(errors="replace")
        detail = parse_wtu_news_detail(html_text, article.url)
        if detail["title"]:
            article.title = detail["title"]
        if detail["summary"]:
            article.summary = detail["summary"]
        if detail["cover_url"]:
            article.cover_url = detail["cover_url"]
        if detail["published_at"]:
            article.published_at = detail["published_at"]
    except Exception:
        pass
    return article


async def fetch_wtu_news_portal(
    session: aiohttp.ClientSession,
    *,
    categories: list[str] | tuple[str, ...] = DEFAULT_WTU_NEWS_CATEGORIES,
    account_name: str = "武汉纺织大学新闻文化网",
    proxy: str | None = None,
) -> SourceResult:
    """Crawl configured category listing pages on https://news.wtu.edu.cn/."""
    cats = [str(c).strip().lstrip("/") for c in (categories or DEFAULT_WTU_NEWS_CATEGORIES) if str(c).strip()]
    if not cats:
        cats = list(DEFAULT_WTU_NEWS_CATEGORIES)

    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    merged: dict[str, Article] = {}
    errors: list[str] = []
    ok_pages = 0

    for page in cats:
        url = urljoin(WTU_NEWS_URL, page)
        try:
            async with session.get(url, headers=headers, proxy=proxy) as resp:
                if resp.status >= 400:
                    errors.append(f"{page} HTTP {resp.status}")
                    continue
                html_text = await resp.text(errors="replace")
            ok_pages += 1
            for art in parse_wtu_news_list(
                html_text,
                category_page=page,
                source_id="wtu_news",
                account_name=account_name,
                base_url=url,
            ):
                merged.setdefault(art.key, art)
        except Exception as exc:
            errors.append(f"{page}: {exc}")

    if ok_pages == 0:
        return SourceResult(
            source_id="wtu_news",
            source_name="武汉纺织大学新闻文化网",
            ok=False,
            error="；".join(errors[:3]) or "所有栏目均抓取失败",
        )

    articles = sorted(merged.values(), key=lambda x: (x.published_at or 0, x.key), reverse=True)
    return SourceResult(
        source_id="wtu_news",
        source_name="武汉纺织大学新闻文化网",
        ok=True,
        articles=articles,
        error="；".join(errors[:2]) if errors else "",
    )
