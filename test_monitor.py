"""Offline regression tests. All state and mail destinations are test doubles."""
import io
import json
import tempfile
import traceback
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import DEFAULT, patch

import monitor as m


TRACKER, HOT, GEMINI, COST, RSS = m.SOURCES[:5]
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
    def test_cross_source_and_second_reset(self):
        first = record(number=NEW)
        copy = replace(first, source=COST, kind="banked", day="2026-12-29")
        second = record(number=int(NEW) + 100)
        seen = set()
        self.assertEqual(m.merge([first, copy, second], seen), [first, second])
        self.assertEqual(m.merge([copy, second], seen), [])
        self.assertNotIn("date:codex:banked:2026-12-29", seen)

    def test_claim_then_second_reset(self):
        for offset in (0, -1, 1):
            with self.subTest(offset=offset):
                seen = set()
                plain = record(when=NOW + timedelta(days=offset), kind="banked")
                self.assertEqual(m.merge([plain], seen), [plain])
                self.assertEqual(seen, {"fallback:" + plain.fallback})
                self.assertEqual(m.merge([record(number=NEW)], seen), [])
                self.assertEqual(seen, {"date:codex:2026-12-28", "x_status:" + NEW})
                second = record(number=int(NEW) + 1)
                self.assertEqual(m.merge([second], seen), [second])

    def test_legacy_and_adjacent_date_keys(self):
        for prefix in ("date:", "fallback:"):
            for kind in ("", "reset:", "banked:"):
                seen = {prefix + "codex:" + kind + "2026-12-27"}
                self.assertEqual(m.merge([record()], seen), [])
                self.assertEqual(m.merge([record(when=NOW - timedelta(days=2))], seen), [])
                item = record(number=NEW)
                self.assertEqual(m.merge([item], seen), [] if prefix == "fallback:" else [item])
                self.assertFalse(any(key.startswith("fallback:") for key in seen))
        self.assertEqual(m.merge([record()], {"date:codex:2026-12-26"}), [record()])

    def test_legacy_claim_already_has_id(self):
        seen = {"fallback:codex:reset:2026-12-28", "fallback:codex:banked:2026-12-28",
                "date:codex:reset:2026-12-28", "x_status:" + NEW}
        second = record(number=int(NEW) + 2)
        self.assertEqual(m.merge([record(number=NEW), second], seen), [second])
        self.assertFalse(any(key.startswith("fallback:") for key in seen))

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
        boundary = int(OLD) + (43200000 << 22)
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


class ParserTests(unittest.TestCase):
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
        self.assertIn("fallback:codex:2026-12-24", self.state()["seen"])

    def test_all_failed(self):
        m.main(now=self.clock)
        before = self.path.read_bytes()
        self.feeds.clear()
        with self.assertRaisesRegex(RuntimeError, "All feeds failed"):
            m.main(now=self.clock)
        self.assertEqual(self.path.read_bytes(), before)
        self.mail.assert_called_once()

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


REAL_SEND = m.send

if __name__ == "__main__":
    unittest.main()
