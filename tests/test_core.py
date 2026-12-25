from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.filters import match_political_keyword
from core.formatter import format_latest_list, format_markdown, format_plain_text, render_article_card_png
from core.models import Article, build_article_key, canonicalize_url
from core.sender import can_send_to_target, download_cover_bytes, normalize_cover_image
from core.sources import (
    parse_feed_document,
    parse_mp_appmsg_response,
    parse_wtu_homepage_wechat,
    parse_wtu_news_detail,
    parse_wtu_news_list,
    parse_wtu_news_wechat,
)
from core.store import PluginStore


class TestModels(unittest.TestCase):
    def test_canonicalize_and_key_wtu_news(self):
        u1 = "http://news.wtu.edu.cn/info/1002/152297.htm#top"
        u2 = "https://news.wtu.edu.cn/info/1002/152297.htm"
        self.assertEqual(canonicalize_url(u1), u2)
        self.assertEqual(build_article_key(u1), "wtunews:1002:152297")
        self.assertEqual(build_article_key(u1), build_article_key(u2))

    def test_canonicalize_and_key_wechat_short(self):
        u1 = "http://mp.weixin.qq.com/s/-ali62zYVj3QDL-extbHXw?from=singlemessage#rd"
        u2 = "https://mp.weixin.qq.com/s/-ali62zYVj3QDL-extbHXw"
        self.assertEqual(canonicalize_url(u1), u2)
        self.assertEqual(build_article_key(u1), build_article_key(u2))
        self.assertEqual(build_article_key(u1), "wx:s:-ali62zYVj3QDL-extbHXw")

    def test_canonicalize_and_key_wechat_long(self):
        u1 = "https://mp.weixin.qq.com/s?__biz=MjM5NjQ0MTg5Mw==&mid=2650901067&idx=1&sn=abc&chksm=xyz&scene=23"
        u2 = "https://mp.weixin.qq.com/s?__biz=MjM5NjQ0MTg5Mw==&mid=2650901067&idx=1&sn=abc"
        self.assertEqual(canonicalize_url(u1), u2)
        self.assertEqual(build_article_key(u1), "wx:MjM5NjQ0MTg5Mw==:2650901067:1")


class TestWtuNewsAndFilter(unittest.TestCase):
    def test_parse_wtu_news_list(self):
        html = """
        <ul>
          <li><span>2026-12-23</span><a href="info/1002/152297.htm">我校全国重点实验室团队荣膺“全国杰出专业技术团队”</a></li>
          <li><span>2026-12-22</span><a href="info/1002/152197.htm">学校举办2026年“双带头人”教师党支部书记培训班</a></li>
          <li><a href="info/1052/29237.htm">官方微信</a></li>
        </ul>
        """
        items = parse_wtu_news_list(html, category_page="xxxw.htm")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].key, "wtunews:1002:152297")
        self.assertEqual(items[0].source_name, "学校新闻")
        self.assertIsNotNone(items[0].published_at)

    def test_parse_wtu_news_detail(self):
        html = """
        <html><body>
          <h1>我校全国重点实验室团队荣膺“全国杰出专业技术团队”</h1>
          <div class="meta">发布时间：2026-12-23</div>
          <div class="v_news_content">
            <p>12月23日，全国杰出专业技术人才和团队表彰大会在北京召开。武汉纺织大学团队被授予荣誉称号。</p>
            <img src="/__local/0/BE/50/sample.jpg" />
          </div>
        </body></html>
        """
        detail = parse_wtu_news_detail(html, "https://news.wtu.edu.cn/info/1002/152297.htm")
        self.assertEqual(detail["title"], "我校全国重点实验室团队荣膺“全国杰出专业技术团队”")
        self.assertIn("表彰大会在北京召开", detail["summary"])
        self.assertEqual(detail["cover_url"], "https://news.wtu.edu.cn/__local/0/BE/50/sample.jpg")
        self.assertIsNotNone(detail["published_at"])

    def test_political_keyword_filter(self):
        political_titles = [
            "学校举办2026年“双带头人”教师党支部书记培训班",
            "学校廉洁教育艺术作品展在阳光校区开展",
            "学校举行第8期“团结•奋进”大讲堂暨党的二十届五中全会精神宣讲",
            "学校组织新提拔中层干部开展警示教育暨集体廉政谈话",
            "我校知联会多项工作获省知联会通报表扬",
            "【书记面对面】跨越时空的科学对话",
        ]
        for title in political_titles:
            self.assertIsNotNone(match_political_keyword(title), f"Expected political match for: {title}")

        normal_titles = [
            "我校全国重点实验室团队荣膺“全国杰出专业技术团队”",
            "我校顺利完成2027年全国硕士研究生招生考试初试组考工作",
            "新增3个！我校通过工程教育认证专业创年度新高",
            "一个人走得快，一群人走得远：武纺大8间寝室全员考（保）研，书写朋辈成长故事",
            "冬至阳生 春归有期 ——国际教育学院举办“二十四节气·冬至”文化体验活动",
            "【学术聚焦】2026年第57期：计算机与人工智能学院胡新荣教授团队发表新成果",
            "学校国际学术期刊Advanced Textiles《先进纺织（英文）》正式上线",
        ]
        for title in normal_titles:
            self.assertIsNone(match_political_keyword(title), f"Unexpected political match for: {title}")

        # Routine attendance mention inside body/summary must NOT cause a false positive
        self.assertIsNone(
            match_political_keyword(
                "冬至阳生 春归有期 ——国际教育学院举办“二十四节气·冬至”文化体验活动",
                "国际教育学院举办冬至文化体验活动。学院直属党支部书记、教师代表与国际学生一起包饺子。",
            )
        )
        # Unambiguous political topic inside summary IS still caught
        self.assertIsNotNone(
            match_political_keyword(
                "学校召开专题工作会议",
                "会议围绕全面从严治党和中央八项规定精神落实进行了部署。",
            )
        )


class TestSources(unittest.TestCase):
    def test_parse_rss2(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0">
          <channel>
            <title>武汉纺织大学</title>
            <item>
              <title>纺大初雪来啦！</title>
              <link>https://mp.weixin.qq.com/s/testSnow1</link>
              <description><![CDATA[<p>阳光校区银装素裹</p><img src="https://mmbiz.qpic.cn/cover.jpg"/>]]></description>
              <pubDate>Fri, 18 Dec 2026 02:30:00 +0000</pubDate>
            </item>
          </channel>
        </rss>"""
        items = parse_feed_document(xml, source_id="rss:1", source_name="test", account_name="武汉纺织大学")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "纺大初雪来啦！")
        self.assertEqual(items[0].cover_url, "https://mmbiz.qpic.cn/cover.jpg")
        self.assertIn("银装素裹", items[0].summary)
        self.assertIsNotNone(items[0].published_at)

    def test_parse_atom(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>武汉纺织大学</title>
          <entry>
            <id>tag:1</id>
            <title>考研加油</title>
            <link rel="alternate" href="https://mp.weixin.qq.com/s/atomPost1"/>
            <published>2026-12-20T08:00:00Z</published>
            <summary>祝你一战成硕</summary>
          </entry>
        </feed>"""
        items = parse_feed_document(xml, source_id="rss:2", source_name="atom", account_name="武汉纺织大学")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].key, "wx:s:atomPost1")
        self.assertEqual(items[0].summary, "祝你一战成硕")

    def test_parse_json_feed(self):
        doc = {
            "version": "https://jsonfeed.org/version/1.1",
            "title": "武汉纺织大学",
            "items": [
                {
                    "id": "1",
                    "url": "https://mp.weixin.qq.com/s/jsonPost1",
                    "title": "校园通知",
                    "summary": "期末考试安排已发布",
                    "image": "https://example.com/a.png",
                    "date_published": "2026-12-21T10:00:00+08:00",
                }
            ],
        }
        items = parse_feed_document(
            json.dumps(doc, ensure_ascii=False),
            source_id="rss:3",
            source_name="jf",
            account_name="武汉纺织大学",
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].cover_url, "https://example.com/a.png")

    def test_parse_wtu_homepage_wechat(self):
        html = """
        <div class="rong2 flex">
          <a href="https://mp.weixin.qq.com/s/-ali62zYVj3QDL-extbHXw" target="_blank">
            <span style="background-image: url(/__local/cover1.jpg);"></span>
            <div class="rongtitle ico2"><h3>纺大，初雪！</h3><p>微信公众号</p></div>
          </a>
        </div>
        <div class="rong1">
          <a href="https://mp.weixin.qq.com/s/-ali62zYVj3QDL-extbHXw" target="_blank">
            <span style="background-image: url(/__local/cover1.jpg);"></span>
            <div class="rongtitle ico2"><time class="din2">2026年12月18日</time><h3>纺大，初雪！</h3></div>
          </a>
        </div>
        <a href="https://mp.weixin.qq.com/s/hbrbRepost">〖湖北日报〗某媒体报道</a>
        """
        items = parse_wtu_homepage_wechat(html)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "纺大，初雪！")
        self.assertEqual(items[0].cover_url, "https://www.wtu.edu.cn/__local/cover1.jpg")
        self.assertIsNotNone(items[0].published_at)

    def test_parse_wtu_news_wechat(self):
        html = """
        <a href="https://mp.weixin.qq.com/s/9nKxKckbIoYAEg9Ysd9Bjw">朱建勋：四十余载锻“天衣”</a>
        <a href="https://mp.weixin.qq.com/s/x9uovJ--slyVa46-gr_LAw">〖湖北日报〗转载</a>
        """
        items = parse_wtu_news_wechat(html)
        self.assertEqual(len(items), 1)
        self.assertIn("朱建勋", items[0].title)

    def test_parse_mp_appmsg_response(self):
        data = {
            "base_resp": {"ret": 0, "err_msg": "ok"},
            "app_msg_list": [
                {
                    "title": "校庆公告",
                    "link": "https://mp.weixin.qq.com/s/mpAnnounce1",
                    "digest": "欢迎校友回家",
                    "cover": "https://mmbiz.qpic.cn/c.jpg",
                    "update_time": 1797561600,
                }
            ],
        }
        items = parse_mp_appmsg_response(data)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "校庆公告")
        self.assertEqual(items[0].summary, "欢迎校友回家")


class TestStoreAndFormatter(unittest.TestCase):
    def test_store_whitelist_and_dedup(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "state.db")
            store = PluginStore(db)
            try:
                self.assertTrue(store.add_target("qq_official:GroupMessage:g1", "qq_official", "群1"))
                self.assertFalse(store.add_target("qq_official:GroupMessage:g1", "qq_official", "群1"))
                merged = store.merged_whitelist(["aiocqhttp:GroupMessage:123", "qq_official:GroupMessage:g1"])
                self.assertEqual(merged, ["aiocqhttp:GroupMessage:123", "qq_official:GroupMessage:g1"])
                self.assertTrue(store.remove_target("qq_official:GroupMessage:g1"))

                art = Article(
                    key="wtunews:1002:152297",
                    title="测试新闻",
                    url="https://news.wtu.edu.cn/info/1002/152297.htm",
                    source_id="wtu_news",
                    source_name="学校新闻",
                    account_name="武汉纺织大学新闻文化网",
                    summary="摘要内容",
                    published_at=1797561600,
                )
                self.assertFalse(store.is_seen("wtu_news", art.key))
                store.record_articles("wtu_news", [art], pushed=True)
                self.assertTrue(store.is_seen("wtu_news", art.key))
                self.assertEqual(store.count_seen("wtu_news"), 1)
            finally:
                store.close()

    def test_formatters_and_schema_defaults(self):
        art = Article(
            key="wtunews:1002:152297",
            title="纺大[重点实验室]获奖*重要*",
            url="https://news.wtu.edu.cn/info/1002/152297.htm",
            source_id="wtu_news",
            source_name="学校新闻",
            account_name="武汉纺织大学新闻文化网",
            summary="科研团队获国家级荣誉_详情见全文",
            published_at=1797561600,
        )
        plain = format_plain_text(art, include_link=True, tz_offset_hours=8.0)
        self.assertIn("【武汉纺织大学新闻文化网 · 学校新闻】", plain)
        self.assertIn("原文链接：", plain)

        md = format_markdown(art, qq_safe=True, include_link=True, tz_offset_hours=8.0)
        self.assertIn("［重点实验室］", md)
        self.assertIn("\\_", md)

        lst = format_latest_list([art])
        self.assertIn("1. 纺大[重点实验室]获奖*重要*", lst)

        png = render_article_card_png(art)
        if png is not None:
            self.assertTrue(png.startswith(b"\x89PNG"))

        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertTrue(schema["enable_wtu_news_source"]["default"])
        self.assertTrue(schema["filter_political_enabled"]["default"])
        self.assertFalse(schema["enable_wtu_site_source"]["default"])
        self.assertEqual(schema["poll_interval_minutes"]["default"], 360)
        self.assertNotIn("quiet_hours_enabled", schema)
        self.assertNotIn("quiet_start", schema)
        self.assertNotIn("quiet_end", schema)


class TestSenderAndDeliveries(unittest.TestCase):
    def test_store_deliveries_queue_and_partial_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = PluginStore(os.path.join(tmp, "state.db"))
            try:
                art1 = Article(
                    key="wtunews:1002:1",
                    title="新闻一",
                    url="https://news.wtu.edu.cn/info/1002/1.htm",
                    source_id="wtu_news",
                    source_name="学校新闻",
                    account_name="武汉纺织大学新闻文化网",
                    published_at=100,
                )
                art2 = Article(
                    key="wtunews:1002:2",
                    title="新闻二",
                    url="https://news.wtu.edu.cn/info/1002/2.htm",
                    source_id="wtu_news",
                    source_name="学校新闻",
                    account_name="武汉纺织大学新闻文化网",
                    published_at=200,
                )
                store.record_articles("wtu_news", [art1, art2], pushed=False)
                umos = ["p:GroupMessage:A", "p:GroupMessage:B"]
                self.assertEqual(store.enqueue_deliveries("wtu_news", art1.key, umos), 2)
                # Idempotent enqueue
                self.assertEqual(store.enqueue_deliveries("wtu_news", art1.key, umos), 0)
                self.assertEqual(store.enqueue_deliveries("wtu_news", art2.key, umos), 2)
                self.assertEqual(store.count_pending_deliveries(), 4)
                self.assertEqual(store.pending_umos(), set(umos))

                # Group A succeeds on art1; Group B deferred (missing msg_id)
                store.mark_delivery_sent("wtu_news", art1.key, "p:GroupMessage:A")
                store.mark_delivery_deferred("wtu_news", art1.key, "p:GroupMessage:B", "no msg_id")
                self.assertEqual(store.count_pending_deliveries("p:GroupMessage:B"), 2)
                row = next(
                    r for r in store.list_pending_deliveries(umo="p:GroupMessage:B")
                    if r["article_key"] == art1.key
                )
                self.assertEqual(row["retries"], 0)

                # Once B receives art1, art1 becomes pushed=1 while art2 remains pending
                store.mark_delivery_sent("wtu_news", art1.key, "p:GroupMessage:B")
                with store._conn:
                    p1 = store._conn.execute(
                        "SELECT pushed FROM seen_articles WHERE article_key = ?", (art1.key,)
                    ).fetchone()["pushed"]
                    p2 = store._conn.execute(
                        "SELECT pushed FROM seen_articles WHERE article_key = ?", (art2.key,)
                    ).fetchone()["pushed"]
                self.assertEqual(p1, 1)
                self.assertEqual(p2, 0)

                # Retry cap transitions to failed
                self.assertEqual(
                    store.mark_delivery_retry("wtu_news", art2.key, "p:GroupMessage:A", "boom", max_retries=2),
                    "pending",
                )
                self.assertEqual(
                    store.mark_delivery_retry("wtu_news", art2.key, "p:GroupMessage:A", "boom", max_retries=2),
                    "failed",
                )
            finally:
                store.close()

    def test_can_send_to_target_qq_official(self):
        # Malformed bare ID rejected
        ok, err = can_send_to_target(SimpleNamespace(), "5DAC99F856692C935D0173EE5DC15468")
        self.assertFalse(ok)
        self.assertIn("不合法", err)

        class _FakeMeta:
            id = "电子橘雪莉"
            name = "qq_official"

        inst = SimpleNamespace(
            meta=lambda: _FakeMeta(),
            _session_last_message_id={"g_cached": "m123"},
            _session_scene={"g_cached": "group", "g_empty": "group"},
            _allow_group_proactive_send=False,
        )
        ctx = SimpleNamespace(platform_manager=SimpleNamespace(platform_insts=[inst]))

        self.assertFalse(can_send_to_target(ctx, "电子橘雪莉:GroupMessage:g_empty")[0])
        self.assertTrue(can_send_to_target(ctx, "电子橘雪莉:GroupMessage:g_cached")[0])
        self.assertTrue(can_send_to_target(ctx, "电子橘雪莉:FriendMessage:u_any")[0])

        inst._allow_group_proactive_send = True
        self.assertTrue(can_send_to_target(ctx, "电子橘雪莉:GroupMessage:g_empty")[0])

    def test_normalize_cover_image_and_chunked_download(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed in local test env")

        # Palette PNG wider than 1280px -> clean baseline RGB JPEG <= 1280px
        src = Image.new("P", (1800, 900), color=12)
        buf = io.BytesIO()
        src.save(buf, format="PNG")
        norm = normalize_cover_image(buf.getvalue(), max_width=1280, quality=85)
        self.assertIsNotNone(norm)
        self.assertTrue(norm.startswith(b"\xff\xd8\xff"))
        with Image.open(io.BytesIO(norm)) as out_im:
            self.assertEqual(out_im.format, "JPEG")
            self.assertEqual(out_im.mode, "RGB")
            self.assertEqual(out_im.width, 1280)

        # Corrupt payload rejected cleanly
        self.assertIsNone(normalize_cover_image(b"not an image"))

        # Multi-chunk aiohttp stream must not truncate (regression test for read(n) bug)
        payload_chunks = [b"A" * 16384, b"B" * 16384, b"C" * 10000]
        expected = b"".join(payload_chunks)

        class _FakeContent:
            async def iter_chunked(self, size):
                for c in payload_chunks:
                    yield c

        class _FakeResp:
            status = 200
            headers = {}
            content = _FakeContent()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        class _FakeSession:
            def get(self, url, headers=None, proxy=None):
                return _FakeResp()

        got = asyncio.run(download_cover_bytes(_FakeSession(), "https://news.wtu.edu.cn/test.jpg"))
        self.assertEqual(got, expected)


if __name__ == "__main__":
    unittest.main()
