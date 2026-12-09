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

When both hosts refuse, the file is cut into parts under the cap with a stream
copy instead: no re-encode, so the quality is untouched, and it is fast enough to
run on his phone. That is the last step before a failure, so a file that is fine
always arrives one way or the other.
"""
import glob
import json
import logging
import os
import time
import shutil
import subprocess
import urllib.parse
import urllib.request

import net
from fmt import ar as _ar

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


# --------------------------------------------------------------------------
# the fallback: parts under the cap, cut with a stream copy
# --------------------------------------------------------------------------
MAX_PART = int(os.environ.get("SPLIT_PART_MB", "45") or 45) * 1024 * 1024
SPLIT_TIMEOUT = int(os.environ.get("SPLIT_TIMEOUT", "900") or 900)

# container for the parts, from the source's own extension: a stream copy can only
# go into a container that takes the codec as it is.
_SEG = {
    ".mp4": ("mp4", ".mp4"), ".m4v": ("mp4", ".mp4"), ".mov": ("mov", ".mov"),
    ".m4a": ("ipod", ".m4a"), ".mkv": ("matroska", ".mkv"),
    ".webm": ("webm", ".webm"), ".ts": ("mpegts", ".ts"),
    ".mp3": ("mp3", ".mp3"), ".aac": ("adts", ".aac"),
    ".ogg": ("ogg", ".ogg"), ".opus": ("ogg", ".opus"),
    ".flac": ("flac", ".flac"), ".wav": ("wav", ".wav"),
}


def _probe(ffprobe, path):
    """What the file is, as ffprobe sees it. None when it is not readable media."""
    try:
        done = subprocess.run(
            [ffprobe, "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    except Exception:  # noqa: BLE001
        return None
    if done.returncode != 0:
        return None
    try:
        data = json.loads(done.stdout.decode("utf-8", "ignore") or "{}")
    except Exception:  # noqa: BLE001
        return None
    try:
        dur = float((data.get("format") or {}).get("duration") or 0)
    except Exception:  # noqa: BLE001
        dur = 0.0
    kinds = {str((s or {}).get("codec_type") or "") for s in (data.get("streams") or [])}
    return {"duration": dur, "video": "video" in kinds, "audio": "audio" in kinds}


def part_label(i, total):
    """جزء ٢ من ٣ — the marker that keeps the parts in order in his chat."""
    return "جزء %s من %s" % (_ar(i), _ar(total))


def part_name(path, i, total, part_path=None):
    """The original name plus the part marker, keeping the part's own extension."""
    stem = os.path.splitext(os.path.basename(path))[0]
    ext = os.path.splitext(part_path or path)[1] or os.path.splitext(path)[1] or ".mp4"
    return "%s — %s%s" % (stem, part_label(i, total), ext)


def cleanup(parts, keep=()):
    """Take the parts off the disk once they have been sent. Never raises."""
    dirs = set()
    for p in parts or ():
        if not p or p in keep:
            continue
        dirs.add(os.path.dirname(p) or ".")
        try:
            os.remove(p)
        except OSError:
            pass
    for d in dirs:
        try:
            os.rmdir(d)
        except OSError:
            pass


def _candidates(path, info):
    """Containers to try for the copy, best first: the source's own, then matroska,
    which takes almost any codec as it is."""
    ext = os.path.splitext(path)[1].lower()
    if ext in _SEG:
        fmt, part_ext = _SEG[ext]
    elif info["video"]:
        fmt, part_ext = "mp4", ".mp4"
    else:
        fmt, part_ext = "mp3", ".mp3"
    out = [(fmt, part_ext, ["-map", "0"]),
           (fmt, part_ext, ["-map", "0:v?", "-map", "0:a?"]),
           ("matroska", ".mkv", ["-map", "0:v?", "-map", "0:a?"])]
    seen, keep = set(), []
    for fmt, part_ext, maps in out:
        key = (fmt, tuple(maps))
        if key not in seen:
            seen.add(key)
            keep.append((fmt, part_ext, maps))
    return keep


def split(path, ffmpeg, ffprobe, max_part=None, workdir=None, tries=3):
    """Cut a file into parts under the cap with a stream copy, and check every part.

    Returns {"ok": True, "parts": [...], "sizes": [...], "durations": [...]} or
    {"ok": False, "reason": "..."}. Never raises: the caller turns a reason into
    words for him.
    """
    if not os.path.isfile(path):
        return {"ok": False, "reason": "الملف مش موجود"}
    size = os.path.getsize(path)
    limit = min(int(max_part or MAX_PART), MAX_PART)
    if size <= limit:
        return {"ok": False, "reason": "الملف أصغر من حد التقسيم"}
    info = _probe(ffprobe, path)
    if not info:
        return {"ok": False, "reason": "مش قادر أقرا الملف عشان أقسّمه"}
    if info["duration"] <= 0 or not (info["video"] or info["audio"]):
        return {"ok": False, "reason": "الملف مش صوت ولا فيديو، فمش بينفع يتقسّم"}
    workdir = workdir or os.path.join(os.path.dirname(path) or ".",
                                      "split_%d" % int(time.time()))
    try:
        os.makedirs(workdir, exist_ok=True)
    except OSError as e:  # noqa: BLE001
        return {"ok": False, "reason": "مش قادر أعمل مكان للأجزاء: %s" % str(e)[:60]}
    # a copy cuts on keyframes, so aim well under the cap and shrink if a part comes
    # out too big; the sizes are checked, not trusted
    seg = max(1, int(info["duration"] * (limit * 0.85) / float(size)))
    reason = ""
    for fmt, part_ext, maps in _candidates(path, info):
        for attempt in range(max(1, tries)):
            for old in glob.glob(os.path.join(workdir, "*")):
                try:
                    os.remove(old)
                except OSError:
                    pass
            pattern = os.path.join(workdir, "part_%03d" + part_ext)
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", path,
                   *maps, "-c", "copy", "-f", "segment", "-segment_format", fmt,
                   "-segment_time", str(seg), "-reset_timestamps", "1", pattern]
            try:
                done = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      timeout=SPLIT_TIMEOUT)
            except Exception as e:  # noqa: BLE001
                reason = "ffmpeg: %s" % str(e)[:90]
                break
            if done.returncode != 0:
                reason = "ffmpeg: %s" % done.stderr.decode("utf-8", "ignore")[-160:].strip()
                break
            parts = sorted(glob.glob(os.path.join(workdir, "part_*")))
            sizes = [os.path.getsize(p) for p in parts]
            if len(parts) < 2 or not all(sizes):
                reason = "القص ما طلّعش أجزاء"
                seg = max(1, seg // 2)
                continue
            worst = max(sizes)
            if worst > limit:
                seg = max(1, int(seg * limit / float(worst) * 0.9))
                reason = "جزء طلع أكبر من الحد، بجرّب أقسّم أصغر"
                continue
            durations = []
            for p in parts:
                got = _probe(ffprobe, p)
                durations.append(round((got or {}).get("duration") or 0, 1))
                if not got or got["duration"] <= 0:
                    reason = "جزء طلع مش سليم"
                    break
            if not all(d > 0 for d in durations):
                seg = max(1, int(seg * 0.8))
                continue
            log.warning("split %s into %d parts (%s) %.0fs", _size_text(size),
                        len(parts), _size_text(worst), 0)
            return {"ok": True, "parts": parts, "sizes": sizes,
                    "durations": durations, "format": fmt, "dir": workdir}
    cleanup(glob.glob(os.path.join(workdir, "part_*")))
    try:
        os.rmdir(workdir)
    except OSError:
        pass
    return {"ok": False, "reason": reason or "مش قادر أقسّم الملف"}


def parts_message(total):
    """Said after the last part, so he knows nothing is still coming."""
    return "وصلت كل الأجزاء ✅ — %s، كل جزء تحت حد تيليجرام." % part_label(total, total)


def failed_part_message(i, total, others_ok=True):
    """Name the part that did not go: a silent drop is the one thing not allowed."""
    if not others_ok:
        return ("مقدرتش أبعت ولا جزء من الملف. جرّب تاني بعد شوية، "
                "أو اطلب جودة أقل.")
    return ("ال%s مش عارف أبعته، والباقي وصل. جرّب تاني بعد شوية، أو اطلب جودة أقل."
            % part_label(i, total))


def too_big_message(path, reason=""):
    name = os.path.basename(path)
    line = ("الملف %s أكبر من حد تيليجرام (٥٠ ميجا)، وجرّبت أرفعه على لينك والرفع فشل."
            % _size_text(os.path.getsize(path)) if os.path.isfile(path) else
            "الملف أكبر من حد تيليجرام وجرّبت أرفعه على لينك والرفع فشل.")
    if reason:
        line += "\nالسبب: %s" % reason[:160]
    line += "\nجرّب تاني بعد شوية، أو اطلب جودة أقل."
    return line
