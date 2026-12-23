from __future__ import annotations

import asyncio
import html as html_lib
import ipaddress
import json
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urljoin, urlparse

import aiohttp
from bs4 import BeautifulSoup

from .models import Article, SourceResult, build_article_key, canonicalize_url

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)

WTU_HOME_URL = "https://www.wtu.edu.cn/"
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

_WTU_INFO_CAT_RE = re.compile(r"/info/(\d+)/(\d+)\.htm", re.I)
_WTU_PUB_DATE_RE = re.compile(r"发布时间[：:]\s*(\d{4}[-./]\d{1,2}[-./]\d{1,2}(?:\s+\d{1,2}:\d{2})?)")

DEFAULT_WTU_NEWS_CATEGORIES: tuple[str, ...] = (
    "xxxw.htm",
    "zhxw1.htm",
    "xsdt.htm",
    "mtbd.htm",
)

_BG_URL_RE = re.compile(r"background-image\s*:\s*url\((['\"]?)([^)'\"]+)\1\)", re.I)
_CN_DATE_RE = re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日")
_ISO_DATE_RE = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _clean_text(raw: str, max_len: int = 240) -> str:
    if not raw:
        return ""
    text = html_lib.unescape(_HTML_TAG_RE.sub(" ", raw))
    text = re.sub(r"\s+", " ", text).strip()
    if max_len > 0 and len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def _parse_any_datetime(value: str | int | float | None) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        ts = int(value)
        return ts if ts > 0 else None

    s = str(value).strip()
    if not s:
        return None
    if s.isdigit():
        ts = int(s)
        if ts > 10_000_000_000:
            ts //= 1000
        return ts if ts > 0 else None

    # RFC 2822 (RSS pubDate)
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except (TypeError, ValueError, IndexError):
        pass

    # ISO 8601 (Atom / JSON Feed)
    try:
        iso = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        pass

    # Chinese date: 2026年12月18日
    m = _CN_DATE_RE.search(s)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            pass

    # Simple YYYY-MM-DD / YYYY.MM.DD
    m = _ISO_DATE_RE.search(s)
    if m:
        try:
            dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
            return int(dt.timestamp())
        except ValueError:
            pass

    return None


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _extract_first_image_from_html(content: str, base_url: str = "") -> str:
    if not content:
        return ""
    soup = BeautifulSoup(content, "html.parser")
    img = soup.find("img")
    if img:
        for attr in ("data-src", "src"):
            val = (img.get(attr) or "").strip()
            if val and not val.startswith("data:"):
                return urljoin(base_url, val) if base_url else val
    return ""


def _validate_feed_url(url: str, allow_private: bool = True) -> str | None:
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "仅支持 http:// 或 https:// 订阅地址"
    if not allow_private:
        host = parsed.hostname.lower()
        if host in ("localhost",):
            return "当前配置不允许访问本机/内网 RSS 地址"
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local:
                return "当前配置不允许访问私有/内网 IP 地址"
        except ValueError:
            pass
    return None


def parse_feed_document(
    payload: str,
    *,
    source_id: str,
    source_name: str,
    account_name: str,
    base_url: str = "",
) -> list[Article]:
    """Parse RSS 2.0, Atom 1.0, or JSON Feed 1.1 text into Article objects."""
    raw = (payload or "").lstrip("\ufeff").strip()
    if not raw:
        return []

    # JSON Feed 1.1
    if raw.startswith("{"):
        data = json.loads(raw)
        feed_title = str(data.get("title") or source_name).strip()
        items = data.get("items") or []
        articles: list[Article] = []
        seen_keys: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            title = _clean_text(str(item.get("title") or ""), max_len=160)
            link = canonicalize_url(str(item.get("url") or item.get("external_url") or ""), base_url)
            guid = str(item.get("id") or "")
            if not title and not link:
                continue
            if not title:
                title = link
            summary_raw = str(item.get("summary") or item.get("content_text") or item.get("content_html") or "")
            summary = _clean_text(summary_raw, max_len=220)
            cover = str(item.get("image") or item.get("banner_image") or "").strip()
            if not cover and item.get("content_html"):
                cover = _extract_first_image_from_html(str(item["content_html"]), base_url)
            published = _parse_any_datetime(item.get("date_published") or item.get("date_modified"))
            key = build_article_key(link, title, guid)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            articles.append(
                Article(
                    key=key,
                    title=title,
                    url=link,
                    source_id=source_id,
                    source_name=feed_title,
                    account_name=account_name or feed_title,
                    summary=summary,
                    cover_url=cover,
                    published_at=published,
                )
            )
        return articles

    # XML (RSS 2.0 / Atom 1.0)
    root = ET.fromstring(raw)
    root_name = _local_name(root.tag)
    articles = []
    seen_keys = set()

    if root_name == "rss" or root_name == "rdf":
        channel = None
        for child in root:
            if _local_name(child.tag) == "channel":
                channel = child
                break
        feed_title = source_name
        item_nodes: list[ET.Element] = []
        if channel is not None:
            for child in channel:
                tag = _local_name(child.tag)
                if tag == "title" and child.text:
                    feed_title = _clean_text(child.text, 80) or source_name
                elif tag == "item":
                    item_nodes.append(child)
        else:
            item_nodes = [el for el in root.iter() if _local_name(el.tag) == "item"]

        for node in item_nodes:
            title = ""
            link = ""
            guid = ""
            desc = ""
            encoded = ""
            cover = ""
            pub_raw = ""
            for child in node:
                tag = _local_name(child.tag)
                txt = (child.text or "").strip()
                if tag == "title" and txt:
                    title = _clean_text(txt, 160)
                elif tag == "link" and txt:
                    link = txt
                elif tag == "guid" and txt:
                    guid = txt
                elif tag == "description" and txt:
                    desc = txt
                elif tag == "encoded" and txt:
                    encoded = txt
                elif tag in ("pubdate", "date", "published", "updated") and txt and not pub_raw:
                    pub_raw = txt
                elif tag == "enclosure":
                    enc_type = (child.attrib.get("type") or "").lower()
                    enc_url = (child.attrib.get("url") or "").strip()
                    if enc_url and enc_type.startswith("image/") and not cover:
                        cover = enc_url
                elif tag in ("content", "thumbnail") and not cover:
                    media_url = (child.attrib.get("url") or "").strip()
                    if media_url:
                        cover = media_url

            norm_link = canonicalize_url(link or (guid if guid.startswith("http") else ""), base_url)
            if not title and not norm_link:
                continue
            if not title:
                title = norm_link
            body_html = desc or encoded
            if not cover:
                cover = _extract_first_image_from_html(body_html, base_url)
            summary = _clean_text(desc or encoded, 220)
            key = build_article_key(norm_link, title, guid)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            articles.append(
                Article(
                    key=key,
                    title=title,
                    url=norm_link,
                    source_id=source_id,
                    source_name=feed_title,
                    account_name=account_name or feed_title,
                    summary=summary,
                    cover_url=cover,
                    published_at=_parse_any_datetime(pub_raw),
                )
            )
        return articles

    if root_name == "feed":
        feed_title = source_name
        for child in root:
            tag = _local_name(child.tag)
            if tag == "title" and child.text:
                feed_title = _clean_text(child.text, 80) or source_name
            elif tag == "entry":
                title = ""
                link = ""
                guid = ""
                summary_raw = ""
                content_raw = ""
                cover = ""
                pub_raw = ""
                for ec in child:
                    etag = _local_name(ec.tag)
                    etxt = (ec.text or "").strip()
                    if etag == "title" and etxt:
                        title = _clean_text(etxt, 160)
                    elif etag == "id" and etxt:
                        guid = etxt
                    elif etag == "link":
                        rel = (ec.attrib.get("rel") or "alternate").lower()
                        href = (ec.attrib.get("href") or "").strip()
                        if href and (rel == "alternate" or not link):
                            link = href
                        if href and (ec.attrib.get("type") or "").startswith("image/") and not cover:
                            cover = href
                    elif etag == "summary" and etxt:
                        summary_raw = etxt
                    elif etag == "content" and etxt:
                        content_raw = etxt
                    elif etag in ("published", "updated") and etxt and (etag == "published" or not pub_raw):
                        pub_raw = etxt
                    elif etag in ("thumbnail",) and not cover:
                        cover = (ec.attrib.get("url") or "").strip()

                norm_link = canonicalize_url(link, base_url)
                if not title and not norm_link:
                    continue
                if not title:
                    title = norm_link
                if not cover:
                    cover = _extract_first_image_from_html(summary_raw or content_raw, base_url)
                key = build_article_key(norm_link, title, guid)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                articles.append(
                    Article(
                        key=key,
                        title=title,
                        url=norm_link,
                        source_id=source_id,
                        source_name=feed_title,
                        account_name=account_name or feed_title,
                        summary=_clean_text(summary_raw or content_raw, 220),
                        cover_url=cover,
                        published_at=_parse_any_datetime(pub_raw),
                    )
                )
        return articles

    raise ValueError(f"无法识别的订阅源格式（根节点: {root.tag}）")


def parse_wtu_homepage_wechat(
    html_text: str,
    *,
    source_id: str = "wtu_site_home",
    source_name: str = "武纺大官网精选公众号",
    account_name: str = "武汉纺织大学",
    base_url: str = WTU_HOME_URL,
) -> list[Article]:
    """Extract curated official WeChat MP articles from www.wtu.edu.cn."""
    soup = BeautifulSoup(html_text, "html.parser")
    by_key: dict[str, Article] = {}

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if "mp.weixin.qq.com" not in href:
            continue

        norm_url = canonicalize_url(href, base_url)
        if not norm_url:
            continue

        # Identify whether this is a dedicated WTU official account card
        p_tag = a.find("p")
        p_text = _clean_text(p_tag.get_text(" ", strip=True), 40) if p_tag else ""
        time_tag = a.find("time")
        time_text = _clean_text(time_tag.get_text(" ", strip=True), 40) if time_tag else ""
        h2_tag = a.find("h2")
        h3_tag = a.find("h3")
        if h2_tag:
            raw_title = _clean_text(h2_tag.get_text(" ", strip=True), 160)
            date_hint = _clean_text(h3_tag.get_text(" ", strip=True), 40) if h3_tag else ""
        elif h3_tag:
            raw_title = _clean_text(h3_tag.get_text(" ", strip=True), 160)
            date_hint = ""
        else:
            raw_title = _clean_text(a.get_text(" ", strip=True), 160)
            date_hint = ""

        # Skip external media reposts (e.g. 〖湖北日报〗) in homepage widget
        if raw_title.startswith("〖") and "武汉纺织大学" not in raw_title:
            continue

        # Skip cards explicitly labelled as another platform
        if p_text and ("微信" not in p_text):
            continue

        # Extract date if present in <time>, <h3> (for <h2> cards), or trailing text
        published_at = _parse_any_datetime(time_text) or _parse_any_datetime(date_hint)
        if published_at is None:
            m_date = _CN_DATE_RE.search(raw_title) or _ISO_DATE_RE.search(raw_title)
            if m_date:
                published_at = _parse_any_datetime(m_date.group(0))
                raw_title = _clean_text(raw_title.replace(m_date.group(0), ""), 160)

        if not raw_title:
            continue

        cover_url = ""
        span = a.find("span", style=True)
        if span:
            m_bg = _BG_URL_RE.search(span.get("style") or "")
            if m_bg:
                cover_url = urljoin(base_url, m_bg.group(2).strip())

        key = build_article_key(norm_url, raw_title)
        existing = by_key.get(key)
        if existing:
            # Merge richer fields across duplicate carousel slides on WTU homepage
            if not existing.published_at and published_at:
                existing.published_at = published_at
            if not existing.cover_url and cover_url:
                existing.cover_url = cover_url
            if (len(raw_title) > len(existing.title) and "…" not in raw_title) or (
                "…" in existing.title and "…" not in raw_title
            ):
                existing.title = raw_title
            continue

        by_key[key] = Article(
            key=key,
            title=raw_title,
            url=norm_url,
            source_id=source_id,
            source_name=source_name,
            account_name=account_name,
            summary="来源：武汉纺织大学官方主页精选微信公众号推文",
            cover_url=cover_url,
            published_at=published_at,
        )

    articles = list(by_key.values())
    articles.sort(key=lambda x: x.published_at or 0, reverse=True)
    return articles


def parse_wtu_news_wechat(
    html_text: str,
    *,
    source_id: str = "wtu_site_news",
    source_name: str = "武纺大新闻网微信链接",
    account_name: str = "武汉纺织大学",
    base_url: str = WTU_NEWS_URL,
) -> list[Article]:
    """Extract mp.weixin.qq.com article links from news.wtu.edu.cn."""
    soup = BeautifulSoup(html_text, "html.parser")
    by_key: dict[str, Article] = {}

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if "mp.weixin.qq.com" not in href:
            continue
        title = _clean_text(a.get_text(" ", strip=True), 160)
        if not title or title.startswith("〖"):
            continue
        norm_url = canonicalize_url(href, base_url)
        if not norm_url:
            continue
        key = build_article_key(norm_url, title)
        if key in by_key:
            continue
        img = a.find("img")
        cover_url = urljoin(base_url, img["src"]) if img and img.get("src") else ""
        by_key[key] = Article(
            key=key,
            title=title,
            url=norm_url,
            source_id=source_id,
            source_name=source_name,
            account_name=account_name,
            summary="来源：武汉纺织大学新闻文化网",
            cover_url=cover_url,
            published_at=None,
        )

    return list(by_key.values())


def parse_mp_appmsg_response(
    data: dict[str, Any],
    *,
    source_id: str = "mp_api",
    source_name: str = "微信公众平台后台",
    account_name: str = "武汉纺织大学",
) -> list[Article]:
    """Parse JSON returned by mp.weixin.qq.com/cgi-bin/appmsg."""
    base_resp = data.get("base_resp") or {}
    ret = base_resp.get("ret", 0)
    if ret != 0:
        err_msg = base_resp.get("err_msg") or f"ret={ret}"
        raise RuntimeError(f"微信公众平台接口错误: {err_msg}（Cookie/Token 可能已失效）")

    articles: list[Article] = []
    seen: set[str] = set()
    for item in data.get("app_msg_list") or []:
        if not isinstance(item, dict):
            continue
        title = _clean_text(str(item.get("title") or ""), 160)
        link = canonicalize_url(str(item.get("link") or ""))
        if not title or not link:
            continue
        key = build_article_key(link, title)
        if key in seen:
            continue
        seen.add(key)
        cover = str(item.get("cover") or "").strip()
        digest = _clean_text(str(item.get("digest") or ""), 220)
        pub_ts = _parse_any_datetime(item.get("update_time") or item.get("create_time"))
        articles.append(
            Article(
                key=key,
                title=title,
                url=link,
                source_id=source_id,
                source_name=source_name,
                account_name=account_name,
                summary=digest,
                cover_url=cover,
                published_at=pub_ts,
            )
        )
    articles.sort(key=lambda x: x.published_at or 0, reverse=True)
    return articles


async def fetch_rss_source(
    session: aiohttp.ClientSession,
    url: str,
    *,
    source_id: str,
    account_name: str = "武汉纺织大学",
    bearer_token: str = "",
    proxy: str | None = None,
    allow_private: bool = True,
) -> SourceResult:
    err = _validate_feed_url(url, allow_private=allow_private)
    if err:
        return SourceResult(source_id=source_id, source_name=url, ok=False, error=err)

    headers = {"User-Agent": DEFAULT_USER_AGENT}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"

    try:
        async with session.get(url, headers=headers, proxy=proxy) as resp:
            if resp.status >= 400:
                return SourceResult(
                    source_id=source_id,
                    source_name=url,
                    ok=False,
                    error=f"HTTP {resp.status}",
                )
            text = await resp.text(errors="replace")
        articles = parse_feed_document(
            text,
            source_id=source_id,
            source_name=url,
            account_name=account_name,
            base_url=url,
        )
        name = articles[0].source_name if articles else url
        return SourceResult(source_id=source_id, source_name=name, ok=True, articles=articles)
    except Exception as exc:
        return SourceResult(source_id=source_id, source_name=url, ok=False, error=str(exc))


async def fetch_wtu_site_source(
    session: aiohttp.ClientSession,
    *,
    include_news: bool = False,
    account_name: str = "武汉纺织大学",
    proxy: str | None = None,
) -> SourceResult:
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    try:
        async with session.get(WTU_HOME_URL, headers=headers, proxy=proxy) as resp:
            if resp.status >= 400:
                return SourceResult(
                    source_id="wtu_site",
                    source_name="武纺大官网精选公众号源",
                    ok=False,
                    error=f"官网 HTTP {resp.status}",
                )
            home_html = await resp.text(errors="replace")

        merged: dict[str, Article] = {}
        for art in parse_wtu_homepage_wechat(home_html, source_id="wtu_site", account_name=account_name):
            merged[art.key] = art

        if include_news:
            try:
                async with session.get(WTU_NEWS_URL, headers=headers, proxy=proxy) as nresp:
                    if nresp.status < 400:
                        news_html = await nresp.text(errors="replace")
                        for art in parse_wtu_news_wechat(
                            news_html, source_id="wtu_site", account_name=account_name
                        ):
                            merged.setdefault(art.key, art)
            except Exception:
                # News page failure should not fail the primary homepage source
                pass

        articles = sorted(merged.values(), key=lambda x: x.published_at or 0, reverse=True)
        return SourceResult(
            source_id="wtu_site",
            source_name="武纺大官网精选公众号源",
            ok=True,
            articles=articles,
        )
    except Exception as exc:
        return SourceResult(
            source_id="wtu_site",
            source_name="武纺大官网精选公众号源",
            ok=False,
            error=str(exc),
        )


async def fetch_mp_api_source(
    session: aiohttp.ClientSession,
    *,
    cookie: str,
    token: str,
    account_name: str = "武汉纺织大学",
    fakeid: str = "",
    count: int = 10,
    proxy: str | None = None,
) -> SourceResult:
    if not cookie.strip() or not token.strip():
        return SourceResult(
            source_id="mp_api",
            source_name="微信公众平台后台",
            ok=False,
            error="未配置 mp_api_cookie 或 mp_api_token",
        )

    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Cookie": cookie.strip(),
        "Referer": "https://mp.weixin.qq.com/",
    }
    resolved_fakeid = fakeid.strip()

    try:
        if not resolved_fakeid:
            params = {
                "action": "search_biz",
                "begin": "0",
                "count": "5",
                "query": account_name,
                "token": token.strip(),
                "lang": "zh_CN",
                "f": "json",
                "ajax": "1",
            }
            async with session.get(
                "https://mp.weixin.qq.com/cgi-bin/searchbiz",
                params=params,
                headers=headers,
                proxy=proxy,
            ) as resp:
                if resp.status >= 400:
                    return SourceResult(
                        source_id="mp_api",
                        source_name="微信公众平台后台",
                        ok=False,
                        error=f"searchbiz HTTP {resp.status}",
                    )
                sdata = await resp.json(content_type=None)
            base_resp = sdata.get("base_resp") or {}
            if base_resp.get("ret", 0) != 0:
                return SourceResult(
                    source_id="mp_api",
                    source_name="微信公众平台后台",
                    ok=False,
                    error=f"searchbiz 错误: {base_resp.get('err_msg') or base_resp.get('ret')}",
                )
            biz_list = sdata.get("list") or []
            if not biz_list:
                return SourceResult(
                    source_id="mp_api",
                    source_name="微信公众平台后台",
                    ok=False,
                    error=f"未搜索到公众号：{account_name}",
                )
            exact = next(
                (b for b in biz_list if (b.get("nickname") or "").strip() == account_name.strip()),
                biz_list[0],
            )
            resolved_fakeid = str(exact.get("fakeid") or "").strip()
            if not resolved_fakeid:
                return SourceResult(
                    source_id="mp_api",
                    source_name="微信公众平台后台",
                    ok=False,
                    error=f"公众号 {account_name} 缺少 fakeid",
                )
            await asyncio.sleep(0.5)

        params = {
            "action": "list_ex",
            "begin": "0",
            "count": str(max(1, min(20, int(count)))),
            "fakeid": resolved_fakeid,
            "type": "9",
            "query": "",
            "token": token.strip(),
            "lang": "zh_CN",
            "f": "json",
            "ajax": "1",
        }
        async with session.get(
            "https://mp.weixin.qq.com/cgi-bin/appmsg",
            params=params,
            headers=headers,
            proxy=proxy,
        ) as resp:
            if resp.status >= 400:
                return SourceResult(
                    source_id="mp_api",
                    source_name="微信公众平台后台",
                    ok=False,
                    error=f"appmsg HTTP {resp.status}",
                )
            data = await resp.json(content_type=None)

        articles = parse_mp_appmsg_response(
            data,
            source_id="mp_api",
            source_name=f"微信公众平台({account_name})",
            account_name=account_name,
        )
        return SourceResult(
            source_id="mp_api",
            source_name=f"微信公众平台({account_name})",
            ok=True,
            articles=articles,
            resolved_fakeid=resolved_fakeid,
        )
    except Exception as exc:
        return SourceResult(
            source_id="mp_api",
            source_name="微信公众平台后台",
            ok=False,
            error=str(exc),
        )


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

        # Locate publish date near parent node
        published_at: int | None = None
        parent = a.parent
        for _ in range(2):
            if parent is None:
                break
            pt = _clean_text(parent.get_text(" ", strip=True), 200)
            m_date = _ISO_DATE_RE.search(pt)
            if m_date:
                published_at = _parse_any_datetime(m_date.group(0))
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
            summary="",
            cover_url="",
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
        # Pick the first meaningful paragraph as summary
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
                dt = datetime.strptime(raw_dt, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
                # WTU timestamps are Beijing time (UTC+8)
                published_at = int(dt.timestamp()) - 8 * 3600
            except ValueError:
                published_at = _parse_any_datetime(raw_dt)
        else:
            published_at = _parse_any_datetime(raw_dt)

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


def make_source_id_for_rss(url: str) -> str:
    import hashlib

    return f"rss:{hashlib.sha256(url.strip().encode('utf-8')).hexdigest()[:12]}"


def now_ts() -> int:
    return int(time.time())
