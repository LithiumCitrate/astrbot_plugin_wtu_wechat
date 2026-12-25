# astrbot_plugin_wtu_wechat

<p align="center">
  <strong>武汉纺织大学新闻文化网（news.wtu.edu.cn）多平台自动转发插件（AstrBot）</strong>
</p>

专为 [AstrBot](https://github.com/AstrBotDevs/AstrBot)（`>=4.16.0,<5`）打造的校园新闻转发插件（适用对象：**武汉纺织大学师生/校友**）。  
定时监控 **[武汉纺织大学新闻文化网](https://news.wtu.edu.cn/)**，自动过滤政治/党建/廉政/思政类新闻，将科研、教学、校园文化、媒体报道、招生就业等非政治类新闻主动转发到白名单聊天会话（群聊 / 私聊 / 频道）。

---

## 核心特性

- **直连新闻文化网（免登录、实时更新）**：
  - 默认抓取栏目：`xxxw.htm`（学校新闻）、`zhxw1.htm`（综合新闻）、`xsdt.htm`（学术动态）、`mtbd.htm`（媒体报道），默认不包含思想观点等政治栏目。
  - 自动按需抓取新新闻详情页，补全完整标题、正文首段摘要与高清封面图，并经 Pillow 转码为标准基线 JPEG 提升跨平台兼容性。
- **政治类新闻双重过滤**：
  - **规则过滤（默认开启）**：内置高精度高校党建/思政/统战/廉政/巡察/全会精神等关键词库，并支持在 WebUI 自定义追加 `political_exclude_keywords`。
  - **LLM 二次语义过滤（可选）**：可一键开启 `use_llm_political_filter`，调用 AstrBot 已配置的大模型对标题+摘要做二次判断，降低漏滤与误滤。
  - 被过滤的新闻也会记录到去重表（不推送），不会反复抓取或重复消耗 Token。
- **自定义轮询周期**：默认 **每 60 分钟（1 小时）全天候轮询一次**，可在 WebUI 自由调整（最小 5 分钟）。
- **多平台广泛支持**：基于 AstrBot 原生 `unified_msg_origin` + `context.send_message()`，声明并适配全部常见平台：
  - QQ 官方机器人（`qq_official` / `qq_official_webhook`）
  - OneBot v11 / NapCat / Lagrange（`aiocqhttp`）
  - Telegram、Discord、Slack、KOOK、飞书（`lark`）、钉钉（`dingtalk`）、企业微信（`wecom` / `wecom_ai_bot`）
  - 个人微信 / 公众号（`weixin_oc` / `weixin_official_account`）、Satori、Misskey、LINE、Mattermost、WebChat 等
- **多种渲染模式**：`auto`（QQ 官方默认安全 Markdown 并将封面图分开发送，失败自动降级纯文本）、`text`、`markdown`、`image`（Pillow 生成带封面图的 PNG 卡片，在后台线程渲染不阻塞事件循环）。
- **可靠去重与待补发队列**：
  - 首次运行默认仅建立基线不推历史旧文；SQLite（WAL 模式）按 `wtunews:<cat>:<id>` 持久去重。
  - 按目标会话维护 `deliveries` 待补发队列：遇到 QQ 官方群聊缺少缓存 `msg_id` 或超出单轮上限时暂缓排队，群内发言后自动补发。

---

## 安装方法

在 AstrBot WebUI → 插件管理 → 安装插件，填入仓库地址：

```text
https://github.com/LithiumCitrate/astrbot_plugin_wtu_wechat
```

或手动克隆到插件目录：

```bash
cd AstrBot/data/plugins
git clone https://github.com/LithiumCitrate/astrbot_plugin_wtu_wechat.git
```

---

## 指令一览

| 指令 | 权限 | 说明 |
| --- | --- | --- |
| `/wtu add` | 管理员 | 将当前群聊/私聊加入转发白名单 |
| `/wtu remove` | 管理员 | 将当前群聊/私聊移出白名单 |
| `/wtu list` | 管理员 | 查看当前全部白名单会话 |
| `/wtu check` | 管理员 | 立即抓取并推送非政治类新新闻 |
| `/wtu retry` | 管理员 | 将失败的投递重置并立即重试补发 |
| `/wtu latest [n]` | 所有人 | 查看最近 `n` 条非政治类新闻（默认 5，最多 10） |
| `/wtu status` | 管理员 | 查看监控栏目、过滤开关、轮询间隔与待补发状态 |
| `/wtu test` | 管理员 | 向当前会话发送一条测试消息，验证主动推送能力 |
| `/wtu help` | 所有人 | 查看帮助说明 |

---

## 主要配置项

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `account_name` | `武汉纺织大学新闻文化网` | 消息标题来源名称 |
| `enabled` | `true` | 是否启用自动轮询转发 |
| `poll_interval_minutes` | `60` | 轮询间隔（分钟），默认 1 小时一次（最小 5 分钟） |
| `wtu_news_categories` | `["xxxw.htm", "zhxw1.htm", "xsdt.htm", "mtbd.htm"]` | 抓取栏目（默认不含思想观点等） |
| `wtu_news_fetch_detail` | `true` | 按需抓取详情页（完整标题、正文首段摘要、封面图） |
| `filter_political_enabled` | `true` | 自动过滤政治类新闻 |
| `political_exclude_keywords` | `[]` | 自定义追加政治过滤关键词 |
| `use_llm_political_filter` | `false` | 可选开启大模型语义二次判断 |
| `whitelist_sessions` | `[]` | 白名单 `unified_msg_origin` 列表（与 `/wtu add` 合并） |
| `render_mode` | `auto` | 发送模式：`auto` / `text` / `markdown` / `image` |
| `send_cover_image` | `true` | 是否附带新闻封面图 |
| `include_link` | `true` | 是否包含原文链接 |
| `max_push_per_round` | `5` | 单轮最大推送条数（超出部分自动排队顺延） |
| `skip_media_reposts` | `false` | 可选跳过 `〖媒体名〗` 开头的外部媒体转载新闻 |
| `dedup_similar_titles` | `true` | 72 小时内自动对高度相似标题去重，防止多栏目重复刷屏 |
| `skip_initial_push` | `true` | 首次运行仅建立基线不刷屏 |

---

## 开源协议

[MIT License](./LICENSE)
