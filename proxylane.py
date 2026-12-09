"""Fetch the page through a free proxy when the site refuses this host.

The site decides by exit IP. From his host the page arrives as its age gate, with no
player config in it at all, while the same page through an exit somewhere else comes
back whole. Only the page moves through the proxy: the media URL it yields is fetched
from the CDN by the bot, and that URL stays good from any IP, so one proxy that answers
once is enough to finish the job.

Measured 2026-12-09 from a build host against his links: a maintained list answered 6
times in 40 dials, a stale dump 0 times in 36, every answer came from outside the US,
and a proxy that worked once was still working on the next link seven minutes later. So
the checked lists are dialled first, in parallel batches inside one hard budget, and the
exit that worked for a host is remembered and dialled first next time. A body that is
the age gate is a miss: never a win, never counted as one.

Every attempt is recorded, win or lose, so the failure block can say how many exits
were tried, how many answered, and what came back.
"""

import json
import logging
import os
import random
import tempfile
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

import net
import storage

log = logging.getLogger("proxylane")

UA = net.UA

# Public lists, plain text, in the order they are dialled. Nothing is filtered on the
# way in: the page reports the exit's own country and region, so the answer is the
# filter. The first two are lists someone re-checks every half hour, and that is what
# decides the hit rate: measured 2026-12-09, 40 dials of each against one of his links
# gave 6 real pages from the first and 2 from the second, against 0 from the stale
# dumps, so the checked lists go first and the dumps are only filler.
POOL_SOURCES = (
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http"
    "&timeout=5000&country=all&ssl=all&anonymity=all",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
)
CHECKED = 300                # the part of the pool that comes from checked lists
POOL_MAX = 1200              # addresses kept: a sweep only ever dials CHECKED of them
POOL_FILE = "proxy_pool.txt"
WINNERS_FILE = "proxy_winners.json"
GOOD_FILE = "proxy_good.json"
POOL_TTL = 6 * 3600          # a free pool turns over in hours, not days
POOL_KEEP = 300              # dialled at most this many per sweep: this host has 256 MB
GOOD_KEEP = 12               # exits that answered before go first in every sweep
DIAL_TIMEOUT = 5.0
BATCH = 24                   # dials in flight at once: at a few percent, a batch is the unit
MAX_BYTES = 2000000
# The site's age gate: a placeholder where the player should be and a null config.
GATE = ("avPlaceholderComponent", '"xplayerSettings":null', '"xplayerSettings": null')


def _work():
    return storage.WORK or tempfile.gettempdir()


def _path(name):
    return os.path.join(_work(), name)


def _valid(addr):
    """A usable exit: a public IPv4 and a real port. A list entry pointing at this
    machine or at a private range would turn a poisoned pool into a local request."""
    host, _, port = str(addr or "").partition(":")
    parts = host.split(".")
    if len(parts) != 4 or not all(p.isdigit() for p in parts):
        return False
    if not port.isdigit() or not 0 < int(port) < 65536:
        return False
    return not net._ip_blocked(host)


def parse_pool(text):
    """Every usable ip:port in a list, once, in order."""
    out, seen = [], set()
    for line in str(text or "").splitlines():
        addr = line.strip()
        if not addr or addr.startswith("#") or addr in seen:
            continue
        if _valid(addr):
            seen.add(addr)
            out.append(addr)
    return out


def _read_file(name):
    try:
        with open(_path(name), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def _write_file(name, text):
    """Keep a small file next to the data, whole or not at all."""
    try:
        path = _path(name)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except OSError as e:  # noqa: BLE001
        log.info("could not keep %s :: %s", name, str(e)[:80])


def pool(refresh=False):
    """Free http proxies, cached for hours: a fresh list costs two requests."""
    age = POOL_TTL + 1
    try:
        age = time.time() - os.path.getmtime(_path(POOL_FILE))
    except OSError:
        pass
    cached = parse_pool(_read_file(POOL_FILE)) if age < POOL_TTL and not refresh else []
    if cached:
        return cached
    found = []
    for src in POOL_SOURCES:
        try:
            with net.http_fetch(src, timeout=12, limit=4 * 1024 * 1024) as resp:
                found += parse_pool(resp.read().decode("utf-8", "replace"))
        except Exception as e:  # noqa: BLE001
            log.info("proxy list %s failed :: %s",
                     urllib.parse.urlsplit(src).netloc, str(e)[:90])
    found = list(dict.fromkeys(found))[:POOL_MAX]
    if found:
        _write_file(POOL_FILE, "\n".join(found) + "\n")
    return found


def _winners():
    try:
        data = json.loads(_read_file(WINNERS_FILE) or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def winner(host):
    """The exit that last gave this host a real page, or ""."""
    row = _winners().get(str(host or "")) or {}
    return str(row.get("proxy") or "")


def good():
    """Exits that have answered before, newest first: the front of the next sweep."""
    try:
        rows = json.loads(_read_file(GOOD_FILE) or "[]")
    except ValueError:
        return []
    return [str(r) for r in rows if _valid(r)] if isinstance(rows, list) else []


def remember(host, proxy):
    if not host or not proxy:
        return
    data = _winners()
    data[str(host)] = {"proxy": str(proxy), "at": int(time.time())}
    _write_file(WINNERS_FILE, json.dumps(data, ensure_ascii=False, indent=0))
    # A pool turns over in hours, so an exit that answered once is worth dialling first
    # next time even for another link: it was the exit that won, not the page.
    rows = [str(proxy)] + [p for p in good() if p != proxy]
    _write_file(GOOD_FILE, json.dumps(rows[:GOOD_KEEP], ensure_ascii=False))


def forget(host):
    data = _winners()
    if data.pop(str(host or ""), None) is not None:
        _write_file(WINNERS_FILE, json.dumps(data, ensure_ascii=False, indent=0))


class _GuardRedirect(urllib.request.HTTPRedirectHandler):
    """Follow the site's own redirects, but only to an address the guard allows.

    The page a user sends is often the short form of the address and the site answers
    it with a 301 to the canonical one. Refusing that redirect made every exit look
    dead, so the hops are followed here with the same check net.open_url makes.
    """

    max_redirections = net.URL_MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        if net.url_problem(target):
            return None                     # the fetch ends on this hop
        return urllib.request.HTTPRedirectHandler.redirect_request(
            self, req, fp, code, msg, headers, target)


def _dial(proxy, url, timeout):
    """One proxy, one page. Never raises: the attempt comes back either way."""
    got = {"proxy": proxy, "ok": False, "status": 0, "bytes": 0, "error": "",
           "body": "", "gate": "", "initials": False, "sources": 0, "script": 0,
           "head": "", "ms": 0}
    why = net.url_problem(url)
    if why:
        got["error"] = "العنوان نفسه مرفوض"
        return got
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": "http://" + proxy,
                                     "https": "http://" + proxy}),
        _GuardRedirect)
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "identity"})
    t0 = time.time()
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read(MAX_BYTES).decode("utf-8", "replace")
            got["status"] = int(getattr(resp, "status", 0) or 0)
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
    got["gate"] = "age" if any(g in body for g in GATE) else ""
    got["head"] = " ".join(body[:400].split())[:200]
    got["ms"] = int((time.time() - t0) * 1000)
    return got


def read(url, take, budget=20.0, report=None, keep=None):
    """Dial proxies until take(body) accepts one.

    take(body) is the caller's validation: it reads the html and returns what it
    extracted, or a falsy value to mean "this is not the page". Every attempt is
    appended to `report` (a list) so the caller can say what each exit did, and the
    list ends with one summary row. `keep`, when given, is filled with the largest
    body seen, for the paste fallback when every exit loses.
    Returns (proxy, value), or ("", None) when no exit gave a usable page.
    """
    report = report if report is not None else []
    host = urllib.parse.urlsplit(url).netloc
    stop = time.time() + max(2.0, float(budget))
    best = {"proxy": "", "body": ""}

    def attempt(proxy):
        left = stop - time.time()
        got = _dial(proxy, url, max(1.0, min(DIAL_TIMEOUT, left)))
        return got, got.pop("body", "")

    def settle(got, body):
        """Record one attempt and return the value it produced, or None."""
        if len(body) > len(best["body"]):
            best["proxy"], best["body"] = got["proxy"], body
        row = dict(got)
        # the age gate is a miss: the exit is in a region the site gates, so this
        # body is not the page, whatever a lenient parser could read out of it.
        row["validated"] = bool(got["ok"] and not got["gate"])
        value = None
        if row["validated"]:
            try:
                value = take(body)
            except Exception as e:  # noqa: BLE001
                log.info("proxy %s body did not parse :: %s", got["proxy"], str(e)[:110])
                value = None
        row["routes"] = len((value or {}).get("routes") or [])
        report.append(row)
        if value:
            row["winner"] = True
            remember(host, got["proxy"])
            log.info("proxy %s won for %s: %d bytes, %d route(s), %sms", got["proxy"],
                     host, got["bytes"], row["routes"], got["ms"])
            return value
        if got["ok"] and got["gate"]:
            log.info("proxy %s for %s is behind the age gate: a miss, not a win",
                     got["proxy"], host)
        elif got["ok"]:
            log.info("proxy %s gave %d bytes for %s and no media came out",
                     got["proxy"], got["bytes"], host)
        return None

    # 1) the exit that worked for this host last time, on its own, before any sweep
    first = winner(host)
    if first and time.time() < stop - 2:
        got, body = attempt(first)
        value = settle(got, body)
        if value:
            return first, value
        forget(host)                  # it died: sweep, and let the sweep pick a new one

    # 2) the pool, in batches: at a few percent a single dial at a time is a lottery
    # nobody wins. The exits that answered before go first, then the checked lists in
    # their own order, then the stale dumps shuffled.
    known = [p for p in good() if p != first]
    everything = pool()
    fresh = [p for p in everything[:CHECKED] if p not in known and p != first]
    rest = [p for p in everything[CHECKED:] if p not in known and p != first]
    # shuffled, not in list order: a list's own order is no promise, and two sweeps
    # in a row should not spend the same twenty seconds on the same dead addresses
    random.shuffle(fresh)
    random.shuffle(rest)
    cands = known + fresh + rest
    idx = 0
    while idx < len(cands) and time.time() < stop - 1.5:
        batch = cands[idx:idx + BATCH]
        idx += BATCH
        ex = ThreadPoolExecutor(max_workers=len(batch))
        try:
            futs = [ex.submit(attempt, p) for p in batch]
            for fut in as_completed(futs, timeout=max(1.0, stop - time.time())):
                try:
                    got, body = fut.result()
                except Exception as e:  # noqa: BLE001
                    log.info("proxy dial raised :: %s", str(e)[:100])
                    continue
                value = settle(got, body)
                if value:
                    for f in futs:
                        f.cancel()
                    return got["proxy"], value
        except Exception as e:  # noqa: BLE001
            log.info("proxy batch ended early :: %s", str(e)[:100])
        finally:
            ex.shutdown(wait=False, cancel_futures=True)

    if keep is not None and best["body"]:
        keep.update(best)
    tried = [r for r in report if not r.get("summary")]
    report.append({"proxy": "", "summary": True, "ok": False, "error": "", "ms": 0,
                   "tried": len(tried),
                   "answered": len([r for r in tried if r.get("ok")]),
                   "gate": len([r for r in tried if r.get("gate")])})
    log.info("no exit reached %s: %d dial(s), %d answered", host, len(tried),
             len([r for r in tried if r.get("ok")]))
    return "", None
