"""One small file per site: which hosts it answers for, and how to resolve them.

Adding a site is adding a file in sites/, not editing the engine:

    sites/youtube.json
    {
      "id": "youtube",
      "name": "يوتيوب",
      "hosts": ["youtube.com", "youtu.be"],
      "lanes": ["ytdlp", "page"],        # optional: default is all three lanes
      "ydl_args": ["--extractor-args", "youtube:player_client=android"],
      "cookies": "required",             # required | optional | no
      "note": "بيحتاج جلسة يوتيوب للفيديوهات المقفولة",
      "verified": "2026-12-08"
    }

Every file is validated on load. A broken one is skipped with a logged reason
and the bot keeps working with the rest, so a typo in one site can never take
the downloader down. `sites/_template.json` is the starting point to copy.
"""
import json
import logging
import os
import threading
import urllib.parse

log = logging.getLogger(__name__)

SITES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sites")
LANES = ("ytdlp", "page", "gallery")
COOKIES = ("required", "optional", "no")

_cache = {"stamp": None, "sites": {}, "errors": []}
_lock = threading.Lock()


def validate(entry):
    """Everything that must be true before a site file is trusted."""
    errs = []
    if not isinstance(entry, dict):
        return ["not a JSON object"]
    if not str(entry.get("id") or "").strip():
        errs.append("id is missing")
    if not str(entry.get("name") or "").strip():
        errs.append("name is missing")
    hosts = entry.get("hosts")
    if not isinstance(hosts, list) or not [h for h in hosts if str(h).strip()]:
        errs.append("hosts must be a non-empty list")
    lanes = entry.get("lanes")
    if lanes is not None:
        if not isinstance(lanes, list) or not lanes:
            errs.append("lanes must be a non-empty list")
        else:
            bad = [x for x in lanes if x not in LANES]
            if bad:
                errs.append("unknown lane(s): %s (known: %s)"
                            % (", ".join(map(str, bad)), ", ".join(LANES)))
    if entry.get("cookies") is not None and entry.get("cookies") not in COOKIES:
        errs.append("cookies must be one of %s" % ", ".join(COOKIES))
    posts = entry.get("post")
    if posts is not None:
        if not isinstance(posts, list) or not posts:
            errs.append("post must be a non-empty list")
        else:
            for i, item in enumerate(posts):
                if not isinstance(item, dict):
                    errs.append("post[%d] must be an object" % i)
                elif not str(item.get("path") or "").startswith("/"):
                    errs.append("post[%d] needs a path that starts with /" % i)
                elif not isinstance(item.get("body") or {}, dict):
                    errs.append("post[%d].body must be an object" % i)
    args = entry.get("ydl_args")
    if args is not None and not (isinstance(args, list) and all(isinstance(a, str) for a in args)):
        errs.append("ydl_args must be a list of strings")
    return errs


def _stamp():
    try:
        names = sorted(os.listdir(SITES_DIR))
    except OSError:
        return None
    out = []
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            out.append((name, os.path.getmtime(os.path.join(SITES_DIR, name))))
        except OSError:
            continue
    return tuple(out)


def load(force=False):
    """Every valid site, keyed by id. Cached until a file on disk changes."""
    stamp = _stamp()
    with _lock:
        if not force and _cache["stamp"] == stamp:
            return _cache["sites"]
        sites, errors = {}, []
        for name, _mtime in (stamp or ()):
            if name.startswith("_"):
                continue                      # the template and anything private
            path = os.path.join(SITES_DIR, name)
            try:
                with open(path, encoding="utf-8") as fh:
                    entry = json.load(fh)
            except Exception as e:  # noqa: BLE001
                errors.append((name, "cannot read: %s" % str(e)[:80]))
                continue
            errs = validate(entry)
            if errs:
                errors.append((name, "; ".join(errs)))
                continue
            entry = dict(entry)
            entry["hosts"] = [str(h).strip().lower().lstrip(".")
                              for h in entry["hosts"] if str(h).strip()]
            entry.setdefault("cookies", "optional")
            entry.setdefault("ydl_args", [])
            sites[entry["id"]] = entry
        for name, why in errors:
            log.warning("site file %s skipped: %s", name, why)
        _cache.update({"stamp": stamp, "sites": sites, "errors": errors})
        return sites


def all_sites():
    return load()


def errors():
    load()
    return list(_cache["errors"])


def _host(url):
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower().strip(".")
    except Exception:  # noqa: BLE001
        return ""


def find(url):
    """The site whose host matches this link, longest host winning, or None."""
    host = _host(url)
    if not host:
        return None
    best, best_len = None, -1
    for entry in load().values():
        for h in entry["hosts"]:
            if (host == h or host.endswith("." + h)) and len(h) > best_len:
                best, best_len = entry, len(h)
    return best


def name_for(url):
    """The Arabic name for the site, or "" when it is not in the registry."""
    return (find(url) or {}).get("name") or ""


def lanes_for(url):
    """Which lanes to try: a list, or None meaning all of them (the default)."""
    return (find(url) or {}).get("lanes")


DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def ua_for(url):
    """A per-site fetch user agent, or "" to use the bot's own."""
    row = find(url) or {}
    return DESKTOP_UA if str(row.get("fetch_ua") or "").lower() == "desktop" else ""


MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 "
             "Mobile/15E148 Safari/604.1")


def fallback_ua(url):
    """A second agent to try when the first one gets an empty shell, or ""."""
    row = find(url) or {}
    return MOBILE_UA if str(row.get("fallback_ua") or "").lower() == "mobile" else ""


def alt_urls(url):
    """The same page on the site's own other domains, in the order its site file lists them."""
    row = find(url) or {}
    hosts = row.get("alt_hosts") or []
    if not hosts:
        return []
    try:
        parts = urllib.parse.urlsplit(url)
    except Exception:  # noqa: BLE001
        return []
    if not parts.path or parts.path == "/":
        return []
    out = []
    for h in list(hosts)[:3]:
        h = str(h or "").strip().strip(".")
        if not h:
            continue
        out.append(urllib.parse.urlunsplit(
            (parts.scheme or "https", h, parts.path, parts.query, "")))
    return out


def ydl_args_for(url):
    return list((find(url) or {}).get("ydl_args") or [])


def cookies_for(url):
    return (find(url) or {}).get("cookies") or "optional"


def note_for(url):
    return (find(url) or {}).get("note") or ""
