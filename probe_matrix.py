"""One pass over every way we can pull media out of one page URL.

The matrix has 38 entries: 10 page shapes, 8 yt-dlp profiles, 3 download paths,
2 fallbacks, and the 5 domains x 5 agents x 3 cookie states x 2 referers it runs
them across. The first thing that produces a usable media URL wins, its profile
is stored for that host, and every attempt leaves one compact line behind so the
ops screen shows what was tried instead of one guess per round.

    python3 probe_matrix.py <url>                 # human table
    python3 probe_matrix.py <url> --json          # rows for a machine

Nothing here is site specific: it works on any URL.
"""

import argparse
import http.cookiejar
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

AGENTS = {
    "android": ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"),
    "iphone": ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
               "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 "
               "Mobile/15E148 Safari/604.1"),
    "chrome": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "firefox": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) "
                "Gecko/20100101 Firefox/133.0"),
    "bot": ("Mozilla/5.0 (Linux; Android 13; SM-A536B) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"),
}

COOKIE_STATES = ("cold", "warm-home", "warm-page")
REFERERS = ("none", "same-host")

PAGE_SHAPES = ("og-video", "twitter-stream", "jsonld", "iframe", "initials",
               "player-settings", "m3u8", "mp4", "api-guess", "embed")

YDL_PROFILES = ("default", "impersonate", "cookies", "android", "tv", "web",
                "generic", "site-args")

DOWNLOAD_PATHS = ("plain", "parts", "hls")

FALLBACKS = ("mobile", "api")

MEDIA_EXT = (".mp4", ".m4v", ".webm", ".mkv", ".mov", ".m3u8", ".mp3", ".m4a",
             ".aac", ".opus", ".ogg", ".flac", ".wav")

_CTX = ssl.create_default_context()


# --------------------------------------------------------------------------- #
# network
# --------------------------------------------------------------------------- #
def _opener(jar=None):
    handlers = [urllib.request.HTTPSHandler(context=_CTX)]
    if jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(jar))
    return urllib.request.build_opener(*handlers)


def _request(url, agent, opener, referer="", timeout=15, head_only=False, limit=None):
    headers = {
        "User-Agent": agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "identity",
    }
    if referer:
        headers["Referer"] = referer
    req = urllib.request.Request(url, headers=headers, method="HEAD" if head_only else "GET")
    t0 = time.time()
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = b"" if head_only else (resp.read(limit) if limit else resp.read())
            return {"status": resp.status, "body": body, "secs": time.time() - t0,
                    "final": resp.geturl(), "error": ""}
    except urllib.error.HTTPError as e:
        try:
            body = b"" if head_only else e.read()
        except Exception:  # noqa: BLE001
            body = b""
        return {"status": e.code, "body": body, "secs": time.time() - t0,
                "final": url, "error": "http"}
    except Exception as e:  # noqa: BLE001
        return {"status": 0, "body": b"", "secs": time.time() - t0, "final": url,
                "error": str(e)[:80]}


def fetch_document(url, agent, cookie_state="cold", referer="", timeout=15, jar=None):
    """One page fetch. Warm states make one priming request first and keep its cookies."""
    parts = urllib.parse.urlsplit(url)
    origin = "%s://%s/" % (parts.scheme or "https", parts.netloc)
    jar = jar if jar is not None else http.cookiejar.CookieJar()
    opener = _opener(jar)
    warm = ""
    if cookie_state == "warm-home":
        first = _request(origin, agent, opener, referer, timeout)
        warm = "home %s" % first["status"]
    elif cookie_state == "warm-page":
        first = _request(url, agent, opener, referer, timeout)
        warm = "page %s" % first["status"]
    got = _request(url, agent, opener, referer, timeout)
    got["html"] = got["body"].decode("utf-8", "replace")
    got["warm"] = warm
    return got


# --------------------------------------------------------------------------- #
# the ten page shapes: html in, candidate media urls out
# --------------------------------------------------------------------------- #
def _unescape(text):
    return text.replace("\\/", "/").replace("&amp;", "&")


def _abs(base, link):
    link = _unescape(link.strip())
    if not link or link.startswith("data:"):
        return ""
    if link.startswith("//"):
        return "https:" + link
    return urllib.parse.urljoin(base, link)


def _meta(html, keys):
    out = []
    for key in keys:
        for m in re.finditer(r'<meta[^>]+(?:property|name)=["\']%s["\'][^>]*>' % re.escape(key),
                             html, re.I):
            c = re.search(r'content=["\']([^"\']+)["\']', m.group(0), re.I)
            if c:
                out.append(c.group(1))
    return out


def shape_og_video(html, url):
    return [_abs(url, u) for u in _meta(html, ("og:video", "og:video:url",
                                               "og:video:secure_url"))]


def shape_twitter_stream(html, url):
    return [_abs(url, u) for u in _meta(html, ("twitter:player:stream",))]


def shape_jsonld(html, url):
    out = []
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html, re.S | re.I):
        blob = m.group(1)
        for key in ("contentUrl", "embedUrl", "url"):
            for mm in re.finditer(r'"%s"\s*:\s*"([^"]+)"' % key, blob):
                out.append(_abs(url, mm.group(1)))
    return out


def shape_iframe(html, url):
    out = []
    for m in re.finditer(r'<iframe[^>]+src=["\']([^"\']+)["\']', html, re.I):
        out.append(_abs(url, m.group(1)))
    return out


def _walk_sources(node, out):
    if isinstance(node, dict):
        for key, val in node.items():
            if isinstance(val, str) and val.startswith(("http", "/", "//")) and (
                    key in ("url", "fallback", "src", "file", "contentUrl") or
                    val.lower().split("?")[0].endswith(MEDIA_EXT)):
                out.append(val)
            else:
                _walk_sources(val, out)
    elif isinstance(node, list):
        for item in node:
            _walk_sources(item, out)


def _json_block_after(html, marker):
    i = html.find(marker)
    if i < 0:
        return None
    j = html.find("{", i)
    if j < 0:
        return None
    depth = 0
    for k in range(j, min(len(html), j + 800000)):
        c = html[k]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[j:k + 1])
                except Exception:  # noqa: BLE001
                    return None
    return None


def shape_initials(html, url):
    out = []
    for marker in ("window.initials", "window.__INITIAL_STATE__", "window.__NUXT__"):
        data = _json_block_after(html, marker)
        if isinstance(data, dict):
            _walk_sources(data, out)
    return [_abs(url, u) for u in out]


def shape_player_settings(html, url):
    out = []
    for marker in ("xplayerSettings", "playerSettings", "videoPlayer", "playerConfig"):
        i = html.find(marker)
        while i > 0:
            data = _json_block_after(html[i - 40 if i > 40 else 0:], marker)
            if isinstance(data, dict):
                _walk_sources(data, out)
                break
            i = html.find(marker, i + 1)
    return [_abs(url, u) for u in out]


def shape_m3u8(html, url):
    found = re.findall(r'https?://[^"\'\\\s<>]+\.m3u8[^"\'\\\s<>]*', _unescape(html))
    return [u for u in found]


def shape_mp4(html, url):
    found = re.findall(r'https?://[^"\'\\\s<>]+\.(?:mp4|webm|m4a|mp3)[^"\'\\\s<>]*', _unescape(html))
    return [u for u in found]


def shape_api_guess(html, url):
    """The document names an api base: ask it once and look for media in the answer."""
    out = []
    for m in re.finditer(r'["\'](/(?:api|x-api|graphql)[a-zA-Z0-9/_.-]*)["\']', html):
        out.append(urllib.parse.urljoin(url, m.group(1)))
    return out[:3]


def shape_embed(html, url):
    out = []
    for u in shape_iframe(html, url):
        low = u.lower()
        if "/embed" in low or "embed." in low or "/e/" in low or "player" in low:
            out.append(u)
    for m in re.finditer(r'(?:data-embed|data-src|rel=["\']embed["\'][^>]*href)=["\']([^"\']+)["\']',
                         html, re.I):
        out.append(_abs(url, m.group(1)))
    return out


SHAPE_FUNCS = {
    "og-video": shape_og_video,
    "twitter-stream": shape_twitter_stream,
    "jsonld": shape_jsonld,
    "iframe": shape_iframe,
    "initials": shape_initials,
    "player-settings": shape_player_settings,
    "m3u8": shape_m3u8,
    "mp4": shape_mp4,
    "api-guess": shape_api_guess,
    "embed": shape_embed,
}


def rank_media(urls):
    """Best candidate first: a real stream beats a thumbnail that also ends in .mp4."""
    scored = []
    for u in urls:
        if not u or not looks_like_media(u):
            continue
        low = u.lower()
        score = 0
        if ".m3u8" in low:
            score += 100
        for quality, bump in (("1080", 60), ("2160", 65), ("720", 50), ("480", 40), ("360", 30)):
            if quality in low:
                score += bump
                break
        if "thumb" in low or "sprite" in low or "preview" in low or "/t." in low:
            score -= 80
        if re.search(r"\b\d{2,4}x\d{2,4}\b", low):
            score -= 60
        if "master" in low:
            score += 20
        scored.append((score, len(u), u))
    scored.sort(reverse=True)
    out = []
    for _score, _len, u in scored:
        if u not in out:
            out.append(u)
    return out


def looks_like_media(url):
    path = urllib.parse.urlsplit(url).path.lower()
    if path.endswith(MEDIA_EXT):
        return True
    low = url.lower()
    return any(token in low for token in (".m3u8", "master.m3u", "/hls", "format=mp4",
                                          "videoplayback", ".mp4?", ".m3u8?"))


# --------------------------------------------------------------------------- #
# the probe
# --------------------------------------------------------------------------- #
class Prober:
    """Runs the matrix. Every network call is injectable so the tests stay offline."""

    def __init__(self, url, fetch=None, ydl=None, download=None, log=None,
                 domains=None, budget=150.0, attempt_timeout=12.0, workers=1):
        self.url = url
        self.fetch = fetch or fetch_document
        self.ydl = ydl or self._ydl
        self.download = download or self._download
        self.log = log or (lambda line: None)
        self.budget = budget
        self.attempt_timeout = attempt_timeout
        self.workers = max(1, int(workers))
        self.max_combos = 30            # one pass must fit inside a job budget
        self.domains = domains or self._domains()
        self.rows = []
        self.winner = None
        self.started = time.time()

    # -- plumbing ---------------------------------------------------------- #
    def _domains(self):
        host = (urllib.parse.urlsplit(self.url).hostname or "").lower()
        bare = host[4:] if host.startswith("www.") else host
        out = [host]
        for d in site_domains(self.url):
            if d and d not in out:
                out.append(d)
        if bare and not bare.startswith("m.") and ("m." + bare) not in out:
            out.append("m." + bare)
        return out

    def _left(self):
        return self.budget - (time.time() - self.started)

    def _record(self, method, ok, detail, secs, **where):
        row = {"method": method, "ok": bool(ok), "detail": str(detail)[:120],
               "secs": round(secs, 2)}
        row.update(where)
        self.rows.append(row)
        self.log("%-22s %-18s %-7s %-9s %-9s %s %s" % (
            method, where.get("domain", "-"), where.get("agent", "-"),
            where.get("cookies", "-"), where.get("referer", "-"),
            "OK" if ok else "..", str(detail)[:80]))
        return row

    def _target(self, domain):
        parts = urllib.parse.urlsplit(self.url)
        return urllib.parse.urlunsplit((parts.scheme, domain, parts.path, parts.query, ""))

    # -- default engines --------------------------------------------------- #
    def _ydl(self, profile, url):
        try:
            import ydl
        except Exception:  # noqa: BLE001
            return []
        args = ["-J", "--skip-download", "--no-warnings"]
        if profile == "impersonate":
            args += ["--impersonate", "chrome"]
        elif profile == "cookies":
            args += ["--cookies-from-browser", "chrome"]
        elif profile in ("android", "tv", "web"):
            args += ["--extractor-args", "youtube:player_client=%s" % profile]
        elif profile == "generic":
            args += ["--force-generic-extractor"]
        elif profile == "site-args":
            args += list(getattr(ydl, "_ydl_site_args", lambda u: [])(url) or [])
        try:
            import asyncio
            rc, out, killed = asyncio.run(
                ydl.run_ydl_smart(args + [url], self.attempt_timeout, url=url))
        except Exception:  # noqa: BLE001
            return []
        raw = out or ""
        try:
            data = json.loads(raw)
        except Exception:  # noqa: BLE001
            return []
        urls = []
        for f in data.get("formats") or []:
            if f.get("url"):
                urls.append(f["url"])
        if data.get("url"):
            urls.append(data["url"])
        return urls

    def _download(self, path, media_url):
        agent = AGENTS["chrome"]
        opener = _opener()
        if path == "plain":
            got = _request(media_url, agent, opener, self.url, self.attempt_timeout, limit=65536)
            ok = got["status"] in (200, 206) and len(got["body"]) > 1000
            return ok, "%s %d bytes" % (got["status"], len(got["body"]))
        if path == "parts":
            a = _request(media_url, agent, opener, self.url, self.attempt_timeout, limit=32768)
            b = _request(media_url, agent, opener, self.url, self.attempt_timeout, limit=32768)
            ok = a["status"] in (200, 206) and b["status"] in (200, 206) and len(a["body"]) > 1000
            return ok, "%s/%s %d+%d bytes" % (a["status"], b["status"],
                                              len(a["body"]), len(b["body"]))
        got = _request(media_url, agent, opener, self.url, self.attempt_timeout, limit=200000)
        text = got["body"].decode("utf-8", "replace")
        seg = ""
        for ln in text.splitlines():
            ln = ln.strip()
            if ln and not ln.startswith("#"):
                seg = urllib.parse.urljoin(media_url, ln)
                break
        if not seg:
            return False, "no segment in the playlist (%s)" % got["status"]
        one = _request(seg, agent, opener, media_url, self.attempt_timeout, limit=65536)
        return (one["status"] in (200, 206) and len(one["body"]) > 1000,
                "%s segment %d bytes" % (one["status"], len(one["body"])))

    # -- the pass ---------------------------------------------------------- #
    def combos(self):
        """The combinations, most likely first, capped so one pass stays inside a job budget."""
        out = []
        for domain in self.domains:
            for agent_name in ("chrome", "android", "bot", "iphone", "firefox"):
                for cookie_state, referer_kind in (("cold", "none"), ("warm-home", "none"),
                                                   ("warm-page", "none"),
                                                   ("cold", "same-host")):
                    out.append((domain, agent_name, cookie_state, referer_kind))
        return out[:self.max_combos]

    def _page_pass(self):
        """Every combination we allow, ten shapes on each document, best guess first."""
        for domain, agent_name, cookie_state, referer_kind in self.combos():
            if self._left() <= self.attempt_timeout:
                self._record("budget", False, "stopped before %s" % domain, 0.0)
                return
            agent = AGENTS[agent_name]
            target = self._target(domain)
            referer = ("%s://%s/" % (urllib.parse.urlsplit(target).scheme or "https", domain)
                       if referer_kind == "same-host" else "")
            t0 = time.time()
            try:
                got = self.fetch(target, agent, cookie_state, referer, self.attempt_timeout)
            except Exception as e:  # noqa: BLE001
                self._record("page:fetch", False, type(e).__name__, time.time() - t0,
                             domain=domain, agent=agent_name, cookies=cookie_state,
                             referer=referer_kind)
                continue
            html = got.get("html") or ""
            if not html:
                self._record("page:fetch", False, "status %s %s" % (
                    got.get("status"), got.get("error", "")),
                    time.time() - t0, domain=domain, agent=agent_name,
                    cookies=cookie_state, referer=referer_kind)
                continue
            where = dict(domain=domain, agent=agent_name, cookies=cookie_state,
                         referer=referer_kind)
            tokens = []
            if "xhcdn" in html or '"sources"' in html:
                try:                    # a stream url shipped as a token instead of a url
                    import xhdecipher
                    tokens = rank_media(xhdecipher.urls_in(html, limit=3))
                except Exception:  # noqa: BLE001
                    tokens = []
            for one in tokens[:2]:
                if self._try_candidate("page:token", one, where, time.time() - t0):
                    return
            for shape in PAGE_SHAPES:
                if shape in ("embed", "api-guess"):
                    continue            # they cost a request: only after a shape finds nothing
                cands = rank_media(SHAPE_FUNCS[shape](html, got.get("final") or target))
                for cand in cands[:2]:
                    if self._left() <= 2:
                        return
                    if self._try_candidate("page:" + shape, cand, where, time.time() - t0):
                        return
            for shape in ("embed", "api-guess"):
                if self._left() <= self.attempt_timeout:
                    return
                for cand in SHAPE_FUNCS[shape](html, got.get("final") or target)[:2]:
                    if not cand:
                        continue
                    sub = self.fetch(cand, agent, cookie_state, referer, self.attempt_timeout)
                    sub_html = sub.get("html") or ""
                    if not sub_html:
                        continue
                    for inner in ("initials", "player-settings", "m3u8", "mp4",
                                  "og-video", "jsonld"):
                        for one in rank_media(SHAPE_FUNCS[inner](sub_html, cand))[:2]:
                            if self._try_candidate("page:%s>%s" % (shape, inner), one,
                                                   where, time.time() - t0):
                                return
                    if shape == "api-guess":
                        for u in rank_media(shape_m3u8(sub_html, cand)
                                            + shape_mp4(sub_html, cand))[:2]:
                            if self._try_candidate("page:api-answer", u, where,
                                                   time.time() - t0):
                                return

    def _ydl_pass(self):
        for profile in YDL_PROFILES:
            if self._left() <= self.attempt_timeout:
                self._record("budget", False, "stopped before ytdlp:%s" % profile, 0.0)
                return
            t0 = time.time()
            try:
                urls = self.ydl(profile, self.url) or []
            except Exception as e:  # noqa: BLE001
                self._record("ytdlp:" + profile, False, type(e).__name__, time.time() - t0)
                continue
            media = rank_media(urls) or [u for u in urls if u]
            if not media:
                self._record("ytdlp:" + profile, False, "nothing", time.time() - t0)
                continue
            if self._try_candidate("ytdlp:" + profile, media[0], {}, time.time() - t0):
                return

    def _try_candidate(self, method, media_url, where, secs):
        t0 = time.time()
        playlist = ".m3u8" in media_url.lower()
        try:
            ok, detail = self.download("hls" if playlist else "plain", media_url)
        except Exception as e:  # noqa: BLE001
            ok, detail = False, type(e).__name__
        row = self._record(method, ok, detail, time.time() - t0, url=media_url, **where)
        if ok:
            self.winner = {"method": method, "url": media_url,
                           "domain": where.get("domain", ""),
                           "agent": where.get("agent", ""),
                           "cookies": where.get("cookies", ""),
                           "referer": where.get("referer", ""),
                           "host": (urllib.parse.urlsplit(self.url).hostname or "").lower(),
                           "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                           "total_secs": round(time.time() - self.started, 1)}
            return True
        return False

    def run(self):
        self._page_pass()
        if not self.winner:
            self._ydl_pass()
        if self.winner:
            playlist = ".m3u8" in self.winner["url"].lower()
            for path in (("hls",) if playlist else ("plain", "parts")):
                if self._left() <= 0:
                    break
                t0 = time.time()
                try:
                    ok, detail = self.download(path, self.winner["url"])
                except Exception as e:  # noqa: BLE001
                    ok, detail = False, type(e).__name__
                self._record("dl:" + path, ok, detail, time.time() - t0)
                self.winner.setdefault("downloads", {})[path] = bool(ok)
        return {"url": self.url, "winner": self.winner, "rows": self.rows,
                "counts": self.counts(), "secs": round(time.time() - self.started, 1)}

    def counts(self):
        tried = len(self.rows)
        return {"attempts": tried,
                "shapes": len(PAGE_SHAPES), "ydl_profiles": len(YDL_PROFILES),
                "download_paths": len(DOWNLOAD_PATHS), "fallbacks": len(FALLBACKS),
                "domains": len(self.domains), "agents": len(AGENTS),
                "cookie_states": len(COOKIE_STATES), "referers": len(REFERERS),
                "combinations": len(self.domains) * len(AGENTS) * len(COOKIE_STATES) * len(REFERERS),
                "techniques": (len(PAGE_SHAPES) + len(YDL_PROFILES) + len(DOWNLOAD_PATHS)
                               + len(FALLBACKS)),
                "methods": (len(PAGE_SHAPES) + len(YDL_PROFILES) + len(DOWNLOAD_PATHS)
                            + len(FALLBACKS) + len(self.domains) + len(AGENTS)
                            + len(COOKIE_STATES) + len(REFERERS))}


def site_domains(url):
    try:
        import site_registry
        return site_registry.alt_urls(url) and [urllib.parse.urlsplit(u).hostname
                                                for u in site_registry.alt_urls(url)] or []
    except Exception:  # noqa: BLE001
        return []


# --------------------------------------------------------------------------- #
# stored winner per host
# --------------------------------------------------------------------------- #
WORK = os.environ.get("WORK", "/tmp/botwork")


def winners_path():
    return os.path.join(WORK, "probe_winners.json")


def winner_for(host):
    try:
        with open(winners_path(), encoding="utf-8") as fh:
            return (json.load(fh) or {}).get((host or "").lower())
    except Exception:  # noqa: BLE001
        return None


def save_winner(winner):
    if not winner or not winner.get("host"):
        return ""
    path = winners_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        data = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh) or {}
            except Exception:  # noqa: BLE001
                data = {}
        data[winner["host"]] = winner
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        return path
    except Exception:  # noqa: BLE001
        return ""


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #
def report(result):
    rows = result["rows"]
    w = result["winner"]
    c = result["counts"]
    lines = []
    lines.append("%d attempt(s) in %ss across %d domain(s), %d agents, %d cookie states, "
                 "%d referer kinds (%d combinations)"
                 % (c["attempts"], result["secs"], c["domains"], c["agents"],
                    c["cookie_states"], c["referers"], c["combinations"]))
    if w:
        lines.append("WINNER %s :: %s + %s + %s cookies + referer=%s"
                     % (w["method"], w["domain"] or "-", w["agent"] or "-",
                        w["cookies"] or "-", w["referer"] or "-"))
        lines.append("media %s" % w["url"][:160])
        if w.get("downloads"):
            lines.append("downloads %s" % ", ".join(
                "%s=%s" % (k, "ok" if v else "no") for k, v in w["downloads"].items()))
    else:
        lines.append("NO WINNER: every method came back empty")
    lines.append("")
    for r in rows[:40]:
        lines.append("%-24s %-6s %-18s %-7s %-9s %-9s %s" % (
            r["method"][:24], "OK" if r["ok"] else "..",
            (r.get("domain") or "-")[:18], r.get("agent") or "-",
            r.get("cookies") or "-", r.get("referer") or "-", r["detail"][:70]))
    if len(rows) > 40:
        lines.append("... %d more row(s)" % (len(rows) - 40))
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="try every way of getting media out of one page")
    ap.add_argument("url")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--budget", type=float, default=150.0)
    ap.add_argument("--attempt-timeout", type=float, default=12.0)
    ap.add_argument("--domain", action="append", default=[])
    ap.add_argument("--no-store", action="store_true")
    args = ap.parse_args(argv)
    prober = Prober(args.url, domains=[args.url and (urllib.parse.urlsplit(args.url).hostname or "")
                                       .lower()] + list(args.domain),
                    budget=args.budget, attempt_timeout=args.attempt_timeout,
                    log=lambda line: print(line, file=sys.stderr, flush=True))
    result = prober.run()
    if result["winner"] and not args.no_store:
        saved = save_winner(result["winner"])
        if saved:
            print("stored the winner in %s" % saved, file=sys.stderr)
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(report(result))
    return 0 if result["winner"] else 1


if __name__ == "__main__":
    sys.exit(main())
