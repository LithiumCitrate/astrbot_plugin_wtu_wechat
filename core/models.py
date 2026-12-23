from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse


_WECHAT_SHORT_RE = re.compile(r"^/s/([A-Za-z0-9_-]+)")
_WTU_NEWS_INFO_RE = re.compile(r"^/info/(\d+)/(\d+)\.htm$", re.I)


def canonicalize_url(raw_url: str, base_url: str = "") -> str:
    """Normalize article URLs so duplicate links share the same identity."""
    url = (raw_url or "").strip()
    if not url:
        return ""
    if base_url:
        url = urljoin(base_url, url)
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return ""

    host = parsed.netloc.lower()
    if host == "news.wtu.edu.cn":
        m_news = _WTU_NEWS_INFO_RE.match(parsed.path)
        if m_news:
            return f"https://news.wtu.edu.cn/info/{m_news.group(1)}/{m_news.group(2)}.htm"

    if host == "mp.weixin.qq.com":
        # Prefer HTTPS for WeChat article links
        scheme = "https"
        m = _WECHAT_SHORT_RE.match(parsed.path)
        if m:
            return f"https://mp.weixin.qq.com/s/{m.group(1)}"
        qs = parse_qs(parsed.query)
        biz = qs.get("__biz", [""])[0]
        mid = qs.get("mid", [""])[0]
        idx = qs.get("idx", ["1"])[0]
        sn = qs.get("sn", [""])[0]
        if biz and mid:
            kept = f"__biz={biz}&mid={mid}&idx={idx}"
            if sn:
                kept += f"&sn={sn}"
            return f"{scheme}://mp.weixin.qq.com/s?{kept}"

    # Generic cleanup: strip fragments and common tracking params
    return urlunparse((parsed.scheme, host, parsed.path, parsed.params, parsed.query, ""))


def build_article_key(url: str, title: str = "", guid: str = "") -> str:
    """Compute a stable deduplication key for an article."""
    norm = canonicalize_url(url)
    if norm:
        parsed = urlparse(norm)
        host = parsed.netloc.lower()
        if host == "news.wtu.edu.cn":
            m_news = _WTU_NEWS_INFO_RE.match(parsed.path)
            if m_news:
                return f"wtunews:{m_news.group(1)}:{m_news.group(2)}"
        if host == "mp.weixin.qq.com":
            m = _WECHAT_SHORT_RE.match(parsed.path)
            if m:
                return f"wx:s:{m.group(1)}"
            qs = parse_qs(parsed.query)
            biz = qs.get("__biz", [""])[0]
            mid = qs.get("mid", [""])[0]
            idx = qs.get("idx", ["1"])[0]
            if biz and mid:
                return f"wx:{biz}:{mid}:{idx}"
        return f"url:{hashlib.sha256(norm.encode('utf-8')).hexdigest()[:24]}"

    if guid:
        return f"guid:{hashlib.sha256(guid.strip().encode('utf-8')).hexdigest()[:24]}"

    fallback = (title or "").strip()
    return f"title:{hashlib.sha256(fallback.encode('utf-8')).hexdigest()[:24]}"


def format_timestamp(ts: int | float | None, tz_offset_hours: float = 8.0) -> str:
    """Format a UTC unix timestamp into a human-readable local time string."""
    if not ts:
        return ""
    try:
        from datetime import timedelta

        tz = timezone(timedelta(hours=float(tz_offset_hours)))
        dt = datetime.fromtimestamp(float(ts), tz=tz)
        return dt.strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


@dataclass(slots=True)
class Article:
    """Normalized representation of a WeChat Official Account article."""

    key: str
    title: str
    url: str
    source_id: str
    source_name: str
    account_name: str = "武汉纺织大学"
    summary: str = ""
    cover_url: str = ""
    published_at: int | None = None
    extra: dict[str, str] = field(default_factory=dict)

    def display_time(self, tz_offset_hours: float = 8.0) -> str:
        return format_timestamp(self.published_at, tz_offset_hours)


@dataclass(slots=True)
class SourceResult:
    """Result returned by fetching a single source."""

    source_id: str
    source_name: str
    ok: bool
    articles: list[Article] = field(default_factory=list)
    error: str = ""
    resolved_fakeid: str = ""
