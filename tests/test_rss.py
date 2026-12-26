import json
import os
import tempfile
import unittest
from io import StringIO
from types import SimpleNamespace
from unittest import mock

from hype.config import Config, ConfigException, RSSFeed
from hype.hype import Hype


AUTH_YAML = """\
bot_account:
  server: "https://mastodon.example"
  access_token: "token"
"""


class FakeClient:
    def __init__(self, failures=0):
        self.failures = failures
        self.posts = []

    def status_post(self, text, visibility="public"):
        if self.failures:
            self.failures -= 1
            raise RuntimeError("temporary Mastodon failure")
        self.posts.append((text, visibility))


class FakeResponse:
    def __init__(self, payload):
        self.content = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def raise_for_status(self):
        return None


class RSSConfigTests(unittest.TestCase):
    def test_feed_defaults_and_custom_settings(self):
        default = RSSFeed("https://example.com/feed.xml")
        self.assertEqual(default.interval, 10)
        self.assertEqual(default.limit, 5)

        custom = RSSFeed(
            "https://example.com/feed.xml", {"interval": 25, "limit": 2}
        )
        self.assertEqual(custom.interval, 25)
        self.assertEqual(custom.limit, 2)

    def test_config_accepts_mapping_and_list_feeds(self):
        configurations = [
            """\
rss_feeds:
  "https://example.com/one.xml":
    interval: 15
    limit: 2
  "https://example.com/two.xml": {}
""",
            """\
rss_feeds:
  - url: "https://example.com/one.xml"
    interval: 15
    limit: 2
  - "https://example.com/two.xml"
""",
        ]
        for configuration in configurations:
            with self.subTest(configuration=configuration):
                with mock.patch(
                    "builtins.open",
                    side_effect=[StringIO(AUTH_YAML), StringIO(configuration)],
                ):
                    config = Config()
                self.assertEqual(len(config.rss_feeds), 2)
                self.assertEqual(config.rss_feeds[0].interval, 15)
                self.assertEqual(config.rss_feeds[0].limit, 2)
                self.assertEqual(config.rss_feeds[1].interval, 10)
                self.assertEqual(config.rss_feeds[1].limit, 5)

    def test_invalid_feed_settings_are_rejected(self):
        for url, props in [
            ("not-a-url", {}),
            ("https://example.com/feed.xml", {"interval": 0}),
            ("https://example.com/feed.xml", {"limit": True}),
        ]:
            with self.subTest(url=url, props=props):
                with self.assertRaises(ConfigException):
                    RSSFeed(url, props)


class RSSPostingTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.state_path = os.path.join(self.tempdir.name, "state", "rss.json")
        self.state_patch = mock.patch("hype.hype.RSS_STATE_PATH", self.state_path)
        self.state_patch.start()

    def tearDown(self):
        self.state_patch.stop()
        self.tempdir.cleanup()

    def make_bot(self, feeds, entries_by_url=None, failures=0):
        config = SimpleNamespace(log_level="CRITICAL", rss_feeds=feeds)
        bot = Hype(config)
        bot.client = FakeClient(failures=failures)
        if entries_by_url is not None:
            bot.fetch_rss_entries = lambda url: entries_by_url[url]
        return bot

    @staticmethod
    def entry(number):
        return {
            "id": f"article-{number}",
            "title": f"Article {number}",
            "link": f"https://example.com/articles/{number}",
        }

    def test_default_limit_posts_five_articles(self):
        url = "https://example.com/feed.xml"
        feed = RSSFeed(url)
        entries = [self.entry(number) for number in range(6, 0, -1)]
        bot = self.make_bot([feed], {url: entries})

        bot.check_rss_feed(feed)

        self.assertEqual(len(bot.client.posts), 5)
        self.assertFalse(
            any(text.startswith("Article 1\n") for text, _ in bot.client.posts)
        )

    def test_limit_backlog_and_persistent_deduplication(self):
        url = "https://example.com/feed.xml"
        entries = [self.entry(3), self.entry(2), self.entry(1)]
        feed = RSSFeed(url, {"limit": 2})

        first = self.make_bot([feed], {url: entries})
        first.check_rss_feed(feed)
        self.assertEqual(
            [text for text, _ in first.client.posts],
            [
                "Article 2\nhttps://example.com/articles/2",
                "Article 3\nhttps://example.com/articles/3",
            ],
        )
        self.assertTrue(all(v == "public" for _, v in first.client.posts))

        # A new bot instance reads the state file. The older, still-unseen
        # article is eligible, but neither published article is repeated.
        restarted = self.make_bot([feed], {url: entries})
        restarted.check_rss_feed(feed)
        restarted.check_rss_feed(feed)
        self.assertEqual(
            [text for text, _ in restarted.client.posts],
            ["Article 1\nhttps://example.com/articles/1"],
        )

        third = self.make_bot([feed], {url: entries})
        third.check_rss_feed(feed)
        self.assertEqual(third.client.posts, [])
        with open(self.state_path) as state_file:
            state = json.load(state_file)
        self.assertEqual(len(state["seen"]), 6)

    def test_same_article_is_not_posted_by_two_feeds(self):
        first_url = "https://one.example/feed.xml"
        second_url = "https://two.example/feed.xml"
        first_entry = {
            "id": "first-guid",
            "title": "Shared article",
            "link": "https://example.com/shared",
        }
        second_entry = {
            "id": "second-guid",
            "title": "Shared article",
            "link": "https://example.com/shared",
        }
        feeds = [RSSFeed(first_url), RSSFeed(second_url)]
        bot = self.make_bot(
            feeds, {first_url: [first_entry], second_url: [second_entry]}
        )

        bot.check_rss_feeds()

        self.assertEqual(len(bot.client.posts), 1)

    def test_same_guid_in_different_feeds_does_not_hide_articles(self):
        first_url = "https://one.example/feed.xml"
        second_url = "https://two.example/feed.xml"
        feeds = [RSSFeed(first_url), RSSFeed(second_url)]
        bot = self.make_bot(
            feeds,
            {
                first_url: [
                    {
                        "id": "shared-guid",
                        "title": "First article",
                        "link": "https://one.example/article",
                    }
                ],
                second_url: [
                    {
                        "id": "shared-guid",
                        "title": "Second article",
                        "link": "https://two.example/article",
                    }
                ],
            },
        )

        bot.check_rss_feeds()

        self.assertEqual(len(bot.client.posts), 2)

    def test_failed_post_is_retried_without_duplicates(self):
        url = "https://example.com/feed.xml"
        feed = RSSFeed(url)
        bot = self.make_bot([feed], {url: [self.entry(1)]}, failures=1)

        bot.check_rss_feed(feed)
        self.assertEqual(bot.client.posts, [])
        bot.check_rss_feed(feed)
        bot.check_rss_feed(feed)

        self.assertEqual(len(bot.client.posts), 1)

    def test_invalid_entry_does_not_block_valid_article(self):
        url = "https://example.com/feed.xml"
        feed = RSSFeed(url, {"limit": 1})
        bot = self.make_bot([feed], {url: [{"id": "no-content"}, self.entry(1)]})

        bot.check_rss_feed(feed)

        self.assertEqual(len(bot.client.posts), 1)
        self.assertIn("Article 1", bot.client.posts[0][0])

    def test_fetches_and_parses_rss_with_timeout(self):
        payload = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Example</title>
<item><guid>article-1</guid><title>Article 1</title>
<link>https://example.com/articles/1</link></item>
</channel></rss>"""
        bot = self.make_bot([])
        with mock.patch(
            "hype.hype.requests.get", return_value=FakeResponse(payload)
        ) as getting:
            entries = bot.fetch_rss_entries("https://example.com/feed.xml")

        self.assertEqual(entries[0]["title"], "Article 1")
        self.assertEqual(getting.call_args.kwargs["timeout"], 30)

    @mock.patch("hype.hype.time.sleep", side_effect=KeyboardInterrupt)
    @mock.patch("hype.hype.schedule")
    def test_each_feed_gets_its_own_schedule(self, schedule_mock, sleep_mock):
        first = RSSFeed("https://one.example/feed.xml", {"interval": 10})
        second = RSSFeed("https://two.example/feed.xml", {"interval": 15})
        bot = self.make_bot([first, second], {})
        bot.config.interval = 60
        bot.config.trending_tags = None
        bot.boost = mock.Mock()
        bot.check_rss_feeds = mock.Mock()

        with self.assertRaises(KeyboardInterrupt):
            bot.start()

        self.assertEqual(
            schedule_mock.every.call_args_list,
            [mock.call(60), mock.call(10), mock.call(15)],
        )
        bot.check_rss_feeds.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
