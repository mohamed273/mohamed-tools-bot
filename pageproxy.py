"""Read a page through a third-party reader when the site refuses this host.

Some sites decide by IP: his host is served a stub page, so the token stream
never arrives and every lane on his host dead-ends on a page that has no media
in it. A reader service fetches the same page from its own IP and hands the
html back, token stream included. Only the page moves; the media URL it yields
is still fetched straight from the CDN, by the bot, with no cookies.

Tested 2026-12-09 from a normal host, html mode:
  r.jina.ai                 200, 578 KB, token stream present, ~0.4 s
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
"""

import logging
import time
import urllib.parse
import urllib.request

log = logging.getLogger("pageproxy")

UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36")

# name, url template ({url} = the page, unencoded), extra headers
PROXIES = (
    ("jina", "https://r.jina.ai/{url}", {"x-respond-with": "html"}),
)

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


def read(url, take, budget=9.0):
    """Try each reader until take(body) accepts one.

    take(body) is the caller's validation: it reads the html and returns
    whatever it extracted, or a falsy value to mean "this is not the page".
    Returns (name, value), or ("", None) when no reader gave a usable page.
    """
    stop = time.time() + max(1.5, float(budget))
    for name, tpl, hdr in PROXIES:
        left = stop - time.time()
        if left < 1.5:
            break
        target = tpl.format(url=url)
        req = urllib.request.Request(target, headers={"User-Agent": UA,
                                                     "Accept": "*/*", **hdr})
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=min(20.0, left)) as resp:
                body = resp.read(MAX_BYTES).decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            log.info("reader %s failed for %s in %.1fs :: %s", name,
                     urllib.parse.urlsplit(url).netloc, time.time() - t0, str(e)[:110])
            continue
        if not looks_real(body):
            log.info("reader %s gave %d bytes for %s but not the page (challenge or stub)",
                     name, len(body), urllib.parse.urlsplit(url).netloc)
            continue
        try:
            got = take(body)
        except Exception as e:  # noqa: BLE001
            log.info("reader %s body did not parse :: %s", name, str(e)[:110])
            continue
        if got:
            log.info("reader %s won for %s: %d bytes in %.1fs", name,
                     urllib.parse.urlsplit(url).netloc, len(body), time.time() - t0)
            return name, got
        log.info("reader %s gave the page for %s but no media came out of it",
                 name, urllib.parse.urlsplit(url).netloc)
    return "", None
