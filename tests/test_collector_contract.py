"""离线验证旧采集入口的多站点汇总、消息确认和文章字段。"""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scrapy import signals
from scrapy.http import HtmlResponse

import main
from csi_crawlers.pipelines import RabbitMQPipeline
from csi_crawlers.spiders.bearblog import BearblogSpider


class CollectorContractTests(unittest.TestCase):
    """以模拟的 Scrapy 信号驱动真实采集入口，不启动网络或消息服务。"""

    def setUp(self):
        """准备两个站点及新旧格式混用的输出队列。"""
        self.ctx = Mock(
            config={},
            inputs={
                "platforms": {"type": "value", "value": ["bearblog", "thepaper"]},
                "resources_config": {"type": "value", "value": {"bearblog": {"sections": ["发现"]}}},
            },
            outputs={
                "articles": {"type": "reference", "streams": [{"queue_name": "a"}], "value": "old"},
                "legacy": {"type": "reference", "value": ["a", "b"]},
            },
        )
        self.ctx.get_config.return_value = None
        self.outcomes = {"bearblog": "finished", "thepaper": "finished"}
        self.process = self.enterContext(patch.object(main, "CrawlerProcess")).return_value
        self.enterContext(patch.object(main, "LoopingCall"))
        self.enterContext(patch.object(main, "get_project_settings"))
        self.process.create_crawler.side_effect = [Mock(), Mock()]
        self.process.start.side_effect = self.emit_signals

    def emit_signals(self):
        """按实际注册的回调模拟站点结束和数据发布失败。"""
        for call, outcome in zip(self.process.crawl.call_args_list, self.outcomes.items(), strict=True):
            name, reason = outcome
            spider = SimpleNamespace(name=name)
            callbacks = {
                entry.kwargs["signal"]: entry.args[0]
                for entry in call.args[0].signals.connect.call_args_list
            }
            callbacks[signals.spider_opened](spider)
            if reason == "item_error":
                callbacks[signals.item_error]({}, None, spider, RuntimeError("发布失败"))
                reason = "finished"
            callbacks[signals.spider_closed](spider, reason)

    def test_empty_success_and_site_resources(self):
        """两个站点正常结束且零条数据仍成功，栏目不能泄漏给其他站点。"""
        result = main.run(self.ctx)
        self.assertEqual(result["success_spiders"], ["bearblog", "thepaper"])
        self.assertEqual(result["total_items_scraped"], 0)
        first, second = self.process.crawl.call_args_list
        self.assertEqual(first.kwargs["sections"], "发现")
        self.assertNotIn("sections", second.kwargs)
        for call in (first, second):
            self.assertEqual(call.kwargs["rabbitmq_queue"], "a,b")

    def test_partial_failure(self):
        """一个站点失败仍返回成功站点及失败明细。"""
        self.outcomes["thepaper"] = "shutdown"
        result = main.run(self.ctx)
        self.assertEqual(result["success_spiders"], ["bearblog"])
        self.assertEqual(result["failed_spiders"][0]["name"], "thepaper")

    def test_all_failed(self):
        """全部站点异常关闭时组件失败。"""
        self.outcomes = dict.fromkeys(self.outcomes, "shutdown")
        with self.assertRaises(main.ComponentFailure):
            main.run(self.ctx)

    def test_item_error_overrides_success(self):
        """即使站点正常结束，消息发布错误也必须传播到组件。"""
        self.outcomes["thepaper"] = "item_error"
        with self.assertRaisesRegex(main.ComponentFailure, "thepaper.*发布失败"):
            main.run(self.ctx)

    def test_partial_delivery_is_not_success(self):
        """批量投递必须获得全部去重后目标队列的确认。"""
        client = self.ctx.rabbitmq
        pipeline = RabbitMQPipeline(client, "a", self.ctx)
        pipeline.crawler = SimpleNamespace(spider=Mock(rabbitmq_queue="a,b,a"))
        pipeline.open_spider()
        client.send_messages_batch.return_value = 1
        with self.assertRaisesRegex(RuntimeError, "message_id"):
            pipeline.process_item({"source_id": "sample"})
        self.ctx.mark_successful_result.assert_not_called()
        client.send_messages_batch.return_value = 2
        pipeline.process_item({"source_id": "sample"})
        self.ctx.mark_successful_result.assert_called_once()
        for call in client.send_messages_batch.call_args_list:
            self.assertEqual(call.args[0], ["a", "b"])
            self.assertTrue(call.kwargs["message_id"])

    def test_article_list_pagination_and_detail(self):
        """使用脱敏页面样本验证列表、页数限制、栏目传递和详情输出。"""
        spider = BearblogSpider(page="2")
        first, = spider.default_start(None)
        html = '<ul class="discover-posts"><li><div><a href="/sample/">文章</a></div></li></ul><a>Next</a>'
        listing = HtmlResponse(first.url, request=first, body=html, encoding="utf-8")
        detail, following = first.callback(listing)
        self.assertEqual(following.meta["current_page"], 1)
        last = listing.replace(request=following, url=following.url)
        self.assertEqual(len(list(following.callback(last))), 1)
        body = '<main><h1>样本标题</h1><time datetime="2026-01-01"></time>正文</main>'
        article, = detail.callback(HtmlResponse(detail.url, request=detail, body=body, encoding="utf-8"))
        self.assertEqual(article["entity_type"], "article")
        self.assertEqual(article["source_id"], "sample")
        self.assertEqual(article["section"], "发现")
        self.assertEqual(article["title"], "样本标题")
        self.assertIn("正文", article["raw_content"])
