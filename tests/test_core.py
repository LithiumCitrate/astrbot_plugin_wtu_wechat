from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.formatter import format_latest_list, format_markdown, format_plain_text, render_article_card_png
from core.models import Article, build_article_key, canonicalize_url
from core.scheduler import is_in_quiet_hours
from core.sources import (
    parse_feed_document,
    parse_mp_appmsg_response,
    parse_wtu_homepage_wechat,
    parse_wtu_news_wechat,
)
from core.store import PluginStore


class TestModels(unittest.TestCase):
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
          <a href="https://www.douyin.com/video/123" target="_blank">
            <h3>抖音视频</h3><p>抖音</p>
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


class TestQuietHours(unittest.TestCase):
    def test_overnight_quiet_hours(self):
        # 23:29 CST (15:29 UTC) -> active
        self.assertFalse(
            is_in_quiet_hours(
                enabled=True,
                start_hhmm="23:30",
                end_hhmm="07:00",
                tz_offset_hours=8.0,
                now_utc=datetime(2026, 12, 23, 15, 29, tzinfo=timezone.utc),
            )
        )
        # 23:30 CST (15:30 UTC) -> quiet
        self.assertTrue(
            is_in_quiet_hours(
                enabled=True,
                start_hhmm="23:30",
                end_hhmm="07:00",
                tz_offset_hours=8.0,
                now_utc=datetime(2026, 12, 23, 15, 30, tzinfo=timezone.utc),
            )
        )
        # 06:59 CST (22:59 UTC prev day) -> quiet
        self.assertTrue(
            is_in_quiet_hours(
                enabled=True,
                start_hhmm="23:30",
                end_hhmm="07:00",
                tz_offset_hours=8.0,
                now_utc=datetime(2026, 12, 23, 22, 59, tzinfo=timezone.utc),
            )
        )
        # 07:00 CST (23:00 UTC) -> active
        self.assertFalse(
            is_in_quiet_hours(
                enabled=True,
                start_hhmm="23:30",
                end_hhmm="07:00",
                tz_offset_hours=8.0,
                now_utc=datetime(2026, 12, 23, 23, 0, tzinfo=timezone.utc),
            )
        )

    def test_disabled_quiet_hours(self):
        self.assertFalse(
            is_in_quiet_hours(
                enabled=False,
                start_hhmm="23:30",
                end_hhmm="07:00",
                tz_offset_hours=8.0,
                now_utc=datetime(2026, 12, 23, 16, 0, tzinfo=timezone.utc),
            )
        )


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
                    key="wx:s:abc",
                    title="测试推文",
                    url="https://mp.weixin.qq.com/s/abc",
                    source_id="wtu_site",
                    source_name="官网",
                    account_name="武汉纺织大学",
                    summary="摘要内容",
                    published_at=1797561600,
                )
                self.assertFalse(store.is_seen("wtu_site", art.key))
                store.record_articles("wtu_site", [art], pushed=True)
                self.assertTrue(store.is_seen("wtu_site", art.key))
                self.assertEqual(store.count_seen("wtu_site"), 1)
            finally:
                store.close()

    def test_formatters_and_schema_defaults(self):
        art = Article(
            key="wx:s:xyz",
            title="纺大[初雪]来啦*重要*",
            url="https://mp.weixin.qq.com/s/xyz",
            source_id="wtu_site",
            source_name="武纺大官网精选公众号源",
            account_name="武汉纺织大学",
            summary="今天武汉下雪了_校园很美",
            published_at=1797561600,
        )
        plain = format_plain_text(art, include_link=True, tz_offset_hours=8.0)
        self.assertIn("【武汉纺织大学】新推文", plain)
        self.assertIn("原文链接：", plain)

        md = format_markdown(art, qq_safe=True, include_link=True, tz_offset_hours=8.0)
        self.assertIn("［初雪］", md)
        self.assertIn("\\_", md)

        lst = format_latest_list([art])
        self.assertIn("1. 纺大[初雪]来啦*重要*", lst)

        # Card PNG renders on machines with CJK fonts (Windows/Linux Noto/WenQuanYi)
        png = render_article_card_png(art)
        if png is not None:
            self.assertTrue(png.startswith(b"\x89PNG"))

        # Verify schema defaults match user requirement (6h polling, 23:30 lights out)
        schema_path = ROOT / "_conf_schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertEqual(schema["poll_interval_minutes"]["default"], 360)
        self.assertTrue(schema["quiet_hours_enabled"]["default"])
        self.assertEqual(schema["quiet_start"]["default"], "23:30")


if __name__ == "__main__":
    unittest.main()
