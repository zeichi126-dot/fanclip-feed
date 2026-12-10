#!/usr/bin/env python3
"""Merge raw X results into the posts db, rebuild the feed, then print the next round's plan.
Usage:
  bin/ingest.py C1=/path/to/raw1.txt C2=/path/to/raw2.txt ...   (call ids from the plan)
  bin/ingest.py --rebuild          # no X data: just retention + rewrite feed (fresh generated_at)
Options: --reads-left=MIN/TODAY  (record the "X reads left" numbers if they were not inside a result file)
         --no-plan  (don't print a follow-up plan)
         --publish-if-done  (run bin/publish.sh when the follow-up plan has no calls)
"""
import json
import os
import re
import sys
from datetime import datetime, timezone

from common import (MYFANS_POST_TEXT_RE, PLAN_FILE, Lock, budget_roll, canonical_myfans_post, is_mfco, jst_iso,
                    load_all, load_works, log, save_works, now_utc, parse_iso, read_raw, save_all)
import works as W
from feed import build_feed
from resolve import resolve_many

MFCO_TTL = 30 * 86400


def err(st, msg):
    log("WARN:", msg)
    st["errors"] = (st.get("errors") or [])[-29:] + [{"at": jst_iso(now_utc()), "msg": msg[:500]}]


def includes_maps(obj):
    inc = obj.get("includes") or {}
    media = {m.get("media_key"): m for m in inc.get("media") or []}
    users = {u.get("id"): u for u in inc.get("users") or []}
    return media, users


def first_video(post, media):
    for k in (post.get("attachments") or {}).get("media_keys") or []:
        m = media.get(k)
        if m and m.get("type") == "video":
            mp4 = [v for v in m.get("variants") or [] if v.get("content_type") == "video/mp4"
                   and (v.get("url") or "").startswith("https://video.twimg.com/")]
            if mp4:
                return m, max(mp4, key=lambda v: v.get("bit_rate") or 0)
    return None, None


def remember_users(cache, users, now):
    for uid, u in users.items():
        if not uid:
            continue
        cache["users"][uid] = {"id": uid, "username": u.get("username"), "name": u.get("name"),
                               "description": u.get("description") or "", "entities": u.get("entities") or {},
                               "url": u.get("url") or "", "seen_ts": int(now.timestamp())}


def is_retweet(post):
    refs = post.get("referenced_tweets") or post.get("referenced_posts") or []
    return any((r.get("type") in ("retweeted", "reposted")) for r in refs) or (post.get("text") or "").startswith("RT @")


def post_urls(post):
    note = post.get("note_tweet") or post.get("note_post") or {}
    if note.get("text"):
        ents = note.get("entities") or {}
        text = note["text"]
        urls = ents.get("urls") or (post.get("entities") or {}).get("urls") or []
        tags = ents.get("hashtags") or (post.get("entities") or {}).get("hashtags") or []
    else:
        ents = post.get("entities") or {}
        text = post.get("text") or ""
        urls = ents.get("urls") or []
        tags = ents.get("hashtags") or []
    return text, urls, tags


def mfco_needed(objs, cache, now):
    need = []
    for obj in objs:
        for p in obj.get("data") or []:
            _, urls, _ = post_urls(p)
            for u in urls:
                e = u.get("expanded_url") or ""
                if is_mfco(e):
                    c = cache["mfco"].get(e)
                    if not c or (not c.get("ok") and now.timestamp() - c.get("at", 0) > 3600):
                        need.append(e)
        for u in (obj.get("includes") or {}).get("users") or []:
            ents = u.get("entities") or {}
            for part in ("url", "description"):
                for x in (ents.get(part) or {}).get("urls", []):
                    e = x.get("expanded_url") or ""
                    if is_mfco(e) and e not in cache["mfco"]:
                        need.append(e)
    return need


def build_record(post, media, users, cache, counted_at, now):
    """Return (record or None, reason)."""
    if is_retweet(post):
        return None, "repost"
    m, best = first_video(post, media)
    if not m:
        return None, "no video"
    author = users.get(post.get("author_id")) or cache["users"].get(post.get("author_id")) or {}
    handle = author.get("username") or ""
    text, urls, tags = post_urls(post)
    links, canon = [], []
    for u in urls:
        e = u.get("expanded_url") or u.get("url") or ""
        short = u.get("url")
        if short and short in text:
            text = text.replace(short, e)
        if u.get("media_key") or re.match(r"https?://(?:x|twitter)\.com/[^/]+/status/\d+/(?:photo|video)/\d", e):
            # the attached-media link; if it points at another account's post the video is borrowed
            mm = re.match(r"https?://(?:x|twitter)\.com/([^/]+)/status/(\d+)/(?:photo|video)/", e)
            if (u.get("media_key") == m.get("media_key") and mm and handle
                    and mm.group(1).lower() != handle.lower() and mm.group(2) != post["id"]):
                return None, "video from another account"
            continue
        c = canonical_myfans_post(e)
        if not c and is_mfco(e):
            c = (cache["mfco"].get(e) or {}).get("to")
        if c and c not in canon:
            canon.append(c)
        if e not in links:
            links.append(e)
    for mt in MYFANS_POST_TEXT_RE.finditer(text):
        c = "https://myfans.jp/posts/" + mt.group(1).lower()
        if c not in canon:
            canon.append(c)
    if not canon:
        pending_mfco = [u.get("expanded_url") for u in urls if is_mfco(u.get("expanded_url") or "")
                        and not (cache["mfco"].get(u.get("expanded_url")) or {}).get("ok")]
        return None, ("mfco unresolved" if pending_mfco else "no myfans post link")
    links = canon + [l for l in links if l not in canon]
    pm = post.get("public_metrics") or {}
    created = parse_iso(post["created_at"])
    rec = {
        "id": str(post["id"]), "handle": handle, "user_id": str(post.get("author_id") or ""),
        "posted_at": jst_iso(created), "text": text, "links": links,
        "hashtags": [t.get("tag") for t in tags if t.get("tag")],
        "likes": int(pm.get("like_count") or 0),
        "views": int(pm["impression_count"]) if pm.get("impression_count") is not None else None,
        "counted_at": jst_iso(counted_at),
        "video_url": best["url"], "thumb_url": m.get("preview_image_url") or "",
        "width": int(m.get("width") or 0), "height": int(m.get("height") or 0),
        "seconds": int(round((m.get("duration_ms") or 0) / 1000)),
        "is_repost": False, "gone": False,
        "_counted_ts": int(counted_at.timestamp()),
    }
    if not rec["thumb_url"].startswith("https://pbs.twimg.com/"):
        return None, "no pbs thumbnail"
    return rec, "ok"


def update_metrics(p, post, counted_at):
    pm = post.get("public_metrics") or {}
    if "like_count" in pm:
        p["likes"] = int(pm["like_count"])
        p["views"] = int(pm["impression_count"]) if pm.get("impression_count") is not None else p.get("views")
        p["counted_at"] = jst_iso(counted_at)
        p["_counted_ts"] = int(counted_at.timestamp())


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    with Lock():
        st, posts, cache = load_all()
        works = load_works()
        now = now_utc()
        b = budget_roll(st, now)
        run = st.get("run") or {}
        try:
            plan = json.load(open(PLAN_FILE, encoding="utf-8"))
        except FileNotFoundError:
            plan = {"calls": {}}
        if args and plan.get("run_id") != run.get("id"):
            err(st, "plan file belongs to another run; ingesting anyway")

        for a in sys.argv[1:]:   # optional: --reads-left=<minute>/<today> when the reads-left note isn't in a file
            m = re.match(r"--reads-left=(\d+)/(\d+)$", a)
            if m:
                b["reads_left_minute"], b["reads_left_today"] = int(m.group(1)), int(m.group(2))
                b["observed_at"] = jst_iso(now)
        loaded = []
        for a in args:
            if "=" not in a:
                sys.exit("argument must be CALL_ID=FILE, got %r" % a)
            cid, path = a.split("=", 1)
            spec = plan["calls"].get(cid)
            if not spec:
                err(st, "unknown call id %s (not in current plan) - skipped" % cid)
                continue
            if not os.path.exists(path):
                err(st, "missing file for %s: %s" % (cid, path))
                continue
            obj, rmin, rday, raw = read_raw(path)
            mtime = datetime.fromtimestamp(os.path.getmtime(path), timezone.utc)
            b["used"] += 1
            run["used"] = run.get("used", 0) + 1
            if rday is not None:
                b["reads_left_today"] = rday
                b["reads_left_minute"] = rmin
                b["observed_at"] = jst_iso(now)
            if obj is None or ("data" not in obj and "meta" not in obj and not obj.get("errors")):
                err(st, "%s (%s) returned no usable JSON: %s" % (cid, spec["kind"], raw[:300].replace("\n", " ")))
                continue
            loaded.append((cid, spec, obj, min(mtime, now)))

        # resolve any mfco.link URLs seen (posts + profiles), cached in state
        need = []
        for _, _, obj, _ in loaded:
            need += mfco_needed([obj], cache, now)
        for url, res in resolve_many(need).items():
            res["at"] = int(now.timestamp())
            cache["mfco"][url] = res

        new_posts = gone_n = 0
        for cid, spec, obj, t in loaded:
            media, users = includes_maps(obj)
            remember_users(cache, users, now)
            if spec["kind"] == "search":
                q = st["queries"][spec["query_key"]]
                for p in obj.get("data") or []:
                    pid = str(p["id"])
                    if pid in posts:
                        update_metrics(posts[pid], p, t)
                        posts[pid]["gone"] = False
                    elif pid not in st["rejected"] and pid not in st["tombstones"] and not is_retweet(p):
                        if first_video(p, media)[0]:
                            st["pending"].setdefault(pid, {"first_seen": int(now.timestamp()), "tries": 0})
                meta = obj.get("meta") or {}
                pg = q.get("paging")
                if spec.get("page") == "first":
                    run.setdefault("fresh_searched", []).append(spec["query_key"])
                run.setdefault("pages", {})[spec["query_key"]] = run.get("pages", {}).get(spec["query_key"], 0) + 1
                if "meta" not in obj:  # error response: retry next round/run
                    err(st, "search %s failed: %s" % (spec["query_key"], json.dumps(obj, ensure_ascii=False)[:300]))
                    continue
                newest = (pg or {}).get("newest_id") if spec.get("page") == "next" else meta.get("newest_id")
                if meta.get("next_token"):
                    keep = {"next_token": meta["next_token"], "newest_id": newest or meta.get("newest_id"),
                            "since_id": spec.get("since_id"), "start_time": spec.get("start_time")}
                    q["paging"] = keep
                else:
                    q["paging"] = None
                    cand = [x for x in (newest, q.get("since_id")) if x]
                    if cand:
                        q["since_id"] = max(cand, key=int)
            else:  # hydrate / recount via get_posts_by_ids
                found = set()
                for p in obj.get("data") or []:
                    pid = str(p["id"])
                    found.add(pid)
                    if pid in posts:
                        rec, why = build_record(p, media, users, cache, t, now)
                        if rec:
                            posts[pid] = rec
                        elif why in ("no myfans post link", "repost", "video from another account"):
                            del posts[pid]          # edited / no longer qualifies (or earlier parse was wrong)
                            st["rejected"][pid] = int(now.timestamp())
                            continue
                        else:
                            update_metrics(posts[pid], p, t)
                        posts[pid]["gone"] = False
                        posts[pid].pop("_gone_ts", None)
                        st["pending"].pop(pid, None)
                        continue
                    rec, why = build_record(p, media, users, cache, t, now)
                    if rec:
                        posts[pid] = rec
                        new_posts += 1
                        st["pending"].pop(pid, None)
                    elif why == "mfco unresolved":
                        pe = st["pending"].setdefault(pid, {"first_seen": int(now.timestamp()), "tries": 0})
                        pe["tries"] += 1
                        if pe["tries"] >= 3:
                            st["pending"].pop(pid, None)
                            st["rejected"][pid] = int(now.timestamp())
                    else:
                        st["pending"].pop(pid, None)
                        st["rejected"][pid] = int(now.timestamp())
                for e in obj.get("errors") or []:
                    rid = str(e.get("resource_id") or e.get("value") or "")
                    if e.get("resource_type") == "post" and rid and rid not in found:
                        if rid in posts and not posts[rid].get("gone"):
                            posts[rid]["gone"] = True
                            posts[rid]["_gone_ts"] = int(t.timestamp())
                            gone_n += 1
                        st["pending"].pop(rid, None)
                        if rid not in posts:
                            st["rejected"][rid] = int(now.timestamp())
                if spec["kind"] == "recount":
                    run.setdefault("recounted", []).extend(spec.get("ids") or [])
                if "data" not in obj and not obj.get("errors"):
                    err(st, "%s failed: %s" % (cid, json.dumps(obj, ensure_ascii=False)[:300]))
        if loaded:
            run["round"] = run.get("round", 0) + 1
            run["new_posts"] = run.get("new_posts", 0) + new_posts
            run["gone"] = run.get("gone", 0) + gone_n
        st["run"] = run or None

        # housekeeping
        ts = now.timestamp()
        for d, ttl in ((st["rejected"], 7 * 86400),):
            for k in [k for k, v in d.items() if ts - v > ttl]:
                del d[k]
        for k in [k for k, v in st["pending"].items() if ts - v["first_seen"] > 3 * 86400]:
            del st["pending"][k]
        for k in [k for k, v in cache["mfco"].items() if ts - v.get("at", ts) > MFCO_TTL]:
            del cache["mfco"][k]
        live_uids = {p["user_id"] for p in posts.values()}
        for k in [k for k, v in cache["users"].items() if k not in live_uids and ts - v.get("seen_ts", ts) > 7 * 86400]:
            del cache["users"][k]

        # MyFans works: plain HTTP (no X calls). New works are read now; every work is re-read about once a day.
        bad = W.sanitize_posts(st, posts)
        wstats = W.refresh(st, posts, works, now)
        n_posts, n_people, size = build_feed(st, posts, cache, now, works)
        log("works: %d in feed; read %d new + %d re-read (%d failed) in %.1fs; %d bogus-link posts dropped" % (
            len(works), wstats["new"], wstats["reread"], wstats["failed"], wstats["seconds"], bad))
        log("ingested %d file(s): +%d new posts, %d newly gone; feed %d posts / %d people / %.1f KB; "
            "X calls used today %d (reads left today %s)" % (len(loaded), new_posts, gone_n, n_posts, n_people,
                                                             size / 1024, b["used"], b.get("reads_left_today")))
        calls = None
        if "--no-plan" not in sys.argv and "--rebuild" not in sys.argv:
            from plan import print_plan
            calls = print_plan(st, posts, now)
        save_all(st, posts, cache)
        save_works(works)
    if calls is not None:
        from plan import publish_if_done
        publish_if_done(calls)


if __name__ == "__main__":
    main()
