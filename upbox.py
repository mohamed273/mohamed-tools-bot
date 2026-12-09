"""Hand him a link when the file is bigger than the chat allows.

Telegram's own limit for a bot is 50 MB per file. He chose the link route over
splitting, so a finished file over the threshold goes to a file host and the chat
gets the link, with its name, its size, and when it stops working.

The hosts are checked against their real APIs, not their documentation:
- gofile.io: no account, no key, large files. Its own FAQ: free content is kept for
  10 days of inactivity and stays longer while it keeps being downloaded.
- filebin.net: no account. The API answers with an expiry date, 7 days from upload.
Two hosts, tried in that order, so one outage is not a dead end. A host that wants an
account or a payment is out by his rule, which is why pixeldrain (now needs an API
key) and 0x0.st (uploads disabled) are not here.

Nothing here runs for a file under the threshold, and a failure is reported as a
failure with the reason, never as a silent drop.
"""
import json
import logging
import os
import time
import urllib.parse
import urllib.request

import net

log = logging.getLogger("bot")

LINK_AT = int(os.environ.get("LINK_UPLOAD_MB", "45") or 45) * 1024 * 1024
GOFILE_API = "https://api.gofile.io/servers"
FILEBIN = "https://filebin.net"
UPLOAD_TIMEOUT = int(os.environ.get("UPLOAD_TIMEOUT", "900") or 900)


def _size_text(n):
    try:
        mb = float(n) / (1024 * 1024)
    except Exception:  # noqa: BLE001
        return ""
    return ("%.1f" % mb).rstrip("0").rstrip(".") + " MB"


def _stamp(ts):
    try:
        return time.strftime("%d/%m", time.localtime(float(ts)))
    except Exception:  # noqa: BLE001
        return ""


def gofile(path):
    """Upload to gofile.io. Returns (ok, url, expires_at, reason)."""
    try:
        servers = net.http_json(GOFILE_API, timeout=25)
        names = ((servers or {}).get("data") or {}).get("servers") or []
        server = str((names[0] or {}).get("name") or "") if names else ""
    except Exception as e:  # noqa: BLE001
        return False, "", 0, "gofile: %s" % str(e)[:90]
    if not server:
        return False, "", 0, "gofile: no server offered"
    target = "https://%s.gofile.io/contents/uploadfile" % server
    try:
        raw = net.upload_file(target, path, field="file",
                              filename=os.path.basename(path), timeout=UPLOAD_TIMEOUT)
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
    except Exception as e:  # noqa: BLE001
        return False, "", 0, "gofile: %s" % str(e)[:90]
    if str(data.get("status") or "") != "ok":
        return False, "", 0, "gofile: %s" % str(data.get("status") or "refused")[:60]
    link = str((data.get("data") or {}).get("downloadPage") or "")
    if not link.startswith("http"):
        return False, "", 0, "gofile: no link in the answer"
    # 10 days of inactivity, and every download resets it
    return True, link, time.time() + 10 * 86400, ""


def filebin(path):
    """Upload to filebin.net. Returns (ok, url, expires_at, reason)."""
    name = os.path.basename(path)
    bin_id = "bot%08x" % (int(time.time()) & 0xFFFFFFFF)
    target = "%s/%s/%s" % (FILEBIN, bin_id, urllib.parse.quote(name))
    try:
        raw = net.upload_file(target, path, raw_body=True,
                              headers={"Content-Type": "application/octet-stream",
                                       "filename": name}, timeout=UPLOAD_TIMEOUT)
        data = json.loads(raw.decode("utf-8", "replace") or "{}")
    except Exception as e:  # noqa: BLE001
        return False, "", 0, "filebin: %s" % str(e)[:90]
    expires = str(((data.get("bin") or {}).get("expired_at")) or "")
    if not expires:
        return False, "", 0, "filebin: no expiry in the answer"
    try:
        ts = time.mktime(time.strptime(expires[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
    except Exception:  # noqa: BLE001
        ts = time.time() + 7 * 86400
    return True, target, ts, ""


HOSTS = (("gofile.io", gofile), ("filebin.net", filebin))


def upload(path):
    """Send the file to the first host that takes it. Never raises."""
    if not os.path.isfile(path):
        return {"ok": False, "reason": "الملف مش موجود"}
    size = os.path.getsize(path)
    if size <= LINK_AT:
        return {"ok": False, "reason": "الملف أصغر من الحد"}
    reasons = []
    for name, fn in HOSTS:
        t0 = time.time()
        ok, url, expires, why = fn(path)
        log.warning("upload %s %s -> %s %.0fs %s", name, _size_text(size),
                    "ok" if ok else "failed", time.time() - t0, why or "")
        if ok:
            return {"ok": True, "url": url, "host": name, "size": size,
                    "expires_at": expires}
        reasons.append(why)
    return {"ok": False, "reason": " · ".join(r for r in reasons if r)[:300], "size": size}


def link_message(path, got):
    """What he reads: name and size, the link on its own line, when it stops, and why."""
    name = os.path.basename(path)
    exp = _stamp(got.get("expires_at") or 0)
    head = "📎 %s · %s" % (name, _size_text(got.get("size") or 0))
    if exp:
        head += " — ينفع لحد %s" % exp
    return "\n".join([head, str(got.get("url") or ""),
                      "اللينك ده مفتوح لأي حد معاه، فخليه لنفسك."])


def too_big_message(path, reason=""):
    name = os.path.basename(path)
    line = ("الملف %s أكبر من حد تيليجرام (٥٠ ميجا)، وجرّبت أرفعه على لينك والرفع فشل."
            % _size_text(os.path.getsize(path)) if os.path.isfile(path) else
            "الملف أكبر من حد تيليجرام وجرّبت أرفعه على لينك والرفع فشل.")
    if reason:
        line += "\nالسبب: %s" % reason[:160]
    line += "\nجرّب تاني بعد شوية، أو اطلب جودة أقل."
    return line
