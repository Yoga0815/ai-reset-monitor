"""Offline regression tests. All state and mail destinations are test doubles."""
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import traceback
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from itertools import permutations
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import DEFAULT, patch
from urllib.error import HTTPError

import monitor as m


TRACKER, HOT, GEMINI, COST, RSS = m.SOURCES[:5]
ALL_SOURCES = tuple(m.SOURCES)
EARLIER = "2136995593327456383"
OLD = "2136995950824673692"
NEW = "2137338978378641753"
NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)


def url(number):
    return f"https://x.com/thsottiaux/status/{number}"


def snowflake(when):
    return str((int(when.timestamp() * 1000) - 1288834974657) << 22)


def record(src=HOT, when=NOW, number=None, kind="reset", summary="test"):
    posts = m.recent_posts([{"url": url(number)}]) if number else []
    return m.event(src, src.product or "codex", kind, when, summary, posts)


def hot_event(**fields):
    row = dict(type="direct_reset", title="Reset", occurredOn="2026-12-29")
    row.update(fields)
    item, = m.aihot(HOT, json.dumps({"events": [row]}))
    return item


class DedupTests(unittest.TestCase):
    def test_december_27_bundle_all_orders(self):
        bundle = hot_event(posts=[{"url": url(EARLIER)}, {"url": url(OLD)}])
        self.assertEqual(set(bundle.keys), {"x_status:" + EARLIER, "x_status:" + OLD})
        single = record(COST, number=OLD)
        plain = record(TRACKER, when=bundle.when)
        for batch in permutations([bundle, single, plain]):
            for known in (set(), {"x_status:" + EARLIER}):
                seen = known.copy()
                self.assertEqual(m.merge(batch, seen, NOW), [] if known else [bundle])
                self.assertEqual(seen, set(bundle.keys) | {"date:codex:reset:2026-12-27"})

    def test_same_day_over_six_hours(self):
        morning = record(number=OLD)
        later = record(number=snowflake(morning.when + timedelta(hours=6, seconds=1)))
        self.assertEqual(morning.day, later.day)
        bundle = hot_event(posts=[{"url": morning.urls[0]}, {"url": later.urls[0]}])
        self.assertEqual(bundle.urls, later.urls)
        seen = set()
        self.assertEqual(m.merge([morning], seen), [morning])
        self.assertEqual(m.merge([later], seen), [later])

    def test_same_source_ties(self):
        item = record(number=NEW, summary="A")
        copy = replace(item, summary="B")
        for batch in permutations([item, copy]):
            self.assertEqual(m.merge(batch, set()), [item])

    def test_cross_source_and_second_reset(self):
        first = record(number=NEW, summary="full reset")
        copy = replace(first, source=COST, kind="banked", day="2026-12-29", summary="banked credit")
        second = record(number=int(NEW) + 100)
        seen = set()
        merged, other = m.merge([first, copy, second], seen)
        self.assertEqual(merged.urls, first.urls)
        self.assertEqual(merged.all_kinds, ("reset", "banked"))
        self.assertIn("full reset", merged.summary)
        self.assertIn("banked credit", merged.summary)
        self.assertEqual(m.notification([merged], [first, copy], NOW)[0], "【Codex（GPT）】额度重置 + 重置券")
        self.assertEqual(other, second)
        self.assertEqual(m.merge([copy, second], seen), [])
        self.assertIn("date:codex:banked:2026-12-29", seen)
        self.assertIn("date:codex:reset:2026-12-28", seen)

    def test_dual_benefit_same_tweet_all_orders(self):
        # Mirrors June 18 (2067399435009622521) & June 29 (2071740419030053227) double-benefit posts.
        tid = "2067399435009622521"
        reset_ev = record(HOT, number=tid, kind="reset", summary="完整额度重置")
        banked_ev = record(HOT, number=tid, kind="banked", summary="额外存入重置卡")
        tracker_ev = record(TRACKER, number=tid, kind="reset", summary="Public reset announcement.")
        for batch in permutations([reset_ev, banked_ev, tracker_ev]):
            seen = set()
            fresh = m.merge(batch, seen)
            self.assertEqual(len(fresh), 1)
            self.assertEqual(fresh[0].all_kinds, ("reset", "banked"))
            subject, body = m.notification(fresh, batch, NOW)
            self.assertEqual(subject, "【Codex（GPT）】额度重置 + 重置券")
            self.assertIn("额度重置 + 重置券", body)
            self.assertIn("完整额度重置", body)
            self.assertIn("额外存入重置卡", body)

    def test_plain_events_by_day_and_kind(self):
        seen = set()
        for offset, kind in [(0, "reset"), (0, "banked"), (1, "banked"), (1, "reset")]:
            item = record(when=NOW + timedelta(days=offset), kind=kind)
            self.assertEqual(m.merge([item], seen), [item])
            self.assertIn(f"fallback:codex:{kind}:{item.day}", seen)
            self.assertEqual(m.merge([item], seen), [])
        for prefix in ("date:", "fallback:"):
            self.assertEqual(m.merge([record()], {prefix + "codex:2026-12-28"}), [])
            for key in ("codex:2026-12-27", "codex:banked:2026-12-28", "antigravity:reset:2026-12-28"):
                self.assertEqual(m.merge([record()], {prefix + key}), [record()])

    def test_claim_then_second_reset(self):
        for hour, offset, claim in [(12, 0, True), (7, -1, True), (16, 1, True),
                                    (8, -1, False), (15, 1, False), (7, 1, False), (16, -1, False)]:
            with self.subTest(hour=hour, offset=offset):
                when = NOW.replace(hour=hour)
                item = record(number=snowflake(when))
                plain = record(when=when + timedelta(days=offset))
                seen = set()
                self.assertEqual(m.merge([plain], seen), [plain])
                legacy = "fallback:codex:" + plain.day
                seen.add(legacy)
                self.assertEqual(m.merge([item], seen), [] if claim else [item])
                self.assertEqual("fallback:" + plain.fallback in seen, not claim)
                self.assertEqual(legacy in seen, not claim)
                self.assertIn("date:codex:reset:2026-12-28", seen)
                second = record(number=snowflake(when + timedelta(seconds=1)))
                self.assertEqual(m.merge([second], seen), [second])

    def test_legacy_claim_already_has_id(self):
        seen = {"fallback:codex:reset:2026-12-28", "fallback:codex:banked:2026-12-28",
                "date:codex:reset:2026-12-28", "x_status:" + NEW}
        second = record(number=int(NEW) + 2)
        self.assertEqual(m.merge([record(number=NEW), second], seen), [second])
        self.assertNotIn("fallback:codex:reset:2026-12-28", seen)
        self.assertIn("fallback:codex:banked:2026-12-28", seen)
        credit = record(number=int(NEW) + 3, kind="banked")
        self.assertEqual(m.merge([credit], seen), [])
        self.assertNotIn("fallback:codex:banked:2026-12-28", seen)
        # An already-known boundary-hour tweet must not steal another day's fresh fallback.
        prev_late = record(number=snowflake(datetime(2026, 12, 27, 20, tzinfo=timezone.utc)))
        boundary_seen = {prev_late.keys[0], "fallback:codex:reset:2026-12-28"}
        self.assertEqual(m.merge([prev_late], boundary_seen), [])
        self.assertIn("fallback:codex:reset:2026-12-28", boundary_seen)

    def test_real_bundle_both_parsers(self):
        posts = [{"url": url(OLD), "text": "preview"}, {"url": url(NEW), "text": "live"}]
        hot = hot_event(posts=posts)
        self.assertEqual(hot.summary, "Reset。 live")
        data = {"events": [{"provider": "codex", "type": "reset", "source": url(OLD),
                            "originalPosts": posts}]}
        tracker, = m.tracker(TRACKER, json.dumps(data))
        for item in (hot, tracker):
            self.assertEqual(item.urls, (url(NEW),))
            self.assertEqual(item.when, datetime(2026, 12, 28, 0, 4, 56, 940000, timezone.utc))
            self.assertEqual(m.merge([item], {"x_status:" + OLD}, NOW), [item])

    def test_mixed_ids_with_inaccurate_publication_times(self):
        item = hot_event(posts=[{"url": url(n), "publishedAt": NOW.isoformat()}
                                for n in (OLD, NEW)])
        self.assertEqual(len(item.urls), 2)
        seen = {"x_status:" + OLD}
        alert, = m.merge([item], seen, NOW)
        self.assertEqual(alert.urls, (url(NEW),))
        self.assertEqual(alert.when, m.tweet_time(NEW))
        self.assertEqual(m.merge([item], seen, NOW), [])

        seen = {"x_status:" + OLD, "fallback:codex:2026-12-28"}
        self.assertEqual(m.merge([item], seen, NOW), [])
        self.assertIn("x_status:" + NEW, seen)
        self.assertNotIn("fallback:codex:2026-12-28", seen)

    def test_thread_boundary_and_latest_known(self):
        boundary = int(OLD) + (21600000 << 22)
        later = boundary + (1 << 22)
        item = replace(record(number=OLD), urls=(url(OLD), url(boundary), url(later)))
        seen = {"x_status:" + OLD, "x_status:" + str(boundary)}
        self.assertEqual(m.merge([item], seen), [])
        self.assertIn("x_status:" + str(later), seen)
        pair = replace(item, urls=item.urls[:2])
        self.assertEqual(m.merge([pair], {"x_status:" + OLD}), [])
        alert, = m.merge([item], {"x_status:" + OLD})
        self.assertEqual(alert.urls, (url(later),))

    def test_age_and_date_only_boundary(self):
        cutoff = NOW - m.MAX_ALERT_AGE
        old = record(when=cutoff - timedelta(seconds=1))
        seen = set()
        self.assertEqual(m.merge([old], seen, NOW), [])
        self.assertIn("fallback:" + old.fallback, seen)
        current = record(when="2026-12-25")
        self.assertEqual(current.when, m.utc_time("2026-12-25T23:59:59Z"))
        self.assertEqual(m.merge([current], set(), NOW), [current])


class NotificationTests(unittest.TestCase):
    def test_only_active_products_and_one_section_per_product(self):
        gemini = record(GEMINI, summary="Gemini news")
        reset = record(number=OLD, summary="first reset")
        later = record(number=NEW, summary="second reset")
        copy = replace(reset, source=COST)
        rows = [gemini, reset, later, copy]
        for selected, products in [([gemini], [GEMINI]), ([reset, later], [HOT]),
                                   ([gemini, reset, later], [GEMINI, HOT])]:
            subject, body = m.notification(selected, rows, NOW)
            for src in (HOT, GEMINI):
                label = m.PRODUCTS[src.product]
                self.assertEqual(subject.count(label), int(src in products))
                self.assertEqual(body.count("【" + label + "】"), int(src in products))
            if HOT in products:
                self.assertIn(COST.page, body)
                self.assertIn(HOT.page, body)
                self.assertLess(body.index("second reset"), body.index("first reset"))
                self.assertEqual(body.count(url(OLD)), 1)
            else:
                self.assertNotIn(COST.page, body)
                self.assertNotIn(HOT.page, body)
            self.assertNotIn("重置券", subject)

    def test_window_and_post_delay(self):
        item = hot_event(posts=[{"url": url(NEW), "publishedAt": NOW.isoformat()}],
                         schedule={"precision": "date", "from": "2026-12-29T00:00:00-08:00",
                                   "through": "2026-12-30T00:00:00-08:00"})
        copy = replace(item, source=TRACKER, schedule="")
        subject, body = m.notification([copy], [copy, item], NOW + timedelta(minutes=133))
        self.assertIn("2026-12-29 16:00 至 2026-12-30 16:00", body)
        self.assertIn("2026-12-28 20:00:00", body)
        self.assertIn("2小时13分0秒", body)
        self.assertEqual(m.beijing_window({"precision": "deadline",
                         "through": "2026-07-01T16:00:00-07:00"}), "预计 2026-07-02 07:00 前")
        self.assertEqual(m.beijing_window(None), "")


class ParserTests(unittest.TestCase):
    def test_author_labels(self):
        for src, author in [(HOT, "thsottiaux"), (HOT, "ajambrosino"), (GEMINI, "_mohansolo")]:
            item = replace(record(src), urls=(f"https://x.com/{author}/status/{NEW}",))
            self.assertIn(f"推文作者：@{author}（链接账号与关注名单匹配，请点原帖确认）", m.describe(item, NOW, [src]))
        item = hot_event(posts=[{"url": url(OLD)}, {"url": f"https://x.com/_AnshulR/status/{EARLIER}"},
                                {"url": url(int(OLD) + 1)}])
        body = m.describe(item, NOW, [HOT])
        self.assertEqual(body.count("@thsottiaux（链接账号与关注名单匹配，请点原帖确认）"), 1)
        self.assertIn("@_anshulr（链接账号不在关注名单内，请点原帖核实）", body)
        self.assertIn("推文作者：来源未提供原帖链接（请打开来源页核实）", m.describe(record(), NOW, [HOT]))

    def test_utc_and_empty_body(self):
        row = {"createdAt": "2026-12-28T01:00:00+08:00"}
        item = hot_event(posts=[{"publishedAt": "2026-12-27T01:00:00+08:00", "text": None}], **row)
        self.assertEqual(item.day, "2026-12-26")
        self.assertEqual(item.summary, "Reset")
        self.assertEqual(hot_event(posts=None, **row).day, "2026-12-27")
        self.assertEqual(hot_event().day, "2026-12-29")

    def test_announcements(self):
        for text in ("didn't reset Codex usage limits", "did not reset Codex", "never reset Codex",
                     "will not reset Codex", "won’t reset Codex", "Claude usage reset",
                     "Grok quota reset", "Cursor limits reset", "Copilot reset", "agy reset"):
            self.assertIsNone(m.announcement(text, "codex"), text)
        self.assertIsNone(m.announcement("no Gemini quota reset", "antigravity"))
        self.assertEqual(m.announcement("resetting agy", "antigravity"), "reset")
        for text in ("Not a drill, resetting Codex usage limits", "No worries, resetting Codex"):
            self.assertEqual(m.announcement(text, "codex"), "reset")

    def test_activity_and_types(self):
        post = dict(author="ThSottiaux", text="reset Codex limits", publishedAt=NOW.isoformat())
        data = {"activities": [dict(post, originalText="  @someone reset Codex limits"),
                               dict(post, eventIds=[1]), dict(post, author="other"), post],
                "events": [dict(type=kind, occurredOn="2026-12-28")
                           for kind in ("limit_change", "roadmap")]}
        item, = m.aihot(HOT, json.dumps(data))
        self.assertEqual(item.summary, post["text"])

    def test_bad_rows_do_not_break_feeds(self):
        row = dict(type="reset", provider="codex", originalPosts=None, summary=None)
        tracker = {"events": [None, row, dict(row, at="2026-12-28"), dict(row, provider="claude")]}
        hot = {"events": [None, {"type": "direct_reset", "posts": None},
                          {"type": "reset_credit", "createdAt": NOW.isoformat(), "posts": [None]}]}
        goat = {"props": {"pageProps": {"tracker": {"events": [
            {"brand": "codex", "type": "reset"}, {"brand": "codex", "type": "reset", "date": "2026-12-28"}
        ]}}}}
        html = b'<script id="__NEXT_DATA__">' + json.dumps(goat).encode() + b'</script>'
        tags = "<category>codex</category><category>reset</category>"
        xml = (f"<rss><channel><item>{tags}</item><item>{tags}"
               "<pubDate>Mon, 28 Dec 2026 00:00:00 GMT</pubDate></item></channel></rss>")
        for src, data in [(TRACKER, json.dumps(tracker)), (HOT, json.dumps(hot)), (COST, html), (RSS, xml)]:
            with self.subTest(source=src.name), redirect_stdout(io.StringIO()) as log:
                item, = src.parse(src, data)
                self.assertEqual(item.day, "2026-12-28")
                self.assertIn("skipped invalid record", log.getvalue())


class RunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "state.json"
        self.feeds = {HOT: [record(number=OLD)], GEMINI: [record(GEMINI)]}
        self.clock = NOW
        self.fake_os = SimpleNamespace(environ={"QQ_MAIL_USER": "canary@example.invalid",
                                                "QQ_MAIL_AUTH_CODE": "canary-secret"})
        mocks = patch.multiple(m, STATE=self.path, SOURCES=[TRACKER, HOT, GEMINI],
                               os=self.fake_os, fetch=DEFAULT, send=DEFAULT)
        self.mocks = mocks.start()
        self.addCleanup(mocks.stop)
        self.mocks["fetch"].side_effect = lambda src: self.feeds.get(src, [])
        self.mail = self.mocks["send"]
        self.log = io.StringIO()
        output = redirect_stdout(self.log)
        output.__enter__()
        self.addCleanup(output.__exit__, None, None, None)

    def state(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def test_recovery_and_backfill(self):
        m.main(now=self.clock)
        self.assertEqual(self.state()["initialized_sources"], sorted([HOT.name, GEMINI.name]))
        self.assertEqual(m.utc_time(self.state()["baseline_at"]), NOW)
        start = self.mail.call_args.args[1]
        for src in m.SOURCES:
            self.assertIn(src.name, start)
        self.mail.reset_mock()
        self.clock += timedelta(hours=2)
        prior_id = snowflake(NOW - timedelta(hours=1))
        later_id = snowflake(NOW + timedelta(hours=1))
        self.feeds[TRACKER] = [record(TRACKER, number=prior_id, summary="before"),
                               record(TRACKER, number=later_id, summary="after")]
        m.main(now=self.clock)
        self.mail.assert_called_once()
        body = self.mail.call_args.args[1]
        self.assertIn("after", body)
        self.assertNotIn("before", body)
        self.assertIn(TRACKER.name, self.state()["initialized_sources"])
        self.assertIn("x_status:" + prior_id, self.state()["seen"])
        self.feeds[TRACKER].append(record(TRACKER, NOW - timedelta(days=4)))
        m.main(now=self.clock)
        self.mail.assert_called_once()
        self.assertIn("fallback:codex:reset:2026-12-24", self.state()["seen"])

    def test_first_run_all_failed(self):
        self.feeds.clear()
        with self.assertRaisesRegex(RuntimeError, "All feeds failed"):
            m.main(now=self.clock)
        self.assertFalse(self.path.exists())
        self.mail.assert_not_called()

    def test_all_failed(self):
        with patch.object(m, "SOURCES", ALL_SOURCES):
            self.feeds = {src: [record(src)] for src in m.SOURCES}
            m.main(now=self.clock)
            self.mail.reset_mock()
            self.feeds.clear()
            for count in range(1, 13):
                self.clock += timedelta(minutes=15)
                with self.assertRaisesRegex(RuntimeError, "All feeds failed or contained no usable history"):
                    m.main(now=self.clock)
                self.assertEqual(self.state()["source_failures"], {
                    src.name: {"count": count, "alerted": count == 12, "error": "ValueError"}
                    for src in m.SOURCES
                })
                if count < 12:
                    self.mail.assert_not_called()
            self.mail.assert_called_once()
            subject, body = self.mail.call_args.args
            self.assertEqual(subject, "【监控告警】全部数据源持续异常")
            for src in m.SOURCES:
                self.assertIn(src.name, body)
            self.mocks["fetch"].side_effect = RuntimeError("changed error")
            with patch.object(m, "save_state") as save, self.assertRaisesRegex(RuntimeError, "All feeds failed"):
                m.main(now=self.clock + m.HEARTBEAT_INTERVAL)
            save.assert_not_called()
            self.mail.assert_called_once()

    def test_outage_alert_delivery_retry(self):
        self.path.write_text('{"seen": []}', encoding="utf-8")
        self.feeds.clear()
        with patch.object(m, "FAILURE_THRESHOLD", 1):
            self.mail.side_effect = RuntimeError("mail failed")
            with self.assertRaisesRegex(RuntimeError, "mail failed"):
                m.main(now=self.clock)
            self.assertEqual(self.state()["source_failures"][HOT.name],
                             {"count": 1, "alerted": False, "error": "ValueError"})
            self.mail.side_effect = None
            with self.assertRaisesRegex(RuntimeError, "All feeds failed"):
                m.main(now=self.clock)
            self.assertTrue(self.state()["source_failures"][HOT.name]["alerted"])

    def test_safe_error_codes_and_legacy_cleanup(self):
        secret = "canary-sensitive-" + "x" * 1000
        old = {src.name: {"count": 11, "alerted": False, "last_error": secret} for src in (TRACKER, HOT)}
        prior = {"seen": ["date:codex:reset:2026-12-28", "date:antigravity:reset:2026-12-28"],
                 "source_failures": old}
        self.path.write_text(json.dumps(prior), encoding="utf-8")
        self.mocks["fetch"].side_effect = [
            HTTPError("https://example.invalid/" + secret, 503, secret, {"header": secret}, None),
            RuntimeError(secret), [record(GEMINI), record()],
        ]
        m.main(now=self.clock)
        self.assertEqual(self.state()["source_failures"], {
            TRACKER.name: {"count": 12, "alerted": True, "error": "HTTPError(503)"},
            HOT.name: {"count": 12, "alerted": True, "error": "RuntimeError"},
        })
        self.mail.assert_called_once()
        self.assertIn("HTTPError(503)", self.mail.call_args.args[1])
        self.assertIn("RuntimeError", self.mail.call_args.args[1])
        for output in (self.log.getvalue(), self.path.read_text(encoding="utf-8"), str(self.mail.call_args)):
            self.assertNotIn("canary", output)
            self.assertNotIn("example.invalid", output)

    def test_startup_delivery_failure(self):
        self.mail.side_effect = RuntimeError("mail failed")
        with self.assertRaisesRegex(RuntimeError, "mail failed"):
            m.main(now=self.clock)
        self.assertFalse(self.path.exists())

    def test_legacy_upgrade_allows_recent_events(self):
        self.path.write_text('{"seen": ["x_status:' + OLD + '"]}')
        self.feeds[HOT].append(record(number=NEW))
        m.main(now=self.clock)
        self.mail.assert_called_once()
        self.assertIn(url(NEW), self.mail.call_args.args[1])
        self.assertEqual(m.utc_time(self.state()["baseline_at"]), NOW)

    def test_product_outage_after_delivery(self):
        self.clock = NOW - timedelta(days=1)
        m.main(now=self.clock)
        self.clock = NOW
        self.mail.reset_mock()
        self.feeds = {TRACKER: [record(TRACKER, number=NEW)]}
        for _ in range(2):
            with self.assertRaisesRegex(RuntimeError, "antigravity"):
                m.main(now=self.clock)
            self.assertIn("x_status:" + NEW, self.state()["seen"])
        self.mail.assert_called_once()
        self.feeds = {GEMINI: [record(GEMINI)]}
        with self.assertRaisesRegex(RuntimeError, "codex"):
            m.main(now=self.clock)

    def test_failure_streak_and_recovery(self):
        m.main(now=self.clock)
        self.mail.reset_mock()
        for _ in range(10):
            m.main(now=self.clock)
        self.mail.assert_not_called()
        m.main(now=self.clock)
        self.assertTrue(self.state()["source_failures"][TRACKER.name]["alerted"])
        with patch.object(m, "save_state") as save:
            m.main(now=self.clock)
            save.assert_not_called()
        self.mail.assert_called_once()
        self.assertIn("监控告警", self.mail.call_args.args[0])
        self.assertIn(TRACKER.name, self.mail.call_args.args[1])
        self.feeds[TRACKER] = [record(TRACKER, number=OLD)]
        m.main(now=self.clock)
        self.assertEqual(self.state()["source_failures"], {})

    def test_second_email_failure(self):
        with patch.object(m, "FAILURE_THRESHOLD", 2):
            m.main(now=self.clock)
            self.feeds[HOT].append(record(number=NEW))
            self.mail.side_effect = [None, RuntimeError("mail failed")]
            with self.assertRaisesRegex(RuntimeError, "mail failed"):
                m.main(now=self.clock)
            self.assertIn("x_status:" + NEW, self.state()["seen"])
            self.assertFalse(self.state()["source_failures"][TRACKER.name]["alerted"])
            self.mail.side_effect = None
            m.main(now=self.clock)
            self.assertIn("监控告警", self.mail.call_args.args[0])
            self.assertTrue(self.state()["source_failures"][TRACKER.name]["alerted"])

    def test_upgrade_and_heartbeat(self):
        self.path.write_text('{"seen": ["x_status:' + OLD + '", "date:antigravity:reset:2026-12-28"]}')
        self.feeds[TRACKER] = [record(TRACKER, NOW - timedelta(days=30))]
        m.main(now=self.clock)
        self.mail.assert_not_called()
        state = self.state()
        self.assertEqual(state["initialized_sources"], sorted(src.name for src in m.SOURCES))
        self.assertEqual(m.utc_time(state["last_heartbeat_at"]), NOW)
        self.clock += timedelta(days=24)
        with patch.object(m, "save_state") as save:
            m.main(now=self.clock)
            save.assert_not_called()
        self.clock += timedelta(days=1)
        m.main(now=self.clock)
        state["last_heartbeat_at"] = self.clock.isoformat()
        self.assertEqual(self.state(), state)
        self.mail.assert_not_called()

    def test_smtp_failures(self):
        m.main(now=self.clock)
        before = self.path.read_bytes()
        self.feeds[HOT].append(record(number=NEW))
        with patch.object(m, "send", REAL_SEND), patch.object(m.ssl, "create_default_context", return_value=None):
            for stage in ("connect", "login", "send_message"):
                with self.subTest(stage=stage), patch.object(m.smtplib, "SMTP_SSL") as smtp:
                    target = smtp if stage == "connect" else getattr(smtp.return_value, stage)
                    target.side_effect = m.smtplib.SMTPException("canary-secret canary@example.invalid")
                    try:
                        m.main(now=self.clock)
                    except RuntimeError:
                        report = traceback.format_exc() + self.log.getvalue()
                        self.assertIn("QQ SMTP failed", report)
                        self.assertNotIn("canary", report)
                    else:
                        self.fail("SMTP error did not fail the run")
                    self.assertEqual(self.path.read_bytes(), before)


class WorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workflow = Path(__file__).parent / ".github" / "workflows" / "monitor.yml"
        cls.workflow = workflow.read_text(encoding="utf-8")
        cls.scripts = [textwrap.dedent(block) for block in re.findall(
            r"^        run: \|\n((?:          .*\n|\n)+)", cls.workflow, re.M)]

    def test_action_pins_and_permissions(self):
        actions = re.findall(r"\buses:\s+(\S+)", self.workflow)
        self.assertEqual(actions, [
            "actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
            "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02",
            "actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
            "actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093",
        ])
        for action in actions:
            self.assertRegex(action, r"@[0-9a-f]{40}$")
        top, jobs = self.workflow.split("\njobs:\n")
        monitor, save = jobs.split("\n  save-state:\n")
        self.assertIn("permissions:\n  contents: read", top)
        self.assertIn("cron: '7,17,27,37,47,57 * * * *'", top)
        self.assertIn("group: ai-reset-monitor\n  cancel-in-progress: false", top)
        self.assertIn("permissions:\n      contents: read", monitor)
        self.assertNotIn("contents: write", monitor)
        self.assertIn("permissions:\n      contents: write", save)
        self.assertNotIn("secrets.", top + save)
        steps = monitor.split("\n      - ")
        self.assertEqual([step for step in steps if "secrets." in step],
                         [step for step in steps if "run: python3 -u monitor.py" in step])
        self.assertEqual(monitor.count("secrets.QQ_MAIL_"), 2)
        self.assertIn("always() && steps.monitor.outcome != 'skipped'", monitor)
        self.assertIn("state_changed: ${{ steps.state.outputs.changed }}", monitor)
        self.assertIn("always() && steps.state.outputs.changed == 'true'", monitor)
        self.assertIn("needs: monitor", save)
        self.assertIn("always() && needs.monitor.outputs.state_changed == 'true'", save)
        self.assertIn("name: monitor-state\n          path: state.json", monitor)
        self.assertIn("retention-days: 1", monitor)
        self.assertIn("if-no-files-found: error", monitor)
        self.assertIn("name: monitor-state\n          path: _state_artifact", save)
        self.assertIn("git add -- state.json", save)
        self.assertIn("git pull --rebase", save)

    def test_bash_syntax(self):
        bash = shutil.which("bash")
        if sys.platform == "win32" and shutil.which("git"):
            git_bash = Path(shutil.which("git")).parents[1] / "bin" / "bash.exe"
            if git_bash.exists():
                bash = str(git_bash)
        self.assertIsNotNone(bash, "Bash is required for workflow syntax checks")
        self.assertEqual(len(self.scripts), 2)
        for script in self.scripts:
            result = subprocess.run([bash, "-n"], input=script, encoding="utf-8", capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_artifact_validation_before_replace(self):
        # Exercise only the Python heredoc, in a throwaway checkout.
        validator = self.scripts[1].split("python3 - <<'PY'\n")[1].split("\nPY\n")[0]
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "state.json"
            artifact = Path(folder) / "_state_artifact" / "state.json"
            artifact.parent.mkdir()
            target.write_bytes(b"original")
            for invalid in ["{", "[]", "{}", '{"seen": [], "extra": 1}', '{"seen": "bad"}',
                            '{"seen": [1]}', '{"seen": [], "baseline_at": NaN}']:
                artifact.write_text(invalid, encoding="utf-8")
                result = subprocess.run([sys.executable, "-I", "-c", validator], cwd=folder, capture_output=True)
                self.assertNotEqual(result.returncode, 0, invalid)
                self.assertEqual(target.read_bytes(), b"original")
            valid = {"seen": ["x_status:" + NEW], "baseline_at": NOW.isoformat(), "initialized_sources": [],
                     "source_failures": {}, "last_heartbeat_at": NOW.isoformat()}
            artifact.write_text(json.dumps(valid), encoding="utf-8")
            subprocess.run([sys.executable, "-I", "-c", validator], cwd=folder, check=True)
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), valid)


REAL_SEND = m.send

if __name__ == "__main__":
    unittest.main()
