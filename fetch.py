"""Fetch every feed in sources.json and write data/items.json for AiTribe Wire.

Runs in GitHub Actions on a schedule. Keeps items from the last KEEP_DAYS days,
merges with the previous run, and pulls attributed quotes out of article text.
"""
import concurrent.futures as cf
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import time
from pathlib import Path

import feedparser
import requests

ROOT = Path(__file__).parent
OUT = ROOT / "data" / "items.json"
KEEP_DAYS = 21
QUOTE_DAYS = 30
DEFAULT_LIMIT = 8
UA = "Mozilla/5.0 (compatible; AiTribeWire/1.0; feed reader)"
NOW = dt.datetime.now(dt.timezone.utc)

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
# “Quote,” said Name Lastname  |  “Quote,” Name Lastname said
QUOTE_RE = re.compile(
    r"[“\"]([^”\"]{50,320}?)[,.!?]?[”\"]\s*,?\s*(?:said|says|wrote|writes|explained|added|told [A-Z][\w.]+)\s+"
    r"((?:[A-Z][\w.'’-]+\s?){1,4})"
    r"|[“\"]([^”\"]{50,320}?)[,.!?]?[”\"]\s*,?\s*((?:[A-Z][\w.'’-]+\s?){1,4})\s+(?:said|says|wrote|writes|explained|added)"
)
BAD_SPEAKERS = {"He", "She", "They", "It", "We", "I", "The", "This", "That", "But", "And"}


def sid(s: str, n: int = 12) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()[:n]


def clean(text: str) -> str:
    text = html.unescape(TAG_RE.sub(" ", text or ""))
    return WS_RE.sub(" ", text).strip()


def to_iso(entry) -> str:
    for key in ("published_parsed", "updated_parsed"):
        t = entry.get(key)
        if t:
            return dt.datetime.fromtimestamp(time.mktime(t), dt.timezone.utc).isoformat(timespec="seconds")
    return ""


def is_ai(text: str, keywords) -> bool:
    low = f" {text.lower()} "
    for k in keywords:
        if len(k) <= 3:
            if re.search(rf"(?<![a-z]){re.escape(k)}(?![a-z])", low):
                return True
        elif k in low:
            return True
    return False


def duration(entry) -> str:
    d = entry.get("itunes_duration") or ""
    if not d:
        return ""
    try:
        parts = [int(p) for p in str(d).split(":")]
    except ValueError:
        return str(d)
    secs = 0
    for p in parts:
        secs = secs * 60 + p
    if secs >= 3600:
        return f"{secs // 3600} hr {secs % 3600 // 60} min"
    return f"{max(1, round(secs / 60))} min"


def quotes_from(text: str):
    out = []
    for m in QUOTE_RE.finditer(text):
        quote = (m.group(1) or m.group(3) or "").strip()
        speaker = (m.group(2) or m.group(4) or "").strip().rstrip(".,")
        if not quote or not speaker or speaker.split()[0] in BAD_SPEAKERS:
            continue
        if not quote.endswith((".", "!", "?")):
            quote += "."
        out.append({"text": quote, "speaker": speaker})
    return out[:3]


_REDDIT_TOKEN = None


def reddit_token():
    """App-only OAuth token from REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET (GitHub secrets)."""
    global _REDDIT_TOKEN
    if _REDDIT_TOKEN is None:
        cid, secret = os.environ.get("REDDIT_CLIENT_ID"), os.environ.get("REDDIT_CLIENT_SECRET")
        _REDDIT_TOKEN = ""
        if cid and secret:
            r = requests.post("https://www.reddit.com/api/v1/access_token", auth=(cid, secret),
                              data={"grant_type": "client_credentials"}, headers={"User-Agent": REDDIT_UA}, timeout=20)
            r.raise_for_status()
            _REDDIT_TOKEN = r.json().get("access_token", "")
    return _REDDIT_TOKEN


REDDIT_UA = "python:aitribe-wire:1.0 (private reading feed)"


def fetch_reddit(src):
    token = reddit_token()
    if not token:
        return src, [], "Reddit keys not set (add REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET repo secrets)"
    r = requests.get(f"https://oauth.reddit.com/r/{src['reddit']}/top", params={"t": "day", "limit": src.get("limit", 6)},
                     headers={"Authorization": f"bearer {token}", "User-Agent": REDDIT_UA}, timeout=20)
    r.raise_for_status()
    items = []
    for child in r.json().get("data", {}).get("children", []):
        d = child.get("data", {})
        if d.get("stickied") or d.get("over_18"):
            continue
        link = "https://www.reddit.com" + d.get("permalink", "")
        title = clean(d.get("title", ""))
        text = clean(d.get("selftext", ""))
        meta = f"{d.get('score', 0)} upvotes, {d.get('num_comments', 0)} comments"
        items.append({
            "id": "i" + sid(link + title), "type": "social", "source": src["name"], "title": title[:300],
            "url": link, "author": "u/" + d.get("author", ""),
            "date": dt.datetime.fromtimestamp(d.get("created_utc", time.time()), dt.timezone.utc).isoformat(timespec="seconds"),
            "summary": (meta + ". " + text[:240]).strip(), "excerpt": text[:1200], "_quotes": [],
        })
    return src, items, ""


def get_with_retry(url, tries=3):
    """GET a feed, retrying brief outages (5xx, 429, timeouts) that hit whole hosts like YouTube at once."""
    for n in range(tries):
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=25)
            if r.status_code in (429, 500, 502, 503, 504) and n < tries - 1:
                time.sleep(4 * (n + 1))
                continue
            r.raise_for_status()
            return r
        except (requests.Timeout, requests.ConnectionError):
            if n == tries - 1:
                raise
            time.sleep(4 * (n + 1))


def fetch(src, keywords):
    if src.get("reddit"):
        try:
            return fetch_reddit(src)
        except Exception as e:  # noqa: BLE001
            return src, [], f"{type(e).__name__}: {str(e)[:120]}"
    url = src.get("url") or f"https://www.youtube.com/feeds/videos.xml?channel_id={src['youtube']}"
    try:
        r = get_with_retry(url)
        feed = feedparser.parse(r.content)
    except Exception as e:  # noqa: BLE001
        return src, [], f"{type(e).__name__}: {str(e)[:120]}"
    if feed.bozo and not feed.entries:
        return src, [], "Could not parse feed"
    items = []
    for e in feed.entries:
        title = clean(e.get("title", ""))
        link = e.get("link", "")
        if not title or not link.startswith("http"):
            continue
        body = ""
        if e.get("content"):
            body = clean(" ".join(c.get("value", "") for c in e["content"]))
        summary = clean(e.get("summary", "")) or body
        if src["type"] == "video":
            summary = clean((e.get("media_description") or e.get("summary") or ""))
        full = body or summary
        if src.get("filter") and not is_ai(f"{title} {summary[:600]}", keywords):
            continue
        author = clean(e.get("author", ""))
        if src["type"] == "social" and src["name"].startswith("r/"):
            author = author.replace("/u/", "u/")
        item = {
            "id": "i" + sid(link + title),
            "type": src["type"],
            "source": src["name"],
            "title": title[:300],
            "url": link,
            "date": to_iso(e),
            "author": author[:80],
            "summary": (summary[:280] + "…") if len(summary) > 280 else summary,
            "excerpt": full[:1200],
        }
        if src["type"] == "podcast":
            item["duration"] = duration(e)
        if src["type"] == "video" and src.get("youtube"):
            vid = e.get("yt_videoid", "")
            if vid:
                item["video_id"] = vid
        item["_quotes"] = quotes_from(full) if src["type"] in ("news", "article") else []
        items.append(item)
        if len(items) >= src.get("limit", 4 if src["type"] == "video" else DEFAULT_LIMIT):
            break
    return src, items, ""


def main():
    cfg = json.loads((ROOT / "sources.json").read_text())
    keywords = cfg["ai_keywords"]
    prev = {"items": [], "quotes": []}
    if OUT.exists():
        try:
            prev = json.loads(OUT.read_text())
        except json.JSONDecodeError:
            pass

    fresh, quotes, statuses = [], [], []
    with cf.ThreadPoolExecutor(max_workers=12) as pool:
        for src, items, err in pool.map(lambda s: fetch(s, keywords), cfg["sources"]):
            statuses.append({"name": src["name"], "type": src["type"], "ok": not err, "count": len(items), "error": err})
            for it in items:
                for q in it.pop("_quotes"):
                    quotes.append({"id": sid(q["text"]), "text": q["text"], "speaker": q["speaker"],
                                   "source": it["source"], "url": it["url"], "date": it["date"]})
                fresh.append(it)

    cutoff = (NOW - dt.timedelta(days=KEEP_DAYS)).isoformat()
    qcut = (NOW - dt.timedelta(days=QUOTE_DAYS)).isoformat()
    by_url = {}
    for it in prev.get("items", []) + fresh:  # fresh wins
        if it.get("via"):  # one-off search results from the first hand-built feed
            continue
        if it.get("date") and it["date"] < cutoff:
            continue
        if not it.get("date"):
            it["date"] = it.get("first_seen") or NOW.isoformat(timespec="seconds")
        old = by_url.get(it["url"])
        it["first_seen"] = (old or {}).get("first_seen") or it.get("first_seen") or NOW.isoformat(timespec="seconds")
        by_url[it["url"]] = it
    items = sorted(by_url.values(), key=lambda x: x.get("date", ""), reverse=True)

    qmap = {}
    for q in prev.get("quotes", []) + quotes:
        if q.get("date", "") and q["date"] < qcut:
            continue
        qmap[q["id"]] = q
    out = {
        "generated_at": NOW.isoformat(timespec="seconds"),
        "items": items,
        "quotes": sorted(qmap.values(), key=lambda q: q.get("date", ""), reverse=True)[:120],
        "sources": sorted(statuses, key=lambda s: (s["type"], s["name"])),
    }
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    ok = sum(s["ok"] for s in statuses)
    print(f"{len(items)} items, {len(out['quotes'])} quotes, {ok}/{len(statuses)} sources ok")
    for s in statuses:
        if not s["ok"]:
            print(f"  FAILED {s['name']}: {s['error']}", file=sys.stderr)


if __name__ == "__main__":
    main()
