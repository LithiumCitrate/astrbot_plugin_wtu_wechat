from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse, urlunparse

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

    return urlunparse((parsed.scheme, host, parsed.path, parsed.params, parsed.query, ""))


def build_article_key(url: str, title: str = "", guid: str = "") -> str:
    """Compute a stable deduplication key for an article."""
    norm = canonicalize_url(url)
    if norm:
        parsed = urlparse(norm)
        if parsed.netloc.lower() == "news.wtu.edu.cn":
            m_news = _WTU_NEWS_INFO_RE.match(parsed.path)
            if m_news:
                return f"wtunews:{m_news.group(1)}:{m_news.group(2)}"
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
        tz = timezone(timedelta(hours=float(tz_offset_hours)))
        dt = datetime.fromtimestamp(float(ts), tz=tz)
        return dt.strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return ""


@dataclass(slots=True)
class Article:
    """Normalized representation of a campus news article."""

    key: str
    title: str
    url: str
    source_id: str
    source_name: str
    account_name: str = "武汉纺织大学新闻文化网"
    summary: str = ""
    cover_url: str = ""
    published_at: int | None = None
    extra: dict[str, str] = field(default_factory=dict)

    def display_time(self, tz_offset_hours: float = 8.0) -> str:
        return format_timestamp(self.published_at, tz_offset_hours)


@dataclass(slots=True)
class SourceResult:
    """Result returned by fetching the news portal."""

    source_id: str
    source_name: str
    ok: bool
    articles: list[Article] = field(default_factory=list)
    error: str = ""
