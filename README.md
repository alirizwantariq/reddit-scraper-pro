# Reddit Scraper Pro (fully local)

A local Reddit scraper for OpenCode: CLI + web backoffice. **No Apify, no
Reddit API key, no AI, no dependencies.** Everything runs on your Mac — the
server binds to 127.0.0.1, results stay on your disk.

---

## Overview

This project replaces the Apify `coding-doctor-omar/Reddit-Scraper-Pro` actor
with code you own end-to-end. It was built in three layers:

| Component | What it is |
|---|---|
| `local/scraper.py` | One-file CLI scraper — pure Python stdlib (3.9+), no installs |
| `backoffice/` | Local web app: `server.py` (stdlib HTTP) + `index.html` (vanilla JS) |
| `sessions/` + `data/` | Run history and permanent exports, both on your disk |

Design rules it follows:

- **Zero AI** — deterministic code only; no LLM, no model calls anywhere
- **Zero dependencies** — `python3 server.py` and you're running
- **Polite by design** — 1 req/s pacing, rate caps, archive-first; it can't
  get your IP flagged by accident
- The only outbound calls are read-only data fetches (see below); nothing of
  yours is uploaded, no telemetry, no accounts

## Working

### The Nov 2026 reality

Reddit serves **403 to anonymous JSON requests** from residential IPs —
`www.reddit.com`, `old.reddit.com` and `api.reddit.com` all block. So live
endpoints are attempted first (off by default in the backoffice) but usually
fail. The workhorse is the free, no-auth **Arctic Shift archive**, with
**PullPush** as a site-wide search fallback — the same failover approach the
scraping community has used since Pushshift died.

```
run ──▶ live Reddit JSON (optional, usually 403)
        └─▶ Arctic Shift archive     ← primary source
              posts/search, posts/ids, comments/search
        └─▶ PullPush                 ← site-wide keyword search fallback
```

### Data flow

- **CLI:** `scraper.py --subreddit X` → fetch + normalize → JSON to stdout
  or `--out data/file.json`
- **Backoffice:** browser → `POST /api/scrape` → server runs the scraper as a
  subprocess → result saved as `sessions/<id>.json` + index line → UI renders
  it in JSON / Table / Reddit views

Output items use the **same field names as the Apify actor's dataset**
(`submissionId`, `title`, `bodyText`, `score`, `numComments`, `subreddit`,
`author`, `submittedAt`, `submissionUrl`, …) for drop-in parity.

### Caveats

- "hot" needs live access; from the archive it approximates "new". "top" =
  date window sorted by score client-side.
- Site-wide keyword search only works when live Reddit or PullPush answer;
  otherwise scope the query with `--subreddit` (reliable via Arctic Shift).
- Archive data can lag live Reddit slightly; deleted/removed posts may appear.
- Don't run multiple instances in parallel — Arctic Shift throttles bursts.
- No proxy rotation: fine for hundreds of posts, not bulk crawling at scale.

## Features

**Scraper modes** (CLI and backoffice share all of them):

- **Subreddit posts** — `--subreddit webscraping`, sorts: hot / new / top
  with day→all time windows
- **Keyword search** — `--query "..."`, scoped with `--subreddit` (site-wide
  only when live/PullPush answer)
- **User posts** — `--user someuser`
- **Specific post + full comment thread** — `--post <url> --comments`
- **Comments on list modes** — top comments per post (1 extra request each)
- **`--archive-only`** — skip live Reddit entirely (default in the backoffice)
- **Protection** — forced 1 req/s pacing, retry with backoff, polite UA

CLI examples:

```sh
python3 local/scraper.py --subreddit webscraping --limit 50 --out data/out.json
python3 local/scraper.py --subreddit LocalLLaMA --sort top --time month --limit 100
python3 local/scraper.py --query "ollama" --subreddit LocalLLaMA --limit 50
python3 local/scraper.py --post 'https://www.reddit.com/r/.../comments/<id>/' --comments
```

## Backoffice

```sh
python3 backoffice/server.py           # → http://127.0.0.1:8788
```

Stdlib-only server + single-file UI. API: `/api/health`, `/api/scrape`,
`/api/abort`, `/api/export`, `/api/sessions[/{id}]` (GET/DELETE).

### The UI

- **Left panel — controls:** mode picker (subreddit / keyword search / user /
  specific post), sort + time window, limit, comments & live toggles
  (iOS-style switches). Locks while a run is in progress.
- **Run banner:** animated, pops across the top while scraping — target, live
  elapsed timer, and a **stop button** that aborts mid-run — then flips to a
  green ✓ / red ✗ state.
- **Summary bar:** post/comment counts, total & average score, top subreddit,
  date range of the current result.
- **Three result views** (the search box filters whichever is active):
  - **JSON** (default) — pretty, syntax-highlighted, searchable with match
    count and only-matching-lines filter
  - **Table** — sortable (score / date / subreddit / author / 💬 headers),
    posts and comments in separate sections, titles link to Reddit
  - **Reddit** — Reddit-lookalike feed: ▲ vote rail (Reddit orange),
    thumbnail, `r/sub · u/author · 3h ago` meta, flair pills, nested
    collapsible comment threads with the classic gray lines, its own sort
    (natural / top / newest)
- **Export:** ⬇ JSON, ⬇ CSV (posts), and 💾 **save to `data/`** — a
  server-side copy that survives session deletes.
- **Sessions tab:** every run saved to `sessions/` with params, source,
  duration and log — view again, re-apply settings to the form, or delete
  (hard-deletes the file, guarded by a confirmation modal + toast).
- **Keyboard shortcuts:** ⌘/Ctrl+Enter runs · `/` focuses search · Enter in
  any form field runs.

### Built-in protection (can't overuse it)

| Guard | Value |
|---|---|
| Network reach | 127.0.0.1 only — unreachable from LAN/internet |
| Concurrency | one run at a time |
| Cooldown | 10s between runs |
| Caps | 30 runs/hour, 150 runs/day (survive restarts — counted from `sessions/index.jsonl`) |
| Limit | max 500 posts (100 with comments on) |
| Pacing | forced 1 req/s inside the scraper |
| Live Reddit | off by default — no 403 spam against reddit.com |
| Run timeout | killed at 600s (or aborted from the banner) |

## Layout

```
reddit-scraper-pro/
├── README.md              ← this file
├── local/scraper.py       ← CLI scraper (stdlib only)
├── backoffice/            ← server.py + index.html (web UI)
├── sessions/              ← backoffice run history (<id>.json + index.jsonl)
└── data/                  ← exports & CLI outputs (permanent)
```

## Appendix: Apify MCP (removed 2026-11-26)

Originally this project used Apify's MCP server running the
`coding-doctor-omar/Reddit-Scraper-Pro` actor. It was removed to make the
project fully local — the local scraper covers the same data. To re-enable:

```sh
opencode mcp add apify --global --url 'https://mcp.apify.com/?tools=actors%2Cdocs%2Ccoding-doctor-omar%2FReddit-Scraper-Pro'
```

plus add this to the server entry in `~/.config/opencode/opencode.jsonc`
(the `auth_server_metadata_url` is required — Apify's 401 omits the RFC 9728
`resource_metadata` link, so without it OpenCode can't discover the OAuth
flow and `/mcps` just shows retry → unauthenticated):

```jsonc
"oauth": {
  "auth_server_metadata_url": "https://console-backend.apify.com/.well-known/oauth-authorization-server",
  "scope": "openid profile email full_api_access"
}
```

Then `/mcps` → apify → sign in.

Links: [Apify MCP docs](https://docs.apify.com/platform/integrations/mcp) ·
[actor](https://apify.com/coding-doctor-omar/reddit-scraper-pro) ·
[tokens](https://console.apify.com/settings/integrations)

Created: 2026-11-26 · Apify removed: 2026-11-26
