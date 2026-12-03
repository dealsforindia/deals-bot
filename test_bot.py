import unittest
from unittest.mock import Mock, call, patch

import feedparser
import requests

import bot


def response(status=200, payload=None, content=b""):
    return Mock(status_code=status, content=content, json=Mock(return_value=payload))


def entry(number):
    return feedparser.FeedParserDict(
        id=f"t3_{number}", title=f"Deal {number}",
        summary=f"<p>https://www.amazon.in/dp/TEST{number}</p>",
    )


@patch.object(bot, "time", wraps=bot.time)
class DeliveryTests(unittest.TestCase):
    def run_queue(self, clock, entries, send_ok=True, last=None, cap=5):
        clock.sleep.return_value = None
        with patch.multiple(
            bot, fetch_feed=Mock(return_value=entries),
            get_last_post=Mock(return_value=last), set_last_post=Mock(), save_seen_deal=Mock(),
            is_duplicate_url=Mock(return_value=False), send_telegram=Mock(return_value=send_ok),
            get_earnkaro_link=Mock(side_effect=lambda url:url),
            MAX_POSTS_PER_SUBREDDIT=cap,
        ):
            try:
                bot.process_subreddit("dealsforindia")
                error = None
            except bot.SourceError as exc:
                error = str(exc)
            return error, bot.set_last_post.call_args_list, bot.save_seen_deal.call_count

    def test_checkpoint_only_after_success(self, clock):
        err, checkpoints, saved = self.run_queue(clock, [entry(2), entry(1)])
        self.assertIsNone(err)
        self.assertEqual(checkpoints, [call("dealsforindia", "t3_1"), call("dealsforindia", "t3_2")])
        self.assertEqual(saved, 2)

    def test_rejected_message_remains_pending(self, clock):
        err, checkpoints, saved = self.run_queue(clock, [entry(2), entry(1)], send_ok=False)
        self.assertIn("not confirmed", err)
        self.assertEqual(checkpoints, [])
        self.assertEqual(saved, 0)

    def test_post_cap_does_not_skip_next_entry(self, clock):
        err, checkpoints, saved = self.run_queue(clock, [entry(3), entry(2), entry(1)], cap=2)
        self.assertIsNone(err)
        self.assertEqual(checkpoints[-1], call("dealsforindia", "t3_2"))
        self.assertEqual(saved, 2)
        self.assertEqual(self.run_queue(clock, [entry(3), entry(2), entry(1)], last="t3_2")[1],
                         [call("dealsforindia", "t3_3")])

    def test_old_deal_advances_checkpoint_without_posting(self, clock):
        old = entry(1)
        old["updated_parsed"] = (2020, 1, 1, 0, 0, 0, 0, 0, 0)
        err, checkpoints, saved = self.run_queue(clock, [old])
        self.assertIsNone(err)
        self.assertEqual(checkpoints, [call("dealsforindia", "t3_1")])
        self.assertEqual(saved, 0)


class ServicesTests(unittest.TestCase):
    def test_telegram_200_without_acceptance_not_success(self):
        with patch.object(bot.requests, "post", return_value=response(200, {"ok":False})) as post:
            self.assertFalse(bot.send_telegram("Example"))
            self.assertEqual(post.call_count, 1)

    def test_telegram_photo_bad_request_falls_back(self):
        with patch.object(bot.requests, "post", side_effect=[
            response(400, {"ok":False}), response(200, {"ok":True})
        ]) as post:
            self.assertTrue(bot.send_telegram("Example", image_url="https://example.com/img.png"))
            self.assertTrue(post.call_args_list[0].args[0].endswith("/sendPhoto"))
            self.assertTrue(post.call_args_list[1].args[0].endswith("/sendMessage"))

    def test_timeout_does_not_send_another_message_inline(self):
        with patch.object(bot.requests, "post", side_effect=requests.Timeout("private URL")) as post:
            self.assertFalse(bot.send_telegram("Example", image_url="https://example.com/img.png"))
            self.assertEqual(post.call_count, 1)

    def test_explicit_html_rejection_falls_back_to_plain_text(self):
        with patch.object(bot.requests, "post", side_effect=[
            response(400, {"ok":False}), response(200, {"ok":True})
        ]) as post:
            self.assertTrue(bot.send_telegram("<b>A &amp; B</b>"))
            final = post.call_args.kwargs["data"]
            self.assertNotIn("parse_mode", final)
            self.assertEqual(final["text"], "A & B")

    def test_api_access_error_fails_run_but_other_sources_checked(self):
        empty = {"kind": "Listing", "data": {"children": []}}
        with patch.object(bot, "SUBREDDITS", ["one", "two", "three"]), \
             patch.object(bot, "_reddit_get", side_effect=[bot.SourceError("HTTP 403"), empty, empty]) as get, \
             patch.object(bot.requests, "post") as post, patch.object(bot.requests, "put") as put:
            self.assertEqual(bot.main(dry_run=True), 1)
            self.assertEqual(get.call_count, 3)
            post.assert_not_called()
            put.assert_not_called()

    def test_live_configuration_checks_only_dealsforindia(self):
        self.assertEqual(bot.SUBREDDITS, ["dealsforindia"])

    def test_rate_limit_stops_further_reddit_requests(self):
        with patch.object(bot, "SUBREDDITS", ["one", "two"]), \
             patch.object(bot, "_reddit_get", side_effect=bot.RedditRateLimited("HTTP 429")) as get:
            self.assertEqual(bot.main(dry_run=True), 1)
            self.assertEqual(get.call_count, 1)

    def test_invalid_response_is_not_mistaken_for_no_deals(self):
        with patch.object(bot, "_reddit_get", return_value={"unexpected": True}):
            with self.assertRaisesRegex(bot.SourceError, "invalid post listing"):
                bot.fetch_feed("dealsforindia")

    def test_approved_oauth_listing_maps_to_deal(self):
        payload = {"kind": "Listing", "data": {"children": [{"kind":"t3","data":{
            "name":"t3_test", "title":"Headphones", "created_utc":1700000000,
            "url_overridden_by_dest":"https://www.amazon.in/dp/TEST", "selftext":"Test details"
        }}]}}
        with patch.multiple(bot, REDDIT_CLIENT_ID="id", REDDIT_CLIENT_SECRET="secret",
                            REDDIT_USER_AGENT="test agent", REDDIT_REFRESH_TOKEN=None, _reddit_token=None), \
             patch.object(bot.requests, "post", return_value=response(payload={"access_token":"test"})) as post, \
             patch.object(bot.requests, "get", return_value=response(payload=payload)) as get:
            entries = bot.fetch_feed("dealsforindia")
            self.assertEqual(entries[0].id, "t3_test")
            self.assertEqual(entries[0].link, "https://www.amazon.in/dp/TEST")
            self.assertEqual(post.call_args.kwargs["data"], {"grant_type":"client_credentials"})
            self.assertEqual(get.call_args.args[0], "https://oauth.reddit.com/r/dealsforindia/new")
            self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer test")
            bot.fetch_feed("dealsforindia")
            post.assert_called_once()

    def test_missing_credentials_no_unauthenticated_fallback(self):
        with patch.object(bot, "REDDIT_CLIENT_ID", None), patch.object(bot.requests, "get") as get:
            with self.assertRaisesRegex(bot.SourceError, "RSS is retired"):
                bot.fetch_feed("dealsforindia")
            get.assert_not_called()

    def test_firebase_permission_error_cannot_look_like_a_first_run(self):
        with patch.multiple(bot, FIREBASE_URL="https://example.com", FIREBASE_SECRET="test"), \
             patch.object(bot.requests, "get", return_value=response(401)):
            with self.assertRaisesRegex(bot.SourceError, "HTTP 401"):
                bot.get_last_post("dealsforindia")
