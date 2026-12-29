"""Track public Codex and Antigravity reset announcements with the standard library."""
import gzip
import json
import os
import re
import smtplib
import ssl
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError
from urllib.request import Request, urlopen

STATE = Path("state.json")
POST_WINDOW = timedelta(hours=6)
MAX_ALERT_AGE = timedelta(hours=72)
HEARTBEAT_INTERVAL = timedelta(days=25)
FAILURE_THRESHOLD = 12
BJ = timezone(timedelta(hours=8))
PRODUCTS = {"codex": "Codex（GPT）", "antigravity": "Antigravity（Gemini）"}
AUTHORS = {"codex": {"thsottiaux", "ajambrosino"}, "antigravity": {"_mohansolo"}}
STATUS = re.compile(r"https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/(\w+)/status(?:es)?/(\d+)", re.I)
KINDS = {
    "direct_reset": "reset", "reset": "reset", "reset_credit": "banked",
    "banked": "banked", "credit_grant": "banked",
}
LABEL = {"reset": "额度重置", "banked": "重置券"}


@dataclass(frozen=True)
class Source:
    name: str
    url: str
    page: str
    parse: Callable
    product: str = ""


@dataclass(frozen=True)
class Event:
    product: str
    kind: str
    day: str
    summary: str
    source: Source
    urls: tuple
    when: datetime
    kinds: tuple = ()
    schedule: str = ""

    @property
    def all_kinds(self):
        order = ("reset", "banked")
        found = set(self.kinds or (self.kind,))
        return tuple(k for k in order if k in found) + tuple(sorted(found - set(order)))

    @property
    def fallback(self):
        return f"{self.product}:{self.kind}:{self.day}"

    @property
    def keys(self):
        return ["x_status:" + url.rsplit("/", 1)[1] for url in self.urls]


def tweet_time(tweet_id):
    try:
        millis = (int(tweet_id) >> 22) + 1288834974657
        return datetime.fromtimestamp(millis / 1000, timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def utc_time(value):
    if isinstance(value, datetime):
        when = value
    else:
        value = (value or "").strip()
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if len(value) == 10:
            when = when.replace(hour=23, minute=59, second=59)
    return when.replace(tzinfo=timezone.utc) if not when.tzinfo else when.astimezone(timezone.utc)


def publication(value):
    if isinstance(value, str):
        with suppress(ValueError):
            when = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if when.tzinfo:
                return utc_time(when)
    return None


def recent_posts(posts, source=None):
    # Tracker can repeat an originalPosts URL in the separate source field.
    urls = {}
    for post in posts or []:
        if not isinstance(post, dict):
            continue
        match = STATUS.search(str(post.get("url") or ""))
        if match:
            author, number = match.groups()
            urls[number] = (f"https://x.com/{author.lower()}/status/{number}", post)
    match = STATUS.search(str(source or ""))
    if match:
        author, number = match.groups()
        urls.setdefault(number, (f"https://x.com/{author.lower()}/status/{number}", {}))
    timed = []
    for number, (url, post) in urls.items():
        when = publication(post.get("publishedAt")) or tweet_time(number)
        if when:
            timed.append((when, url, post))
    timed.sort(key=lambda entry: entry[0], reverse=True)
    return [entry for entry in timed if timed[0][0] - entry[0] <= POST_WINDOW]


def event(src, product, kind, timestamp, summary, posts):
    when = posts[0][0] if posts else utc_time(timestamp)
    day = when.date().isoformat()
    return Event(product, kind, day, " ".join((summary or "").split())[:450], src,
                 tuple(url for _, url, _ in posts), when)


def parse_rows(src, rows, parse):
    for row in rows or []:
        try:
            item = parse(row)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError) as exc:
            print(f"{src.name} skipped invalid record: {type(exc).__name__}", flush=True)
            continue
        if item:
            yield item


def tracker(src, data):
    def parse(row):
        product = row.get("provider")
        if product in PRODUCTS and row.get("type") in ("reset", "banked"):
            posts = recent_posts(row.get("originalPosts"), row.get("source"))
            return event(src, product, row["type"], row.get("announcedAt") or row.get("at"),
                         row.get("summary"), posts)

    yield from parse_rows(src, json.loads(data).get("events"), parse)


def announcement(text, product):
    # Unclassified account activity includes replies about unrelated support issues.
    if re.search(r"\b(claude|grok|cursor|copilot)\b|reset (your |the )?(chats?|password|session|app)\b", text, re.I):
        return None
    if re.search(r"\b(not|never|no|cannot|\w+n['’]t)\b[^.,;!?\n]{0,40}\b(reset(?:s|ting)?|refill(?:ed|ing)?)\b", text, re.I):
        return None
    if product == "codex" and re.search(r"\b(antigravity|gemini|agy)\b", text, re.I):
        return None
    if product == "antigravity" and re.search(r"\bcodex\b", text, re.I):
        return None
    if re.search(r"\b(banked resets?|reset (credits?|tokens?|vouchers?)|bank a reset)\b", text, re.I):
        return "banked"
    if re.search(r"\b(reset(?:s|ting)?|refill(?:ed|ing)?)\b", text, re.I) and re.search(
        r"\b(quotas?|limits?|usage|codex|antigravity|gemini|agy|everyone|all users)\b", text, re.I
    ):
        return "reset"
    return None


def beijing_window(schedule):
    if not isinstance(schedule, dict):
        return ""
    start = publication(schedule.get("from"))
    end = publication(schedule.get("through"))
    if not end:
        return ""
    finish = end.astimezone(BJ).strftime("%Y-%m-%d %H:%M")
    if schedule.get("precision") == "deadline":
        return f"预计 {finish} 前"
    if schedule.get("precision") == "date" and start and start < end:
        begin = start.astimezone(BJ).strftime("%Y-%m-%d %H:%M")
        return f"预计 {begin} 至 {finish} 之间，具体时刻待公布"
    return ""


def aihot(src, data):
    obj = json.loads(data)
    product = src.product

    def parse_event(row):
        if row.get("type") not in ("direct_reset", "reset_credit"):
            return None
        posts = [post for post in row.get("posts") or [] if isinstance(post, dict)]
        recent = recent_posts(posts)
        post = recent[0][2] if recent else (posts[0] if posts else {})
        summary = row.get("title") or ""
        body = (post.get("text") or post.get("originalText") or "").strip()
        if body:
            summary += "。 " + body
        timestamp = publication(post.get("publishedAt")) or publication(row.get("createdAt"))
        item = event(src, product, KINDS[row["type"]], timestamp or row.get("createdAt") or row.get("occurredOn"),
                     summary, recent)
        item = replace(item, schedule=beijing_window(row.get("schedule")))
        # The UTC calendar alias can come from the site even when X gives a more precise age.
        if timestamp and item.when.date() != timestamp.date():
            return replace(item, day=timestamp.date().isoformat())
        return item

    def parse_activity(post):
        author = (post.get("author") or "").lower()
        text = post.get("originalText") or post.get("text") or ""
        if author not in AUTHORS[product] or post.get("eventIds") or text.lstrip().startswith("@"):
            return None
        kind = announcement(text, product)
        if kind:
            return event(src, product, kind, post.get("publishedAt"), post.get("text") or text,
                         recent_posts([post]))

    yield from parse_rows(src, obj.get("events"), parse_event)
    yield from parse_rows(src, obj.get("activities"), parse_activity)


def costgoat(src, data):
    script = re.search(rb'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', data, re.S)
    if not script:
        raise ValueError("missing __NEXT_DATA__")
    rows = json.loads(script[1])["props"]["pageProps"]["tracker"]["events"]

    def parse(row):
        if row.get("brand") == src.product and row.get("type") in ("reset", "banked"):
            return event(src, src.product, row["type"], row.get("date"), row.get("summary"),
                         recent_posts([], row.get("source")))

    yield from parse_rows(src, rows, parse)


def tandem(src, data):
    def parse(item):
        categories = [tag.text for tag in item.findall("category")]
        if src.product not in categories:
            return None
        kind = next((KINDS[c] for c in categories if c in ("reset", "credit_grant")), None)
        if kind:
            posts = recent_posts([{"url": item.findtext("link")}, {"url": item.findtext("description")}])
            when = posts[0][0] if posts else parsedate_to_datetime(item.findtext("pubDate") or "")
            return event(src, src.product, kind, when, item.findtext("title"), posts)

    yield from parse_rows(src, ET.fromstring(data).findall("channel/item"), parse)


WATCH = "https://opentandem.org/tools/agent-quota-watch"
SOURCES = [
    Source("Reset Tracker", "https://reset-tracker.com/api/v1/resets.json",
           "https://reset-tracker.com/", tracker),
    Source("AIHOT Codex", "https://aihot.news/api/v1/codex-resets",
           "https://aihot.news/en/codex-reset", aihot, "codex"),
    Source("AIHOT Antigravity", "https://aihot.news/api/v1/antigravity-resets",
           "https://aihot.news/en/antigravity-reset", aihot, "antigravity"),
]
for product, slug in (("codex", "codex"), ("antigravity", "gemini")):
    page = "https://costgoat.com/resets/" + slug
    SOURCES.append(Source("CostGoat " + slug, page, page, costgoat, product))
    SOURCES.append(Source("OpenTandem " + slug, WATCH + "/feed.xml?product=" + product,
                          WATCH, tandem, product))


def fetch(src):
    request = Request(src.url, headers={"User-Agent": "ai-reset-monitor/1.0", "Accept-Encoding": "gzip"})
    with urlopen(request, timeout=18) as response:
        data = response.read(5000001)
        if response.headers.get("Content-Encoding", "").lower() == "gzip":
            data = gzip.decompress(data)
        if len(data) > 5000000:
            raise ValueError("response too large")
        return list(src.parse(src, data))


def error_code(exc):
    if isinstance(exc, HTTPError):
        return f"HTTPError({exc.code})"
    return type(exc).__name__


def collect():
    events, counts, errors = [], {}, {}
    # Start all requests together, but keep the configured source order for merging.
    with ThreadPoolExecutor(max_workers=len(SOURCES)) as pool:
        jobs = {src: pool.submit(fetch, src) for src in SOURCES}
        for src, job in jobs.items():
            try:
                items = job.result()
                if not items:
                    raise ValueError("no matching records, check schema")
                events.extend(items)
                counts[src.name] = len(items)
                print(f"{src.name} HTTP 200 | {len(items)} records", flush=True)
            except Exception as exc:
                errors[src.name] = error_code(exc)
                print(f"{src.name} ERROR {errors[src.name]}", flush=True)
    return events, counts, errors


def aliases(item, offsets=(0,)):
    day = datetime.fromisoformat(item.day).date()
    for offset in offsets:
        date = day + timedelta(days=offset)
        yield (f"{item.product}:{item.kind}:{date}", f"{item.product}:{date}")


def claim_fallback(item, seen, adjacent=True):
    offsets = [0]
    if adjacent:
        if item.when.hour < 8:
            offsets.append(-1)
        elif item.when.hour >= 16:
            offsets.append(1)
    for group in aliases(item, offsets):
        if any("fallback:" + alias in seen for alias in group):
            for alias in group:
                seen.discard("fallback:" + alias)
            return True
    return False


def register_posts(item, seen):
    known = seen.intersection(item.keys)
    if known:
        seen.add("date:" + item.fallback)
        unseen = [(key, url) for key, url in zip(item.keys, item.urls) if key not in known]
        if not unseen:
            claim_fallback(item, seen, adjacent=False)
            return None
        # Independently check Snowflakes in case the feed reused a publication time.
        times = [tweet_time(key.split(":")[1]) for key in known]
        if None in times:
            claim_fallback(item, seen, adjacent=False)
            return None
        latest = max(times)
        newer = []
        for key, url in unseen:
            when = tweet_time(key.split(":")[1])
            if when and when - latest > POST_WINDOW:
                newer.append((when, url))
            elif when and abs(when - latest) <= POST_WINDOW:
                seen.add(key)
        if not newer:
            claim_fallback(item, seen, adjacent=False)
            return None
        when = max(time for time, _ in newer)
        item = replace(item, urls=tuple(url for _, url in newer), when=when, day=when.date().isoformat())
    claimed = claim_fallback(item, seen, adjacent=True)
    seen.update(item.keys)
    seen.add("date:" + item.fallback)
    return None if claimed else item


def merge_kind(existing, extra):
    if existing.product != extra.product or extra.kind in existing.all_kinds:
        return existing
    kinds = tuple(k for k in ("reset", "banked") if k in existing.all_kinds or k == extra.kind)
    summary = existing.summary
    if extra.summary and extra.summary not in summary:
        summary = f"{summary} / {extra.summary}"[:600]
    return replace(existing, kinds=kinds, summary=summary)


def merge(events, seen, now=None, baseline=None, initialized=()):
    fresh = []
    fresh_by_key = {}
    # Register IDs first so a date-only copy in this batch can't hide a second reset.
    initial_seen = set(seen)
    for item in sorted(events, key=lambda x: (
        not x.urls, not any(k in initial_seen for k in x.keys), -len(x.keys),
        tuple(sorted(x.keys)), x.day, x.kind, x.source.name,
        # Break ties between distinct rows from the same feed.
        x.product, x.when, x.urls, x.summary,
    )):
        if item.urls:
            raw = item
            item = register_posts(item, seen)
            if item is None:
                for key in raw.keys:
                    if key in fresh_by_key:
                        idx = fresh_by_key[key]
                        fresh[idx] = merge_kind(fresh[idx], raw)
                        break
                continue
        else:
            known = any(prefix + alias in seen for group in aliases(item)
                        for alias in group for prefix in ("date:", "fallback:"))
            if known:
                continue
            seen.add("fallback:" + item.fallback)
        if now and now - item.when > MAX_ALERT_AGE:
            continue
        if baseline and item.source.name not in initialized and item.when <= baseline:
            continue
        idx = len(fresh)
        fresh.append(item)
        for key in item.keys:
            fresh_by_key[key] = idx
    return fresh


def send(subject, body):
    user = os.environ["QQ_MAIL_USER"]
    code = os.environ["QQ_MAIL_AUTH_CODE"]
    if not user or not code:
        raise RuntimeError("Missing QQ SMTP secrets")
    server = None
    try:
        message = EmailMessage()
        message["From"] = message["To"] = user
        message["Subject"] = subject
        message.set_content(body)
        server = smtplib.SMTP_SSL("smtp.qq.com", 465, timeout=20, context=ssl.create_default_context())
        server.login(user, code)
        server.send_message(message)
        print("QQ SMTP accepted message", flush=True)
    except Exception as exc:
        raise RuntimeError(f"QQ SMTP failed ({type(exc).__name__})") from None
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                with suppress(Exception):
                    server.close()


def describe(item, now, sources):
    authors = sorted({match[1].lower() for url in item.urls if (match := STATUS.search(url))})
    labels = []
    for author in authors:
        status = "链接账号与关注名单匹配，请点原帖确认" if author in AUTHORS[item.product] else "链接账号不在关注名单内，请点原帖核实"
        labels.append(f"@{author}（{status}）")
    benefit = " + ".join(LABEL[kind] for kind in item.all_kinds)
    lines = [f"• {benefit}｜{item.summary}"]
    if item.schedule:
        lines.append(f"重置时间（北京）：{item.schedule}")
    if item.urls:
        posted = item.when.astimezone(BJ).strftime("%Y-%m-%d %H:%M:%S")
        seconds = int((now - item.when).total_seconds())
        hours, left = divmod(seconds, 3600)
        delay = (f"{hours}小时" if hours else "") + f"{left // 60}分{left % 60}秒"
        if seconds < 0:
            delay = "时间待核实"
        lines.append(f"原帖发布：{posted} · 发现延迟：{delay}")
    else:
        lines.append("原帖发布时间未知，无法计算延迟")
    lines.append("推文作者：" + ("、".join(labels) or "来源未提供原帖链接（请打开来源页核实）"))
    if item.urls:
        lines.append("原始 X：" + " ".join(item.urls))
    lines.extend(f"来源：{src.name}  {src.page}" for src in sources)
    return "\n".join(lines)


def notification(fresh, events, now):
    """Group only new announcements and collect matching links from this scan."""
    groups = {}
    by_id = {}
    for row in events:
        for key in row.keys:
            by_id.setdefault(key, []).append(row)
    for item in fresh:
        groups.setdefault(item.product, []).append(item)

    titles = []
    local = now.astimezone(BJ).strftime("%Y-%m-%d %H:%M:%S")
    sections = [f"发现时间：{local}（北京时间） · {len(fresh)} 条新公告"]
    for product, items in groups.items():
        kinds = {kind for item in items for kind in item.all_kinds}
        benefits = " + ".join(label for kind, label in LABEL.items() if kind in kinds)
        titles.append(f"【{PRODUCTS[product]}】{benefits}")
        entries = [f"【{PRODUCTS[product]}】"]
        for item in sorted(items, key=lambda row: row.when, reverse=True):
            sources = [item.source]
            for key in item.keys:
                for other in by_id[key]:
                    if other.product != product:
                        continue
                    if other.source not in sources:
                        sources.append(other.source)
                    if not item.schedule and other.urls[0] == item.urls[0] and other.schedule:
                        item = replace(item, schedule=other.schedule)
            entries.append(describe(item, now, sources))
        sections.append("\n\n".join(entries))
    return "｜".join(titles), "\n\n".join(sections)


def save_state(state):
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    temp.replace(STATE)


def main(now=None):
    first = not STATE.exists()
    previous = {"seen": []} if first else json.loads(STATE.read_text(encoding="utf-8"))
    events, counts, errors = collect()
    if first and not events:
        raise RuntimeError("All feeds failed or contained no usable history")
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(BJ).strftime("%Y-%m-%d %H:%M:%S")
    baseline = publication(previous.get("baseline_at"))
    initialized = set(previous.get("initialized_sources", []))
    seen = set(previous["seen"])
    fresh = merge(events, seen, now, baseline, initialized)

    failures = {}
    pending = []
    for name, error in errors.items():
        prior = previous.get("source_failures", {}).get(name, {})
        alerted = prior.get("alerted", False)
        count = FAILURE_THRESHOLD if alerted else min(prior.get("count", 0) + 1, FAILURE_THRESHOLD)
        failures[name] = {
            "count": count,
            "alerted": alerted,
            "error": prior.get("error", error) if alerted else error,
        }
        if count >= FAILURE_THRESHOLD and not alerted:
            pending.append(name)

    state = dict(previous, seen=sorted(seen), initialized_sources=sorted(initialized.union(counts)),
                 source_failures=failures)
    if not baseline:
        state["baseline_at"] = now.isoformat()
    heartbeat = publication(previous.get("last_heartbeat_at"))
    if events and (not heartbeat or now - heartbeat >= HEARTBEAT_INTERVAL):
        state["last_heartbeat_at"] = now.isoformat()

    if first:
        successes = "\n".join(f"{name}：{count} 条" for name, count in counts.items())
        send("多源监控已启动", f"发现时间：{local}（北京时间 UTC+8）\n已建立历史基准。\n"
             f"成功源（去重前）：\n{successes}\n失败源：{'、'.join(errors) or '无'}")
    elif fresh:
        send(*notification(fresh, events, now))

    if pending:
        # A failed second delivery must not replay the already accepted reset email.
        if first or fresh:
            save_state(state)
        subject = "【监控告警】数据源持续异常" if events else "【监控告警】全部数据源持续异常"
        try:
            send(subject, "\n".join(
                f"{name} 连续失败 {failures[name]['count']} 次：{failures[name]['error']}" for name in pending))
        except Exception:
            if not events and state != previous:
                save_state(state)
            raise
        for name in pending:
            failures[name]["alerted"] = True
    if state != previous:
        save_state(state)

    if not events:
        raise RuntimeError("All feeds failed or contained no usable history")
    missing = PRODUCTS.keys() - {item.product for item in events}
    if missing:
        raise RuntimeError("No usable records for: " + ", ".join(sorted(missing)))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        sys.exit(f"Monitor failed: {error}")
