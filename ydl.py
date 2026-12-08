"""The yt-dlp command line: which flags every run carries, and when to pose as Chrome.

Moved out of bot.py without changes. The process runner, the cookies and the
per-site registry stay in bot.py; this module only builds the command and
decides whether a second attempt as a real browser is worth making.
"""
import sys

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
