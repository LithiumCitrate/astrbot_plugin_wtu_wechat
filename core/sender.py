from __future__ import annotations

import asyncio
import io
from typing import Any

import aiohttp

from astrbot.api import logger

from .formatter import format_markdown, format_plain_text, render_article_card_png
from .models import Article

# AstrBot platform IDs that use QQ Official Bot API semantics
QQ_OFFICIAL_PLATFORMS = {"qq_official", "qq_official_webhook"}

# Platforms where Markdown formatting generally renders cleanly
MARKDOWN_FRIENDLY_PLATFORMS = {
    "qq_official",
    "qq_official_webhook",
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


def parse_umo(umo: str) -> tuple[str, str, str]:
    """Parse AstrBot unified_msg_origin into (platform_id, message_type, session_id)."""
    parts = (umo or "").split(":", 2)
    if len(parts) != 3:
        return "", "", ""
    return parts[0].strip(), parts[1].strip(), parts[2].strip()


def _find_platform_inst(context: Any, platform_id: str) -> Any | None:
    if not platform_id:
        return None
    try:
        pm = getattr(context, "platform_manager", None)
        if pm is not None:
            for inst in getattr(pm, "platform_insts", []) or []:
                meta = inst.meta()
                if meta.id == platform_id or meta.name == platform_id:
                    return inst
    except Exception:
        pass
    return None


def resolve_platform_type(context: Any, umo: str) -> str:
    """Resolve the underlying AstrBot adapter type (e.g. 'qq_official', 'aiocqhttp')."""
    platform_id = extract_platform_from_umo(umo)
    if not platform_id:
        return ""
    inst = _find_platform_inst(context, platform_id)
    if inst is not None:
        try:
            return str(inst.meta().name or "").lower()
        except Exception:
            pass
    return platform_id.lower()


def can_send_to_target(context: Any, umo: str) -> tuple[bool, str]:
    """Preflight check before calling context.send_message(umo, ...).

    Catches malformed UMOs and AstrBot's QQOfficial adapter silently skipping
    group proactive sends when no passive msg_id is cached.
    """
    platform_id, msg_type, session_id = parse_umo(umo)
    if not platform_id or not msg_type or not session_id:
        return False, f"不合法的 session 字符串（需为 平台ID:消息类型:会话ID）: {umo}"

    inst = _find_platform_inst(context, platform_id)
    if inst is None:
        return True, ""

    platform_type = ""
    try:
        platform_type = str(inst.meta().name or "").lower()
    except Exception:
        return True, ""

    if platform_type in QQ_OFFICIAL_PLATFORMS and msg_type == "GroupMessage":
        allow_proactive = bool(getattr(inst, "_allow_group_proactive_send", False))
        scene_map = getattr(inst, "_session_scene", None)
        scene = scene_map.get(session_id) if isinstance(scene_map, dict) else None
        msg_id_map = getattr(inst, "_session_last_message_id", None)
        cached_msg_id = msg_id_map.get(session_id) if isinstance(msg_id_map, dict) else None
        if not cached_msg_id and not (scene == "group" and allow_proactive):
            return False, "QQ官方群聊缺少缓存 msg_id，已加入待补发队列（群内发言后自动补发）"

    return True, ""


def normalize_cover_image(
    data: bytes,
    *,
    max_width: int = 1280,
    quality: int = 85,
) -> bytes | None:
    """Validate and transcode cover bytes to a clean baseline RGB JPEG.

    Fixes palette-mode PNGs, alpha channels, oversized dimensions, and strips
    broken/non-image payloads before uploading to IM gateways.
    """
    if not data:
        return None
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return data

    try:
        with Image.open(io.BytesIO(data)) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode in ("RGBA", "LA", "PA"):
                bg = Image.new("RGB", im.size, (255, 255, 255))
                rgba = im.convert("RGBA")
                bg.paste(rgba, mask=rgba.split()[-1])
                im = bg
            elif im.mode != "RGB":
                im = im.convert("RGB")
            if max_width > 0 and im.width > max_width:
                target_h = max(1, int(im.height * (max_width / im.width)))
                im = im.resize((max_width, target_h), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            im.save(out, format="JPEG", quality=quality, optimize=True, progressive=False)
            return out.getvalue()
    except Exception as exc:
        logger.warning("Failed to normalize cover image (%d bytes): %s", len(data), exc)
        return None


async def download_cover_bytes(
    session: aiohttp.ClientSession | None,
    url: str,
    proxy: str | None = None,
    max_bytes: int = 5 * 1024 * 1024,
) -> bytes | None:
    """Download complete cover image bytes without aiohttp partial-read truncation."""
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
            content_len = resp.headers.get("Content-Length")
            if content_len and content_len.isdigit() and int(content_len) > max_bytes:
                return None
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.content.iter_chunked(65536):
                total += len(chunk)
                if total > max_bytes:
                    return None
                chunks.append(chunk)
            data = b"".join(chunks)
            return data or None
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
    prefetched_cover: bytes | None = None,
) -> tuple[bool, str]:
    """Deliver a single Article to one unified_msg_origin with platform-aware formatting.

    Returns (success, error_message).
    """
    ok_pre, pre_err = can_send_to_target(context, umo)
    if not ok_pre:
        return False, pre_err

    platform_type = resolve_platform_type(context, umo)
    is_qq_official = platform_type in QQ_OFFICIAL_PLATFORMS
    mode = (render_mode or "auto").lower()

    if mode == "auto":
        effective_mode = "markdown" if platform_type in MARKDOWN_FRIENDLY_PLATFORMS else "text"
    else:
        effective_mode = mode

    cover_bytes: bytes | None = None
    if send_cover_image or effective_mode == "image":
        if prefetched_cover is not None:
            cover_bytes = prefetched_cover
        elif article.cover_url:
            raw_cover = await download_cover_bytes(http_session, article.cover_url, proxy=proxy)
            if raw_cover:
                cover_bytes = await asyncio.to_thread(normalize_cover_image, raw_cover)

    plain_text = format_plain_text(
        article,
        include_link=include_link,
        tz_offset_hours=tz_offset_hours,
    )

    try:
        if effective_mode == "image":
            card_png = await asyncio.to_thread(
                render_article_card_png,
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
            effective_mode = "text"

        if effective_mode == "markdown":
            md_text = format_markdown(
                article,
                qq_safe=is_qq_official,
                include_link=include_link,
                tz_offset_hours=tz_offset_hours,
            )
            # AstrBot's QQOfficial adapter forces msg_type=7 and strips markdown
            # when an image is in the same MessageChain. Send cover separately first.
            if is_qq_official and send_cover_image and cover_bytes:
                img_chain = _build_message_chain(
                    "",
                    use_markdown=False,
                    image_bytes=cover_bytes,
                )
                try:
                    await context.send_message(umo, img_chain)
                except Exception as img_err:
                    logger.warning(
                        "Cover image send failed for %s (%s), continuing with markdown: %s",
                        umo,
                        platform_type,
                        img_err,
                    )
                md_chain = _build_message_chain(md_text, use_markdown=True)
            else:
                md_chain = _build_message_chain(
                    md_text,
                    use_markdown=True,
                    image_bytes=cover_bytes if (send_cover_image and not is_qq_official) else None,
                )

            try:
                await context.send_message(umo, md_chain)
                return True, ""
            except Exception as md_err:
                logger.warning(
                    "Markdown send failed for %s (%s), retrying as plain text: %s",
                    umo,
                    platform_type,
                    md_err,
                )
                # Plain text fallback (do not re-send cover image if already sent above)
                text_chain = _build_message_chain(
                    plain_text,
                    use_markdown=False if is_qq_official else None,
                )
                await context.send_message(umo, text_chain)
                return True, ""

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
    ok_pre, pre_err = can_send_to_target(context, umo)
    if not ok_pre:
        return False, pre_err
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
