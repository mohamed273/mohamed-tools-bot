"""The endpoints a player can call, tried from this host, one short line each.

A page that arrives with window.initials and no "sources" leaves exactly one
question: does the site answer a plain request for that video as data? The paths
below come from the site's own player bundle and from the shapes its api prefix
implies. A site file lists them under "probe" and says with "id_pattern" which
part of the link is the video id, so a site with no list costs nothing.

Tested from the build box on 2026-12-09 (plain request, no cookies, no referer):
every guessed /api path answered 404, /api/v1/player/metrics is a POST-only
metrics sink and /api/front/search/suggest is search, so neither can carry a
stream. They are still asked from his host: a site can answer an api to an
address it dislikes differently from one it likes, and a 403 with a body says
more than silence does.

A site whose player asks its api with a POST is a different case, and the one that
worked: vidara.to keeps the stream out of the page and POSTs the file code to
/api/stream, which answers with the HLS url. The site file declares that under "post"
(path, body shape with {id}, and the field that carries the answer), so the probe asks
the question the player asks instead of guessing a GET.
"""
import json
import logging
import re
import time
import urllib.error
import urllib.parse

import net
import site_registry

log = logging.getLogger("apiprobe")

MAX_BYTES = 65536
MEDIA_HINTS = ("m3u8", ".mp4", '"sources"', "xhcdn")
# the first stream url in an answer, so a path that turns out to work can be used
# instead of only reported
MEDIA_RE = re.compile(r'https?://[^"\'\s<>\\]+?\.(?:mp4|m3u8)[^"\'\s<>\\]*')


def video_id(url):
    """The id the site uses in its own api paths, taken from the last path segment."""
    row = site_registry.find(url) or {}
    pat = str(row.get("id_pattern") or r"([A-Za-z0-9]+)$")
    try:
        path = urllib.parse.urlsplit(url).path.rstrip("/")
    except Exception:  # noqa: BLE001
        return ""
    seg = path.rsplit("/", 1)[-1]
    try:
        m = re.search(pat, seg)
    except re.error:
        return ""
    return m.group(1) if m else ""


def candidates(url):
    """[(template, absolute url)] for this site, in the order its file lists them."""
    row = site_registry.find(url) or {}
    tpls = row.get("probe") or []
    vid = video_id(url)
    if not vid or not tpls:
        return []
    try:
        parts = urllib.parse.urlsplit(url)
    except Exception:  # noqa: BLE001
        return []
    if not parts.scheme or not parts.netloc:
        return []
    origin = "%s://%s" % (parts.scheme, parts.netloc)
    out = []
    for tpl in tpls[:6]:
        tpl = str(tpl or "")
        if "{id}" not in tpl:
            continue
        out.append((tpl, origin + tpl.replace("{id}", urllib.parse.quote(vid))))
    return out


def _fill(obj, vid):
    """The site's own body shape with the video id dropped in, one level deep."""
    out = {}
    for k, v in (obj or {}).items():
        if isinstance(v, str):
            out[k] = v.replace("{id}", vid)
        elif isinstance(v, list):
            out[k] = [x.replace("{id}", vid) if isinstance(x, str) else x for x in v]
        else:
            out[k] = v
    return out


def post_candidates(url):
    """[(path, absolute url, body, pick)] for a site whose player asks its api with a POST.

    Some players never put a stream in the page: they POST the file code to their own
    endpoint and get the url back. The site file says which path, which body shape and
    which field carries the answer, so nothing here is guessed.
    """
    row = site_registry.find(url) or {}
    items = row.get("post") or []
    vid = video_id(url)
    if not vid or not items:
        return []
    try:
        parts = urllib.parse.urlsplit(url)
    except Exception:  # noqa: BLE001
        return []
    if not parts.scheme or not parts.netloc:
        return []
    origin = "%s://%s" % (parts.scheme, parts.netloc)
    out = []
    for item in items[:3]:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "")
        if not path.startswith("/"):
            continue
        out.append((path, origin + path, _fill(item.get("body") or {}, vid),
                    str(item.get("pick") or "streaming_url")))
    return out


def _pick(payload, path):
    """The stream url the site named, read from a dotted path in its own json answer."""
    cur = payload
    for part in str(path or "").split("."):
        if not part:
            continue
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if idx < len(cur) else None
        else:
            return ""
    return cur if isinstance(cur, str) and cur.startswith("http") else ""


def _look(raw, ctype):
    """What came back, in one word: json, html, text, or empty."""
    text = (raw or b"").decode("utf-8", "replace")
    low = str(ctype or "").lower()
    if "json" in low or text.lstrip()[:1] in ("{", "["):
        try:
            json.loads(text)
            return "json"
        except Exception:  # noqa: BLE001
            return "text"
    if "<html" in text[:2000].lower():
        return "html"
    return "text" if text.strip() else ""


def _one_post(url, path, target, body, pick, timeout, left):
    """One POST probe, in the shape the site's own player uses."""
    facts = {"path": path, "tpl": path, "post": True, "status": 0, "bytes": 0,
             "kind": "", "hint": False, "media": "", "error": "", "ms": 0}
    t0 = time.time()
    try:
        payload = json.dumps(body).encode("utf-8")
        with net.http_fetch(target, timeout=min(float(timeout), left), limit=MAX_BYTES,
                            headers={"Accept": "application/json",
                                     "Content-Type": "application/json",
                                     "Referer": url}, data=payload) as resp:
            raw = resp.read()
            facts["status"] = int(resp.status or 0)
            facts["bytes"] = len(raw)
            facts["kind"] = _look(raw, resp.headers.get("Content-Type") or "")
            text = raw.decode("utf-8", "replace")
            flat = text.replace(chr(92) + "/", "/")
            facts["hint"] = any(h in flat for h in MEDIA_HINTS)
            media = ""
            if facts["kind"] == "json":
                try:
                    media = _pick(json.loads(flat), pick)
                except Exception:  # noqa: BLE001
                    media = ""
            if not media:
                hit = MEDIA_RE.search(flat)
                media = hit.group(0) if hit else ""
            facts["media"] = media
    except urllib.error.HTTPError as e:
        facts["status"] = int(getattr(e, "code", 0) or 0)
        try:
            raw = e.read(MAX_BYTES)
            facts["bytes"] = len(raw)
            facts["kind"] = _look(raw, (e.headers or {}).get("Content-Type") or "")
        except Exception:  # noqa: BLE001
            pass
    except Exception as e:  # noqa: BLE001
        facts["error"] = "%s: %s" % (type(e).__name__, str(e)[:70])
    facts["ms"] = int((time.time() - t0) * 1000)
    log.info("api POST %s -> %s %s %dB %s %dms", path,
             facts["status"] or facts["error"], facts["kind"] or "-", facts["bytes"],
             "media" if facts["media"] else "", facts["ms"])
    return facts


def run(url, timeout=2.5, budget=4.0):
    """Try each candidate, bounded in total. Returns [(path, facts)]; never raises.

    A site that declares a POST is asked that way first: its player is the only route
    it offers, so the plain GET probes are the fallback, not the other way round.
    """
    stop = time.time() + max(1.0, float(budget))
    rows = []
    for path, target, body, pick in post_candidates(url):
        left = stop - time.time()
        if left < 1.0:
            break
        rows.append((path, _one_post(url, path, target, body, pick, timeout, left)))
    for tpl, target in candidates(url):
        left = stop - time.time()
        if left < 1.0:
            break
        facts = {"path": urllib.parse.urlsplit(target).path or tpl, "tpl": tpl,
                 "status": 0, "bytes": 0, "kind": "", "hint": False, "media": "",
                 "error": "", "ms": 0}
        t0 = time.time()
        try:
            with net.http_fetch(target, timeout=min(float(timeout), left), limit=MAX_BYTES,
                                headers={"Accept": "application/json,*/*"}) as resp:
                raw = resp.read()
                facts["status"] = int(resp.status or 0)
                facts["bytes"] = len(raw)
                facts["kind"] = _look(raw, resp.headers.get("Content-Type") or "")
                text = raw.decode("utf-8", "replace").replace(chr(92) + "/", "/")
                facts["hint"] = any(h in text for h in MEDIA_HINTS)
                hit = MEDIA_RE.search(text)
                facts["media"] = hit.group(0) if hit else ""
        except urllib.error.HTTPError as e:
            # a 404 here is the answer too: the path does not exist for this site
            facts["status"] = int(getattr(e, "code", 0) or 0)
            try:
                raw = e.read(MAX_BYTES)
                facts["bytes"] = len(raw)
                facts["kind"] = _look(raw, (e.headers or {}).get("Content-Type") or "")
            except Exception:  # noqa: BLE001
                pass
        except Exception as e:  # noqa: BLE001
            facts["error"] = "%s: %s" % (type(e).__name__, str(e)[:70])
        facts["ms"] = int((time.time() - t0) * 1000)
        rows.append((tpl, facts))
        log.info("api %s -> %s %s %dB %s %dms", tpl,
                 facts["status"] or facts["error"], facts["kind"] or "-",
                 facts["bytes"], "media-hint" if facts["hint"] else "", facts["ms"])
    return rows
