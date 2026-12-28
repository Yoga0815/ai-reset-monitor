"""Track public Codex and Antigravity reset announcements with the standard library."""
import gzip
import json
import os
import re
import smtplib
import ssl
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable
from urllib.request import Request, urlopen

STATE = Path("state.json")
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

    @property
    def fallback(self):
        return f"{self.product}:{self.kind}:{self.day}"

    @property
    def keys(self):
        return ["x_status:" + url.rsplit("/", 1)[1] for url in self.urls]


def event(src, product, kind, timestamp, summary, links):
    # Use one date convention even when a site displays local calendar dates.
    when = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    day = when.astimezone(timezone.utc).date().isoformat() if when.tzinfo else when.date().isoformat()
    urls = {}
    for link in links:
        match = STATUS.search(link or "")
        if match:
            author, number = match.groups()
            urls[number] = f"https://x.com/{author.lower()}/status/{number}"
    return Event(product, kind, day, " ".join(summary.split())[:450], src, tuple(urls.values()))


def tracker(src, data):
    for row in json.loads(data)["events"]:
        product = row["provider"]
        if product in PRODUCTS and row["type"] in ("reset", "banked"):
            links = [row.get("source")] + [post.get("url") for post in row["originalPosts"]]
            yield event(src, product, row["type"], row.get("announcedAt") or row["at"],
                        row["summary"], links)


def announcement(text, product):
    # Unclassified account activity includes replies about unrelated support issues.
    if re.search(r"\b(claude|grok|cursor|copilot)\b|reset (your |the )?(chats?|password|session|app)\b", text, re.I):
        return None
    if product == "codex" and re.search(r"\b(antigravity|gemini)\b", text, re.I):
        return None
    if product == "antigravity" and re.search(r"\bcodex\b", text, re.I):
        return None
    if re.search(r"\b(banked resets?|reset (credits?|tokens?|vouchers?)|bank a reset)\b", text, re.I):
        return "banked"
    if re.search(r"\b(reset(?:s|ting)?|refill(?:ed|ing)?)\b", text, re.I) and re.search(
        r"\b(quotas?|limits?|usage|codex|antigravity|gemini|everyone|all users)\b", text, re.I
    ):
        return "reset"
    return None


def aihot(src, data):
    obj = json.loads(data)
    product = src.product
    for row in obj["events"]:
        if row["type"] not in ("direct_reset", "reset_credit"):
            continue
        posts = row["posts"]
        summary = row["title"]
        if posts:
            summary += "。 " + (posts[0].get("text") or posts[0].get("originalText") or "")
        yield event(src, product, KINDS[row["type"]], row.get("occurredOn") or row["createdAt"],
                    summary, [post.get("url") for post in posts])
    for post in obj["activities"]:
        author = post["author"].lower()
        if author not in AUTHORS[product] or post["eventIds"]:
            continue
        kind = announcement(post.get("originalText") or post["text"], product)
        if kind:
            yield event(src, product, kind, post["publishedAt"], post["text"], [post.get("url")])


def costgoat(src, data):
    script = re.search(rb'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', data, re.S)
    if not script:
        raise ValueError("missing __NEXT_DATA__")
    rows = json.loads(script[1])["props"]["pageProps"]["tracker"]["events"]
    for row in rows:
        if row["brand"] == src.product and row["type"] in ("reset", "banked"):
            yield event(src, src.product, row["type"], row["date"], row["summary"], [row.get("source")])


def tandem(src, data):
    for item in ET.fromstring(data).findall("channel/item"):
        categories = [tag.text for tag in item.findall("category")]
        if src.product not in categories:
            continue
        kind = next((KINDS[c] for c in categories if c in ("reset", "credit_grant")), None)
        if kind:
            when = parsedate_to_datetime(item.findtext("pubDate"))
            yield event(src, src.product, kind, when.isoformat(), item.findtext("title"),
                        [item.findtext("link"), item.findtext("description")])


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
        items = list(src.parse(src, data))
        if not items:
            raise ValueError("no matching records, check schema")
        return items


def collect():
    events, counts = [], []
    for src in SOURCES:
        try:
            items = fetch(src)
            events.extend(items)
            counts.append(f"{src.name}：{len(items)} 条")
            print(f"{src.name} HTTP 200 | {len(items)} records", flush=True)
        except Exception as exc:
            print(f"{src.name} ERROR {type(exc).__name__}: {exc}", flush=True)
    if not events:
        raise RuntimeError("All feeds failed or contained no usable history")
    return events, counts


def merge(events, seen):
    # A dated alias is only used when one side lacks an X ID. Distinct tweets
    # on the same day must still be able to trigger separate notifications.
    fresh = []
    for item in sorted(events, key=lambda x: not x.urls):
        day = item.fallback
        if item.urls:
            known = any(key in seen for key in item.keys) or "fallback:" + day in seen
            seen.update(item.keys)
            seen.add("date:" + day)
        else:
            known = "date:" + day in seen or "fallback:" + day in seen
            if not known:
                seen.add("fallback:" + day)
        if not known:
            fresh.append(item)
    return fresh


def send(subject, body):
    user = os.environ["QQ_MAIL_USER"]
    code = os.environ["QQ_MAIL_AUTH_CODE"]
    if not user or not code:
        raise RuntimeError("Missing QQ SMTP secrets")
    message = EmailMessage()
    message["From"] = message["To"] = user
    message["Subject"] = subject
    message.set_content(body)
    server = smtplib.SMTP_SSL("smtp.qq.com", 465, timeout=20, context=ssl.create_default_context())
    try:
        server.login(user, code)
        server.send_message(message)
        print("QQ SMTP accepted message", flush=True)
    except (OSError, smtplib.SMTPException) as exc:
        raise RuntimeError(f"QQ SMTP {type(exc).__name__} ({getattr(exc, 'smtp_code', '-')})") from None
    finally:
        try:
            server.quit()
        except Exception:
            server.close()


def describe(item, now):
    return "\n".join([
        f"【{PRODUCTS[item.product]}】{LABEL[item.kind]}",
        f"摘要：{item.summary}",
        f"首发检测来源：{item.source.name}",
        f"发现时间：{now}（北京时间 UTC+8）",
        "原始 X：" + (" ".join(item.urls) or "来源未提供"),
        f"来源页：{item.source.page}",
    ])


def main():
    first = not STATE.exists()
    seen = set() if first else set(json.loads(STATE.read_text(encoding="utf-8"))["seen"])
    before = seen.copy()
    events, counts = collect()
    now = datetime.now(BJ).strftime("%Y-%m-%d %H:%M:%S")
    fresh = merge(events, seen)
    if first:
        send("多源监控已启动", f"发现时间：{now}（北京时间 UTC+8）\n已建立历史基准，以下为去重前条数。\n"
             + "\n".join(counts))
    elif fresh:
        subject = "、".join(sorted({PRODUCTS[x.product] for x in fresh}))
        send(f"【{subject}】{len(fresh)} 条额度重置或重置券公告",
             "\n\n".join(describe(item, now) for item in fresh))
    if seen != before:
        temp = STATE.with_suffix(".tmp")
        temp.write_text(json.dumps({"seen": sorted(seen)}, indent=2) + "\n", encoding="utf-8")
        temp.replace(STATE)
        print(f"state.json updated | baseline={first} | new alerts={0 if first else len(fresh)}")
    else:
        print("No new events or state changes")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        sys.exit(f"Monitor failed: {error}")
