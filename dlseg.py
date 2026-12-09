"""How a direct link gets downloaded: probe the server, then choose one stream or parts.

Parallel by default: a direct download runs in up to SEG_CONNS parts when the
server advertises byte ranges and the size is worth splitting. Every other case
keeps the single stream it has always used, silently. SEG_CONNS=1 turns the
split off entirely.

This module only decides. The downloader that acts on the decision lives with
the rest of the media pipeline in bot.py.
"""
import os
import json
import re
import threading
import urllib.parse

SEG_CONNS_DEFAULT = 3               # a phone link often caps one connection, not three


def _env_conns(default=SEG_CONNS_DEFAULT):
    """SEG_CONNS from the environment, and a value nobody can break the bot with."""
    raw = (os.environ.get("SEG_CONNS") or "").strip()
    if not raw:
        return default
    try:
        return max(1, min(4, int(raw)))
    except ValueError:
        return default


SEG_CONNS = _env_conns()


class Stopped(Exception):
    """The caller asked the download to stop. The partial file is thrown away, not kept."""
SEG_MIN_BYTES = 4 * 1024 * 1024      # below this, parts cost more than they save
SEG_MAX_BYTES = 49 * 1024 * 1024     # Telegram will not take a bigger file anyway;
                                    # bot.py raises it to MAX_OUT when that is higher

_CONTENT_RANGE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.I)


class Target:
    """What the server said about a URL, before anything is downloaded."""

    __slots__ = ("url", "size", "ranges_ok", "etag", "last_modified", "content_type")

    def __init__(self, url, size=0, ranges_ok=False, etag="", last_modified="", content_type=""):
        self.url = url
        self.size = int(size or 0)
        self.ranges_ok = bool(ranges_ok)
        self.etag = etag or ""
        self.last_modified = last_modified or ""
        self.content_type = content_type or ""

    @property
    def validator(self):
        """The thing that has to stay the same for a partial file to be worth keeping."""
        if self.etag and not self.etag.startswith("W/"):
            return "etag:" + self.etag
        if self.last_modified:
            return "lm:" + self.last_modified
        return "size:%d" % self.size

    def __repr__(self):
        return "Target(size=%d, ranges=%s, type=%s)" % (self.size, self.ranges_ok, self.content_type)


class Plan:
    """One stream or N parts, and the sentence that explains why."""

    __slots__ = ("mode", "conns", "reason")

    def __init__(self, mode, conns=1, reason=""):
        self.mode = mode
        self.conns = int(conns)
        self.reason = reason

    def __repr__(self):
        return "Plan(%s, %d, %s)" % (self.mode, self.conns, self.reason)


def _header(headers, name):
    if not headers:
        return ""
    try:
        value = headers.get(name)
    except AttributeError:
        return ""
    return str(value or "")


def net_fetch(url, headers=None, method=None, timeout=20, limit=None):
    """The real fetcher: net owns the guard, the caps and the errors."""
    from net import URL_MAX_BYTES, http_fetch

    return http_fetch(url, timeout=timeout, headers=headers, method=method,
                      limit=limit or URL_MAX_BYTES)


def probe(url, fetch=None, timeout=20):
    """Ask the server what it will give us. fetch(url, headers) -> response object.

    A HEAD first, because it costs nothing; if the server answers without the
    length or refuses HEAD, a one-byte Range GET is tried instead. Anything that
    raises comes back as an empty Target, which always means one stream.
    """
    fetch = fetch or net_fetch
    target = Target(url)
    resp = None
    try:
        resp = fetch(url, {"Range": "bytes=0-0"}, "HEAD", timeout)
    except Exception:  # noqa: BLE001
        resp = None
    if resp is None:
        try:
            resp = fetch(url, {"Range": "bytes=0-0"}, "GET", timeout)
        except Exception:  # noqa: BLE001
            return target
    try:
        status = int(getattr(resp, "status", 0) or 0)
        headers = getattr(resp, "headers", None)
        target.etag = _header(headers, "ETag")
        target.last_modified = _header(headers, "Last-Modified")
        target.content_type = _header(headers, "Content-Type")
        accept = _header(headers, "Accept-Ranges").lower()
        ctype = _header(headers, "Content-Range")
        length = _header(headers, "Content-Length")
        target.ranges_ok = "bytes" in accept
        if ctype:
            m = _CONTENT_RANGE.match(ctype.strip())
            if m:
                target.ranges_ok = True
                total = m.group(3)
                if total.isdigit():
                    target.size = int(total)
                elif length.isdigit():
                    target.size = int(length)
        elif status == 206 and length.isdigit():
            # a 206 with no Content-Range: that length is the range, not the file
            target.size = 0
        elif length.isdigit():
            target.size = int(length)
        if status >= 400:
            return Target(url, etag=target.etag, last_modified=target.last_modified,
                          content_type=target.content_type)
    finally:
        closer = getattr(resp, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:  # noqa: BLE001
                pass
    return target


def plan(target, conns=None, min_bytes=None, max_bytes=None):
    """Decide between one stream and parts. Every reason is one a person could read."""
    conns = SEG_CONNS if conns is None else max(1, int(conns))
    min_bytes = SEG_MIN_BYTES if min_bytes is None else int(min_bytes)
    # read at call time, so a raised ceiling (the local Bot API server) moves with it
    max_bytes = SEG_MAX_BYTES if max_bytes is None else int(max_bytes)
    if conns <= 1:
        return Plan("single", 1, "parts are off")
    if not target or not target.size:
        return Plan("single", 1, "the server did not say how big it is")
    if not target.ranges_ok:
        return Plan("single", 1, "the server does not take byte ranges")
    if target.size < min_bytes:
        return Plan("single", 1, "too small to be worth splitting")
    if target.size > max_bytes:
        return Plan("single", 1, "bigger than Telegram will take anyway")
    return Plan("parts", conns, "%d bytes in %d parts" % (target.size, conns))


def parts_for(size, conns):
    """[start, end] pairs that cover 0..size-1 exactly once, end inclusive."""
    size = int(size)
    conns = max(1, int(conns))
    if size <= 0:
        return []
    chunk = size // conns
    out = []
    start = 0
    for i in range(conns):
        end = size - 1 if i == conns - 1 else start + chunk - 1
        if end >= start:
            out.append((start, end))
        start = end + 1
    return out


def covers(size, spans):
    """True when the spans tile the file with no gap and no overlap."""
    pos = 0
    for start, end in spans:
        if start != pos or end < start:
            return False
        pos = end + 1
    return pos == int(size)


def file_name_for(url):
    """A safe file name from the URL's last path piece."""
    path = urllib.parse.urlparse(url or "").path
    name = os.path.basename(path) or "download"
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:80]
    return name or "download"


def download_parts(url, path, target, conns, state=None, fetch=None, chunk=64 * 1024,
                   stop=None):
    """Fetch the file in parts into one preallocated file.

    Returns True only when every part reported 206 and the file is exactly the
    size the server promised. Any failure returns False and leaves the caller to
    delete the partial and take the single-stream path, which is always correct:
    parts are never stitched together across a short read.
    """
    fetch = fetch or net_fetch
    state = state if state is not None else {"got": 0, "total": target.size}
    spans = parts_for(target.size, conns)
    if not spans or not covers(target.size, spans):
        return False
    try:
        with open(path, "wb") as fh:
            fh.truncate(target.size)
    except OSError:
        return False
    problems = []
    lock = threading.Lock()

    def worker(start, end):
        want = end - start + 1
        got = 0
        if stop is not None and stop():
            problems.append("cancelled")
            return
        try:
            resp = fetch(url, {"Range": "bytes=%d-%d" % (start, end)}, "GET", 60,
                         limit=want + 1)
        except Exception as e:  # noqa: BLE001
            problems.append("%d-%d: %s" % (start, end, str(e)[:80]))
            return
        try:
            status = int(getattr(resp, "status", 0) or 0)
            if status != 206:
                problems.append("%d-%d: status %s" % (start, end, status))
                return
            with open(path, "r+b") as fh:
                fh.seek(start)
                while got < want:
                    if stop is not None and stop():
                        problems.append("cancelled")
                        return
                    data = resp.read(min(chunk, want - got))
                    if not data:
                        break
                    fh.write(data)
                    got += len(data)
                    with lock:
                        state["got"] = state.get("got", 0) + len(data)
        except Exception as e:  # noqa: BLE001
            problems.append("%d-%d: %s" % (start, end, str(e)[:80]))
        finally:
            closer = getattr(resp, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:  # noqa: BLE001
                    pass
        if got != want:
            problems.append("%d-%d: %d of %d bytes" % (start, end, got, want))

    threads = [threading.Thread(target=worker, args=span, daemon=True) for span in spans]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    if problems:
        return False
    try:
        return os.path.getsize(path) == target.size
    except OSError:
        return False


def journal_path(path):
    return str(path) + ".resume.json"


def write_journal(path, url, target):
    """Remember what this partial belongs to, so a retry can trust it."""
    try:
        with open(journal_path(path), "w", encoding="utf-8") as fh:
            json.dump({"url": url, "validator": target.validator, "size": target.size}, fh)
    except OSError:
        pass


def read_journal(path):
    try:
        with open(journal_path(path), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def clear_journal(path):
    for p in (journal_path(path),):
        try:
            os.remove(p)
        except OSError:
            pass


def resume_usable(journal, target, have):
    """True only when the partial on disk belongs to this exact file."""
    if not journal or not target or not target.ranges_ok:
        return False
    if not target.size or not have or have <= 0 or have >= target.size:
        return False
    if int(journal.get("size") or 0) != target.size:
        return False
    return str(journal.get("validator") or "") == target.validator


def download_resume(url, path, target, state=None, fetch=None, chunk=64 * 1024, stop=None):
    """Continue a partial file from where it stopped. True only when it is complete."""
    fetch = fetch or net_fetch
    state = state if state is not None else {"got": 0, "total": target.size}
    try:
        have = os.path.getsize(path)
    except OSError:
        return False
    if not have or have >= target.size:
        return False
    state["total"] = target.size
    state["got"] = have
    try:
        resp = fetch(url, {"Range": "bytes=%d-" % have}, "GET", 60,
                     limit=target.size - have + 1)
    except Exception:  # noqa: BLE001
        return False
    try:
        if int(getattr(resp, "status", 0) or 0) != 206:
            return False
        with open(path, "ab") as fh:
            while True:
                if stop is not None and stop():
                    raise Stopped("cancelled")
                data = resp.read(chunk)
                if not data:
                    break
                fh.write(data)
                state["got"] = state.get("got", 0) + len(data)
    except Stopped:
        raise
    except Exception:  # noqa: BLE001
        return False
    finally:
        closer = getattr(resp, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:  # noqa: BLE001
                pass
    try:
        done = os.path.getsize(path) == target.size
    except OSError:
        return False
    if done:
        clear_journal(path)
    return done
