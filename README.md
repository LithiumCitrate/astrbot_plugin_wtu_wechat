# astrbot_plugin_wtu_wechat

<p align="center">
  <strong>武汉纺织大学微信公众号推文多平台自动转发插件（AstrBot）</strong>
</p>

专为 [AstrBot](https://github.com/AstrBotDevs/AstrBot)（`>=4.16.0`）打造的多平台公众号推文转发插件。  
定时监控微信公众号 **“武汉纺织大学”** 的新推文，按白名单主动推送到任意已接入 AstrBot 的聊天会话（群聊 / 私聊 / 频道）。

---

## 设计理念：不重复造轮子

微信公众号生态本身没有公开的免登录全量 RSS，因此本插件采用**多源可插拔架构**，复用成熟开源生态与 AstrBot 原生能力：

- **标准 RSS / Atom / JSON Feed 订阅源（推荐获取 100% 全量推文）**：无缝兼容 [WeWe-RSS](https://github.com/cooderl/wewe-rss)、[we-mp-rss](https://github.com/rachelos/we-mp-rss)、[RSSHub](https://github.com/DIYgod/RSSHub) 等开源工具生成的公众号订阅源。
- **微信公众平台后台官方接口（`mp_api`，高级可选）**：填写自备的 `cookie` + `token` 即可直连 `mp.weixin.qq.com/cgi-bin/appmsg` 获取全量推文（含摘要、封面图、精确发布时间），无需额外部署 Docker 服务。
- **武纺大官网精选公众号源（`wtu_site`，默认开启、免登录）**：开箱即用，自动抓取 `www.wtu.edu.cn` 官网展示的官方公众号 `mp.weixin.qq.com` 推文（可选同步扫描 `news.wtu.edu.cn`）。
- **零额外依赖**：仅依赖 AstrBot 镜像已内置的 `aiohttp`、`beautifulsoup4`、`Pillow` 以及 Python 标准库（`sqlite3`、`xml.etree`、`json`）。

> 若你同时有“在群里发送任意公众号链接自动 AI 总结精读”的需求，推荐搭配开源插件 [`VesperaZephyr/astrbot_plugin_wechat_article`](https://github.com/VesperaZephyr/astrbot_plugin_wechat_article)；若你只需要通用多源 RSS 编排，也可了解 [`FlanChanXwO/astrbot_plugin_rsshub`](https://github.com/FlanChanXwO/astrbot_plugin_rsshub) 或 [`RhoninSeiei/astrbot_plugin_rss_forwarder`](https://github.com/RhoninSeiei/astrbot_plugin_rss_forwarder)。

---

## 核心特性

- **多平台广泛支持**：基于 AstrBot 原生 `unified_msg_origin` + `context.send_message()`，声明并适配全部常见平台：
  - QQ 官方机器人（`qq_official` / `qq_official_webhook`）— 内置安全 Markdown 子集、失败自动降级纯文本、主动推送兼容
  - OneBot v11 / NapCat / Lagrange（`aiocqhttp`）
  - Telegram（`telegram`）、Discord（`discord`）、Slack（`slack`）、KOOK（`kook`）
  - 飞书（`lark`）、钉钉（`dingtalk`）、企业微信（`wecom` / `wecom_ai_bot`）
  - 个人微信 / 公众号（`weixin_oc` / `weixin_official_account`）
  - Satori、Misskey、LINE、Mattermost、WebChat 等
- **白名单会话管理**：支持在 WebUI 配置或直接通过 `/wtu add` / `/wtu remove` 在目标群聊、私聊中动态增删，数据持久化于 SQLite（WAL 模式）。
- **自定义轮询 + 熄灯停工**：
  - 默认 **每 6 小时（360 分钟）轮询一次**，可在插件设置中自由调整（最小 5 分钟）。
  - 默认开启 **23:30 熄灯停工**（次日 **07:00** 恢复自动轮询），起止时间与时区均可自定义；手动指令不受熄灯限制。
- **防刷屏与可靠去重**：
  - 首次运行默认仅建立基线，不推送历史旧文。
  - 基于微信文章规范化标识（`__biz+mid+idx` 或 `/s/<slug>`）做持久化去重。
  - 单轮最大推送条数限制、单会话失败隔离（某个群推送失败不影响其他白名单会话）。
- **多种渲染模式**：
  - `auto`（默认）：QQ 官方默认安全纯文本，Markdown 友好平台默认富文本，自动附带封面图并在失败时降级。
  - `text`：纯文本。
  - `markdown`：Markdown（QQ 官方自动转安全子集）。
  - `image`：使用 Pillow 生成带封面图与标题摘要的 PNG 卡片（无中文字体时自动降级纯文本）。

---

## 安装方法

### 方式一：通过 AstrBot 插件市场 / Git URL 安装

在 AstrBot WebUI → 插件管理 → 安装插件，填入仓库地址：

```text
https://github.com/LithiumCitrate/astrbot_plugin_wtu_wechat
```

### 方式二：手动克隆安装

```bash
cd AstrBot/data/plugins
git clone https://github.com/LithiumCitrate/astrbot_plugin_wtu_wechat.git
```

重启 AstrBot 或在管理后台重载插件即可生效。

---

## 指令一览

| 指令 | 权限 | 说明 |
| --- | --- | --- |
| `/wtu add` | 管理员 | 将当前群聊/私聊加入转发白名单 |
| `/wtu remove` | 管理员 | 将当前群聊/私聊移出白名单 |
| `/wtu list` | 管理员 | 查看当前全部白名单会话 |
| `/wtu check` | 管理员 | 立即抓取并检查一次新推文（忽略熄灯时段） |
| `/wtu latest [n]` | 所有人 | 查看最近 `n` 条推文（默认 3，最多 10） |
| `/wtu status` | 管理员 | 查看插件运行状态、轮询间隔、熄灯时段与各数据源健康度 |
| `/wtu test` | 管理员 | 向当前会话发送一条测试消息，验证主动推送能力 |
| `/wtu help` | 所有人 | 查看帮助说明 |

---

## 主要配置项

在 AstrBot WebUI 的插件配置页中可直接可视化修改：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `account_name` | `武汉纺织大学` | 目标微信公众号名称 |
| `enabled` | `true` | 是否启用自动轮询转发 |
| `poll_interval_minutes` | `360` | 轮询间隔（分钟），默认 6 小时一次 |
| `quiet_hours_enabled` | `true` | 是否开启熄灯停工免打扰时段 |
| `quiet_start` | `23:30` | 熄灯开始时间（`HH:MM`） |
| `quiet_end` | `07:00` | 熄灯结束时间（`HH:MM`） |
| `initial_delay_seconds` | `45` | 启动后首次检查延迟（秒） |
| `skip_initial_push` | `true` | 首次运行仅建立基线，防止历史推文刷屏 |
| `whitelist_sessions` | `[]` | 白名单 `unified_msg_origin` 列表（会与 `/wtu add` 记录合并） |
| `render_mode` | `auto` | 发送模式：`auto` / `text` / `markdown` / `image` |
| `send_cover_image` | `true` | 是否附带封面图 |
| `include_link` | `true` | 是否包含原文链接 |
| `max_push_per_round` | `5` | 单轮最大推送条数 |
| `enable_wtu_site_source` | `true` | 启用武纺大官网精选免登录源 |
| `wtu_site_include_news` | `false` | 额外扫描新闻网中的微信推文链接 |
| `rss_urls` | `[]` | RSS / Atom / JSON Feed 订阅地址（推荐接入 WeWe-RSS / we-mp-rss） |
| `mp_api_enabled` | `false` | 启用微信公众平台后台 `appmsg` 接口（需填写 Cookie/Token） |
| `timezone_offset_hours` | `8.0` | 时区偏移（北京时间 `8.0`） |

---

## 获取 100% 全量推文建议

武纺大官网首页（`wtu_site`）免登录即可工作，但只展示学校官网精选的公众号推文。若需要 **100% 不漏推**，建议任选以下一种方式补充数据源：

1. **接入 WeWe-RSS / we-mp-rss（推荐）**：
   在有余量内存的设备或云端运行 [WeWe-RSS](https://github.com/cooderl/wewe-rss) 或 [we-mp-rss](https://github.com/rachelos/we-mp-rss)，订阅“武汉纺织大学”公众号后，把生成的 `.rss` / `.atom` / `.json` 链接填入本插件的 `rss_urls` 配置项即可。
2. **启用 `mp_api` 模式（零额外容器内存）**：
   在浏览器登录微信公众平台后台，从请求头获取 `Cookie` 与 URL 中的 `token`，填入插件配置并开启 `mp_api_enabled`。

---

## QQ 官方机器人（`qq_official`）说明

- AstrBot `>=4.28` 已支持 QQ 官方群聊与私聊主动推送，但群聊会话需先在群内发过至少一条消息（例如 `/wtu add`）以缓存场景信息（`scene`）。
- 若 QQ 官方机器人平台未报备 `mp.weixin.qq.com` 域名导致带链接消息被过滤，可将 `render_mode` 设为 `image`（图文卡片）或将 `include_link` 设为 `false`。
- 注意 QQ 官方主动消息频率与额度限制，默认的 6 小时轮询间隔 + 23:30 熄灯停工已对额度非常友好。

---

## 开发与测试

```bash
python -m unittest discover -s tests -v
```

运行数据默认保存在 `AstrBot/data/plugin_data/astrbot_plugin_wtu_wechat/state.db`。

## 开源协议

[MIT License](./LICENSE)
