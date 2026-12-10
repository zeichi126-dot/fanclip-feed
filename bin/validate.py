#!/usr/bin/env python3
"""Validate data/fanclip-feed.json against the fanclip spec. Exit 1 on any problem."""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import FEED_FILE  # noqa: E402

TS = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+09:00$")
NUM = re.compile(r"^\d+$")
MF = re.compile(r"myfans\.jp/(?:[a-z]{2}/)?posts/[0-9a-fA-F-]+")
WID = re.compile(r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9]+)$")
WID_IN_LINK = re.compile(r"myfans\.jp/(?:[a-z]{2}/)?posts/([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9]+)(?![\w\-])")
CUSER = re.compile(r"^[A-Za-z0-9_.\-]{1,40}$")
SECRET = re.compile(r"(gh[pousr]_[A-Za-z0-9]{20,}|AAAAAAAAAAAAAAAAAAAA|auth_token|ct0=|Bearer\s+[A-Za-z0-9])")


def main(path=FEED_FILE):
    raw = open(path, "rb").read()
    errs = []
    if len(raw) > 20 * 1024 * 1024:
        errs.append("file larger than 20MB")
    if SECRET.search(raw.decode("utf-8")):
        errs.append("something that looks like a secret is in the feed")
    d = json.loads(raw.decode("utf-8"))
    if set(d) != {"generated_at", "works", "people", "posts"}:
        errs.append("top-level keys: %s" % sorted(d))
    if not TS.match(d.get("generated_at", "")):
        errs.append("generated_at format")
    posts, people = d["posts"], d["people"]
    if len(posts) > 50000:
        errs.append("more than 50,000 posts")
    ids = set()
    for p in posts:
        e = []
        if not (isinstance(p.get("id"), str) and NUM.match(p["id"])): e.append("id")
        if p["id"] in ids: e.append("duplicate id")
        ids.add(p["id"])
        if not (isinstance(p.get("user_id"), str) and NUM.match(p["user_id"])): e.append("user_id")
        if not p.get("handle") or p["handle"].startswith("@"): e.append("handle")
        if not str(p.get("video_url", "")).startswith("https://video.twimg.com/") or ".mp4" not in p["video_url"]: e.append("video_url")
        if not str(p.get("thumb_url", "")).startswith("https://pbs.twimg.com/"): e.append("thumb_url")
        for k in ("width", "height", "seconds", "likes"):
            if not isinstance(p.get(k), int) or isinstance(p.get(k), bool) or p[k] < 0: e.append(k)
        if p.get("views") is not None and not isinstance(p["views"], int): e.append("views")
        for k in ("posted_at", "counted_at"):
            if not TS.match(str(p.get(k))): e.append(k)
        if not isinstance(p.get("text"), str) or "https://t.co/" in p["text"]: e.append("text (t.co left)")
        if not isinstance(p.get("links"), list) or not any(MF.search(l) for l in p["links"]): e.append("links lack myfans post")
        if not isinstance(p.get("hashtags"), list) or any(h.startswith("#") for h in p["hashtags"]): e.append("hashtags")
        if not isinstance(p.get("gone"), bool) or not isinstance(p.get("is_repost"), bool): e.append("gone/is_repost")
        if e:
            errs.append("post %s: %s" % (p.get("id"), ", ".join(e)))
    puids = set()
    for u in people:
        if not (isinstance(u.get("user_id"), str) and NUM.match(u["user_id"])) or not u.get("handle") \
                or not all(isinstance(u.get(k), str) for k in ("name", "bio", "myfans_url")):
            errs.append("person %s malformed" % u.get("user_id"))
        puids.add(u.get("user_id"))
    wids = set()
    for w in d["works"]:
        e = []
        if not (isinstance(w.get("post_id"), str) and WID.match(w["post_id"])): e.append("post_id")
        if w.get("post_id") in wids: e.append("duplicate post_id")
        wids.add(w.get("post_id"))
        if not isinstance(w.get("found"), bool): e.append("found")
        if not isinstance(w.get("title"), str) or (w.get("found") and not w["title"]): e.append("title")
        if not isinstance(w.get("description"), str): e.append("description")
        if w.get("released") is not None and not TS.match(str(w["released"])): e.append("released")
        if not TS.match(str(w.get("checked_at"))): e.append("checked_at")
        if not isinstance(w.get("tags"), list) or any(not isinstance(t, str) or t.startswith("#") for t in w["tags"]): e.append("tags")
        if not isinstance(w.get("minutes"), int) or isinstance(w["minutes"], bool) or w["minutes"] < 0: e.append("minutes")
        if set(w) - {"creator"} != {"post_id", "found", "title", "description", "released", "checked_at", "tags", "minutes"}: e.append("keys")
        if "creator" in w:
            cr = w["creator"]
            if not isinstance(cr, dict):
                e.append("creator not an object")
            else:
                if not (isinstance(cr.get("username"), str) and CUSER.match(cr["username"])): e.append("creator.username")
                if not all(isinstance(cr.get(k), str) for k in ("name", "about", "avatar_url")): e.append("creator name/about/avatar_url")
                if cr.get("avatar_url") and not cr["avatar_url"].startswith("https://"): e.append("creator.avatar_url not https")
                if "id" in cr and not (isinstance(cr["id"], str) and cr["id"]): e.append("creator.id")
                if set(cr) - {"id"} != {"username", "name", "about", "avatar_url"}: e.append("creator keys")
        if e:
            errs.append("work %s: %s" % (w.get("post_id"), ", ".join(e)))
    referenced = {m.group(1) for p in posts for l in p["links"] for m in WID_IN_LINK.finditer(l)}
    for wid in sorted(wids - referenced)[:5]:
        errs.append("work %s is not referenced by any post" % wid)
    unread = referenced - wids
    if unread:   # warning only: a failed/blocked read is retried next run; dropped gone-works also end up here
        print("WARNING: %d linked work(s) have no works entry yet, e.g. %s" % (len(unread), sorted(unread)[:3]))
    missing = {p["user_id"] for p in posts} - puids
    if missing:
        errs.append("people missing for user_ids %s" % sorted(missing)[:5])
    for x in errs[:40]:
        print("INVALID:", x)
    print("feed OK: %d posts, %d works, %d people, %.1f KB" % (len(posts), len(d["works"]), len(people), len(raw) / 1024) if not errs
          else "feed has %d problem(s)" % len(errs))
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
