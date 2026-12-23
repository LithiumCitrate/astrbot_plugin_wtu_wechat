from __future__ import annotations

import io
import os
import re
from typing import Iterable

from .models import Article

# Characters that break Markdown links or QQ Official Markdown subset
_MD_ESCAPE_RE = re.compile(r"([\[\]()*_`~<>#])")

_FONT_CANDIDATES: tuple[str, ...] = (
    # Linux common CJK fonts
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/arphic/uming.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    # Windows
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsun.ttc",
    # macOS
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
)


def sanitize_single_line(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def escape_qq_md_title(text: str) -> str:
    s = sanitize_single_line(text)
    replacements = {
        "[": "［",
        "]": "］",
        "(": "（",
        ")": "）",
        "*": "＊",
        "_": "＿",
        "`": "｀",
        "~": "～",
        "#": "＃",
    }
    for src, dst in replacements.items():
        s = s.replace(src, dst)
    return s


def format_plain_text(
    article: Article,
    *,
    include_link: bool = True,
    tz_offset_hours: float = 8.0,
) -> str:
    tag = f" · {article.source_name}" if article.source_name else ""
    lines: list[str] = [f"【{article.account_name}{tag}】"]
    lines.append(sanitize_single_line(article.title))

    time_str = article.display_time(tz_offset_hours)
    if time_str:
        lines.append(f"发布时间：{time_str}")

    if article.summary and article.summary.strip():
        lines.append("")
        lines.append(article.summary.strip())

    if include_link and article.url:
        lines.append("")
        lines.append(f"原文链接：{article.url}")

    return "\n".join(lines)


def format_markdown(
    article: Article,
    *,
    qq_safe: bool = False,
    include_link: bool = True,
    tz_offset_hours: float = 8.0,
) -> str:
    title = escape_qq_md_title(article.title) if qq_safe else sanitize_single_line(article.title)
    account = sanitize_single_line(article.account_name)
    cat = f" · {sanitize_single_line(article.source_name)}" if article.source_name else ""
    time_str = article.display_time(tz_offset_hours)

    lines: list[str] = [f"## {account}{cat}"]
    if include_link and article.url:
        lines.append(f"### [{title}](<{article.url}>)")
    else:
        lines.append(f"### {title}")

    if time_str:
        lines.append(f"发布时间：{time_str}")

    if article.summary and article.summary.strip():
        summary = article.summary.strip()
        if qq_safe:
            summary = _MD_ESCAPE_RE.sub(r"\\\1", summary)
        lines.append("")
        lines.append(summary)

    if include_link and article.url:
        lines.append("")
        lines.append(f"原文：[点击阅读全文](<{article.url}>)")

    return "\n".join(lines)


def format_latest_list(
    articles: Iterable[Article],
    *,
    include_link: bool = True,
    tz_offset_hours: float = 8.0,
) -> str:
    items = list(articles)
    if not items:
        return "暂未获取到推文。"
    lines: list[str] = [f"最近 {len(items)} 条【{items[0].account_name}】推文："]
    for idx, art in enumerate(items, 1):
        t = art.display_time(tz_offset_hours)
        header = f"{idx}. {sanitize_single_line(art.title)}"
        if t:
            header += f"（{t}）"
        lines.append(header)
        if include_link and art.url:
            lines.append(f"   {art.url}")
    return "\n".join(lines)


def _find_cjk_font() -> str | None:
    for path in _FONT_CANDIDATES:
        if os.path.exists(path):
            return path
    return None


def _wrap_text(text: str, draw, font, max_width: int, max_lines: int = 4) -> list[str]:
    if not text:
        return []
    lines: list[str] = []
    cur = ""
    for ch in text:
        if ch == "\n":
            lines.append(cur)
            cur = ""
            if len(lines) >= max_lines:
                break
            continue
        candidate = cur + ch
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if bbox[2] - bbox[0] <= max_width or not cur:
            cur = candidate
        else:
            lines.append(cur)
            cur = ch
            if len(lines) >= max_lines:
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    elif cur and lines:
        last = lines[-1]
        if len(last) > 1:
            lines[-1] = last[:-1] + "…"
    return lines


def render_article_card_png(
    article: Article,
    *,
    cover_bytes: bytes | None = None,
    include_link: bool = True,
    tz_offset_hours: float = 8.0,
) -> bytes | None:
    """Render a clean PNG summary card using Pillow.

    Returns None when Pillow or a CJK font is unavailable so callers can
    gracefully fall back to text delivery.
    """
    font_path = _find_cjk_font()
    if not font_path:
        return None

    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return None

    width = 900
    pad = 44
    inner_w = width - pad * 2

    font_badge = ImageFont.truetype(font_path, 22)
    font_title = ImageFont.truetype(font_path, 36)
    font_meta = ImageFont.truetype(font_path, 22)
    font_body = ImageFont.truetype(font_path, 26)
    font_footer = ImageFont.truetype(font_path, 19)

    tmp_img = Image.new("RGB", (width, 100), (247, 249, 252))
    tmp_draw = ImageDraw.Draw(tmp_img)

    title_lines = _wrap_text(sanitize_single_line(article.title), tmp_draw, font_title, inner_w, max_lines=3)
    summary_lines = _wrap_text(
        sanitize_single_line(article.summary), tmp_draw, font_body, inner_w, max_lines=4
    )
    link_lines = (
        _wrap_text(article.url, tmp_draw, font_footer, inner_w, max_lines=2)
        if include_link and article.url
        else []
    )

    cover_img = None
    cover_h = 0
    if cover_bytes:
        try:
            raw_cover = Image.open(io.BytesIO(cover_bytes)).convert("RGB")
            ratio = inner_w / max(1, raw_cover.width)
            target_h = min(420, int(raw_cover.height * ratio))
            cover_img = raw_cover.resize((inner_w, max(160, target_h)))
            cover_h = cover_img.height + 24
        except Exception:
            cover_img = None
            cover_h = 0

    height = (
        108  # top accent + header badge
        + cover_h
        + len(title_lines) * 48
        + 42  # meta line
        + (len(summary_lines) * 38 + 18 if summary_lines else 0)
        + (len(link_lines) * 28 + 34 if link_lines else 16)
        + 56  # bottom margin & brand line
    )

    canvas = Image.new("RGB", (width, max(320, height)), (244, 247, 251))
    draw = ImageDraw.Draw(canvas)

    # White rounded-ish card container
    card_margin = 20
    draw.rounded_rectangle(
        (card_margin, card_margin, width - card_margin, canvas.height - card_margin),
        radius=20,
        fill=(255, 255, 255),
        outline=(226, 232, 240),
        width=2,
    )
    # WTU navy accent bar
    draw.rectangle(
        (card_margin + 24, card_margin + 22, width - card_margin - 24, card_margin + 28),
        fill=(15, 76, 129),
    )

    y = 66
    badge_suffix = f" · {sanitize_single_line(article.source_name)}" if article.source_name else ""
    badge_text = f"  {sanitize_single_line(article.account_name)}{badge_suffix}  "
    bbox = draw.textbbox((0, 0), badge_text, font=font_badge)
    bw = bbox[2] - bbox[0]
    draw.rounded_rectangle((pad, y, pad + bw + 8, y + 36), radius=8, fill=(232, 241, 250))
    draw.text((pad + 4, y + 5), badge_text, font=font_badge, fill=(15, 76, 129))
    y += 52

    if cover_img is not None:
        canvas.paste(cover_img, (pad, y))
        y += cover_img.height + 24

    for line in title_lines:
        draw.text((pad, y), line, font=font_title, fill=(15, 23, 42))
        y += 48

    time_str = article.display_time(tz_offset_hours)
    meta_parts = [p for p in [time_str, article.source_name] if p]
    if meta_parts:
        draw.text((pad, y + 4), "  |  ".join(meta_parts), font=font_meta, fill=(100, 116, 139))
    y += 42

    if summary_lines:
        y += 6
        for line in summary_lines:
            draw.text((pad, y), line, font=font_body, fill=(51, 65, 85))
            y += 38
        y += 12

    if link_lines:
        draw.line((pad, y, width - pad, y), fill=(226, 232, 240), width=1)
        y += 14
        draw.text((pad, y), "原文链接：", font=font_footer, fill=(100, 116, 139))
        y += 26
        for line in link_lines:
            draw.text((pad, y), line, font=font_footer, fill=(37, 99, 235))
            y += 26

    footer_y = canvas.height - 52
    draw.text(
        (pad, footer_y),
        "Powered by AstrBot · astrbot_plugin_wtu_wechat",
        font=font_footer,
        fill=(148, 163, 184),
    )

    out = io.BytesIO()
    canvas.save(out, format="PNG")
    return out.getvalue()
