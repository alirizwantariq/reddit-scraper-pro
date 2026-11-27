#!/usr/bin/env python3
"""
Backoffice for the local Reddit scraper — localhost-only web UI. Stdlib only.

Run:   python3 backoffice/server.py [--port 8788]
Open:  http://127.0.0.1:8788

API:
  GET    /api/health           status + protection counters
  POST   /api/scrape           run the scraper (JSON body: mode, subreddit?, user?,
                               post?, query?, sort?, time?, limit?, comments?, live?)
  GET    /api/sessions         session history (metadata)
  GET    /api/sessions/{id}    full session incl. items
  DELETE /api/sessions/{id}    delete a session

Protections built in (so you can't overuse it or get your IP flagged):
  - binds 127.0.0.1 only — unreachable from the network, no auth needed
  - one run at a time (global lock)
  - COOLDOWN_SECS between runs
  - MAX_RUNS_PER_HOUR / MAX_RUNS_PER_DAY caps (counted from session history)
  - limit capped at MAX_LIMIT (MAX_LIMIT_WITH_COMMENTS when comments are on:
    every post costs an extra request)
  - request pacing forced: scraper always invoked with --sleep 1.0
  - archive-only by default; live Reddit only when explicitly requested
  - hard subprocess timeout (RUN_TIMEOUT_SECS) — killed, never left hanging
"""

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRAPER = os.path.join(ROOT, "local", "scraper.py")
HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
SESSIONS_DIR = os.path.join(ROOT, "sessions")
INDEX = os.path.join(SESSIONS_DIR, "index.jsonl")

# ---- protection knobs -------------------------------------------------------
MAX_LIMIT = 500              # posts per run without comments
MAX_LIMIT_WITH_COMMENTS = 100  # posts per run with comments (1 extra request each)
MAX_RUNS_PER_HOUR = 30
MAX_RUNS_PER_DAY = 150
COOLDOWN_SECS = 10           # min gap between the end of one run and the next
RUN_TIMEOUT_SECS = 600

SUB_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_]{1,20}$")
POST_RE = re.compile(r"^https?://([a-z0-9-]+\.)*reddit\.com/\S+$", re.IGNORECASE)
ID_RE = re.compile(r"^[0-9a-f]{12}$")

_run_lock = threading.Lock()
_state_lock = threading.RLock()  # reentrant: do_DELETE rewrites the index while holding it
_last_run_end = 0.0


# ---- session index ----------------------------------------------------------

def _read_index():
    rows = []
    if os.path.exists(INDEX):
        with _state_lock:
            with open(INDEX, encoding="utf-8") as f:
                for line in f:
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass
    return rows


def _counts():
    now = time.time()
    rows = _read_index()
    return (sum(1 for r in rows if now - r["startedTs"] < 3600),
            sum(1 for r in rows if now - r["startedTs"] < 86400))


# ---- validation -------------------------------------------------------------

def _validate(body):
    """Return (cli_args, meta) or raise ValueError with a user-friendly message."""
    mode = body.get("mode")
    if mode not in ("subreddit", "user", "post", "query"):
        raise ValueError("mode must be subreddit, user, post or query")
    sort = body.get("sort") or "hot"
    if sort not in ("hot", "new", "rising", "top"):
        raise ValueError("invalid sort")
    window = body.get("time") or "month"
    if window not in ("day", "week", "month", "year", "all"):
        raise ValueError("invalid time window")
    try:
        limit = int(body.get("limit", 100))
    except (TypeError, ValueError):
        raise ValueError("limit must be an integer")
    comments = bool(body.get("comments"))
    live = bool(body.get("live"))
    cap = MAX_LIMIT_WITH_COMMENTS if comments else MAX_LIMIT
    if not 1 <= limit <= cap:
        raise ValueError(f"limit must be 1..{cap}" +
                         (" (comments enabled: each post costs an extra request)" if comments else ""))

    args = ["--limit", str(limit), "--sleep", "1.0"]
    if not live:
        args.append("--archive-only")
    if comments:
        args.append("--comments")

    def subreddit_field(optional):
        s = (body.get("subreddit") or "").strip().strip("/").removeprefix("r/")
        if not s:
            if optional:
                return None
            raise ValueError("subreddit name required")
        if not SUB_RE.match(s):
            raise ValueError("invalid subreddit name")
        return s

    if mode == "subreddit":
        args += ["--subreddit", subreddit_field(optional=False)]
        args += ["--sort", sort]
        if sort == "top":
            args += ["--time", window]
    elif mode == "user":
        u = (body.get("user") or "").strip().strip("/").removeprefix("u/")
        if not SUB_RE.match(u):
            raise ValueError("invalid username")
        args += ["--user", u]
    elif mode == "post":
        p = (body.get("post") or "").strip()
        if not POST_RE.match(p):
            raise ValueError("invalid Reddit post URL")
        args += ["--post", p]
    else:  # query
        q = (body.get("query") or "").strip()
        if not 1 <= len(q) <= 200:
            raise ValueError("query must be 1..200 characters")
        args += ["--query", q]
        scope = subreddit_field(optional=True)
        if scope:
            args += ["--subreddit", scope]
        if sort in ("new", "top"):
            args += ["--sort", sort]

    meta = {"mode": mode, "limit": limit, "comments": comments, "live": live,
            "sort": sort, "time": window, "subreddit": body.get("subreddit"),
            "user": body.get("user"), "post": body.get("post"), "query": body.get("query")}
    return args, meta


# ---- scraping ---------------------------------------------------------------

_current_proc = None


def _run_scrape(cli_args, meta, sid):
    global _current_proc
    started = time.time()
    try:
        proc = subprocess.Popen([sys.executable, SCRAPER] + cli_args,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except OSError as e:
        return None, 500, {"error": f"failed to start scraper: {e}"}
    _current_proc = proc
    try:
        while True:
            try:
                out, err = proc.communicate(timeout=0.25)
                break
            except subprocess.TimeoutExpired:
                if time.time() - started > RUN_TIMEOUT_SECS:
                    proc.kill()
                    out, err = proc.communicate()
                    return None, 504, {"error": f"run exceeded {RUN_TIMEOUT_SECS}s and was killed"}
    finally:
        if _current_proc is proc:
            _current_proc = None
    duration = round(time.time() - started, 1)

    if proc.returncode < 0:  # killed by signal (abort uses SIGTERM)
        return None, 409, {"error": "run aborted", "aborted": True}
    if proc.returncode != 0:
        return None, 502, {"error": "scraper failed",
                           "log": (err or "").strip().splitlines()[-5:]}
    try:
        result = json.loads(out)
    except json.JSONDecodeError:
        return None, 502, {"error": "scraper produced invalid output",
                           "log": (err or "").strip().splitlines()[-5:]}

    log = [l for l in (err or "").splitlines() if l.strip()]
    session = {
        "id": sid,
        "startedAt": datetime.now(timezone.utc).isoformat(),
        "startedTs": started,
        "durationSecs": duration,
        "params": meta,
        "source": result.get("source"),
        "totalItems": result.get("totalItems", 0),
        "log": log,
        "items": result.get("items", []),
    }
    with _state_lock:
        os.makedirs(SESSIONS_DIR, exist_ok=True)
        with open(os.path.join(SESSIONS_DIR, f"{sid}.json"), "w", encoding="utf-8") as f:
            json.dump(session, f, ensure_ascii=False)
        with open(INDEX, "a", encoding="utf-8") as f:
            meta_keys = ("id", "startedAt", "startedTs", "durationSecs", "params",
                         "source", "totalItems")
            f.write(json.dumps({k: session[k] for k in meta_keys}, ensure_ascii=False) + "\n")
    return session, 200, None


# ---- HTTP handler -----------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass  # quiet

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _html(self, code, text):
        body = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # GET ---------------------------------------------------------------
    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            with open(HTML, encoding="utf-8") as f:
                return self._html(200, f.read())
        if path == "/api/health":
            hour, day = _counts()
            cooldown = max(0, round(COOLDOWN_SECS - (time.time() - _last_run_end)))
            return self._json(200, {
                "ok": True, "busy": _run_lock.locked(), "cooldownSecs": cooldown,
                "runsLastHour": hour, "maxRunsPerHour": MAX_RUNS_PER_HOUR,
                "runsToday": day, "maxRunsPerDay": MAX_RUNS_PER_DAY,
                "maxLimit": MAX_LIMIT, "maxLimitWithComments": MAX_LIMIT_WITH_COMMENTS})
        if path == "/api/sessions":
            rows = sorted(_read_index(), key=lambda r: r["startedTs"], reverse=True)
            return self._json(200, {"sessions": rows})
        m = re.match(r"^/api/sessions/([0-9a-f]{12})$", path)
        if m:
            sid = m.group(1)
            fp = os.path.join(SESSIONS_DIR, f"{sid}.json")
            if not os.path.exists(fp):
                return self._json(404, {"error": "no such session"})
            with open(fp, encoding="utf-8") as f:
                return self._json(200, json.load(f))
        return self._json(404, {"error": "not found"})

    # POST --------------------------------------------------------------
    def do_POST(self):
        global _last_run_end
        path = urlparse(self.path).path

        if path == "/api/abort":
            p = _current_proc
            if p is not None and p.poll() is None:
                p.terminate()
                return self._json(200, {"ok": True, "aborted": True})
            return self._json(200, {"ok": False, "aborted": False,
                                    "error": "no active run to abort"})

        if path == "/api/export":
            try:
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, json.JSONDecodeError):
                return self._json(400, {"error": "invalid JSON body"})
            sid = body.get("id") or ""
            if not ID_RE.match(sid):
                return self._json(400, {"error": "invalid session id"})
            src = os.path.join(SESSIONS_DIR, f"{sid}.json")
            if not os.path.exists(src):
                return self._json(404, {"error": "no such session"})
            with open(src, encoding="utf-8") as f:
                session = json.load(f)
            data_dir = os.path.join(ROOT, "data")
            os.makedirs(data_dir, exist_ok=True)
            dst = os.path.join(data_dir, f"{sid}.json")
            with open(dst, "w", encoding="utf-8") as f:
                json.dump(session, f, ensure_ascii=False, indent=2)
            return self._json(200, {"ok": True, "path": dst})

        if path != "/api/scrape":
            return self._json(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, json.JSONDecodeError):
            return self._json(400, {"error": "invalid JSON body"})

        try:
            cli_args, meta = _validate(body)
        except ValueError as e:
            return self._json(400, {"error": str(e)})

        if not _run_lock.acquire(blocking=False):
            return self._json(429, {"error": "a run is already in progress"})
        try:
            hour, day = _counts()
            if hour >= MAX_RUNS_PER_HOUR:
                return self._json(429, {"error": f"hourly protection cap reached "
                                                  f"({hour}/{MAX_RUNS_PER_HOUR}) — take a break"})
            if day >= MAX_RUNS_PER_DAY:
                return self._json(429, {"error": f"daily protection cap reached "
                                                  f"({day}/{MAX_RUNS_PER_DAY})"})
            wait = round(COOLDOWN_SECS - (time.time() - _last_run_end))
            if wait > 0:
                return self._json(429, {"error": f"cooldown between runs: {wait}s",
                                        "retryInSecs": wait})
            session, code, err = _run_scrape(cli_args, meta, uuid.uuid4().hex[:12])
            _last_run_end = time.time()
            if err:
                return self._json(code, err)
            return self._json(200, session)
        finally:
            _run_lock.release()

    # DELETE ------------------------------------------------------------
    def do_DELETE(self):
        m = re.match(r"^/api/sessions/([0-9a-f]{12})$", urlparse(self.path).path)
        if not m:
            return self._json(404, {"error": "not found"})
        sid = m.group(1)
        fp = os.path.join(SESSIONS_DIR, f"{sid}.json")
        with _state_lock:
            if os.path.exists(fp):
                os.remove(fp)
            if os.path.exists(INDEX):
                rows = [r for r in _read_index() if r.get("id") != sid]
                with open(INDEX, "w", encoding="utf-8") as f:
                    for r in rows:
                        f.write(json.dumps(r, ensure_ascii=False) + "\n")
        return self._json(200, {"ok": True})


def main():
    ap = argparse.ArgumentParser(description="Reddit scraper backoffice (localhost only)")
    ap.add_argument("--port", type=int, default=8788)
    args = ap.parse_args()
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"backoffice: http://127.0.0.1:{args.port}  (Ctrl+C to stop)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
