import contextlib
import io
import itertools
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import requests
from discord_webhook import DiscordEmbed

import main
import history_store


def response(status, body=""):
    result = requests.Response()
    result.status_code = status
    result._content = body.encode("utf-8")
    result._content_consumed = True
    result.encoding = "utf-8"
    return result


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.output = io.StringIO()
        self.stdout = contextlib.redirect_stdout(self.output)
        self.stdout.__enter__()
        self.addCleanup(self.stdout.__exit__, None, None, None)
        self.dry = patch.object(main, "DRY_RUN", False)
        self.dry.start()
        self.addCleanup(self.dry.stop)

    def test_400_retries_without_image_and_204_is_success(self):
        embed = DiscordEmbed(title="News")
        embed.set_image(url="https://example.com/image.jpg")
        images = []

        def send(webhook):
            images.append("image" in webhook.embeds[0])
            return response(400 if len(images) == 1 else 204)

        with patch.object(main.DiscordWebhook, "api_post_request", send):
            self.assertTrue(main.send_webhook("https://example.com/webhook", embed))
        self.assertEqual(images, [True, False])

    def test_repeated_429_has_bounded_retries(self):
        with patch.object(main.DiscordWebhook, "api_post_request",
                          side_effect=lambda: response(429, '{"retry_after": 0.1}')) as send, \
                patch.object(main.time, "sleep") as sleep:
            self.assertFalse(main.send_webhook("https://example.com/webhook", DiscordEmbed(title="News")))
        self.assertEqual(send.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_distinct_hosts_overlap_same_host_serial_and_one_failure_isolated(self):
        sites = [{"url": f"https://{name}"} for name in ("a.test/1", "a.test/2", "b.test/1", "a.test/3")]
        barrier = threading.Barrier(2, timeout=3)
        order = []

        def fetch(site):
            if site["url"].endswith("/1"):
                barrier.wait()
            if "a.test" in site["url"]:
                order.append(site)
            if site == sites[1]:
                raise RuntimeError("private request details")
            return [site]

        with patch.object(main, "fetch_items", side_effect=fetch):
            results = main.fetch_sources([(site, None) for site in sites])
        self.assertEqual(results, [[sites[0]], [], [sites[2]], [sites[3]]])
        self.assertEqual(order, [sites[0], sites[1], sites[3]])
        self.assertNotIn("private request details", self.output.getvalue())

    def test_bad_links_and_images_do_not_stop_valid_articles(self):
        rows = [dict(title="story", link=link, img="https://[broken")
                for link in ("", "#", "javascript:void(0)", "https://[oops", "/story")]
        site = dict(url="https://news.test/feed", parser=lambda _: rows, limit=10, lang="id")
        with patch.object(main.SESSION, "get", return_value=response(200, "<html></html>")):
            [item] = main.fetch_items(site)
        self.assertEqual(item["link"], "https://news.test/story")
        self.assertEqual(item["img"], "")

    def test_deadline_prevents_new_source_requests(self):
        with patch.object(main, "fetch_items") as fetch:
            self.assertEqual(main.fetch_sources([({"url": "https://a.test"}, None)], deadline=0), [[]])
        fetch.assert_not_called()

    def test_metadata_falls_back_from_invalid_meta_to_json_ld(self):
        html = ('<meta property="article:published_time" content="invalid">'
                '<script type="application/ld+json">{"datePublished":"2026-08-01T01:00:00Z"}</script>'
                '<time datetime="2025-04-30"></time>')
        with patch.object(main.SESSION, "get", return_value=response(200, html)):
            item = main.enrich({"link": "https://example.com/story"})
        self.assertEqual(item["published"].isoformat(), "2026-08-01T01:00:00+00:00")

    def test_social_post_keeps_warning_and_links_within_description_limit(self):
        item = dict(site={"telegram": "news", "leak": True}, source="News", title="A\n" * 600,
                    title_id="Judul\n" + "X" * 4000, link="https://t.me/news/1",
                    x_link="https://x.com/" + "a" * 400)
        embed = main.build_social_embed(item)
        self.assertLessEqual(len(embed.description), 4096)
        self.assertIn("Bocoran", embed.description)
        self.assertIn(item["x_link"], embed.description)

    def test_failed_batch_is_not_repeated_for_each_item(self):
        items = [dict(title=str(i), lang="ja") for i in range(4)]
        with patch.object(main.TRANSLATOR, "translate_many", side_effect=main.TranslationUnavailable("failed")) as many:
            main.translate_ahead(items)
            main.translate_ahead(items[1:])
        many.assert_called_once()

    def test_large_retry_after_is_deferred_without_sleep(self):
        with patch.object(main.DiscordWebhook, "api_post_request", return_value=response(429, '{"retry_after": 3600}')), \
                patch.object(main.time, "sleep") as sleep:
            self.assertFalse(main.send_webhook("https://example.com/webhook", DiscordEmbed(title="News")))
        sleep.assert_not_called()

    def test_gallery_shares_url_and_400_falls_back_to_single_image_free_embed(self):
        embed = DiscordEmbed(title="News", url="https://t.me/sugoileaks/1")
        embed.set_image(url="https://cdn/1.jpg")
        sent = []

        def send(webhook):
            sent.append([(e.get("url"), (e.get("image") or {}).get("url")) for e in webhook.embeds])
            return response(400 if len(sent) == 1 else 204)

        with patch.object(main.DiscordWebhook, "api_post_request", send):
            self.assertTrue(main.send_webhook("https://example.com/webhook", embed,
                                              extra_images=["https://cdn/2.jpg", "https://cdn/3.jpg"]))
        self.assertEqual(sent[0], [("https://t.me/sugoileaks/1", f"https://cdn/{n}.jpg") for n in (1, 2, 3)])
        self.assertEqual(sent[1], [("https://t.me/sugoileaks/1", None)])

    def test_enrich_reads_publish_date_from_article_meta(self):
        html = '<meta property="article:published_time" content="2026-10-01T09:00:00+09:00">'
        item = {"link": "https://example.com/a"}
        with patch.object(main.SESSION, "get", return_value=response(200, html)):
            main.enrich(item)
        self.assertEqual(item["published"].isoformat(), "2026-10-01T09:00:00+09:00")


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        folder = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "history.json"
        self.stack.enter_context(patch.object(main, "HISTORY_FILE", str(self.path)))
        self.stack.enter_context(patch.object(main, "DRY_RUN", False))
        self.stack.enter_context(patch.object(main, "WH_AREAANIME", None))
        self.stack.enter_context(patch.object(main, "WH_DIGEST", None))
        self.stack.enter_context(patch.dict(main.os.environ, {"DISCORD_WEBHOOK_TEST": "category"}))
        self.stack.enter_context(patch.object(main.time, "sleep"))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.site = {"url": "https://example.com", "channel": "TEST"}
        self.stack.enter_context(patch.object(main, "TARGETS", [self.site]))
        self.items = [dict(title=title, link=f"https://example.com/{title}", lang="id",
                           source="Test", site=self.site) for title in ("new", "old")]
        self.stack.enter_context(patch.object(main, "fetch_items", return_value=self.items))
        self.stack.enter_context(patch.object(main.x_trends, "fetch", return_value=[]))
        self.stack.enter_context(patch.object(main, "enrich", side_effect=lambda item: item))
        self.stack.enter_context(patch.object(main, "build_news_embed", return_value=DiscordEmbed(title="Test")))

    def test_digest_sends_new_news_once_as_file(self):
        self.items[1]["published"] = main.datetime(2020, 1, 1, tzinfo=main.timezone.utc)  # basi
        with patch.object(main, "WH_DIGEST", "digest"), \
                patch.object(main, "send_webhook", return_value=True) as send:
            main.main()
            digests = [c for c in send.call_args_list if c.args[0] == "digest"]
            self.assertEqual(len(digests), 1)
            [(name, content)] = digests[0].kwargs["files"]
            self.assertTrue(name.startswith("digest-") and name.endswith(".txt"))
            text = content.decode("utf-8")
            self.assertIn("https://example.com/new", text)
            self.assertNotIn("https://example.com/old", text)
            self.assertEqual(set(history_store.load(self.path)["digest_seen"]),
                             {"https://example.com/new", "https://example.com/old"})
            send.reset_mock()
            main.main()
        self.assertNotIn("digest", [c.args[0] for c in send.call_args_list])

    def test_failed_digest_stays_retryable(self):
        with patch.object(main, "WH_DIGEST", "digest"), \
                patch.object(main, "send_webhook", side_effect=lambda url, *a, **kw: url != "digest"):
            main.main()
        self.assertEqual(history_store.load(self.path)["digest_seen"], [])

    def test_waiting_digest_survives_feed_rotation_and_deduplicates(self):
        history_store.save(self.path, {"digest_last": main.datetime.now(main.timezone.utc).isoformat()})
        self.site["parser"] = lambda _: None  # tidak boleh masuk JSON
        self.items[0].update(published=main.datetime.now(main.timezone.utc), summary="Konteks awal")
        with patch.object(main.digest, "MIN_ITEMS", 3), patch.object(main, "send_webhook", return_value=True) as send:
            main.run_digest(history_store.load(self.path), self.items, [])
            send.assert_not_called()
            data = history_store.load(self.path)
            self.assertEqual(len(data["digest_pending"]), 2)
            self.assertNotIn("site", data["digest_pending"][0])
            third = dict(self.items[1], title="third", link="https://example.com/third")
            main.run_digest(data, [self.items[1], third], [])
        content = send.call_args.kwargs["files"][0][1].decode()
        self.assertIn("Konteks awal", content)
        self.assertEqual(content.count("\nLink: "), 3)
        self.assertEqual(history_store.load(self.path)["digest_pending"], [])

    def test_digest_overflow_and_failure_are_retried_even_with_empty_feed(self):
        with patch.object(main.digest, "MAX_ITEMS", 1), patch.object(main.digest, "MIN_ITEMS", 1), \
                patch.object(main, "send_webhook", side_effect=[False, True, True]) as send:
            main.run_digest(history_store.load(self.path), self.items, [])
            self.assertEqual(len(history_store.load(self.path)["digest_pending"]), 2)
            main.run_digest(history_store.load(self.path), [], [])
            data = history_store.load(self.path)
            self.assertEqual(len(data["digest_seen"]), 1)
            self.assertEqual(len(data["digest_pending"]), 1)
            main.run_digest(data, [], [])
        self.assertEqual(set(history_store.load(self.path)["digest_seen"]), {i["link"] for i in self.items})
        self.assertEqual(history_store.load(self.path)["digest_pending"], [])
        self.assertTrue(all(c.kwargs["files"][0][1].count(b"\nLink: ") == 1 for c in send.call_args_list))

    def test_category_starts_before_later_batches_and_skips_duplicate_and_stale_requests(self):
        self.items.append(dict(self.items[1]))
        self.items.insert(0, dict(self.items[0], link="https://example.com/stale",
                                  published=main.datetime(2001, 1, 1, tzinfo=main.timezone.utc)))
        events = []
        with patch.object(main, "BATCH_SIZE", 1), \
                patch.object(main, "enrich", side_effect=lambda item: events.append(item["title"])), \
                patch.object(main, "send_webhook", side_effect=lambda *a, **kw: events.append("send") or True):
            main.main()
        self.assertEqual(events, ["old", "send", "new", "send"])

    def test_radar_rechecks_age_after_enrichment(self):
        def enrich(item):
            item["published"] = main.datetime(2020, 1, 1, tzinfo=main.timezone.utc)
            return item

        with patch.object(main, "WH_AREAANIME", "radar"), patch.object(main, "enrich", side_effect=enrich), \
                patch.object(main.curator, "select", return_value=([(self.items[0], {})], [])), \
                patch.object(main, "send_webhook") as send:
            main.main()
        send.assert_not_called()
        self.assertIn(self.items[0]["link"], history_store.load(self.path)["areaanime_seen"])

    def test_digest_waits_for_enough_news_or_interval(self):
        recent = (main.datetime.now(main.timezone.utc) - main.timedelta(minutes=5)).isoformat(timespec="seconds")
        self.path.write_text(json.dumps({"digest_last": recent}), encoding="utf-8")
        with patch.object(main, "WH_DIGEST", "digest"), \
                patch.object(main, "send_webhook", return_value=True) as send:
            main.main()  # 2 berita < 100, digest terakhir baru saja: tunggu
            self.assertNotIn("digest", [c.args[0] for c in send.call_args_list])
            self.assertEqual(history_store.load(self.path)["digest_seen"], [])
            with patch.object(main.digest, "MIN_ITEMS", 2):
                main.main()  # jumlah tercapai walau belum 2 jam
        self.assertIn("digest", [c.args[0] for c in send.call_args_list])
        self.assertGreater(history_store.load(self.path)["digest_last"], recent)

    def test_upcoming_news_are_translated_in_one_batch(self):
        for item in self.items:
            item['lang'] = 'ja'
        with patch.object(main.TRANSLATOR, 'translate_many', return_value=[('Lama', ''), ('Baru', '')]) as many, \
                patch.object(main.TRANSLATOR, 'translate') as single, \
                patch.object(main, 'build_news_embed', side_effect=lambda item: main.translate_item(item) and DiscordEmbed()), \
                patch.object(main, 'send_webhook', return_value=True):
            main.main()
        many.assert_called_once()
        single.assert_not_called()
        self.assertEqual([i['title_id'] for i in self.items], ['Baru', 'Lama'])

    def test_stale_news_is_remembered_but_not_sent(self):
        self.items[1]["published"] = main.datetime(2020, 1, 1, tzinfo=main.timezone.utc)
        with patch.object(main, "send_webhook", return_value=True) as send:
            main.main()
        self.assertEqual(send.call_count, 1)
        self.assertEqual(history_store.load(self.path)["sent"], ["https://example.com/old", "https://example.com/new"])

    def test_leaks_channel_is_sent_before_other_categories(self):
        leak_site = {"url": "https://t.me/s/leaks", "channel": "LEAK", "leak": True}
        leak_item = dict(title="bocoran", link="https://t.me/leaks/1", lang="id", source="Leak", site=leak_site)
        with patch.object(main, "TARGETS", [self.site, leak_site]), \
                patch.dict(main.os.environ, {"DISCORD_WEBHOOK_LEAK": "leaks"}), \
                patch.object(main, "fetch_items", side_effect=lambda site: [leak_item] if site.get("leak") else self.items), \
                patch.object(main, "send_webhook", return_value=True) as send:
            main.main()
        self.assertEqual([call.args[0] for call in send.call_args_list], ["leaks", "category", "category"])

    def test_run_stops_cleanly_at_time_limit_and_keeps_rest_retryable(self):
        with patch.object(main, "RUN_TIME_LIMIT_MINUTES", 1), \
                patch.object(main.time, "monotonic", side_effect=itertools.count(0, 100)), \
                patch.object(main, "send_webhook", return_value=True) as send:
            main.main()
        send.assert_not_called()
        self.assertEqual(history_store.load(self.path)["sent"], [])

    def test_interruption_keeps_each_successful_delivery(self):
        with patch.object(main, "send_webhook", side_effect=[True, KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                main.main()
        self.assertEqual(history_store.load(self.path)["sent"], ["https://example.com/old"])

    def test_failed_delivery_remains_retryable(self):
        with patch.object(main, "send_webhook", side_effect=[False, True]):
            main.main()
        self.assertEqual(history_store.load(self.path)["sent"], ["https://example.com/new"])

    def test_areaanime_is_first_and_failed_pick_is_not_seen(self):
        info = {"score": 8, "reason": "Test", "key": "test", "mode": "heuristik"}
        with patch.object(main, "WH_AREAANIME", "areaanime"), \
                patch.object(main.curator, "select", return_value=([(self.items[0], info)], [])), \
                patch.object(main, "build_areaanime_embed", return_value=DiscordEmbed(title="Area")), \
                patch.object(main, "send_webhook", side_effect=[False, True, True]) as send:
            main.main()
        self.assertEqual([call.args[0] for call in send.call_args_list], ["areaanime", "category", "category"])
        data = history_store.load(self.path)
        self.assertNotIn(self.items[0]["link"], data["areaanime_seen"])
        self.assertEqual(data["areaanime_posts"], [])

    def test_successful_area_post_survives_later_interruption(self):
        info = {"score": 8, "reason": "Test", "key": "test", "mode": "heuristik"}
        with patch.object(main, "WH_AREAANIME", "areaanime"), \
                patch.object(main.curator, "select", return_value=([(self.items[0], info)], [])), \
                patch.object(main, "build_areaanime_embed", return_value=DiscordEmbed(title="Area")), \
                patch.object(main, "send_webhook", side_effect=[True, KeyboardInterrupt]):
            with self.assertRaises(KeyboardInterrupt):
                main.main()
        data = history_store.load(self.path)
        self.assertIn(self.items[0]["link"], data["areaanime_seen"])
        self.assertEqual(data["areaanime_posts"][0]["link"], self.items[0]["link"])

    def test_x_watch_is_sent_and_remembered(self):
        watch = [{"term": "#呪術廻戦", "region": "Jepang", "rank": 2, "tag": "JUJUTSU KAISEN",
                  "reason": "Test", "key": "x:呪術廻戦"}]
        with patch.object(main, "WH_AREAANIME", "areaanime"),                 patch.object(main.curator, "select", return_value=([], watch)),                 patch.object(main, "send_webhook", return_value=True) as send:
            main.main()
        self.assertEqual(send.call_args_list[0].args[0], "areaanime")
        post = history_store.load(self.path)["areaanime_posts"][0]
        self.assertEqual((post["key"], post["title"]), ("x:呪術廻戦", "#呪術廻戦"))
        self.assertIn("x.com/search", post["link"])

    def test_radar_source_is_curated_but_never_sent_to_a_category(self):
        radar = dict(self.items[0], site={"url": "https://example.com", "channel": None})
        with patch.object(main, "TARGETS", [{"url": "https://example.com", "channel": None}]),                 patch.object(main, "fetch_items", return_value=[radar]),                 patch.object(main, "WH_AREAANIME", "areaanime"),                 patch.object(main.curator, "select", return_value=([], [])) as select,                 patch.object(main, "send_webhook") as send:
            main.main()
        send.assert_not_called()
        self.assertEqual(select.call_args.args[0], [radar])

    def test_dry_run_never_sends_or_changes_history(self):
        self.path.write_text(json.dumps(["existing"]), encoding="utf-8")
        before = self.path.read_bytes()
        with patch.object(main, "DRY_RUN", True), \
                patch.object(main.DiscordWebhook, "api_post_request") as send:
            main.main()
        send.assert_not_called()
        self.assertEqual(self.path.read_bytes(), before)

    def test_missing_gemini_key_defers_foreign_news_without_marking_sent(self):
        for item in self.items:
            item['lang'] = 'ja'
        with patch.object(main, 'TRANSLATOR', main.GeminiTranslator(api_key='')), \
                patch.object(main, 'build_news_embed', side_effect=lambda item: main.translate_item(item)), \
                patch.object(main, 'send_webhook') as send:
            main.main()
        send.assert_not_called()
        self.assertEqual(history_store.load(self.path)['sent'], [])
        self.assertNotIn('title_id', self.items[0])

    def test_missing_key_keeps_selected_area_news_retryable(self):
        self.items[0]['lang'] = 'ja'
        info = {'score': 8, 'reason': 'Test', 'key': 'test', 'mode': 'heuristik'}
        with patch.object(main, 'TRANSLATOR', main.GeminiTranslator(api_key='')), \
                patch.object(main, 'WH_AREAANIME', 'areaanime'), \
                patch.object(main.curator, 'select', return_value=([(self.items[0], info)], [])), \
                patch.object(main, 'build_areaanime_embed', side_effect=lambda item, info: main.translate_item(item)), \
                patch.object(main, 'build_news_embed', side_effect=lambda item: main.translate_item(item)), \
                patch.object(main, 'send_webhook', return_value=True) as send:
            main.main()
        self.assertEqual([call.args[0] for call in send.call_args_list], ['category'])
        data = history_store.load(self.path)
        self.assertEqual(data['sent'], [self.items[1]['link']])
        self.assertNotIn(self.items[0]['link'], data['areaanime_seen'])
        self.assertEqual(data['areaanime_posts'], [])

    def test_translated_item_is_reused_across_channels(self):
        self.items[0]['lang'] = 'ja'
        with patch.object(main.TRANSLATOR, 'translate', return_value=('Judul', 'Ringkasan')) as translate:
            main.translate_item(self.items[0])
            main.translate_item(self.items[0])
        translate.assert_called_once()
        self.assertEqual(self.items[0]['title_id'], 'Judul')
