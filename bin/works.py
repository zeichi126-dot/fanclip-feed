"""MyFans works ("作品"): read the public myfans.jp/posts/<id> page (no login, no cookies) and keep one entry per
distinct work id that appears in any post's links. Plain HTTP only; no X calls.

How a page exposes the data (server-rendered, no JS needed):
  * HTTP 200 + <script id="__NEXT_DATA__"> JSON with props.pageProps.{metadata, initialData}
  * <script type="application/ld+json"> VideoObject: name, description, uploadDate (+09:00)
  * 404 (page "/404") for ids that don't exist; public_visibility == "hidden" (no initialData) for not-viewable ones.
"""
import html
import json
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from common import JST, MYFANS_POST_RE, jst_iso, log, parse_iso

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0.0.0 Safari/537.36")
URL = "https://myfans.jp/posts/"
WORKERS = 3
MIN_GAP = 0.25            # seconds between request starts (global): <= 4 requests/second
TIMEOUT = 20
REREAD_AFTER = 23 * 3600  # re-read each work about once a day (hourly runs => at most ~1 day old)
MAX_REREADS_PER_RUN = 300 # new works are always read; daily re-reads are capped per run (oldest first)
TIME_BUDGET = 240         # seconds of fetching per ingest call; leftovers wait for the next call
GONE_KEEP_DAYS = 7
NEXT_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
LD_RE = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
META_DESC_RE = re.compile(r'<meta name="description" content="([^"]*)"')
OG_TITLE_RE = re.compile(r'<meta property="og:title" content="([^"]*)"')

_gate = threading.Lock()
_next_start = [0.0]


def _throttle():
    with _gate:
        now = time.monotonic()
        wait = _next_start[0] - now
        _next_start[0] = max(now, _next_start[0]) + MIN_GAP
    if wait > 0:
        time.sleep(wait)


def work_ids_from_posts(posts):
    ids = {}
    for p in posts.values():
        for l in p.get("links") or []:
            for m in MYFANS_POST_RE.finditer(l):
                ids.setdefault(m.group(1), set()).add(p["id"])
    return ids


def sanitize_posts(st, posts):
    """Remove bogus myfans links (truncated ids like '05980e04…'); drop posts left with no valid work link."""
    dropped = 0
    for pid in list(posts):
        p = posts[pid]
        p["links"] = [l for l in p.get("links") or [] if "myfans.jp" not in l or "/posts/" not in l or MYFANS_POST_RE.search(l)]
        if not any(MYFANS_POST_RE.search(l) for l in p["links"]):
            del posts[pid]
            st["rejected"][pid] = int(time.time())
            dropped += 1
    return dropped


def _iso_jst(s):
    if not s:
        return None
    try:
        dt = parse_iso(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return jst_iso(dt)
    except Exception:
        return None


CREATOR_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,40}$")
RESERVED_USERNAMES = {"posts", "s", "search", "login", "signup", "ja", "en", "th", "ko"}


def creator_from_page(post, meta):
    """The work's myfans creator, from the same __NEXT_DATA__ blob as the other work fields (no extra request).
    Primary: initialData.post.user {id, username, name, about, avatar_url}. Fallback: metadata.breadcrumb
    (creator_username + creator_name only). Returns None when the creator can't be determined (caller omits it)."""
    u = post.get("user") or {}
    bc = meta.get("breadcrumb") or {}
    uname = u.get("username") or bc.get("creator_username") or ""
    if not (isinstance(uname, str) and CREATOR_USERNAME_RE.match(uname) and uname.lower() not in RESERVED_USERNAMES):
        return None
    c = {"username": uname,
         "name": (u.get("name") if u.get("username") else None) or bc.get("creator_name") or "",
         "about": u.get("about") or "",
         "avatar_url": u.get("avatar_url") or ""}
    if u.get("id"):
        c["id"] = str(u["id"])
    return c


def parse_page(body):
    """Return a dict of fields from a 200 page body, or {"found": False, ...} when the page isn't viewable."""
    m = NEXT_RE.search(body)
    if not m:
        return None  # not the page we know: treat as a read failure, not as "gone"
    pp = json.loads(m.group(1)).get("props", {}).get("pageProps", {})
    meta = pp.get("metadata") or {}
    init = pp.get("initialData") or {}
    post = init.get("post") or {}
    ld_video = {}
    for raw in LD_RE.findall(body):
        try:
            d = json.loads(raw)
        except ValueError:
            continue
        for o in d if isinstance(d, list) else [d]:
            if isinstance(o, dict) and o.get("@type") == "VideoObject":
                ld_video = o
    title = ld_video.get("name") or meta.get("og_title") or html.unescape((OG_TITLE_RE.search(body) or [None, ""])[1])
    mdesc = META_DESC_RE.search(body)
    desc = ld_video.get("description") or meta.get("og_description") or (html.unescape(mdesc.group(1)) if mdesc else "")
    released = _iso_jst(ld_video.get("uploadDate")) or _iso_jst(post.get("published_at") or meta.get("published_at"))
    tags = [t["name"].lstrip("#") for t in init.get("tags") or [] if t.get("name")]
    dur = (post.get("main_video_info") or {}).get("duration_ms") or (post.get("metadata") or {}).get("video", {}).get("duration") \
        or (meta.get("video") or {}).get("duration") or 0
    visible = bool(post.get("id")) and meta.get("public_visibility") not in ("hidden", "private") and not post.get("deleted_at")
    return {"found": visible, "title": title or "", "description": desc or "", "released": released,
            "tags": tags, "minutes": int(round(dur / 60000.0)) if dur else 0,
            "creator": creator_from_page(post, meta)}


def fetch_work(wid):
    """Return (record_fields or None, status). None => transient failure (keep old data, retry later)."""
    _throttle()
    req = urllib.request.Request(URL + wid, headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml",
                                                    "Accept-Language": "ja,en;q=0.8"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            body = r.read().decode("utf-8", "replace")
        out = parse_page(body)
        return (out, "ok") if out else (None, "unparsable")
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return {"found": False, "title": "", "description": "", "released": None, "tags": [], "minutes": 0,
                    "creator": None}, str(e.code)
        return None, "http %d" % e.code
    except Exception as e:
        return None, "%s" % type(e).__name__


def refresh(st, posts, works, now, force_all=False):
    """Read new works + works due for the daily re-read. Mutates `works`. Returns a small stats dict."""
    ts = now.timestamp()
    ref = work_ids_from_posts(posts)
    tomb = st.setdefault("works_dropped", {})
    for wid in list(tomb):                        # a dropped gone-work stays remembered while any post still links it
        if wid not in ref:
            del tomb[wid]
    new = [w for w in sorted(ref) if w not in works and w not in tomb]
    due = sorted((w for w, v in works.items() if w in ref and (force_all or "_creator" not in v
                                                              or ts - v.get("_checked_ts", 0) >= REREAD_AFTER)),
                 key=lambda w: works[w].get("_checked_ts", 0))[:MAX_REREADS_PER_RUN]
    todo = new + due
    stats = {"new": 0, "reread": 0, "failed": 0, "requests": 0, "seconds": 0.0, "blocked": False}
    t0 = time.monotonic()
    if todo:
        stop = threading.Event()
        tally = {"ok": 0, "fail": 0}

        def job(wid):
            if stop.is_set() or time.monotonic() - t0 > TIME_BUDGET:
                return wid, None, "skipped"
            res, status = fetch_work(wid)
            tally["fail" if res is None else "ok"] += 1
            if res is None and (status in ("http 403", "http 429") or (tally["fail"] >= 8 and not tally["ok"])):
                stop.set()   # blocked or site down: stop hammering, retry next run
            return wid, res, status

        with ThreadPoolExecutor(WORKERS) as ex:
            results = list(ex.map(job, todo))
        nnew = set(new)
        for wid, res, status in results:
            if status == "skipped":
                continue
            stats["requests"] += 1
            if res is None:
                stats["failed"] += 1
                log("works: %s read failed (%s); will retry" % (wid, status))
                if status in ("http 403", "http 429"):
                    stats["blocked"] = True
                continue
            old = works.get(wid) or {}
            rec = {"post_id": wid, "found": res["found"], "title": res["title"], "description": res["description"],
                   "released": res["released"], "checked_at": jst_iso(now), "tags": res["tags"],
                   "minutes": res["minutes"], "_checked_ts": int(ts), "_creator": res.get("creator")}
            if not res["found"]:
                # not viewable / 404: remember when it first went missing; keep old good info if we had any
                for k in ("title", "description", "released", "tags", "minutes", "_creator"):
                    if not rec[k] and old.get(k):
                        rec[k] = old[k]
                rec["_false_since"] = old.get("_false_since") or int(ts)
            stats["new" if wid in nnew else "reread"] += 1
            works[wid] = rec
    stats["seconds"] = round(time.monotonic() - t0, 1)
    # retention: found:false for more than 7 days -> drop (remembered so it isn't re-added while posts still link it)
    for wid in list(works):
        v = works[wid]
        if not v.get("found") and ts - v.get("_false_since", ts) > GONE_KEEP_DAYS * 86400:
            tomb[wid] = int(ts)
            del works[wid]
    return stats


def prune_unreferenced(works, feed_post_ids_links):
    """Drop works that no post in the final feed references (called after the feed's posts are final)."""
    for wid in [w for w in works if w not in feed_post_ids_links]:
        del works[wid]


def public_work(v):
    out = {"post_id": v["post_id"], "found": bool(v["found"]), "title": v.get("title") or "",
            "description": v.get("description") or "", "released": v.get("released"), "checked_at": v["checked_at"],
            "tags": list(v.get("tags") or []), "minutes": int(v.get("minutes") or 0)}
    if v.get("_creator"):
        out["creator"] = dict(v["_creator"])
    return out
