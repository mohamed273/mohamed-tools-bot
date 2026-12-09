"""The ops log: one line per finished job, plus the counts the stats screen shows.

Moved out of bot.py without changes. It owns the file and the rotation; the
screen that renders it stays in bot.py, because that one needs the Arabic
formatters and the engine and memory figures.
"""
import json
import os
import time


OPS_FILE = ""                      # bot sets this at import: <WORK>/ops.jsonl
OPS_KEEP = 2000


def ops_log(kind, ok=True, secs=0.0, note=""):
    """One line per finished job. Never raises: the bot must not fail over its own diary."""
    try:
        rec = {"t": int(time.time()), "k": str(kind)[:40], "ok": bool(ok),
               "s": round(float(secs or 0), 2), "n": str(note or "")[:200]}
        with open(OPS_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if os.path.getsize(OPS_FILE) > 400 * 1024:
            with open(OPS_FILE, encoding="utf-8") as fh:
                keep = fh.readlines()[-OPS_KEEP:]
            with open(OPS_FILE, "w", encoding="utf-8") as fh:
                fh.writelines(keep)
    except Exception:  # noqa: BLE001
        pass


def ops_read(limit=400):
    out = []
    try:
        with open(OPS_FILE, encoding="utf-8") as fh:
            for line in fh.readlines()[-limit:]:
                try:
                    out.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    continue
    except Exception:  # noqa: BLE001
        pass
    return out


def ops_stats(days=7):
    """Counts per kind for the window, plus the raw rows."""
    since = time.time() - days * 86400
    rows = [r for r in ops_read() if r.get("t", 0) >= since]
    per = {}
    for r in rows:
        d = per.setdefault(str(r.get("k") or "?"), {"ok": 0, "fail": 0, "secs": 0.0})
        d["ok" if r.get("ok") else "fail"] += 1
        d["secs"] += float(r.get("s") or 0)
    return per, rows
