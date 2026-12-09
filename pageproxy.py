"""Read a page through a third-party reader when the site refuses this host.

Some sites decide by IP: his host is served a stub page, so the token stream
never arrives and every lane on his host dead-ends on a page with no media in
it. A reader service fetches the same page from its own IP and hands the html
back, token stream included. Only the page moves; the media URL it yields is
still fetched straight from the CDN, by the bot, with no cookies.

Tested 2026-12-09 from a normal host, html mode:
  r.jina.ai                 200, 578 KB, token stream present, ~0.4 s
  r.jina.ai + script selector 200, 181 KB, token stream present, ~0.5 s
  api.allorigins.win        522
  api.codetabs.com          521
  corsproxy.io / cors.lol   401 (key now required)
  corsfix / htmldriven      400 / 404
  cors.eu.org / cors.workers.dev  429
  cors-anywhere             403
  thingproxy / yacdn        no DNS
  translate.goog            400
So the list below is deliberately short. Add an entry only after it returns a
real page with the token stream in it, and say when it was tested.

Every attempt is recorded, win or lose, so a failure block can say which reader
was reached, what came back and whether it was the page.
"""

import logging
import os
import time
import urllib.parse
import urllib.request

log = logging.getLogger("pageproxy")

UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36")

def _mobile_url(url):
    """The phone version of the same page: a smaller document, often rendered whole."""
    try:
        parts = urllib.parse.urlsplit(url)
    except Exception:  # noqa: BLE001
        return ""
    host = (parts.hostname or "").lower()
    if not host or host.startswith("m."):
        return ""
    return urllib.parse.urlunsplit((parts.scheme, "m." + host, parts.path, parts.query, ""))


# name, url template ({url} = the page, unencoded), extra headers, url transform.
# The second asks the same reader for a fresh render: its cache can hold an older body
# of the page. The third asks for the phone version, which some sites serve whole.
# The fourth takes a different path inside the reader: it returns the page's own
# <script> contents, so a body the html mode mangles or serves stale can still arrive
# whole. Order matters: the cheapest shape that has worked goes first.
PROXIES = (
    ("jina", "https://r.jina.ai/{url}", {"x-respond-with": "html"}, None),
    ("jina-fresh", "https://r.jina.ai/{url}",
     {"x-respond-with": "html", "x-no-cache": "true"}, None),
    ("jina-mobile", "https://r.jina.ai/{url}", {"x-respond-with": "html"}, _mobile_url),
    ("jina-script", "https://r.jina.ai/{url}",
     {"x-respond-with": "html", "x-target-selector": "script"}, None),
)

# The reader is a third party: it fetches the page from its own IP, so the URL he
# sent leaves the phone. PAGE_READER=off turns the lane off and a gated site fails
# with its own line instead. On by default: that is what runs today.
READER_ON = (os.environ.get("PAGE_READER", "on") or "on").strip().lower() not in (
    "off", "0", "no", "false")


def reader_url(url):
    """The page without its query or fragment: trackers and tokens are not the page."""
    try:
        parts = urllib.parse.urlsplit(url)
    except Exception:  # noqa: BLE001
        return url
    if not parts.netloc:
        return url
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


MIN_BYTES = 20000
MAX_BYTES = 3000000
# what a reader returns instead of the page when it is the one being refused
CHALLENGE = ("just a moment", "attention required", "cf-browser-verification",
             "enable javascript and cookies to continue", "captcha")
MARKERS = ("window.initials", '"sources"', "xhcdn", ".m3u8", ".mp4")


def looks_real(body):
    """A reader can hand back its own error page; only a page with media counts."""
    if not body or len(body) < MIN_BYTES:
        return False
    head = body[:4000].lower()
    if any(c in head for c in CHALLENGE):
        return False
    return "<" in body and any(m in body for m in MARKERS)


def _fetch(tpl, hdr, url, timeout):
    """One reader, one page. Never raises: the attempt comes back either way."""
    target = tpl.format(url=url)
    req = urllib.request.Request(target, headers={"User-Agent": UA,
                                                 "Accept": "*/*", **hdr})
    t0 = time.time()
    got = {"ok": False, "status": 0, "bytes": 0, "error": "", "body": "",
           "initials": False, "sources": 0, "script": 0, "head": "", "final": ""}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(MAX_BYTES).decode("utf-8", "replace")
            got["status"] = int(getattr(resp, "status", 0) or 0)
            try:
                got["final"] = str(resp.geturl() or "")
            except Exception:  # noqa: BLE001
                got["final"] = ""
    except Exception as e:  # noqa: BLE001
        got["error"] = "%s: %s" % (type(e).__name__, str(e)[:90])
        got["ms"] = int((time.time() - t0) * 1000)
        return got
    got["ok"] = True
    got["bytes"] = len(body)
    got["body"] = body
    got["initials"] = "window.initials" in body
    got["sources"] = body.count('"sources"')
    got["script"] = body.count("<script")
    got["head"] = " ".join(body[:400].split())[:200]
    got["ms"] = int((time.time() - t0) * 1000)
    return got


def read(url, take, budget=9.0, report=None, keep=None):
    """Try each reader until take(body) accepts one.

    take(body) is the caller's validation: it reads the html and returns whatever
    it extracted, or a falsy value to mean "this is not the page". Every attempt is
    appended to `report` (a list) so the caller can say what each reader did.
    `keep`, when given, is filled with the largest body seen and the reader that
    sent it: the caller may need those exact bytes when every reader loses.
    Returns (name, value), or ("", None) when no reader gave a usable page.
    """
    report = report if report is not None else []
    if not READER_ON:
        log.info("reader lane is off (PAGE_READER=off); nothing leaves the phone")
        report.append({"proxy": "reader", "ok": False, "error": "lane off", "ms": 0})
        return "", None
    best = {"proxy": "", "body": ""}
    stop = time.time() + max(1.5, float(budget))
    for name, tpl, hdr, url_fn in PROXIES:
        left = stop - time.time()
        if left < 1.5:
            break
        page = reader_url(url_fn(url) if url_fn else url)
        if not page:
            continue                    # this shape does not apply to this link
        got = _fetch(tpl, hdr, page, min(20.0, left))
        body = got.pop("body", "")
        if len(body) > len(best["body"]):      # one body only: this host has 256 MB
            best["proxy"], best["body"] = name, body
        attempt = {"proxy": name, "routes": 0, "validated": False}
        attempt.update(got)
        report.append(attempt)
        if not attempt["ok"]:
            log.info("reader %s failed for %s in %sms :: %s", name,
                     urllib.parse.urlsplit(url).netloc, attempt["ms"],
                     attempt["error"])
            continue
        attempt["validated"] = looks_real(body)
        if attempt.get("final"):
            log.info("reader %s asked for %s and landed on %s", name,
                     urllib.parse.urlsplit(page).netloc,
                     urllib.parse.urlsplit(attempt["final"]).netloc)
        if not attempt["validated"]:
            log.info("reader %s gave %d bytes for %s but not the page (challenge or stub)",
                     name, attempt["bytes"], urllib.parse.urlsplit(url).netloc)
            continue
        try:
            value = take(body)
        except Exception as e:  # noqa: BLE001
            log.info("reader %s body did not parse :: %s", name, str(e)[:110])
            continue
        if value:
            attempt["routes"] = len((value or {}).get("routes") or [])
            attempt["winner"] = True
            log.info("reader %s won for %s: %d bytes, %d route(s), %sms", name,
                     urllib.parse.urlsplit(url).netloc, attempt["bytes"],
                     attempt["routes"], attempt["ms"])
            return name, value
        log.info("reader %s gave the page for %s but no media came out of it",
                 name, urllib.parse.urlsplit(url).netloc)
    if keep is not None and best["body"]:
        keep.update(best)
    return "", None
