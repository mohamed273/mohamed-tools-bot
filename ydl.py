"""How we run yt-dlp: the command line, the environment, the probe, the formats.

Moved out of bot.py without changes. The process runner, the cookie file, the
per-site flags and the format strings all live here now; bot.py sets WORK and
owner_uid once at import and keeps calling the same names.
"""


import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import urllib.parse

import site_registry as SITES
from settings_store import st_on

log = logging.getLogger("bot")

WORK = ""                      # bot sets this at import: the durable data dir
owner_uid = lambda: None       # bot sets this at import: who the settings belong to

YDL_PROBE_TIMEOUT = int(os.environ.get("YDL_PROBE_TIMEOUT", "60"))
YDL_FORMAT_VIDEO = (
    "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[height<=720]/bv*+ba/b"
)
DENO_ENV = os.environ.get("DENO_BIN") or ""
_ydl_ver_cache = {"ver": None}

PL_PROBE_MAX = 25


IMPERSONATE_HINTS = ("no video formats", "impersonate", "403", "forbidden",
                     "not a bot", "sign in to confirm", "unable to extract")


def _impersonate_ok():
    """yt-dlp can pose as a real browser only when a curl_cffi it supports is installed."""
    try:
        import curl_cffi  # noqa: F401

        return True
    except Exception:  # noqa: BLE001
        return False


def _ydl_cmd():
    return [
        sys.executable, "-m", "yt_dlp",
        "--no-warnings", "--no-playlist", "--no-cache-dir", "--geo-bypass",
        "--socket-timeout", "20", "--retries", "2", "--fragment-retries", "2",
        "--concurrent-fragments", "1", "--playlist-end", str(PL_PROBE_MAX),
    ]


# --------------------------------------------------------------------------
# the download engine: exactly what requirements.txt pins, nothing else
# --------------------------------------------------------------------------


def _ydl_env():
    """yt-dlp must never write to the read-only root: HOME and cache go to WORK."""
    env = dict(os.environ)
    env["HOME"] = WORK
    env["XDG_CACHE_HOME"] = os.path.join(WORK, ".cache")
    env["PYTHONUNBUFFERED"] = "1"
    if _yt_js_on():
        env["PATH"] = os.path.dirname(_deno_path()) + os.pathsep + env.get("PATH", "")
    # HOME now points at WORK, which hides a per-user install (pip --user, a venv
    # without --system-site-packages): keep the interpreter's own site dirs on the
    # path, so `python -m gallery_dl` and `-m yt_dlp` can still be found.
    keep = []
    try:
        import site as _site

        keep.append(_site.getusersitepackages())
    except Exception:  # noqa: BLE001
        pass
    for path in keep:
        if path and os.path.isdir(path) and path not in (env.get("PYTHONPATH") or ""):
            env["PYTHONPATH"] = path + (
                os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


DENO_ENV = os.environ.get("DENO_BIN") or ""


def _deno_path():
    """The JS runtime yt-dlp needs for YouTube's full format list, if the image ships one."""
    for cand in (DENO_ENV, "/usr/local/bin/deno", "/usr/bin/deno", os.path.join(WORK, "deno")):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which("deno") or ""


def _yt_js_on(uid=None):
    return bool(_deno_path()) and st_on(uid or owner_uid() or 0, "ytjs")


def _yt_on(uid=None):
    return st_on(uid or owner_uid() or 0, "youtube")


def _ydl_version():
    """Ask the installed yt-dlp for its version. Read-only: runs `-m yt_dlp --version`."""
    try:
        r = subprocess.run([sys.executable, "-m", "yt_dlp", "--version"],
                           capture_output=True, text=True, timeout=40, env=_ydl_env())
        lines = (r.stdout or r.stderr or "").strip().splitlines()
        return lines[0][:40] if lines else ""
    except Exception:  # noqa: BLE001
        return ""


def ydl_version():
    """The yt-dlp actually installed. Read for screens; never installs anything."""
    if _ydl_ver_cache["ver"] is None:
        _ydl_ver_cache["ver"] = _ydl_version()
    return _ydl_ver_cache["ver"]


def _ydl_cookies():
    for cand in (os.environ.get("COOKIES_FILE"), os.path.join(WORK, "cookies.txt")):
        if cand and os.path.isfile(cand):
            return ["--cookies", cand]
    return []


async def _drain(proc, deadline):
    """Consume the rest of a pipe in bounded chunks. None means the deadline hit."""
    total = 0
    while True:
        left = deadline - time.time()
        if left <= 0:
            return None
        try:
            chunk = await asyncio.wait_for(proc.stdout.read(65536), timeout=min(left, 30))
        except asyncio.TimeoutError:
            continue
        except ValueError:  # never expected for a bounded read, but never fatal
            continue
        if not chunk:
            return total
        total += len(chunk)


async def run_ydl(args, timeout, on_line=None, should_stop=None):
    """Run yt-dlp, stream its output, and never leave a stray process behind.

    should_stop, when given, is polled between output lines: True kills the child
    and comes back as killed, which is how a job that runs the plan out of memory
    stops before the host kills the whole bot.
    """
    log.info("yt-dlp %s", " ".join(str(a) for a in args)[:300])
    try:
        proc = await asyncio.create_subprocess_exec(
            *_ydl_cmd(), *_ydl_cookies(), *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=_ydl_env(),
            limit=8 * 1024 * 1024,  # -J prints one huge json line
        )
    except FileNotFoundError as e:
        return 127, "yt-dlp could not start: %s" % e, False
    deadline = time.time() + timeout
    lines = []
    killed = False
    try:
        while True:
            left = deadline - time.time()
            if left <= 0:
                killed = True
                proc.kill()
                break
            if should_stop is not None:
                try:
                    if should_stop():
                        killed = True
                        proc.kill()
                        break
                except Exception:  # noqa: BLE001
                    pass
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout=min(left, 30))
            except asyncio.TimeoutError:
                continue
            except ValueError:
                # A single line longer than the buffer. Stop using readline, but keep
                # consuming the pipe: if we walk away the child fills the OS pipe
                # buffer, blocks on write and never exits, so proc.wait() hangs.
                skipped = await _drain(proc, deadline)
                if skipped is None:
                    killed = True
                    proc.kill()
                else:
                    lines.append("[skipped %d bytes: output line too long]" % skipped)
                break
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            lines.append(line)
            del lines[:-60]
            if on_line is not None:
                try:
                    await on_line(line)
                except Exception:  # noqa: BLE001
                    pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=max(1.0, min(10.0, deadline - time.time() + 1.0)))
        except asyncio.TimeoutError:  # the child will not exit on its own
            killed = True
            proc.kill()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return proc.returncode, "\n".join(lines), killed


async def run_ydl_smart(args, timeout, on_line=None, url="", should_stop=None):
    """Run yt-dlp; if the site refused the plain client, try once more as Chrome."""
    rc, out, killed = await run_ydl(args, timeout, on_line, should_stop)
    low = (out or "").lower()
    refused = any(hint in low for hint in IMPERSONATE_HINTS)
    if killed or not refused or "--impersonate" in args or not _impersonate_ok():
        return rc, out, killed
    log.info("site refused the plain client, retrying as a browser: %s", (url or "")[:90])
    return await run_ydl(["--impersonate", "chrome"] + list(args), timeout, on_line,
                         should_stop)


async def ydl_probe(url):
    """Read the link's metadata. Returns (info, state, raw) with state in ok/timeout/error."""
    rc, out, killed = await run_ydl_smart(
        ["-J", "--skip-download"] + _ydl_site_args(url) + [url], YDL_PROBE_TIMEOUT, url=url)
    if killed:
        return None, "timeout", out
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line), "ok", out
            except Exception:  # noqa: BLE001
                continue
    return None, "error", out


def _host_of(url):
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def _is_youtube(url):
    host = _host_of(url)
    return "youtube.com" in host or "youtu.be" in host


def _ydl_site_args(url):
    """Per-site flags this host needs: whatever sites/<id>.json says, plus YouTube's client."""
    try:
        args = SITES.ydl_args_for(url)
    except Exception as e:  # noqa: BLE001
        log.warning("site registry args failed: %s", str(e)[:120])
        args = []
    if _is_youtube(url):
        if _yt_js_on():
            return args + ["--extractor-args", "youtube:player_client=default,android"]
        return args + ["--extractor-args", "youtube:player_client=android"]
    return args


def _ydl_format(url, want, q=""):
    """q is what he picked: a height like 720, "w" for the smallest, or empty."""
    if want == "a":
        return "ba/b"
    if q == "w":
        return "wv*+wa/w/wv*+wa"
    if q.isdigit():
        h = int(q)
        if _is_youtube(url):
            return "b[height<=%d][ext=mp4]/b[height<=%d]/b" % (h, h)
        return ("bv*[height<=%d][ext=mp4]+ba[ext=m4a]/b[height<=%d][ext=mp4]/"
                "b[height<=%d]/bv*+ba/b" % (h, h, h))
    if _is_youtube(url):
        return "b[ext=mp4]/b"
    return YDL_FORMAT_VIDEO
