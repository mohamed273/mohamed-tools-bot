"""Per-user settings on disk: the defaults, the validation, and the cycle buttons.

Moved out of bot.py without changes. The screens that render these settings
stay in bot.py; this module only reads, validates and writes them.
"""
import json
import logging
import os

log = logging.getLogger(__name__)

PL_CHOICES = (3, 5, 10, 20)

ST_DIR = ""                        # bot sets this at import: <WORK>/settings
ST_PAGES = (8, 12, 20)
ST_DEFAULTS = {"watch": True, "group_reply": False, "photo_video": True, "ai": True,
               "page": 8, "youtube": True, "ytjs": False, "plmax": 5}
ST_LABELS = (("watch", "🔔 تنبيه السعر"),
             ("group_reply", "💬 الرد على الجروبات"), ("photo_video", "🎬 الفيديو من الصور"),
             ("ai", "🤖 الذكاء الاصطناعي"))
ST_KEYS = tuple(ST_DEFAULTS)


def _st_path(uid):
    return os.path.join(ST_DIR, "%d.json" % int(uid))


def st_load(uid):
    """Always returns a full, sane dict: missing file or junk never crashes."""
    d = dict(ST_DEFAULTS)
    p = _st_path(uid)
    try:
        with open(p, encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return d
    except Exception as e:  # noqa: BLE001
        log.warning("settings unreadable, using defaults: %s", e)
        try:
            os.replace(p, p + ".bad")
        except Exception:  # noqa: BLE001
            pass
        return d
    if not isinstance(raw, dict):
        return d
    for k in ST_DEFAULTS:
        if k not in raw:
            continue
        v = raw[k]
        if k in ("page", "plmax"):
            try:
                v = int(v)
            except (TypeError, ValueError):
                continue
            if k == "page" and v not in ST_PAGES:
                continue
            if k == "plmax" and v not in PL_CHOICES:
                continue
        else:
            v = bool(v)
        d[k] = v
    return d


def st_save(uid, d):
    try:
        os.makedirs(ST_DIR, exist_ok=True)
        tmp = _st_path(uid) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False)
        os.replace(tmp, _st_path(uid))
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("settings save failed: %s", e)
        return False


def st_on(uid, key):
    return bool(st_load(uid).get(key, ST_DEFAULTS.get(key)))


def st_toggle(uid, key):
    d = st_load(uid)
    if key not in ST_KEYS:
        return d
    d[key] = not bool(d.get(key))
    st_save(uid, d)
    return d


def st_page(uid):
    try:
        return int(st_load(uid).get("page") or 8)
    except Exception:  # noqa: BLE001
        return 8


def st_cycle_page(uid):
    d = st_load(uid)
    try:
        i = ST_PAGES.index(int(d.get("page") or 8))
    except ValueError:
        i = 0
    d["page"] = ST_PAGES[(i + 1) % len(ST_PAGES)]
    st_save(uid, d)
    return d["page"]


def pl_max(uid):
    """How many items of a playlist he wants by default."""
    try:
        n = int(st_load(uid).get("plmax") or 5)
    except Exception:  # noqa: BLE001
        n = 5
    return n if n in PL_CHOICES else 5


def st_cycle_pl(uid):
    d = st_load(uid)
    try:
        cur = int(d.get("plmax") or 5)
    except Exception:  # noqa: BLE001
        cur = 5
    order = list(PL_CHOICES)
    nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else order[1]
    d["plmax"] = nxt
    st_save(uid, d)
    return nxt
