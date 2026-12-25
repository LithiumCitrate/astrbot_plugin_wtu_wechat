from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

from .core.filters import (
    DEFAULT_POLITICAL_KEYWORDS,
    classify_political_with_llm,
    match_political_keyword,
)
from .core.formatter import format_latest_list
from .core.models import Article, SourceResult, format_timestamp
from .core.sender import (
    can_send_to_target,
    download_cover_bytes,
    extract_platform_from_umo,
    normalize_cover_image,
    parse_umo,
    send_article_to_target,
    send_plain_to_target,
)
from .core.sources import (
    DEFAULT_WTU_NEWS_CATEGORIES,
    enrich_wtu_news_article,
    fetch_wtu_news_portal,
    find_similar_title,
    is_media_repost_title,
)
from .core.store import PluginStore

PLUGIN_NAME = "astrbot_plugin_wtu_wechat"


class WtuWechatForwarderPlugin(Star):
    """Forward non-political news from news.wtu.edu.cn to whitelisted multi-platform chats."""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config: dict[str, Any] = config if config is not None else {}
        data_dir = str(StarTools.get_data_dir(PLUGIN_NAME))
        os.makedirs(data_dir, exist_ok=True)
        self.store = PluginStore(os.path.join(data_dir, "state.db"))

        self._poll_lock = asyncio.Lock()
        self._flush_lock = asyncio.Lock()
        self._bg_task: asyncio.Task[None] | None = None
        self._flush_tasks: dict[str, asyncio.Task[None]] = {}
        self._pending_umos: set[str] = self.store.pending_umos()
        self._stopping = False
        self._last_poll_at: float = 0.0

    async def initialize(self) -> None:
        self._stopping = False
        st = self.store.get_source_state("wtu_news")
        if st and st.get("last_check_at"):
            try:
                self._last_poll_at = float(st["last_check_at"])
            except (TypeError, ValueError):
                self._last_poll_at = 0.0

        pruned = self.store.prune_deliveries(max_age_days=30)
        if pruned > 0:
            logger.info("[%s] 已清理 %d 条超过 30 天的历史投递记录", PLUGIN_NAME, pruned)

        whitelist = self._get_whitelist()
        invalid_umos = self._invalid_whitelist_entries(whitelist)
        if invalid_umos:
            logger.warning(
                "[%s] 检测到 %d 个格式无效的白名单会话（需为 平台ID:消息类型:会话ID）：%s",
                PLUGIN_NAME,
                len(invalid_umos),
                ", ".join(invalid_umos[:5]),
            )

        self._bg_task = asyncio.create_task(self._scheduler_loop(), name="wtu_news_scheduler")
        last_check_str = format_timestamp(self._last_poll_at, self._tz_offset()) if self._last_poll_at else "无"
        logger.info(
            "[%s] 已启动：来源=%s，政治过滤=%s（LLM=%s），轮询间隔=%d分钟，白名单=%d个（上次检查：%s）",
            PLUGIN_NAME,
            self._account_name(),
            "开" if bool(self.config.get("filter_political_enabled", True)) else "关",
            "开" if bool(self.config.get("use_llm_political_filter", False)) else "关",
            self._poll_interval_minutes(),
            len(whitelist),
            last_check_str,
        )

    async def terminate(self) -> None:
        self._stopping = True
        if self._bg_task and not self._bg_task.done():
            self._bg_task.cancel()
            try:
                await self._bg_task
            except asyncio.CancelledError:
                pass
        for task in list(self._flush_tasks.values()):
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._flush_tasks.clear()
        self.store.close()
        logger.info("[%s] 已停止", PLUGIN_NAME)

    # --- Config helpers ---

    def _account_name(self) -> str:
        return str(self.config.get("account_name") or "武汉纺织大学新闻文化网").strip() or "武汉纺织大学新闻文化网"

    def _poll_interval_minutes(self) -> int:
        try:
            val = int(self.config.get("poll_interval_minutes", 60))
        except (TypeError, ValueError):
            val = 60
        return max(5, val)

    def _initial_delay_seconds(self) -> int:
        try:
            val = int(self.config.get("initial_delay_seconds", 45))
        except (TypeError, ValueError):
            val = 45
        return max(0, min(600, val))

    def _tz_offset(self) -> float:
        try:
            return float(self.config.get("timezone_offset_hours", 8.0))
        except (TypeError, ValueError):
            return 8.0

    def _timeout_seconds(self) -> int:
        try:
            val = int(self.config.get("request_timeout_seconds", 20))
        except (TypeError, ValueError):
            val = 20
        return max(5, min(120, val))

    def _max_push_per_round(self) -> int:
        try:
            val = int(self.config.get("max_push_per_round", 5))
        except (TypeError, ValueError):
            val = 5
        return max(1, min(30, val))

    def _dedup_retention(self) -> int:
        try:
            val = int(self.config.get("dedup_retention", 1000))
        except (TypeError, ValueError):
            val = 1000
        return max(100, min(10000, val))

    def _proxy(self) -> str | None:
        raw = str(self.config.get("http_proxy") or "").strip()
        return raw or None

    def _news_categories(self) -> list[str]:
        raw = self.config.get("wtu_news_categories")
        if isinstance(raw, list) and raw:
            cleaned = [str(x).strip() for x in raw if str(x).strip()]
            if cleaned:
                return cleaned
        return list(DEFAULT_WTU_NEWS_CATEGORIES)

    def _effective_political_keywords(self) -> list[str]:
        merged: list[str] = list(DEFAULT_POLITICAL_KEYWORDS)
        extra = self.config.get("political_exclude_keywords")
        if isinstance(extra, list):
            for kw in extra:
                s = str(kw).strip()
                if s and s not in merged:
                    merged.append(s)
        return merged

    def _get_whitelist(self) -> list[str]:
        cfg_list = self.config.get("whitelist_sessions")
        if not isinstance(cfg_list, list):
            cfg_list = []
        return self.store.merged_whitelist([str(x) for x in cfg_list])

    @staticmethod
    def _is_valid_umo(umo: str) -> bool:
        platform_id, msg_type, session_id = parse_umo(umo)
        return bool(platform_id and msg_type and session_id)

    def _invalid_whitelist_entries(self, whitelist: list[str] | None = None) -> list[str]:
        items = whitelist if whitelist is not None else self._get_whitelist()
        return [u for u in items if not self._is_valid_umo(u)]

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        if not bool(self.config.get("admin_only_manage", True)):
            return True
        if hasattr(event, "is_admin"):
            try:
                return bool(event.is_admin())
            except Exception:
                pass
        return False

    async def _check_political(self, article: Article, *, allow_llm: bool = True) -> tuple[bool, str]:
        if not bool(self.config.get("filter_political_enabled", True)):
            return False, ""
        matched_kw = match_political_keyword(
            article.title,
            article.summary,
            keywords=self._effective_political_keywords(),
        )
        if matched_kw:
            return True, f"命中关键词：{matched_kw}"
        if allow_llm and bool(self.config.get("use_llm_political_filter", False)):
            is_pol, reason = await classify_political_with_llm(
                self.context,
                article.title,
                article.summary,
                provider_id=str(self.config.get("llm_filter_provider_id") or "").strip(),
            )
            if is_pol is True:
                return True, reason
        return False, ""

    # --- Fetching & Scheduling ---

    def _create_http_session(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self._timeout_seconds()),
        )

    async def _fetch_portal(self, session: aiohttp.ClientSession) -> SourceResult:
        return await fetch_wtu_news_portal(
            session,
            categories=self._news_categories(),
            account_name=self._account_name(),
            proxy=self._proxy(),
        )

    async def _flush_pending_deliveries(
        self,
        session: aiohttp.ClientSession,
        *,
        umo: str | None = None,
        max_per_target: int = 5,
    ) -> dict[str, int]:
        """Deliver queued pending articles per target UMO, with cover reuse and deferral."""
        stats = {"send_ok": 0, "send_fail": 0, "deferred": 0, "pushed_articles": 0}
        if self._flush_lock.locked():
            return stats

        async with self._flush_lock:
            rows = self.store.list_pending_deliveries(umo=umo, limit=max(50, max_per_target * 20))
            if not rows:
                self._pending_umos = self.store.pending_umos()
                return stats

            render_mode = str(self.config.get("render_mode") or "auto")
            send_cover = bool(self.config.get("send_cover_image", True))
            include_link = bool(self.config.get("include_link", True))
            tz_offset = self._tz_offset()
            proxy = self._proxy()

            per_target_sent: dict[str, int] = {}
            cover_cache: dict[str, bytes | None] = {}
            completed_keys: set[tuple[str, str]] = set()
            deferred_targets: set[str] = set()

            for row in rows:
                if self._stopping:
                    break
                target = str(row["umo"])
                sid = str(row["source_id"])
                akey = str(row["article_key"])

                # Respect per-round cap per target so overflow stays queued for next round
                if per_target_sent.get(target, 0) >= max_per_target:
                    continue
                # If this target already lacks QQ cached msg_id in this pass, skip remaining rows quickly
                if target in deferred_targets:
                    continue

                ok_pre, pre_err = can_send_to_target(self.context, target)
                if not ok_pre:
                    self.store.mark_delivery_deferred(sid, akey, target, pre_err)
                    stats["deferred"] += 1
                    deferred_targets.add(target)
                    logger.info("[%s] 暂缓推送至 %s（%s）: %s", PLUGIN_NAME, target, row["title"], pre_err)
                    continue

                art = Article(
                    key=akey,
                    title=str(row["title"] or ""),
                    url=str(row["url"] or ""),
                    source_id=sid,
                    source_name="",
                    account_name=str(row["account_name"] or self._account_name()),
                    summary=str(row["summary"] or ""),
                    cover_url=str(row["cover_url"] or ""),
                    published_at=row["published_at"],
                )

                prefetched_cover: bytes | None = None
                if (send_cover or render_mode.lower() == "image") and art.cover_url:
                    if art.cover_url not in cover_cache:
                        raw = await download_cover_bytes(session, art.cover_url, proxy=proxy)
                        cover_cache[art.cover_url] = (
                            await asyncio.to_thread(normalize_cover_image, raw) if raw else None
                        )
                    prefetched_cover = cover_cache[art.cover_url]

                ok, err = await send_article_to_target(
                    self.context,
                    target,
                    art,
                    http_session=session,
                    render_mode=render_mode,
                    send_cover_image=send_cover,
                    include_link=include_link,
                    tz_offset_hours=tz_offset,
                    proxy=proxy,
                    prefetched_cover=prefetched_cover,
                )
                if ok:
                    self.store.mark_delivery_sent(sid, akey, target)
                    stats["send_ok"] += 1
                    per_target_sent[target] = per_target_sent.get(target, 0) + 1
                    completed_keys.add((sid, akey))
                else:
                    new_status = self.store.mark_delivery_retry(sid, akey, target, err)
                    stats["send_fail"] += 1
                    logger.warning(
                        "[%s] 推送至 %s 失败（%s，状态=%s）: %s",
                        PLUGIN_NAME,
                        target,
                        art.title,
                        new_status,
                        err,
                    )
                await asyncio.sleep(0.3)

            stats["pushed_articles"] = len(completed_keys)
            self._pending_umos = self.store.pending_umos()
            return stats

    async def _delayed_flush_target(self, umo: str) -> None:
        try:
            await asyncio.sleep(2.0)
            if self._stopping:
                return
            if self.store.count_pending_deliveries(umo) == 0:
                self._pending_umos.discard(umo)
                return
            async with self._create_http_session() as session:
                stats = await self._flush_pending_deliveries(
                    session,
                    umo=umo,
                    max_per_target=self._max_push_per_round(),
                )
            if stats["send_ok"] > 0:
                logger.info(
                    "[%s] 已向 %s 自动补发 %d 条待推送新闻",
                    PLUGIN_NAME,
                    umo,
                    stats["send_ok"],
                )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("[%s] 自动补发异常 (%s): %s", PLUGIN_NAME, umo, exc)
        finally:
            self._flush_tasks.pop(umo, None)

    async def _scheduler_loop(self) -> None:
        delay = self._initial_delay_seconds()
        if delay > 0:
            await asyncio.sleep(delay)

        while not self._stopping:
            enabled = bool(self.config.get("enabled", True))

            if not enabled:
                await asyncio.sleep(60)
                continue

            interval_sec = self._poll_interval_minutes() * 60
            elapsed = time.time() - self._last_poll_at
            if self._last_poll_at == 0.0 or elapsed >= interval_sec:
                try:
                    await self.run_poll_once(manual=False)
                except Exception as exc:
                    logger.exception("[%s] 自动轮询异常: %s", PLUGIN_NAME, exc)
                self._last_poll_at = time.time()

            await asyncio.sleep(60)

    async def run_poll_once(self, *, manual: bool = False) -> dict[str, Any]:
        """Fetch news.wtu.edu.cn, filter political news, deduplicate, and push to whitelisted chats."""
        if self._poll_lock.locked():
            return {"busy": True, "summary": "当前已有检查任务在执行，请稍后再试。"}

        async with self._poll_lock:
            whitelist = self._get_whitelist()
            skip_initial = bool(self.config.get("skip_initial_push", True))
            fetch_detail = bool(self.config.get("wtu_news_fetch_detail", True))
            retention = self._dedup_retention()
            max_push = self._max_push_per_round()
            proxy = self._proxy()

            summary: dict[str, Any] = {
                "busy": False,
                "sources_total": 1,
                "sources_ok": 0,
                "fetched_total": 0,
                "baselined": 0,
                "new_found": 0,
                "filtered_political": 0,
                "deduped_repost": 0,
                "pushed_articles": 0,
                "send_ok": 0,
                "send_fail": 0,
                "deferred": 0,
                "pending_total": 0,
                "whitelist_count": len(whitelist),
                "errors": [],
            }

            async with self._create_http_session() as session:
                res = await self._fetch_portal(session)
                raw_new: list[tuple[str, Article]] = []
                round_keys: set[str] = set()

                if not res.ok:
                    self.store.mark_source_error(res.source_id, res.source_name, res.error)
                    summary["errors"].append(f"{res.source_name}: {res.error}")
                    logger.warning("[%s] 数据源抓取失败 [%s]: %s", PLUGIN_NAME, res.source_name, res.error)
                else:
                    summary["sources_ok"] = 1
                    summary["fetched_total"] = len(res.articles)
                    state = self.store.get_source_state(res.source_id)
                    initialized = bool(state and state.get("initialized"))

                    if not initialized and skip_initial:
                        self.store.record_articles(
                            res.source_id,
                            res.articles,
                            pushed=False,
                            retention=retention,
                        )
                        self.store.mark_source_success(
                            res.source_id,
                            res.source_name,
                            initialized=True,
                        )
                        summary["baselined"] = len(res.articles)
                        logger.info(
                            "[%s] 数据源 [%s] 首次初始化，已建立 %d 条历史基线（不推送）",
                            PLUGIN_NAME,
                            res.source_name,
                            len(res.articles),
                        )
                    else:
                        self.store.mark_source_success(
                            res.source_id,
                            res.source_name,
                            initialized=True,
                        )
                        for art in res.articles:
                            if self.store.is_seen(res.source_id, art.key):
                                continue
                            if art.key in round_keys:
                                continue
                            round_keys.add(art.key)
                            raw_new.append((res.source_id, art))

                # Optional media repost / cross-category similar title dedup
                skip_reposts = bool(self.config.get("skip_media_reposts", False))
                dedup_similar = bool(self.config.get("dedup_similar_titles", True))
                recent_titles: list[str] = (
                    self.store.list_recent_pushed_titles("wtu_news", within_hours=72)
                    if dedup_similar
                    else []
                )

                # Enrich & filter political news
                pending_to_push: list[tuple[str, Article]] = []
                for sid, art in raw_new:
                    if skip_reposts and is_media_repost_title(art.title):
                        summary["deduped_repost"] += 1
                        self.store.record_articles(sid, [art], pushed=False, retention=retention)
                        logger.info("[%s] 已跳过媒体转载新闻：%s", PLUGIN_NAME, art.title)
                        continue

                    if dedup_similar:
                        sim_match = find_similar_title(art.title, recent_titles)
                        if sim_match:
                            summary["deduped_repost"] += 1
                            self.store.record_articles(sid, [art], pushed=False, retention=retention)
                            logger.info(
                                "[%s] 已跳过相似标题新闻：%s（匹配：%s）",
                                PLUGIN_NAME,
                                art.title,
                                sim_match,
                            )
                            continue

                    # Fast title-level keyword check first (saves detail HTTP requests)
                    is_pol, reason = await self._check_political(art, allow_llm=False)
                    if is_pol:
                        summary["filtered_political"] += 1
                        self.store.record_articles(sid, [art], pushed=False, retention=retention)
                        logger.info("[%s] 已过滤政治类新闻：%s（%s）", PLUGIN_NAME, art.title, reason)
                        continue

                    if fetch_detail and sid == "wtu_news":
                        await enrich_wtu_news_article(session, art, proxy=proxy)
                        await asyncio.sleep(0.2)

                    # Re-check with full title + summary (and optional LLM)
                    is_pol2, reason2 = await self._check_political(art, allow_llm=True)
                    if is_pol2:
                        summary["filtered_political"] += 1
                        self.store.record_articles(sid, [art], pushed=False, retention=retention)
                        logger.info("[%s] 已过滤政治类新闻：%s（%s）", PLUGIN_NAME, art.title, reason2)
                        continue

                    pending_to_push.append((sid, art))
                    if dedup_similar and art.title:
                        recent_titles.append(art.title)

                summary["new_found"] = len(pending_to_push)

                if pending_to_push:
                    if not whitelist:
                        logger.info(
                            "[%s] 检测到 %d 条新新闻，但白名单为空；请在目标聊天发送 /wtu add",
                            PLUGIN_NAME,
                            len(pending_to_push),
                        )
                        summary["pending_total"] = self.store.count_pending_deliveries()
                        return summary

                    # Record ALL new non-political articles and enqueue per-target deliveries.
                    # Items beyond max_push_per_round remain pending and naturally drain next round.
                    pending_to_push.sort(key=lambda pair: pair[1].published_at or 0)
                    for sid, art in pending_to_push:
                        self.store.record_articles(sid, [art], pushed=False, retention=retention)
                        self.store.enqueue_deliveries(sid, art.key, whitelist)
                    self._pending_umos = self.store.pending_umos()

                # Flush both newly enqueued articles and any previously deferred/pending items
                if self.store.count_pending_deliveries() > 0:
                    fstats = await self._flush_pending_deliveries(
                        session,
                        max_per_target=max_push,
                    )
                    summary["pushed_articles"] = fstats["pushed_articles"]
                    summary["send_ok"] = fstats["send_ok"]
                    summary["send_fail"] = fstats["send_fail"]
                    summary["deferred"] = fstats["deferred"]

                self.store.prune_deliveries(max_age_days=30)
                summary["pending_total"] = self.store.count_pending_deliveries()

                if summary["sources_ok"] > 0 and summary["baselined"] == 0:
                    if summary["send_ok"] or summary["send_fail"] or summary["deferred"]:
                        logger.info(
                            "[%s] 轮询完成：新发现 %d 条，政治过滤 %d 条，转载/相似去重 %d 条，推进 %d 篇（成功 %d / 失败 %d / 暂缓 %d / 待补发 %d）",
                            PLUGIN_NAME,
                            summary["new_found"],
                            summary["filtered_political"],
                            summary["deduped_repost"],
                            summary["pushed_articles"],
                            summary["send_ok"],
                            summary["send_fail"],
                            summary["deferred"],
                            summary["pending_total"],
                        )
                    else:
                        logger.info(
                            "[%s] 轮询完成：无新新闻（抓取 %d 条，政治过滤 %d 条，转载/相似去重 %d 条，待补发 %d 条）",
                            PLUGIN_NAME,
                            summary["fetched_total"],
                            summary["filtered_political"],
                            summary["deduped_repost"],
                            summary["pending_total"],
                        )
                return summary

    # --- Passive listener for QQOfficial auto-redelivery ---

    @filter.event_message_type(filter.EventMessageType.ALL, priority=-10)
    async def on_any_message_flush_pending(self, event: AstrMessageEvent):
        """When a chat with queued pending deliveries sends a message (refreshing msg_id), auto-flush."""
        if not self._pending_umos:
            return
        try:
            umo = event.unified_msg_origin
        except Exception:
            return
        if umo in self._pending_umos and umo not in self._flush_tasks:
            self._flush_tasks[umo] = asyncio.create_task(
                self._delayed_flush_target(umo),
                name=f"wtu_flush_{umo[-8:]}",
            )

    # --- Commands ---

    @filter.command_group("wtu")
    def wtu(self):
        """武汉纺织大学新闻转发指令组。"""

    @wtu.command("add")
    async def cmd_add(self, event: AstrMessageEvent):
        if not self._is_admin(event):
            yield event.plain_result("权限不足：仅管理员可管理新闻转发白名单。")
            return
        umo = event.unified_msg_origin
        platform = extract_platform_from_umo(umo)
        label = ""
        try:
            label = str(event.get_group_id() or event.get_sender_name() or "")
        except Exception:
            pass
        added = self.store.add_target(umo, platform=platform, label=label)
        if added:
            yield event.plain_result(
                f"已将当前会话加入【{self._account_name()}】新闻转发白名单。\n会话标识：{umo}"
            )
        else:
            yield event.plain_result(f"当前会话已在白名单中。\n会话标识：{umo}")

    @wtu.command("remove")
    async def cmd_remove(self, event: AstrMessageEvent):
        if not self._is_admin(event):
            yield event.plain_result("权限不足：仅管理员可管理新闻转发白名单。")
            return
        umo = event.unified_msg_origin
        removed = self.store.remove_target(umo)
        if removed:
            yield event.plain_result(f"已将当前会话移出白名单。\n会话标识：{umo}")
        else:
            yield event.plain_result(
                f"动态白名单中未找到当前会话（若写在插件配置 whitelist_sessions 中，请在 WebUI 移除）。\n会话标识：{umo}"
            )

    @wtu.command("list")
    async def cmd_list(self, event: AstrMessageEvent):
        if not self._is_admin(event):
            yield event.plain_result("权限不足：仅管理员可查看白名单。")
            return
        whitelist = self._get_whitelist()
        if not whitelist:
            yield event.plain_result("当前白名单为空。在目标群聊/私聊发送 /wtu add 即可添加。")
            return
        lines = [f"当前新闻转发白名单（共 {len(whitelist)} 个）："]
        for i, umo in enumerate(whitelist, 1):
            suffix = "" if self._is_valid_umo(umo) else "（格式无效）"
            lines.append(f"{i}. {umo}{suffix}")
        yield event.plain_result("\n".join(lines))

    @wtu.command("check")
    async def cmd_check(self, event: AstrMessageEvent):
        if not self._is_admin(event):
            yield event.plain_result("权限不足：仅管理员可触发立即检查。")
            return
        yield event.plain_result(f"正在检查【{self._account_name()}】最新新闻...")
        res = await self.run_poll_once(manual=True)
        if res.get("busy"):
            yield event.plain_result(str(res.get("summary")))
            return
        lines = [
            f"检查完成：数据源 {res['sources_ok']}/{res['sources_total']} 正常",
            f"新建基线：{res['baselined']} 条 | 政治过滤：{res['filtered_political']} 条 | 转载/相似去重：{res.get('deduped_repost', 0)} 条",
            f"待推送新新闻：{res['new_found']} 条 | 本轮推进：{res['pushed_articles']} 篇",
            f"投递统计：成功 {res['send_ok']} 次 / 失败 {res['send_fail']} 次 / 暂缓 {res.get('deferred', 0)} 次",
            f"白名单：{res['whitelist_count']} 个 | 待补发队列：{res.get('pending_total', 0)} 条",
        ]
        if res.get("errors"):
            lines.append("异常信息：" + "；".join(res["errors"][:3]))
        yield event.plain_result("\n".join(lines))

    @wtu.command("retry")
    async def cmd_retry(self, event: AstrMessageEvent):
        if not self._is_admin(event):
            yield event.plain_result("权限不足：仅管理员可重试失败投递。")
            return
        reset_count = self.store.reset_failed_deliveries()
        self._pending_umos = self.store.pending_umos()
        pending_now = self.store.count_pending_deliveries()
        if reset_count == 0 and pending_now == 0:
            yield event.plain_result("当前没有失败或待补发的投递记录。")
            return
        async with self._create_http_session() as session:
            fstats = await self._flush_pending_deliveries(
                session,
                max_per_target=self._max_push_per_round(),
            )
        yield event.plain_result(
            f"已重置失败记录 {reset_count} 条，本轮补发：成功 {fstats['send_ok']} 次 / 失败 {fstats['send_fail']} 次 / 暂缓 {fstats['deferred']} 次；剩余待补发：{self.store.count_pending_deliveries()} 条。"
        )

    @wtu.command("latest")
    async def cmd_latest(self, event: AstrMessageEvent, count: int = 5):
        n = max(1, min(10, int(count)))
        fetch_detail = bool(self.config.get("wtu_news_fetch_detail", True))
        proxy = self._proxy()

        async with self._create_http_session() as session:
            res = await self._fetch_portal(session)
            errors: list[str] = []
            if not res.ok:
                errors.append(f"{res.source_name}: {res.error}")
                candidates: list[Article] = []
            else:
                candidates = sorted(res.articles, key=lambda a: (a.published_at or 0, a.key), reverse=True)

            selected: list[Article] = []
            for art in candidates:
                is_pol, _ = await self._check_political(art, allow_llm=False)
                if is_pol:
                    continue
                if fetch_detail:
                    await enrich_wtu_news_article(session, art, proxy=proxy)
                    is_pol2, _ = await self._check_political(art, allow_llm=False)
                    if is_pol2:
                        continue
                selected.append(art)
                if len(selected) >= n:
                    break

        if not selected:
            err_hint = f"（错误：{'；'.join(errors[:2])}）" if errors else ""
            yield event.plain_result(f"暂未获取到【{self._account_name()}】非政治类新闻。{err_hint}")
            return

        msg = format_latest_list(
            selected,
            include_link=bool(self.config.get("include_link", True)),
            tz_offset_hours=self._tz_offset(),
        )
        yield event.plain_result(msg)

    @wtu.command("status")
    async def cmd_status(self, event: AstrMessageEvent):
        if not self._is_admin(event):
            yield event.plain_result("权限不足：仅管理员可查看插件运行状态。")
            return
        tz = self._tz_offset()
        whitelist = self._get_whitelist()
        invalid_umos = self._invalid_whitelist_entries(whitelist)
        failed_cnt = self.store.count_failed_deliveries()
        lines = [
            f"插件状态：{'启用' if self.config.get('enabled', True) else '已暂停'}",
            f"新闻来源：{self._account_name()}",
            f"监控栏目：{', '.join(self._news_categories())}",
            f"政治过滤：{'开启' if self.config.get('filter_political_enabled', True) else '关闭'}（LLM二次判断：{'开启' if self.config.get('use_llm_political_filter', False) else '关闭'}）",
            f"去重策略：跳过转载={'开启' if self.config.get('skip_media_reposts', False) else '关闭'} | 72h相似去重={'开启' if self.config.get('dedup_similar_titles', True) else '关闭'}",
            f"轮询间隔：每 {self._poll_interval_minutes()} 分钟（{self._poll_interval_minutes() / 60:.1f} 小时）",
            f"发送模式：{self.config.get('render_mode', 'auto')} | 白名单：{len(whitelist)} 个 | 已记录：{self.store.count_seen()} 条 | 待补发：{self.store.count_pending_deliveries()} 条 | 失败：{failed_cnt} 条",
        ]
        if invalid_umos:
            lines.append(f"⚠ 白名单格式异常（{len(invalid_umos)} 个）：{', '.join(invalid_umos[:3])}")
        st = self.store.get_source_state("wtu_news")
        if st:
            t_ok = format_timestamp(st.get("last_success_at"), tz) or "无"
            err = f" | 错误: {st['last_error']}" if st.get("last_error") else ""
            lines.append(f"最近成功：{t_ok}{err}")
        yield event.plain_result("\n".join(lines))

    @wtu.command("test")
    async def cmd_test(self, event: AstrMessageEvent):
        if not self._is_admin(event):
            yield event.plain_result("权限不足：仅管理员可发送测试消息。")
            return
        umo = event.unified_msg_origin
        ok, err = await send_plain_to_target(
            self.context,
            umo,
            f"【{self._account_name()}】新闻转发插件主动推送测试成功！\n当前会话：{umo}",
        )
        if not ok:
            yield event.plain_result(f"主动推送测试失败：{err}")

    @wtu.command("help")
    async def cmd_help(self, event: AstrMessageEvent):
        yield event.plain_result(
            "\n".join(
                [
                    f"【{self._account_name()}新闻转发】指令帮助：",
                    "/wtu add      - 将当前聊天加入白名单（管理员）",
                    "/wtu remove   - 将当前聊天移出白名单（管理员）",
                    "/wtu list     - 查看白名单会话列表（管理员）",
                    "/wtu check    - 立即检查并推送非政治类新闻（管理员）",
                    "/wtu retry    - 重试队列中已失败的投递（管理员）",
                    "/wtu latest n - 查看最近 n 条非政治类新闻（默认 5，最多 10）",
                    "/wtu status   - 查看轮询/过滤/数据源状态（管理员）",
                    "/wtu test     - 测试当前会话主动推送能力（管理员）",
                    f"默认策略：每 {self._poll_interval_minutes()} 分钟全天候轮询（可在插件设置中自定义）",
                ]
            )
        )
