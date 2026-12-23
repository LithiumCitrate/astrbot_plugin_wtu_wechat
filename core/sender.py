from __future__ import annotations

import logging
from typing import Any

import aiohttp

from .formatter import format_markdown, format_plain_text, render_article_card_png
from .models import Article

logger = logging.getLogger(__name__)

# AstrBot platform IDs that use QQ Official Bot API semantics
QQ_OFFICIAL_PLATFORMS = {"qq_official", "qq_official_webhook"}

# Platforms where Markdown formatting generally renders cleanly
MARKDOWN_FRIENDLY_PLATFORMS = {
    "telegram",
    "discord",
    "lark",
    "dingtalk",
    "slack",
    "kook",
    "mattermost",
    "webchat",
}


def extract_platform_from_umo(umo: str) -> str:
    """Extract platform identifier prefix from an AstrBot unified_msg_origin."""
    parts = (umo or "").split(":", 2)
    return parts[0].strip() if parts else ""


def resolve_platform_type(context: Any, umo: str) -> str:
    """Resolve the underlying AstrBot adapter type (e.g. 'qq_official', 'aiocqhttp')."""
    platform_id = extract_platform_from_umo(umo)
    if not platform_id:
        return ""
    try:
        pm = getattr(context, "platform_manager", None)
        if pm is not None:
            for inst in getattr(pm, "platform_insts", []) or []:
                meta = inst.meta()
                if meta.id == platform_id or meta.name == platform_id:
                    return str(meta.name or "").lower()
    except Exception:
        pass
    return platform_id.lower()


async def download_cover_bytes(
    session: aiohttp.ClientSession | None,
    url: str,
    proxy: str | None = None,
    max_bytes: int = 5 * 1024 * 1024,
) -> bytes | None:
    if not session or not url or not url.startswith(("http://", "https://")):
        return None
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": "https://mp.weixin.qq.com/" if "qpic.cn" in url else url,
        }
        async with session.get(url, headers=headers, proxy=proxy) as resp:
            if resp.status >= 400:
                return None
            data = await resp.content.read(max_bytes + 1)
            if len(data) > max_bytes or not data:
                return None
            return data
    except Exception:
        return None


def _build_message_chain(
    plain_text: str,
    *,
    use_markdown: bool | None = None,
    image_bytes: bytes | None = None,
    image_url: str = "",
):
    from astrbot.api.event import MessageChain
    from astrbot.api.message_components import Image, Plain

    comps: list[Any] = []
    if image_bytes:
        comps.append(Image.fromBytes(image_bytes))
    elif image_url:
        comps.append(Image.fromURL(image_url))
    if plain_text:
        comps.append(Plain(plain_text))

    chain = MessageChain(chain=comps)
    if use_markdown is not None:
        # AstrBot MessageChain exposes use_markdown(...) or attribute use_markdown_
        if hasattr(chain, "use_markdown") and callable(getattr(chain, "use_markdown")):
            chain.use_markdown(use_markdown)
        else:
            setattr(chain, "use_markdown_", use_markdown)
    return chain


async def send_article_to_target(
    context: Any,
    umo: str,
    article: Article,
    *,
    http_session: aiohttp.ClientSession | None = None,
    render_mode: str = "auto",
    send_cover_image: bool = True,
    include_link: bool = True,
    tz_offset_hours: float = 8.0,
    proxy: str | None = None,
) -> tuple[bool, str]:
    """Deliver a single Article to one unified_msg_origin with platform-aware formatting.

    Returns (success, error_message).
    """
    platform_type = resolve_platform_type(context, umo)
    is_qq_official = platform_type in QQ_OFFICIAL_PLATFORMS
    mode = (render_mode or "auto").lower()

    if mode == "auto":
        effective_mode = "text" if is_qq_official else (
            "markdown" if platform_type in MARKDOWN_FRIENDLY_PLATFORMS else "text"
        )
    else:
        effective_mode = mode

    cover_bytes: bytes | None = None
    if (send_cover_image or effective_mode == "image") and article.cover_url:
        cover_bytes = await download_cover_bytes(http_session, article.cover_url, proxy=proxy)

    plain_text = format_plain_text(
        article,
        include_link=include_link,
        tz_offset_hours=tz_offset_hours,
    )

    try:
        if effective_mode == "image":
            card_png = render_article_card_png(
                article,
                cover_bytes=cover_bytes,
                include_link=include_link,
                tz_offset_hours=tz_offset_hours,
            )
            if card_png:
                chain = _build_message_chain(
                    "" if is_qq_official else plain_text,
                    use_markdown=False if is_qq_official else None,
                    image_bytes=card_png,
                )
                await context.send_message(umo, chain)
                return True, ""
            # Fallback to text when no CJK font is available
            effective_mode = "text"

        if effective_mode == "markdown":
            md_text = format_markdown(
                article,
                qq_safe=is_qq_official,
                include_link=include_link,
                tz_offset_hours=tz_offset_hours,
            )
            chain = _build_message_chain(
                md_text,
                use_markdown=True,
                image_bytes=cover_bytes if send_cover_image else None,
            )
            try:
                await context.send_message(umo, chain)
                return True, ""
            except Exception as md_err:
                logger.warning(
                    "Markdown send failed for %s (%s), retrying as plain text: %s",
                    umo,
                    platform_type,
                    md_err,
                )

        # Plain text delivery (+ optional cover image with automatic text-only retry)
        if send_cover_image and (cover_bytes or article.cover_url):
            try:
                chain = _build_message_chain(
                    plain_text,
                    use_markdown=False if is_qq_official else None,
                    image_bytes=cover_bytes,
                    image_url="" if cover_bytes else article.cover_url,
                )
                await context.send_message(umo, chain)
                return True, ""
            except Exception as img_err:
                logger.warning(
                    "Image+text send failed for %s (%s), retrying text only: %s",
                    umo,
                    platform_type,
                    img_err,
                )

        text_chain = _build_message_chain(
            plain_text,
            use_markdown=False if is_qq_official else None,
        )
        await context.send_message(umo, text_chain)
        return True, ""
    except Exception as exc:
        return False, str(exc)


async def send_plain_to_target(context: Any, umo: str, text: str) -> tuple[bool, str]:
    """Send a plain text message to one target session (used by /wtu test)."""
    platform_type = resolve_platform_type(context, umo)
    is_qq_official = platform_type in QQ_OFFICIAL_PLATFORMS
    try:
        chain = _build_message_chain(
            text,
            use_markdown=False if is_qq_official else None,
        )
        await context.send_message(umo, chain)
        return True, ""
    except Exception as exc:
        return False, str(exc)
