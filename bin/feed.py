"""Build data/fanclip-feed.json from the posts db, applying retention and size caps."""
import json
import re

from works import public_work

from common import (MYFANS_POST_RE, FEED_FILE, GONE_KEEP_DAYS, MAX_FEED_BYTES, MAX_POSTS, _atomic_write, canonical_myfans_post,
                    is_mfco, jst_iso, parse_iso)

POST_KEYS = ["id", "handle", "user_id", "posted_at", "text", "links", "hashtags", "likes", "views", "counted_at",
             "video_url", "thumb_url", "width", "height", "seconds", "is_repost", "gone"]


def myfans_profile_url(user, mfco_cache):
    """myfans URL from the profile url / description entities; '' if none."""
    ents = user.get("entities") or {}
    urls = [u.get("expanded_url") or "" for part in ("url", "description") for u in (ents.get(part) or {}).get("urls", [])]
    urls += re.findall(r"(?:https?://)?(?:www\.)?myfans\.jp/[A-Za-z0-9_\-./]+", user.get("description") or "")
    for u in urls:
        if not u.startswith("http"):
            u = "https://" + u
        if is_mfco(u):
            c = mfco_cache.get(u) or {}
            u = c.get("final") or ""
        m = re.match(r"https?://(?:www\.)?myfans\.jp/(?:[a-z]{2}/)?([A-Za-z0-9_\-]+)/?(?:[?#].*)?$", u)
        if m and m.group(1) not in ("posts", "s", "search", "login", "signup"):
            return "https://myfans.jp/" + m.group(1)
    return ""  # a myfans *post* link is not the person's myfans page


def apply_retention(st, posts, now):
    """Drop gone posts after 7 days, then enforce the 50,000-post cap (oldest first)."""
    ts = now.timestamp()
    dropped = 0
    for pid in list(posts):
        p = posts[pid]
        if p.get("gone") and ts - p.get("_gone_ts", ts) > GONE_KEEP_DAYS * 86400:
            st["tombstones"][pid] = int(ts)
            del posts[pid]
            dropped += 1
    if len(posts) > MAX_POSTS:
        for pid in sorted(posts, key=lambda k: posts[k]["posted_at"])[: len(posts) - MAX_POSTS]:
            st["tombstones"][pid] = int(ts)
            del posts[pid]
            dropped += 1
    for pid in [k for k, v in st["tombstones"].items() if ts - v > 30 * 86400]:
        del st["tombstones"][pid]
    return dropped


def render(people, posts_list, generated_at, works_list=()):
    lines = ['{"generated_at": %s,' % json.dumps(generated_at), '"works": [',
             ",\n".join(json.dumps(w, ensure_ascii=False, separators=(",", ":")) for w in works_list), "],", '"people": [']
    lines.append(",\n".join(json.dumps(p, ensure_ascii=False, separators=(",", ":")) for p in people))
    lines.append('],\n"posts": [')
    lines.append(",\n".join(json.dumps(p, ensure_ascii=False, separators=(",", ":")) for p in posts_list))
    lines.append("]}\n")
    return "\n".join(lines)


def build_feed(st, posts, cache, now, works=None):
    apply_retention(st, posts, now)
    ordered = sorted(posts.values(), key=lambda p: (p["posted_at"], p["id"]), reverse=True)
    out_posts = []
    for p in ordered:
        u = cache["users"].get(p["user_id"]) or {}
        q = {k: p.get(k) for k in POST_KEYS}
        if u.get("username"):
            q["handle"] = u["username"]
        out_posts.append(q)

    def people_for(plist):
        seen, res = set(), []
        for p in plist:
            uid = p["user_id"]
            if uid in seen:
                continue
            seen.add(uid)
            u = cache["users"].get(uid) or {}
            res.append({"handle": u.get("username") or p["handle"], "user_id": uid, "name": u.get("name") or "",
                        "bio": u.get("description") or "", "myfans_url": myfans_profile_url(u, cache["mfco"])})
        return res

    gen = jst_iso(now)

    def works_for(plist):
        if works is None:
            return []
        used = {m.group(1) for p in plist for l in p["links"] for m in MYFANS_POST_RE.finditer(l)}
        for wid in [w for w in works if w not in used]:   # nothing in the feed references it any more
            del works[wid]
        ordered_w = sorted(works.values(), key=lambda w: (w.get("released") or "", w["post_id"]), reverse=True)
        return [public_work(w) for w in ordered_w]

    text = render(people_for(out_posts), out_posts, gen, works_for(out_posts))
    # size cap: drop oldest posts from the feed (and db) until under 20MB
    while len(text.encode("utf-8")) > MAX_FEED_BYTES and out_posts:
        cut = max(1, len(out_posts) // 50)
        for p in out_posts[-cut:]:
            st["tombstones"][p["id"]] = int(now.timestamp())
            posts.pop(p["id"], None)
        out_posts = out_posts[:-cut]
        text = render(people_for(out_posts), out_posts, gen, works_for(out_posts))
    _atomic_write(FEED_FILE, text)
    return len(out_posts), len(people_for(out_posts)), len(text.encode("utf-8"))
