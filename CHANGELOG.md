# 更新日志

All notable changes to `astrbot_plugin_wtu_wechat` will be documented in this file.

## [1.4.0] - 2026-12-25

### Added
- 新增 `CHANGELOG.md`（消除 AstrBot 4.30.5 缺少变更日志文件的告警）。
- 新增跨栏目/媒体转载去重选项：`skip_media_reposts`（可选跳过 `〖媒体名〗` 转载标题）与 `dedup_similar_titles`（默认开启，72 小时内对高度相似标题自动去重，避免同一事件多栏目重复推送）。
- 新增 `/wtu retry` 管理员指令，可将 `deliveries` 队列中已标记为 `failed` 的投递重新入队并立即触发补发。
- 新增 `deliveries` 历史记录定期清理（默认清理超过 30 天的 `sent`/`failed` 记录）。
- 新增启动与状态查看时的 `whitelist_sessions` 格式校验，提前提示裸群号等不合法会话标识。
- 新增 `.github/workflows/test.yml` 自动运行编译检查与单元测试。

### Changed
- 启动时从 `source_state.last_check_at` 恢复上次轮询时间，避免热重载或重启后立刻重复抓取。
- 补全推送成功与无新文章轮询汇总日志，便于直接从日志确认插件运行与投递状态。
- `/wtu status` 新增展示永久失败（`failed`）投递计数及白名单格式异常提示。

## [1.3.0] - 2026-12-25

### Changed
- 默认轮询间隔由 `360` 分钟（6 小时）调整为 `60` 分钟（1 小时）。
- 移除冗余数据源（RSS/Atom/JSON Feed、微信公众平台后台 `mp_api`、官网微信链接抓取）及对应配置项，聚焦 `news.wtu.edu.cn`。
- 移除已废弃的 `@register(...)` 装饰器，统一使用 `from astrbot.api import logger`。
- 将 Pillow 封面图转码与图文卡片渲染移至 `asyncio.to_thread()`，避免阻塞事件循环。
- 完善 `metadata.yaml`（`astrbot_version: ">=4.16.0,<5"`）并新增 `256x256` `logo.png`。

## [1.2.0] - 2026-12-25

### Fixed
- 修复 `aiohttp` 分块读取不完整导致封面图被截断、QQ 官方返回 `850019 / 富媒体文件格式不支持` 的问题；新增 Pillow 基线 JPEG 转码规范化。
- 新增 `deliveries` 持久化待补发队列与被动消息自动补发监听，解决 QQ 官方群聊缺少缓存 `msg_id` 时静默丢消息以及超出单轮上限被丢弃的问题。
- QQ 官方 `auto` 模式默认使用安全 Markdown 并将封面图分开发送。

## [1.0.0] - 2026-12-23

### Added
- 初始版本发布：支持武汉纺织大学新闻文化网抓取、政治类新闻过滤、多平台白名单转发与 SQLite 去重。
