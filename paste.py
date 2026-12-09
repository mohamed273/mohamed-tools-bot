"""When every route failed, the real bytes go to a short-lived public paste.

Why this exists: a failure block is a handful of short lines, and a page that
arrives with its player config stripped cannot be diagnosed from marker counts
alone. The body here is a public web page, fetched by us with no cookies and no
login, so nothing of his is in it; the paste expires in an hour and the link is
only ever put in the block he already forwards.

Tested from the build box on 2026-12-09: dpaste.org took a 578,394-byte html body
and returned it byte-identical at <url>/raw (578,408 bytes with the trailing
newline), expiry one hour. paste.rs answered nothing and sprunge.us returned an
error page, so the list stays at one host.
"""
import logging
import time
import urllib.parse
import urllib.request

import net

log = logging.getLogger("paste")

API = "https://dpaste.org/api/"
EXPIRY = "3600"                 # one hour: long enough to read, short enough to forget
MIN_BYTES = 20000               # a stub page says nothing a marker line does not
MAX_BYTES = 1200000             # one page, capped: this host has 256 MB


def upload(body, timeout=8.0):
    """Post the body, return the paste URL or "" — never raises, never blocks past timeout."""
    body = str(body or "")
    if len(body) < MIN_BYTES:
        return ""
    data = urllib.parse.urlencode({"content": body[:MAX_BYTES], "format": "url",
                                   "expiry": EXPIRY}).encode("utf-8")
    req = urllib.request.Request(API, data=data, method="POST", headers={
        "Content-Type": "application/x-www-form-urlencoded", "Accept": "text/plain"})
    t0 = time.time()
    try:
        with net.http_fetch(req, timeout=float(timeout), limit=4096) as resp:
            got = resp.read().decode("utf-8", "replace").strip()
    except Exception as e:  # noqa: BLE001
        log.info("paste upload failed after %dms :: %s", int((time.time() - t0) * 1000),
                 str(e)[:120])
        return ""
    if not got.startswith("https://") or len(got) > 200:
        log.info("paste answered %r", got[:80])
        return ""
    log.info("body pasted (%d bytes) as %s in %dms", len(body), got,
             int((time.time() - t0) * 1000))
    return got
