"""Resolve mfco.link affiliate links to their myfans destination (no X calls)."""
import html
import re
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin

from common import canonical_myfans_post, is_mfco

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _step(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ja"})
    try:
        r = _opener.open(req, timeout=12)
        body = r.read(200000).decode("utf-8", "replace")
        m = (re.search(r'http-equiv=["\']refresh["\'][^>]*content=["\'][^"\']*url=([^"\'>]+)', body, re.I)
             or re.search(r'location\.(?:href|replace)\s*[=(]\s*["\']([^"\']+)', body))
        return ("html", urljoin(url, html.unescape(m.group(1)).strip())) if m else ("final", url)
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
            return ("redirect", urljoin(url, e.headers["Location"]))
        return ("http_error", "%s %s" % (e.code, url))


def resolve_one(url):
    """Return {"to": canonical myfans post url or None, "final": last url seen, "ok": bool}."""
    cur = url
    try:
        for _ in range(6):
            kind, nxt = _step(cur)
            if kind == "http_error":
                return {"to": None, "final": nxt, "ok": False}
            if kind == "final":
                break
            cur = nxt
            if canonical_myfans_post(cur) or not is_mfco(cur):
                break
        return {"to": canonical_myfans_post(cur), "final": cur.split("?")[0], "ok": True}
    except Exception as e:  # network trouble: not cached as a negative result
        return {"to": None, "final": "%s: %s" % (type(e).__name__, str(e)[:120]), "ok": False}


def resolve_many(urls, workers=8):
    urls = sorted(set(urls))
    if not urls:
        return {}
    with ThreadPoolExecutor(workers) as ex:
        return dict(zip(urls, ex.map(resolve_one, urls)))
