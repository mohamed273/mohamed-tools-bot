"""The generic page lane: read a page once, collect every media URL we can justify.

Moved out of bot.py without changes. This is the fallback that runs when yt-dlp
has no extractor for a link: the publisher's own patterns, iframes, a generic
sweep of anything that looks like a media file, and finally its JSON-LD.
"""
import gzip
import html as html_lib
import json
import logging
import re
import time
import zlib
import urllib.error
import urllib.parse

from net import URL_MAX_BYTES, http_fetch, http_json as _http_json, open_url, url_problem

log = logging.getLogger("bot")


BBC_API = ("https://open.live.bbc.co.uk/mediaselector/6/select/version/2.0/"
           "mediaset/pc/vpid/%s/format/json")


MEDIA_PATS = (
    r'"(?:contentUrl|videoUrl|mediaUrl|playlistUrl)":"(https?://[^"]+?\.(?:mp4|m3u8)[^"]*)"',
    r'<meta[^>]+property="og:video(?::url|:secure_url)?"[^>]+content="([^"]+)"',
    r'<meta[^>]+name="twitter:player:stream"[^>]+content="([^"]+)"',
)


MEDIA_EXT = r"(?:mp4|m3u8|webm|m4v|mov|mp3|m4a)"


MEDIA_ANY = re.compile(r'(https?://[^"\'\\\s<>()]+?\.' + MEDIA_EXT + r'(?:\?[^"\'\\\s<>]*)?'
                       r'|["\'(](/[^"\'\\\s<>()]+?\.' + MEDIA_EXT + r'(?:\?[^"\'\\\s<>]*)?))', re.I)


MEDIA_SKIP = ("thumbnail", "thumb_", "/thumbs/", "thumb-", "sprite", "poster", "preview.mp4",
              "adsystem", "doubleclick", "googlesyndication", "imasdk", "adserver",
              "pixel.", "/1x1", "blank.", "placeholder", "sample.mp4", "dummy.",
              # interface sounds and icons that sites ship as .mp4/.mp3
              "rsrc.php", "/rsrc/", "cdninstagram.com/rsrc", "fbcdn.net/rsrc",
              "thumb.", "/thumb/")


MEDIA_SCORE = (("mp4", 4), ("webm", 3), ("m4v", 3), ("mov", 3), ("m3u8", 2), ("mp3", 1), ("m4a", 1))


IFRAME_RE = re.compile(r'<iframe[^>]+src=["\']([^"\']+)["\']', re.I)


# A page that carries one of these builds its video inside the site's own player and
# hands out no file link: the player is the only way in, and we do not run it.
PLAYER_LIBS = ("jwplayer", "hls.js", "video.js", "videojs", "shaka-player", "plyr",
               "flowplayer", "clappr", "/api/stream", "mediaelement")


PLAYER_HINT = ("youtube.com/embed/", "youtube-nocookie.com/embed/", "player.vimeo.com/",
               "dailymotion.com/embed/", "facebook.com/plugins/video", "ok.ru/videoembed",
               "player.twitch.tv", "streamable.com/e/", "drive.google.com/file", "/embed/")


PAGE_BUDGET = 35          # seconds the whole fallback may take, worst case


def _bbc_media(vpid):
    """BBC's own media selector: the playlist behind a /watch/ or /av-embeds/ page."""
    try:
        data = _http_json(BBC_API % vpid, timeout=20)
    except Exception as e:  # noqa: BLE001
        log.warning("bbc mediaselector failed: %s", e)
        return ""
    best = None
    for m in data.get("media") or []:
        if (m.get("kind") or "") != "video":
            continue
        for c in m.get("connection") or []:
            href = c.get("href") or ""
            if href.startswith("https://"):
                score = int(m.get("bitrate") or 0)
                if best is None or score > best[0]:
                    best = (score, href)
    return best[1] if best else ""


def _text_of(raw, encoding=""):
    """A body as text, decompressed if the server compressed it anyway."""
    enc = str(encoding or "").lower()
    if raw[:2] == b"\x1f\x8b" or "gzip" in enc:
        try:
            raw = gzip.decompress(raw)
        except Exception:  # noqa: BLE001
            pass
    elif raw[:1] == b"\x78" or "deflate" in enc:
        try:
            raw = zlib.decompress(raw)
        except Exception:  # noqa: BLE001
            pass
    return raw.decode("utf-8", "replace")


def _get_text(url, referer="", timeout=20, limit=2000000, headers=None):
    """Fetch a page as text, through the URL guard (scheme, address, every redirect hop)."""
    headers = dict(headers or {})
    if referer:
        headers["Referer"] = referer
    cap = min(int(limit), URL_MAX_BYTES)          # no page may exceed the global ceiling
    try:
        with http_fetch(url, timeout=timeout, headers=headers, limit=cap) as resp:
            raw = resp.read(cap)
            return _text_of(raw, resp.headers.get("Content-Encoding") or "")
    except ValueError:
        raise                           # blocked address: the caller must tell the user
    except Exception as e:  # noqa: BLE001
        log.info("page fetch %s -> %s", url[:90], str(e)[:150])
        return ""


def master_variants(url, headers=None, timeout=8):
    """The qualities a master playlist offers, biggest first.

    yt-dlp hands back one format for a master, not one per variant, so a page lane
    that resolves a master has no quality list to show and the picker never appears.
    This reads the master itself: one row per #EXT-X-STREAM-INF, with the height, the
    bandwidth, the codec family and the variant's own URL.
    """
    try:
        text = _get_text(url, timeout=timeout, headers=headers)
    except Exception:  # noqa: BLE001
        return []
    if "#EXT-X-STREAM-INF" not in (text or ""):
        return []
    lines = text.splitlines()
    out, seen = [], set()
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        attrs = dict(re.findall(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line))
        nxt = ""
        for follow in lines[i + 1:]:
            if follow.strip() and not follow.strip().startswith("#"):
                nxt = follow.strip()
                break
        if not nxt:
            continue
        res = re.search(r"x(\d+)", attrs.get("RESOLUTION", ""))
        codecs = attrs.get("CODECS", "").strip('"').lower()
        try:                            # average is what the file really costs
            tbr = int(float(attrs.get("AVERAGE-BANDWIDTH")
                            or attrs.get("BANDWIDTH") or 0))
        except ValueError:
            tbr = 0
        row = {"h": int(res.group(1)) if res else 0,
               "url": urllib.parse.urljoin(url, nxt), "tbr": tbr,
               "codec": "av1" if "av01" in codecs else ("h264" if "avc1" in codecs else "")}
        if row["url"] in seen:
            continue
        seen.add(row["url"])
        out.append(row)
    out.sort(key=lambda r: (-r["h"], -r["tbr"]))
    return out


def _media_candidates(page, base):
    """Every media-looking URL in the html, best kind first (mp4 before webm before playlist)."""
    text = page.replace("\\/", "/").replace("\\u0026", "&")
    seen, out = set(), []
    for m in MEDIA_ANY.finditer(text):
        raw = m.group(1) or m.group(0)
        u = html_lib.unescape(raw).strip().strip("\"'")
        if not u:
            continue
        u = urllib.parse.urljoin(base, u)
        if not u.startswith(("http://", "https://")):
            continue
        low = u.lower()
        if any(bad in low for bad in MEDIA_SKIP) or u in seen:
            continue
        seen.add(u)
        score = 0
        path = low.split("?")[0]
        for ext, val in MEDIA_SCORE:
            if path.endswith("." + ext):
                score = val
                break
        out.append((score, u))
    out.sort(key=lambda t: -t[0])
    return [u for _, u in out]


def _media_ok(url, timeout=6, min_bytes=150000):
    """A playlist has no size to check; a file must say it is video/audio and not tiny."""
    if url_problem(url):
        return False                   # a page may not point us at the host's own network
    if url.lower().split("?")[0].endswith((".m3u8", ".mp3", ".m4a")):
        return True
    try:
        with open_url(url, timeout=timeout, method="HEAD") as r:
            ctype = (r.headers.get("Content-Type") or "").lower()
            clen = int(r.headers.get("Content-Length") or 0)
    except urllib.error.HTTPError as e:
        return False if 400 <= e.code < 500 else True   # a 4xx is a dead link, not a maybe
    except Exception:  # noqa: BLE001
        return True          # can't tell: let yt-dlp try it
    if ctype.startswith(("video/", "audio/")):
        return clen == 0 or clen > min_bytes
    if ctype.startswith(("application/vnd.apple.mpegurl", "application/x-mpegurl",
                         "application/dash+xml")):
        return True      # a playlist only points at the file, so it has no size of its own
    return False


def _find_media(page, base, deadline, tries=3):
    """Specific patterns first, then the generic sweep with a light type/size check."""
    for pat in MEDIA_PATS:
        for mm in re.finditer(pat, page):
            u = urllib.parse.urljoin(base, html_lib.unescape(mm.group(1)).replace("\\/", "/"))
            if u.startswith("http"):
                return u
    for u in _media_candidates(page, base)[:max(tries, 1)]:
        if time.time() > deadline:
            return ""
        if _media_ok(u):
            return u
    return ""


def page_routes(url, deadline=None, headers=None, page=""):
    """Read the page once and collect every media URL we can justify, best guess first.

    `page` is the html itself, for when something else already fetched it (a reader
    service, when the site refuses this host). Nothing else changes: the same scan
    runs on the same text.
    """
    deadline = deadline or (time.time() + PAGE_BUDGET)
    if not page:
        page = _get_text(url, timeout=20, headers=headers)
    if not page:
        return {"title": "", "dur": 0, "routes": [], "size": 0, "head": "",
                "initials": False, "sources": 0, "script": 0, "gate": "", "player": "",
                "page": ""}
    title = ""
    m = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', page)
    if m:
        title = html_lib.unescape(m.group(1)).strip()[:120]
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
        if m:
            title = re.sub(r"\s+", " ", html_lib.unescape(m.group(1))).strip()[:120]
    dur = 0
    m = re.search(r'"duration"\s*:\s*"?PT(?:(\d+)M)?(?:(\d+)S)?"?', page)
    if m:
        dur = int(m.group(1) or 0) * 60 + int(m.group(2) or 0)
    if not dur:
        m = re.search(r'"duration"\s*:\s*"?(\d{1,6})(?:\.\d+)?"?', page)
        if m and 3 < int(m.group(1)) < 7200:
            dur = int(m.group(1))
    routes, seen = [], set()

    def add(route, media):
        if media and media not in seen:
            seen.add(media)
            routes.append((route, media))

    m = re.search(r'"versionId":"(p[0-9a-z]{6,})"', page)
    if m:
        add("bbc", _bbc_media(m.group(1)))
    if "xhcdn" in page or '"sources"' in page or "window.initials" in page:
        try:                            # some pages ship the stream url as a token, not a url
            import xhdecipher
            found = list(xhdecipher.urls_in(page, limit=4))
            # h264 before av1: the first route is the default, and a phone that cannot
            # decode av1 should not get it by accident
            found.sort(key=lambda u: 1 if "av1" in u.lower() else 0)
            for u in found:
                add("token", u)
        except Exception as e:  # noqa: BLE001
            log.info("token decode skipped :: %s", str(e)[:120])
    for pat in MEDIA_PATS:
        hit = ""
        for mm in re.finditer(pat, page):
            u = urllib.parse.urljoin(url, html_lib.unescape(mm.group(1)).replace("\\/", "/"))
            if u.startswith("http"):
                hit = u
                break
        if hit:
            add("pattern", hit)
            break
    frames = [urllib.parse.urljoin(url, html_lib.unescape(f)) for f in IFRAME_RE.findall(page)]
    frames = [f for f in frames if f.startswith("http")
              and not any(bad in f.lower() for bad in MEDIA_SKIP)]
    for f in frames[:2]:
        if time.time() > deadline:
            break
        if any(h in f.lower() for h in PLAYER_HINT):
            add("iframe", f)
            break
        try:
            inner = _get_text(f, referer=url, timeout=10)
        except Exception as e:  # noqa: BLE001
            log.info("iframe fetch failed %s :: %s", f[:80], str(e)[:120])
            continue
        if not inner:
            continue
        m = re.search(r'"versionId":"(p[0-9a-z]{6,})"', inner)
        if m:
            add("iframe", _bbc_media(m.group(1)))
        hit = _find_media(inner, f, deadline)
        if hit:
            add("iframe", hit)
    for u in _media_candidates(page, url)[:3]:
        if time.time() > deadline:
            break
        if u.lower().split("?")[0].endswith((".mp3", ".m4a")):
            continue                      # an audio file is not the video he asked for
        if _media_ok(u):
            add("generic", u)
            break
    # Last: the publisher's own structured data. Some sites name the stream only in
    # JSON-LD, with no file extension to spot in the html, so the scan above misses
    # it. Lowest priority, and only a URL the guard allows. Idea from his file.
    for blob in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>',
                           page, re.S | re.I):
        try:
            data = json.loads(blob.strip())
        except Exception:  # noqa: BLE001
            continue
        for obj in (data if isinstance(data, list) else [data]):
            if not isinstance(obj, dict):
                continue
            for key in ("contentUrl", "embedUrl"):
                cand = obj.get(key)
                if not isinstance(cand, str) or not cand.strip():
                    continue
                full = urllib.parse.urljoin(url, cand.strip())
                if full.startswith(("http://", "https://")) and not url_problem(full):
                    add("jsonld", full)
            name = obj.get("name")
            if not title and isinstance(name, str) and name.strip():
                title = name.strip()[:120]
    # The site answered and its video lives inside its own player: a library it loads,
    # an /api/stream call it makes, or a second page we opened and got nothing out of.
    # That is a different story from a site that broke or never answered.
    player = ""
    if not routes:
        low = page.lower()
        for lib in PLAYER_LIBS:
            if lib in low:
                player = lib
                break
        if not player and frames:
            try:
                player = "iframe " + urllib.parse.urlsplit(frames[0]).netloc
            except Exception:  # noqa: BLE001
                player = "iframe"
    return {"title": title, "dur": dur, "routes": routes, "size": len(page),
            "head": page[:300],
            # what the body itself looks like: a page can arrive with its player
            # config missing, and these three numbers are how that is told apart
            # from a page that never had one.
            "initials": "window.initials" in page,
            "sources": page.count('"sources"'),
            "script": page.count("<script"),
            # the site's own age gate: a placeholder where the player should be, and
            # a null player config. Nothing is broken on our side when this is set.
            "gate": "age" if ("avPlaceholderComponent" in page
                               or '"xplayerSettings":null' in page
                               or '"xplayerSettings": null' in page) else "",
            "player": player,
            "page": page}
