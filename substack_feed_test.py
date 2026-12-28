#!/usr/bin/env python3
"""Test every Substack feed in substack_sources.csv.

Reports which feeds respond, when each last posted, how often it posts, and
how much of it is free. Reads public pages only and never logs in.

Usage: python substack_feed_test.py [sources.csv] [output folder]
Needs Python 3.9+ and no extra packages.
"""
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

WINDOW_DAYS = 90      # look-back for post counts; no post in this window = STALE
MIN_FREE_SHARE = 0.25 # below this share of free posts = MOSTLY PAID
DELAY = float(os.environ.get("FEED_DELAY", "2"))  # seconds between requests
RETRY_WAIT = float(os.environ.get("FEED_RETRY_WAIT", "20"))
AGENT = "Mozilla/5.0 (compatible; personal-feed-reader/1.0)"
BODY = "{http://purl.org/rss/1.0/modules/content/}encoded"


def fetch(url):
    """Return (body, error). Waits and retries once if throttled or down."""
    error = ""
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": AGENT})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read(), ""
        except urllib.error.HTTPError as e:
            error = f"HTTP {e.code}"
            if e.code not in (403, 429) and e.code < 500:
                break
        except Exception as e:
            error = f"{type(e).__name__}: {e}"[:120]
        finally:
            time.sleep(DELAY)
        if attempt == 0:
            time.sleep(RETRY_WAIT)
    return None, error


def utc(dt):
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def read_rss(body):
    """Return a list of (date, words of text in the feed)."""
    posts = []
    for item in ET.fromstring(body).iter("item"):
        try:
            when = utc(parsedate_to_datetime(item.findtext("pubDate")))
        except (TypeError, ValueError):
            continue
        posts.append((when, len(re.sub(r"<[^>]+>", " ", item.findtext(BODY) or "").split())))
    return posts


def read_archive(base):
    """Return a list of (date, is_free) from Substack's public post list.

    This address is not officially documented, so an empty list is normal
    and only means the free/paid mix is unknown.
    """
    body, _ = fetch(f"{base}/api/v1/archive?sort=new&limit=25")
    try:
        return [(utc(datetime.fromisoformat(p["post_date"].replace("Z", "+00:00"))),
                 p.get("audience") == "everyone") for p in json.loads(body)]
    except (TypeError, ValueError, KeyError, AttributeError):
        return []


def check(source, now):
    row = dict(source, status="", last_post="", posts_90d="", free_share="",
               median_words="", detail="")
    body, error = fetch(source["feed"])
    if body is None:
        row["detail"] = error
        row["status"] = ("BLOCKED" if error in ("HTTP 403", "HTTP 429")
                         else "NOT FOUND" if error in ("HTTP 404", "HTTP 410") else "ERROR")
        return row
    try:
        rss = read_rss(body)
    except ET.ParseError:
        row.update(status="ERROR", detail="Answered, but not with a feed")
        return row

    archive = read_archive(source["feed"].rsplit("/feed", 1)[0])
    dates = [d for d, _ in (archive or rss)]
    if not dates:
        row.update(status="STALE", detail="Feed has no posts")
        return row
    cutoff = now - timedelta(days=WINDOW_DAYS)
    recent = sum(d >= cutoff for d in dates)
    capped = recent == len(dates)  # the list may stop before the window does
    row["last_post"] = max(dates).date().isoformat()
    row["posts_90d"] = f"{recent}+" if capped else str(recent)
    words = sorted(n for _, n in rss)
    if words:
        row["median_words"] = words[len(words) // 2]
    share = None
    if archive:
        sample = [f for d, f in archive if d >= cutoff] or [f for _, f in archive]
        share = sum(sample) / len(sample)
        row["free_share"] = f"{share:.0%}"
    else:
        row["detail"] = "Free/paid mix unknown"
    row["status"] = ("STALE" if recent == 0
                     else "MOSTLY PAID" if share is not None and share < MIN_FREE_SHARE
                     else "LIVE")
    return row


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "substack_sources.csv"
    folder = sys.argv[2] if len(sys.argv) > 2 else "."
    with open(path, newline="", encoding="utf-8-sig") as f:
        sources = list(csv.DictReader(f))
    now = datetime.now(timezone.utc)
    rows = []
    for i, source in enumerate(sources, 1):
        try:
            row = check(source, now)
        except Exception as e:  # one odd feed must not stop the run
            row = dict(source, status="ERROR", detail=f"{type(e).__name__}: {e}"[:120])
        rows.append(row)
        print(f"[{i}/{len(sources)}] {row['status']:<12}{row['publication']}", flush=True)

    order = ["LIVE", "MOSTLY PAID", "STALE", "BLOCKED", "NOT FOUND", "ERROR"]
    rows.sort(key=lambda r: order.index(r["status"]))
    fields = ["status", "publication", "tier", "region", "last_post", "posts_90d",
              "free_share", "median_words", "detail", "feed"]
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "feed_report.csv"), "w", newline="", encoding="utf-8") as f:
        out = csv.DictWriter(f, fields, extrasaction="ignore", restval="")
        out.writeheader()
        out.writerows(rows)

    counts = Counter(r["status"] for r in rows)
    lines = ["# Substack feed test", "",
             f"{len(rows)} feeds checked {now:%Y-%m-%d}: "
             + ", ".join(f"{counts[s]} {s.lower()}" for s in order if counts[s]), "",
             "| Status | Publication | Last post | Posts, 90 days | Free | Detail |",
             "|---|---|---|---|---|---|"]
    for r in rows:
        cells = [r["status"], r["publication"], r.get("last_post", ""),
                 r.get("posts_90d", ""), r.get("free_share", ""), r.get("detail", "")]
        lines.append("| " + " | ".join(str(c).replace("|", "/").replace("\n", " ") for c in cells) + " |")
    text = "\n".join(lines) + "\n"
    with open(os.path.join(folder, "feed_report.md"), "w", encoding="utf-8") as f:
        f.write(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text)


if __name__ == "__main__":
    main()
