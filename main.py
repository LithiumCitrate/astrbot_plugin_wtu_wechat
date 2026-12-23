from __future__ import annotations

import asyncio
import os
import time
from typing import Any

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register

from .core.formatter import format_latest_list
from .core.models import Article, SourceResult, format_timestamp
from .core.scheduler import is_in_quiet_hours
from .core.sender import extract_platform_from_umo, send_article_to_target, send_plain_to_target
from .core.sources import (
    fetch_mp_api_source,
    fetch_rss_source,
    fetch_wtu_site_source,
    make_source_id_for_rss,
)
from .core.store import PluginStore

PLUGIN_NAME = "astrbot_plugin_wtu_wechat"


@register(
    PLUGIN_NAME,
    "LithiumCitrate",
    "多平台微信公众号“武汉纺织大学”推文自动转发插件",
    "1.0.0",
    "https://github.com/LithiumCitrate/astrbot_plugin_wtu_wechat",
)
class WtuWechatForwarderPlugin(Star):
    """Forward WeChat Official Account articles (default: 武汉纺织大学) to whitelisted chats."""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config: dict[str, Any] = config if config is not None else {}
        data_dir = str(StarTools.get_data_dir(PLUGIN_NAME))
        os.makedirs(data_dir, exist_ok=True)
        self.store = PluginStore(os.path.join(data_dir, "state.db"))

        self._poll_lock = asyncio.Lock()
        self._bg_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._last_poll_at: float = 0.0
        self._last_quiet_logged: bool = False

    async def initialize(self) -> None:
        self._stopping = False
        self._bg_task = asyncio.create_task(self._scheduler_loop(), name="wtu_wechat_scheduler")
        interval = self._poll_interval_minutes()
        quiet_desc = self._quiet_window_desc()
        logger.info(
            "[%s] 已启动：轮询间隔 %d 分钟，熄灯时段 %s，当前白名单 %d 个会话",
            PLUGIN_NAME,
            interval,
            quiet_desc,
            len(self._get_whitelist()),
        )

    async def terminate(self) -> None:
        self._stopping = True
        if self._bg_task and not self._bg_task.done():
            self._bg_task.cancel()
            try:
                await self._bg_task
            except asyncio.CancelledError:
                pass
        self.store.close()
        logger.info("[%s] 已停止", PLUGIN_NAME)

    # --- Config helpers ---

    def _account_name(self) -> str:
        return str(self.config.get("account_name") or "武汉纺织大学").strip() or "武汉纺织大学"

    def _poll_interval_minutes(self) -> int:
        try:
            val = int(self.config.get("poll_interval_minutes", 360))
        except (TypeError, ValueError):
            val = 360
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

    def _in_quiet_hours(self) -> bool:
        return is_in_quiet_hours(
            enabled=bool(self.config.get("quiet_hours_enabled", True)),
            start_hhmm=str(self.config.get("quiet_start") or "23:30"),
            end_hhmm=str(self.config.get("quiet_end") or "07:00"),
            tz_offset_hours=self._tz_offset(),
        )

    def _quiet_window_desc(self) -> str:
        if not bool(self.config.get("quiet_hours_enabled", True)):
            return "已关闭"
        return f"{self.config.get('quiet_start') or '23:30'} ~ {self.config.get('quiet_end') or '07:00'}"

    def _get_whitelist(self) -> list[str]:
        cfg_list = self.config.get("whitelist_sessions")
        if not isinstance(cfg_list, list):
            cfg_list = []
        return self.store.merged_whitelist([str(x) for x in cfg_list])

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        if not bool(self.config.get("admin_only_manage", True)):
            return True
        if hasattr(event, "is_admin"):
            try:
                return bool(event.is_admin())
            except Exception:
                pass
        return False

    # --- Fetching & Scheduling ---

    def _create_http_session(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self._timeout_seconds()),
        )

    async def _fetch_all_sources(self, session: aiohttp.ClientSession) -> list[SourceResult]:
        results: list[SourceResult] = []
        account = self._account_name()
        proxy = self._proxy()

        # 1. RSS / Atom / JSON Feed sources (WeWe-RSS / we-mp-rss / RSSHub)
        rss_urls = self.config.get("rss_urls") or []
        bearer = str(self.config.get("rss_bearer_token") or "").strip()
        allow_private = bool(self.config.get("allow_private_rss_hosts", True))
        if isinstance(rss_urls, list):
            for raw in rss_urls:
                url = str(raw).strip()
                if not url:
                    continue
                sid = make_source_id_for_rss(url)
                results.append(
                    await fetch_rss_source(
                        session,
                        url,
                        source_id=sid,
                        account_name=account,
                        bearer_token=bearer,
                        proxy=proxy,
                        allow_private=allow_private,
                    )
                )

        # 2. WeChat MP backend official API (optional)
        if bool(self.config.get("mp_api_enabled", False)):
            state = self.store.get_source_state("mp_api") or {}
            cfg_fakeid = str(self.config.get("mp_api_fakeid") or "").strip()
            fakeid = cfg_fakeid or str(state.get("cached_fakeid") or "")
            results.append(
                await fetch_mp_api_source(
                    session,
                    cookie=str(self.config.get("mp_api_cookie") or ""),
                    token=str(self.config.get("mp_api_token") or ""),
                    account_name=account,
                    fakeid=fakeid,
                    proxy=proxy,
                )
            )

        # 3. WTU official site curated WeChat MP links (zero-login default)
        if bool(self.config.get("enable_wtu_site_source", True)):
            results.append(
                await fetch_wtu_site_source(
                    session,
                    include_news=bool(self.config.get("wtu_site_include_news", False)),
                    account_name=account,
                    proxy=proxy,
                )
            )

        return results

    async def _scheduler_loop(self) -> None:
        delay = self._initial_delay_seconds()
        if delay > 0:
            await asyncio.sleep(delay)

        while not self._stopping:
            enabled = bool(self.config.get("enabled", True))
            quiet = self._in_quiet_hours()

            if not enabled:
                await asyncio.sleep(60)
                continue

            if quiet:
                if not self._last_quiet_logged:
                    logger.info(
                        "[%s] 当前处于熄灯停工时段（%s），暂停自动轮询与推送",
                        PLUGIN_NAME,
                        self._quiet_window_desc(),
                    )
                    self._last_quiet_logged = True
                await asyncio.sleep(60)
                continue

            if self._last_quiet_logged:
                logger.info("[%s] 熄灯时段结束，恢复自动轮询", PLUGIN_NAME)
                self._last_quiet_logged = False

            interval_sec = self._poll_interval_minutes() * 60
            elapsed = time.time() - self._last_poll_at
            if self._last_poll_at == 0.0 or elapsed >= interval_sec:
                try:
                    await self.run_poll_once(manual=False)
                except Exception as exc:
                    logger.exception("[%s] 自动轮询异常: %s", PLUGIN_NAME, exc)
                self._last_poll_at = time.time()

            # Sleep in 60s ticks so WebUI config changes (interval / quiet hours) take effect promptly
            await asyncio.sleep(60)

    async def run_poll_once(self, *, manual: bool = False) -> dict[str, Any]:
        """Fetch all sources, deduplicate, and push new articles to whitelisted chats."""
        if self._poll_lock.locked():
            return {"busy": True, "summary": "当前已有检查任务在执行，请稍后再试。"}

        async with self._poll_lock:
            whitelist = self._get_whitelist()
            skip_initial = bool(self.config.get("skip_initial_push", True))
            retention = self._dedup_retention()
            max_push = self._max_push_per_round()
            render_mode = str(self.config.get("render_mode") or "auto")
            send_cover = bool(self.config.get("send_cover_image", True))
            include_link = bool(self.config.get("include_link", True))
            tz_offset = self._tz_offset()
            proxy = self._proxy()

            summary: dict[str, Any] = {
                "busy": False,
                "sources_total": 0,
                "sources_ok": 0,
                "baselined": 0,
                "new_found": 0,
                "pushed_articles": 0,
                "send_ok": 0,
                "send_fail": 0,
                "whitelist_count": len(whitelist),
                "errors": [],
            }

            async with self._create_http_session() as session:
                results = await self._fetch_all_sources(session)
                summary["sources_total"] = len(results)
                if not results:
                    summary["errors"].append("未启用任何数据源")
                    return summary

                pending_to_push: list[tuple[str, Article]] = []
                round_keys: set[str] = set()

                for res in results:
                    if not res.ok:
                        self.store.mark_source_error(res.source_id, res.source_name, res.error)
                        summary["errors"].append(f"{res.source_name}: {res.error}")
                        logger.warning("[%s] 数据源抓取失败 [%s]: %s", PLUGIN_NAME, res.source_name, res.error)
                        continue

                    summary["sources_ok"] += 1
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
                            cached_fakeid=res.resolved_fakeid,
                        )
                        summary["baselined"] += len(res.articles)
                        logger.info(
                            "[%s] 数据源 [%s] 首次初始化，已建立 %d 条历史基线（不推送）",
                            PLUGIN_NAME,
                            res.source_name,
                            len(res.articles),
                        )
                        continue

                    self.store.mark_source_success(
                        res.source_id,
                        res.source_name,
                        initialized=True,
                        cached_fakeid=res.resolved_fakeid,
                    )

                    for art in res.articles:
                        if self.store.is_seen(res.source_id, art.key):
                            continue
                        if art.key in round_keys:
                            # Already queued from a higher-priority source in this round
                            self.store.record_articles(res.source_id, [art], pushed=True, retention=retention)
                            continue
                        round_keys.add(art.key)
                        pending_to_push.append((res.source_id, art))

                summary["new_found"] = len(pending_to_push)
                if not pending_to_push:
                    return summary

                # Sort newest first to apply cap, then push oldest->newest for natural reading order
                pending_to_push.sort(key=lambda pair: pair[1].published_at or 0, reverse=True)
                to_send = list(reversed(pending_to_push[:max_push]))
                overflow = pending_to_push[max_push:]

                if not whitelist:
                    logger.info(
                        "[%s] 检测到 %d 条新推文，但白名单为空；请在目标聊天发送 /wtu add",
                        PLUGIN_NAME,
                        len(pending_to_push),
                    )
                    # Record them so they don't accumulate forever? Wait: only if non-manual
                    # Actually keeping them unseen allows immediate push once user runs /wtu add!
                    return summary

                for sid, art in to_send:
                    ok_cnt = 0
                    fail_cnt = 0
                    for umo in whitelist:
                        ok, err = await send_article_to_target(
                            self.context,
                            umo,
                            art,
                            http_session=session,
                            render_mode=render_mode,
                            send_cover_image=send_cover,
                            include_link=include_link,
                            tz_offset_hours=tz_offset,
                            proxy=proxy,
                        )
                        if ok:
                            ok_cnt += 1
                            summary["send_ok"] += 1
                        else:
                            fail_cnt += 1
                            summary["send_fail"] += 1
                            logger.warning(
                                "[%s] 推送至 %s 失败（%s）: %s",
                                PLUGIN_NAME,
                                umo,
                                art.title,
                                err,
                            )
                        await asyncio.sleep(0.3)

                    # Mark pushed unless every single target failed
                    if ok_cnt > 0 or fail_cnt == 0:
                        self.store.record_articles(sid, [art], pushed=True, retention=retention)
                        summary["pushed_articles"] += 1

                # Mark overflow beyond max_push_per_round as seen to prevent drip spam
                for sid, art in overflow:
                    self.store.record_articles(sid, [art], pushed=False, retention=retention)

                return summary

    # --- Commands ---

    @filter.command_group("wtu")
    def wtu(self):
        """武汉纺织大学公众号推文转发指令组。"""

    @wtu.command("add")
    async def cmd_add(self, event: AstrMessageEvent):
        if not self._is_admin(event):
            yield event.plain_result("权限不足：仅管理员可管理推文转发白名单。")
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
                f"已将当前会话加入【{self._account_name()}】推文转发白名单。\n会话标识：{umo}"
            )
        else:
            yield event.plain_result(f"当前会话已在白名单中。\n会话标识：{umo}")

    @wtu.command("remove")
    async def cmd_remove(self, event: AstrMessageEvent):
        if not self._is_admin(event):
            yield event.plain_result("权限不足：仅管理员可管理推文转发白名单。")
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
        lines = [f"当前推文转发白名单（共 {len(whitelist)} 个）："]
        for i, umo in enumerate(whitelist, 1):
            lines.append(f"{i}. {umo}")
        yield event.plain_result("\n".join(lines))

    @wtu.command("check")
    async def cmd_check(self, event: AstrMessageEvent):
        if not self._is_admin(event):
            yield event.plain_result("权限不足：仅管理员可触发立即检查。")
            return
        yield event.plain_result(f"正在检查【{self._account_name()}】最新推文...")
        res = await self.run_poll_once(manual=True)
        if res.get("busy"):
            yield event.plain_result(str(res.get("summary")))
            return
        lines = [
            f"检查完成：数据源 {res['sources_ok']}/{res['sources_total']} 正常",
            f"新建基线：{res['baselined']} 条 | 新推文：{res['new_found']} 条 | 已推送：{res['pushed_articles']} 条",
            f"投递统计：成功 {res['send_ok']} 次 / 失败 {res['send_fail']} 次（白名单 {res['whitelist_count']} 个）",
        ]
        if res.get("errors"):
            lines.append("异常信息：" + "；".join(res["errors"][:3]))
        yield event.plain_result("\n".join(lines))

    @wtu.command("latest")
    async def cmd_latest(self, event: AstrMessageEvent, count: int = 3):
        n = max(1, min(10, int(count)))
        async with self._create_http_session() as session:
            results = await self._fetch_all_sources(session)

        merged: dict[str, Article] = {}
        errors: list[str] = []
        for res in results:
            if not res.ok:
                errors.append(f"{res.source_name}: {res.error}")
                continue
            for art in res.articles:
                merged.setdefault(art.key, art)

        items = sorted(merged.values(), key=lambda a: a.published_at or 0, reverse=True)[:n]
        if not items:
            err_hint = f"（错误：{'；'.join(errors[:2])}）" if errors else ""
            yield event.plain_result(f"暂未获取到【{self._account_name()}】推文。{err_hint}")
            return

        msg = format_latest_list(
            items,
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
        states = self.store.list_source_states()
        lines = [
            f"插件状态：{'启用' if self.config.get('enabled', True) else '已暂停'}",
            f"目标公众号：{self._account_name()}",
            f"轮询间隔：每 {self._poll_interval_minutes()} 分钟（{self._poll_interval_minutes() / 60:.1f} 小时）",
            f"熄灯停工：{self._quiet_window_desc()}（当前{'休眠中' if self._in_quiet_hours() else '工作中'}）",
            f"发送模式：{self.config.get('render_mode', 'auto')} | 白名单：{len(self._get_whitelist())} 个 | 已记录：{self.store.count_seen()} 条",
        ]
        if states:
            lines.append("数据源状态：")
            for st in states:
                t_ok = format_timestamp(st.get("last_success_at"), tz) or "无"
                err = f" | 错误: {st['last_error']}" if st.get("last_error") else ""
                lines.append(f"- {st.get('source_name') or st['source_id']}（最近成功: {t_ok}{err}）")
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
            f"【{self._account_name()}】推文转发插件主动推送测试成功！\n当前会话：{umo}",
        )
        if not ok:
            yield event.plain_result(f"主动推送测试失败：{err}")

    @wtu.command("help")
    async def cmd_help(self, event: AstrMessageEvent):
        yield event.plain_result(
            "\n".join(
                [
                    f"【{self._account_name()}公众号推文转发】指令帮助：",
                    "/wtu add      - 将当前聊天加入白名单（管理员）",
                    "/wtu remove   - 将当前聊天移出白名单（管理员）",
                    "/wtu list     - 查看白名单会话列表（管理员）",
                    "/wtu check    - 立即检查并推送新推文（管理员）",
                    "/wtu latest n - 查看最近 n 条推文（默认 3，最多 10）",
                    "/wtu status   - 查看轮询/熄灯/数据源状态（管理员）",
                    "/wtu test     - 测试当前会话主动推送能力（管理员）",
                    f"默认策略：每 {self._poll_interval_minutes()} 分钟轮询，熄灯时段 {self._quiet_window_desc()}",
                ]
            )
        )
