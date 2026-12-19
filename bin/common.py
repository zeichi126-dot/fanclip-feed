"""Shared helpers for the fanclip-feed collector. No secrets are ever stored here."""
import fcntl
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_DIR = os.path.join(ROOT, "state")
DATA_DIR = os.path.join(ROOT, "data")
STATE_FILE = os.path.join(STATE_DIR, "state.json")      # small: queries, budget, run, queues
POSTS_FILE = os.path.join(STATE_DIR, "posts.json")      # posts db (one post per line)
CACHE_FILE = os.path.join(STATE_DIR, "cache.json")      # users + mfco.link resolution cache
WORKS_FILE = os.path.join(STATE_DIR, "works.json")      # myfans works db (internal fields incl.)
PLAN_FILE = os.path.join(STATE_DIR, "plan.json")        # last printed plan (call_id -> call)
FEED_FILE = os.path.join(DATA_DIR, "fanclip-feed.json")
LOCK_FILE = os.path.join(STATE_DIR, ".lock")

JST = timezone(timedelta(hours=9))

# ---- tunables -------------------------------------------------------------
DAILY_BUDGET = 200           # max X calls this collector uses per UTC day (1000/day is shared with other sessions)
RUN_INTERVAL_HOURS = 3       # the routine runs every 3 hours
ACCOUNT_RESERVE = 200        # never push the account's "reads left today" below this
MAX_CALLS_PER_ROUND = 20     # stay well under 30 reads/minute
MAX_CALLS_PER_RUN = 60
MIN_CALLS_PER_RUN = 4
MAX_PAGES_PER_QUERY_PER_RUN = 6
INITIAL_LOOKBACK_HOURS = 6   # first ever search of a query (no since_id yet)
FRESH_HOURS = 48             # posts younger than this: recount hourly
FRESH_INTERVAL = 3600
OLD_INTERVAL = 86400
GONE_KEEP_DAYS = 7
MAX_POSTS = 50000
MAX_FEED_BYTES = 19_500_000  # spec: 20MB; keep margin
BATCH = 25                   # get_posts_by_ids returns at most 25 posts per call

QUERIES = {
    "mfco": 'url:"mfco.link" has:videos -is:retweet',
    "myfans": 'url:"myfans.jp/posts" has:videos -is:retweet',
}

POST_FIELDS = ["created_at", "entities", "public_metrics", "attachments", "note_post", "text", "id"]  # author_id is rejected here; it comes via the author_id expansion
EXPANSIONS = ["attachments.media_keys", "author_id", "referenced_posts"]
MEDIA_FIELDS = ["type", "variants", "duration_ms", "width", "height", "preview_image_url", "media_key"]
USER_FIELDS = ["username", "name", "description", "entities", "url", "id"]

_ID = r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9]+)(?![\w\-])"
MYFANS_POST_RE = re.compile(r"https?://(?:www\.)?myfans\.jp/(?:[a-z]{2}/)?posts/" + _ID)
MYFANS_POST_TEXT_RE = re.compile(r"myfans\.jp/(?:[a-z]{2}/)?posts/" + _ID)
WORK_ID_IN_LINK_RE = MYFANS_POST_RE


def now_utc():
    return datetime.now(timezone.utc)


def jst_iso(dt):
    return dt.astimezone(JST).strftime("%Y-%m-%dT%H:%M:%S+09:00")


def parse_iso(s):
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    return datetime.fromisoformat(s)


def x_time_iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_myfans_post(url):
    m = MYFANS_POST_RE.search(url or "")
    if not m:
        return None
    return "https://myfans.jp/posts/" + m.group(1).lower()


def is_mfco(url):
    return bool(re.match(r"https?://(?:www\.)?mfco\.link/", url or "", re.I))


class Lock:
    def __enter__(self):
        os.makedirs(STATE_DIR, exist_ok=True)
        self.f = open(LOCK_FILE, "w")
        fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def _atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def default_state():
    return {
        "version": 1,
        "queries": {k: {"query": q, "since_id": None, "paging": None} for k, q in QUERIES.items()},
        "budget": {"utc_day": None, "used": 0, "reads_left_today": None, "reads_left_minute": None,
                   "observed_at": None, "history": {}},
        "run": None,
        "pending": {},
        "rejected": {},
        "tombstones": {},
        "works_dropped": {},
        "errors": [],
        "stats": {"runs": []},
    }


def load_all():
    st = _read_json(STATE_FILE, None) or default_state()
    for k, q in QUERIES.items():
        st["queries"].setdefault(k, {"query": q, "since_id": None, "paging": None})
        st["queries"][k]["query"] = q
    posts = _read_json(POSTS_FILE, {})
    cache = _read_json(CACHE_FILE, {"users": {}, "mfco": {}})
    cache.setdefault("users", {})
    cache.setdefault("mfco", {})
    return st, posts, cache


def load_works():
    return _read_json(WORKS_FILE, {})


def save_works(works):
    _atomic_write(WORKS_FILE, dump_lines(works))


def dump_lines(obj_dict, sort_key=None):
    """One entry per line: compact, diff/delta friendly."""
    keys = sorted(obj_dict.keys(), key=sort_key) if sort_key else sorted(obj_dict.keys())
    if not keys:
        return "{}\n"
    lines = [json.dumps(k, ensure_ascii=False) + ": " + json.dumps(obj_dict[k], ensure_ascii=False, sort_keys=True,
                                                                  separators=(",", ":")) for k in keys]
    return "{\n" + ",\n".join(lines) + "\n}\n"


def save_all(st, posts, cache):
    os.makedirs(STATE_DIR, exist_ok=True)
    _atomic_write(STATE_FILE, json.dumps(st, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
    _atomic_write(POSTS_FILE, dump_lines(posts))
    users = dump_lines(cache["users"])
    mfco = dump_lines(cache["mfco"])
    _atomic_write(CACHE_FILE, '{"users": ' + users.rstrip("\n") + ',\n"mfco": ' + mfco.rstrip("\n") + "}\n")


def budget_roll(st, now=None):
    now = now or now_utc()
    day = now.strftime("%Y-%m-%d")
    b = st["budget"]
    if b.get("utc_day") != day:
        if b.get("utc_day"):
            b.setdefault("history", {})[b["utc_day"]] = b.get("used", 0)
            # keep 14 days of history
            for d in sorted(b["history"])[:-14]:
                del b["history"][d]
        b["utc_day"] = day
        b["used"] = 0
        b["reads_left_today"] = None
        b["reads_left_minute"] = None
    return b


def budget_remaining_today(st, now=None):
    b = budget_roll(st, now)
    rem = DAILY_BUDGET - b["used"]
    if b.get("reads_left_today") is not None:
        rem = min(rem, b["reads_left_today"] - ACCOUNT_RESERVE)
    return max(0, rem)


READS_RE = re.compile(r"X reads left for this user:\s*(\d+) of (\d+) this minute.*?(\d+) of (\d+) today", re.S)


def read_raw(path):
    """Return (json_obj_or_None, reads_left_minute, reads_left_today, raw_text).
    Follows the 'Full text: <path>' pointer that write_to_file leaves when it truncates."""
    with open(path, encoding="utf-8", errors="replace") as f:
        s = f.read()
    m = re.search(r"Full text: (\S+?\.txt)", s)
    if m and os.path.exists(m.group(1)):
        with open(m.group(1), encoding="utf-8", errors="replace") as f:
            s = f.read()
    rm = READS_RE.search(s)
    rmin = int(rm.group(1)) if rm else None
    rday = int(rm.group(3)) if rm else None
    obj = None
    i = s.find("{")
    while i != -1:
        try:
            obj, _ = json.JSONDecoder().raw_decode(s[i:])
            if isinstance(obj, dict):
                break
            obj = None
        except json.JSONDecodeError:
            pass
        i = s.find("{", i + 1)
    return obj, rmin, rday, s


def log(*a):
    print(*a, file=sys.stderr)
