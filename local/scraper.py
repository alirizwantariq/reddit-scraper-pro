#!/usr/bin/env python3
"""
Local Reddit scraper — no Apify, no API key, stdlib only.

A local replacement for the Apify `coding-doctor-omar/Reddit-Scraper-Pro` actor.

Reality check (Nov 2026): Reddit serves 403 to anonymous JSON requests from
residential IPs, so live endpoints are attempted first but usually fail.
The workhorse is the free Arctic Shift archive (no auth), with PullPush as a
site-wide-search fallback. This mirrors what the web-scraping community does
since Pushshift died: "automatic failover between Arctic Shift & PullPush".

Modes:
  --subreddit webscraping [--sort hot|new|rising|top --time day|week|month|year|all]
  --user someuser
  --post https://www.reddit.com/r/.../comments/...   [--comments]
  --query "how to scrape reddit" [--subreddit scope]  # scope strongly recommended
  (--query + --subreddit = keyword search scoped to a subreddit)

Options:
  --limit N        max items (default 100)
  --comments       also scrape comments (post mode: full thread; list modes: top comments of each post)
  --archive-only   skip live Reddit entirely (recommended: no 403 spam, Arctic Shift only)
  --sleep SEC      delay between requests (default 1.0)
  --out FILE       write JSON to file instead of stdout

Caveats vs the Apify actor:
  - "hot" needs live access; via the archive it approximates "new".
  - "top" = date window sorted by score client-side.
  - Site-wide keyword search needs PullPush (often flaky); scoped search is reliable.
  - Archive data can lag live Reddit a bit; removed/deleted posts may appear.

Output field names match the Apify actor's dataset for drop-in parity.
"""

import argparse
import gzip
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

ARCTIC = "https://arctic-shift.photon-reddit.com/api"
PULLPUSH = "https://api.pullpush.com/reddit/search/submission"
WINDOWS = {"day": 1, "week": 7, "month": 30, "year": 365}

SLEEP = 1.0
MAX_TOP_COMMENTS = 20
_last_request = 0.0


class ScrapeError(Exception):
    pass


# ---------------------------------------------------------------- HTTP layer

def _get(url, params=None, retries=3, old_fallback=True):
    global _last_request
    full = url if not params else f"{url}?{urllib.parse.urlencode(params)}"
    for attempt in range(retries + 1):
        wait = SLEEP - (time.time() - _last_request)
        if wait > 0:
            time.sleep(wait)
        req = urllib.request.Request(full, headers={
            "User-Agent": UA,
            "Accept": "application/json",
            "Accept-Language": "en-US,en;q=0.9",
        })
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                _last_request = time.time()
                data = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                return json.loads(data.decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            _last_request = time.time()
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(float(e.headers.get("Retry-After", 0) or 2 ** attempt))
                continue
            if e.code == 403 and old_fallback and "www.reddit.com" in full:
                return _get(full.replace("https://www.reddit.com", "https://old.reddit.com"),
                            retries=1, old_fallback=False)
            raise ScrapeError(f"HTTP {e.code} for {full}")
        except urllib.error.URLError as e:
            if attempt < retries:
                time.sleep(2 ** attempt)
                continue
            raise ScrapeError(f"network error: {e.reason}")
        except json.JSONDecodeError:
            raise ScrapeError(f"invalid/empty JSON from {full}")


# ------------------------------------------------------------ live Reddit

def _live_paginate(base, extra_params, limit):
    items, after = [], None
    while len(items) < limit:
        params = dict(extra_params)
        params["limit"] = min(100, limit - len(items))
        params["raw_json"] = 1
        if after:
            params["after"] = after
        data = _get(base, params)
        children = (data.get("data") or {}).get("children") or []
        if not children:
            break
        items.extend(c.get("data", {}) for c in children)
        after = (data.get("data") or {}).get("after")
        if not after:
            break
    return items[:limit]


def _live_post(url, comments):
    url = url.split("?")[0].rstrip("/")
    if not url.endswith(".json"):
        url += ".json"
    data = _get(url, {"raw_json": 1})
    post = _norm_post(data[0]["data"]["children"][0]["data"])
    if not comments:
        return [post]
    items = [post]
    items.extend(_comments_of(data[1]))
    return items


def _comments_of(listing, max_depth=10):
    out = []

    def walk(node, depth):
        for c in (node.get("data") or {}).get("children") or []:
            d = c.get("data") or {}
            if c.get("kind") == "t1" and d.get("body"):
                out.append({
                    "submissionId": d.get("id"),
                    "submissionType": "comment",
                    "parentId": d.get("parent_id"),
                    "parentPostId": d.get("link_id"),
                    "depth": d.get("depth", depth),
                    "bodyText": d.get("body"),
                    "author": d.get("author"),
                    "score": d.get("score"),
                    "submittedAt": _iso(d.get("created_utc")),
                })
                replies = d.get("replies")
                if isinstance(replies, dict) and depth < max_depth:
                    walk(replies, depth + 1)

    walk(listing, 0)
    return out


# ------------------------------------------------------------ Arctic Shift

def _arctic_page(path, params, limit):
    """Page through Arctic Shift; cursor = before=<oldest created_utc>."""
    items, cursor = [], None
    while len(items) < limit:
        p = dict(params)
        p["limit"] = min(100, limit - len(items))
        if cursor:
            p["before"] = cursor
        rows = _get(f"{ARCTIC}{path}", p, old_fallback=False).get("data") or []
        if not rows:
            break
        items.extend(rows)
        cursor = rows[-1].get("created_utc")
        if len(rows) < p["limit"]:
            break
    return items[:limit]


def _arctic_posts(params, limit, sort=None):
    rows = _arctic_page("/posts/search", params, limit)
    posts = [_norm_post(r) for r in rows if r.get("id")]
    if sort == "top":
        posts.sort(key=lambda p: p.get("score") or 0, reverse=True)
    return posts


def _arctic_comments(link_id):
    rows = _get(f"{ARCTIC}/comments/search",
                {"link_id": f"t3_{link_id}", "limit": 100},
                old_fallback=False).get("data") or []
    out = [{
        "submissionId": r.get("id"),
        "submissionType": "comment",
        "parentId": r.get("parent_id"),
        "parentPostId": r.get("link_id"),
        "depth": r.get("depth"),
        "bodyText": r.get("body"),
        "author": r.get("author"),
        "score": r.get("score"),
        "submittedAt": _iso(r.get("created_utc")),
    } for r in rows if r.get("body")]
    out.sort(key=lambda c: c.get("score") or 0, reverse=True)
    return out


def _post_id_from_url(url):
    parts = url.split("?")[0].rstrip("/").split("/")
    if "comments" in parts:
        return parts[parts.index("comments") + 1]
    raise ScrapeError(f"cannot find post id in {url}")


# ------------------------------------------------------------------ normalize

def _iso(ts):
    if not ts:
        return None
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()


def _norm_post(d):
    sub = d.get("subreddit")
    return {
        "submissionId": d.get("id"),
        "submissionIdPrefixed": d.get("name") or (f"t3_{d['id']}" if d.get("id") else None),
        "submissionType": "post",
        "submissionUrl": "https://www.reddit.com" + d.get("permalink", ""),
        "submittedAt": _iso(d.get("created_utc")),
        "title": d.get("title"),
        "bodyText": d.get("selftext") or None,
        "author": d.get("author"),
        "subreddit": f"r/{sub}" if sub else None,
        "score": d.get("score"),
        "upvoteRatio": d.get("upvote_ratio"),
        "numComments": d.get("num_comments"),
        "postFlair": d.get("link_flair_text") or None,
        "postType": "text" if d.get("is_self") else "link",
        "externalUrl": None if d.get("is_self") else d.get("url_overridden_by_dest") or d.get("url"),
        "thumbnailUrl": d.get("thumbnail") if str(d.get("thumbnail", "")).startswith("http") else None,
    }


def _norm_pullpush(r):
    post = _norm_post(r)
    ts = r.get("created_utc") or r.get("created")
    post["submittedAt"] = _iso(ts) if ts else None
    return post


# ----------------------------------------------------------------- mode logic

def scrape_subreddit(name, sort, t, limit, comments, live=True):
    name = name.strip("/").removeprefix("r/")
    items, source = None, None
    if live:
        try:
            params = {"t": t} if sort == "top" else {}
            items = _live_paginate(f"https://www.reddit.com/r/{name}/{sort}.json", params, limit)
            source = f"live:r/{name}/{sort}"
        except ScrapeError:
            pass
    if items is None:
        params = {"subreddit": name}
        if sort == "top" and t != "all":
            after = datetime.now(timezone.utc) - timedelta(days=WINDOWS[t])
            params["after"] = after.strftime("%Y-%m-%d")
        items = _arctic_posts(params, limit, sort="top" if sort == "top" else None)
        source = f"archive:arctic-shift/r/{name}" + (f"/top-{t}" if sort == "top" else "/recent")
    if comments:
        _attach_comments(items, source)
    return items, source


def scrape_user(name, limit, comments, live=True):
    name = name.strip("/").removeprefix("u/")
    items, source = None, None
    if live:
        try:
            items = [_norm_post(d) for d in _live_paginate(
                f"https://www.reddit.com/user/{name}/submitted.json", {}, limit)]
            source = f"live:u/{name}"
        except ScrapeError:
            pass
    if items is None:
        items = _arctic_posts({"author": name}, limit)
        source = f"archive:arctic-shift/u/{name}"
    if comments:
        _attach_comments(items, source)
    return items, source


def scrape_post(url, comments, live=True):
    post_id = _post_id_from_url(url)
    if live:
        try:
            return _live_post(url, comments), f"live:{url}"
        except ScrapeError:
            pass
    rows = _get(f"{ARCTIC}/posts/ids", {"ids": post_id}, old_fallback=False).get("data") or []
    if not rows:
        raise ScrapeError(f"post {post_id} not found in archive and live Reddit is blocked")
    items = [_norm_post(rows[0])]
    source = f"archive:arctic-shift/{post_id}"
    if comments:
        items.extend(_arctic_comments(post_id))
    return items, source


def scrape_search(query, subreddit, sort, limit, comments, live=True):
    if live:
        try:
            params = {"q": query, "sort": sort, "raw_json": 1}
            if subreddit:
                params["restrict_sr"] = 1
                base = f"https://www.reddit.com/r/{subreddit}/search.json"
            else:
                base = "https://www.reddit.com/search.json"
            items = [_norm_post(d) for d in _live_paginate(base, params, limit)]
            if items:
                return items, "live:reddit-search"
        except ScrapeError:
            pass
    # PullPush (site-wide), then Arctic Shift (scoped)
    if not subreddit:
        try:
            rows = _get(PULLPUSH, {"q": query, "size": min(100, limit)},
                        retries=1, old_fallback=False).get("data") or []
            items = [_norm_pullpush(r) for r in rows[:limit] if r.get("id")]
            if items:
                return items, "archive:pullpush"
        except ScrapeError:
            pass
        raise ScrapeError(
            "site-wide keyword search failed: live Reddit is blocked and PullPush is down. "
            "Add --subreddit <name> to search scoped to one subreddit (Arctic Shift, reliable).")
    items = _arctic_posts({"query": query, "subreddit": subreddit.strip("/").removeprefix("r/")},
                          limit, sort="top" if sort == "top" else None)
    if comments:
        _attach_comments(items, "archive:arctic-shift")
    return items, f"archive:arctic-shift/r/{subreddit}?query={query}"


def _attach_comments(posts, source):
    for i, p in enumerate(posts):
        if p.get("submissionType") != "post" or not p.get("submissionId"):
            continue
        try:
            p["topComments"] = _arctic_comments(p["submissionId"])[:MAX_TOP_COMMENTS]
            print(f"  comments {i + 1}/{len(posts)}", file=sys.stderr)
        except ScrapeError as e:
            print(f"  comments skipped for {p['submissionId']}: {e}", file=sys.stderr)


# ----------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(description="Local Reddit scraper (no Apify, stdlib only)")
    ap.add_argument("--subreddit", help="subreddit name, e.g. webscraping")
    ap.add_argument("--user", help="username to fetch posts of")
    ap.add_argument("--post", help="URL of a specific post")
    ap.add_argument("--query", help="keyword search (combine with --subreddit to scope it)")
    ap.add_argument("--sort", default="hot", choices=["hot", "new", "rising", "top"],
                    help="subreddit sort (default: hot; 'top' uses --time window)")
    ap.add_argument("--time", default="month", choices=["day", "week", "month", "year", "all"],
                    help="window when --sort top (default: month)")
    ap.add_argument("--limit", type=int, default=100, help="max items (default: 100)")
    ap.add_argument("--comments", action="store_true", help="include comments per post (slower)")
    ap.add_argument("--archive-only", action="store_true",
                    help="skip live Reddit entirely (recommended: no 403 spam, archive only)")
    ap.add_argument("--sleep", type=float, default=1.0, help="seconds between requests (default: 1.0)")
    ap.add_argument("--out", help="write JSON to this file instead of stdout")
    args = ap.parse_args()

    if not (args.subreddit or args.user or args.post or args.query):
        ap.error("choose a mode: --subreddit | --user | --post | --query")
    if sum(bool(x) for x in (args.user, args.post, args.query)) > 1:
        ap.error("--user/--post/--query are mutually exclusive; --subreddit only pairs with --query")

    global SLEEP
    SLEEP = max(0.5, args.sleep)
    live = not args.archive_only

    try:
        if args.post:
            items, source = scrape_post(args.post, args.comments, live)
        elif args.query:
            items, source = scrape_search(args.query, args.subreddit, args.sort, args.limit, args.comments, live)
        elif args.user:
            items, source = scrape_user(args.user, args.limit, args.comments, live)
        else:
            items, source = scrape_subreddit(args.subreddit, args.sort, args.time, args.limit, args.comments, live)
    except ScrapeError as e:
        sys.exit(f"error: {e}")

    result = {
        "scraper": "local (live Reddit JSON -> Arctic Shift archive fallback)",
        "source": source,
        "scrapedAt": datetime.now(timezone.utc).isoformat(),
        "totalItems": len(items),
        "items": items,
    }
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        print(f"{len(items)} items <- {source} -> {args.out}", file=sys.stderr)
    else:
        print(text)


if __name__ == "__main__":
    main()
