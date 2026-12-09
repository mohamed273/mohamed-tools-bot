"""The one way out of the bot: the URL guard, the opener, and a capped response.

Every outbound fetch in the bot goes through http_fetch(). Moved out of bot.py
without changes; bot.py imports the names back, so no call site moved.
"""
import io
import ipaddress
import json
import os
import socket
import urllib.error
import urllib.parse
import uuid
import urllib.request

UA = "Mozilla/5.0 (Linux; Android 13; SM-A536B) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"


# --------------------------------------------------------------------------
# URL guard: the bot opens whatever link a user sends, so nothing it fetches may
# reach the host's own network, a cloud metadata endpoint or a non-http scheme,
# and no redirect may smuggle one in afterwards.
# --------------------------------------------------------------------------
URL_MAX_REDIRECTS = 5
URL_MAX_BYTES = 3 * 1024 * 1024         # one html page is never bigger than this
DL_MAX_BYTES = 400 * 1024 * 1024        # hard ceiling for one media stream
PRIVATE_NETS = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16",
    "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
    "255.255.255.255/32", "::/128", "::1/128", "64:ff9b::/96", "100::/64",
    "2001:db8::/32", "fc00::/7", "fe80::/10", "ff00::/8",
))
BAD_HOSTS = ("metadata.google.internal", "metadata.goog", "instance-data", "metadata",
             "kubernetes.default", "kubernetes.default.svc")
UNVERIFIED_MSG = ("مش قادر أتأكد إن اللينك ده بيوصّل لفين، ومش هفتح حاجة مش متأكد منها. "
                  "جرّب تاني بعد شوية.")
BLOCK_MSG = ("اللينك ده بيوصّل لعنوان جوّه السيرفر نفسه، ومش هينفع أفتحه من هنا. "
             "ابعت لينك من موقع عادي وأنا أنزّله، أو نزّل الملف على تليفونك وابعتهولي.")


def _ip_blocked(ip):
    """True for loopback, private, link-local, metadata and any other non-public address."""
    try:
        addr = ipaddress.ip_address(str(ip).strip("[]"))
    except ValueError:
        return True                      # unparsable: treat as unsafe
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped:
        addr = mapped
    return any(addr in net for net in PRIVATE_NETS if net.version == addr.version)


def url_problem(url):
    """Arabic reason this URL must not be fetched, or "" when it is fine to open."""
    if not url or not isinstance(url, str) or len(url) > 4000:
        return BLOCK_MSG
    try:
        parts = urllib.parse.urlsplit(url.strip())
        scheme = (parts.scheme or "").lower()
        host = (parts.hostname or "").strip().rstrip(".")
        port = parts.port
    except ValueError:
        return BLOCK_MSG
    if scheme not in ("http", "https") or not host:
        return BLOCK_MSG
    low = host.lower()
    if low in BAD_HOSTS or low.endswith((".internal", ".local", ".localhost")):
        return BLOCK_MSG
    try:
        ipaddress.ip_address(low)
    except ValueError:
        pass                             # a name: resolved and checked below
    else:
        return BLOCK_MSG if _ip_blocked(low) else ""
    try:
        infos = socket.getaddrinfo(host, port or (443 if scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
    except Exception:  # noqa: BLE001  (socket.gaierror included)
        # Cannot verify the address, so do not open it: a name that resolves only
        # inside this machine is exactly what the check above exists to stop.
        return UNVERIFIED_MSG
    for info in infos:
        if _ip_blocked(info[4][0]):
            return BLOCK_MSG
    return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse to follow a redirect inside urlopen: every hop gets checked by hand."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _peer_problem(resp):
    """Check the socket we actually connected to, closing the gap before connecting."""
    try:
        peer = resp.fp.raw._sock.getpeername()[0]
    except Exception:  # noqa: BLE001
        return UNVERIFIED_MSG
    return BLOCK_MSG if _ip_blocked(peer) else ""


def open_url(url, timeout=20, headers=None, method=None, data=None):
    """Open a user-supplied URL: scheme and address checked, redirects re-checked one by one."""
    # Ask for a plain body: a compressed page read without decoding is a page with no
    # markers in it, which looks exactly like a site that stopped working.
    hdrs = {"User-Agent": UA, "Accept-Language": "ar,en;q=0.8", "Accept-Encoding": "identity"}
    hdrs.update(headers or {})
    hops = 0
    body, verb = data, method
    while True:
        why = url_problem(url)
        if why:
            raise ValueError(why)
        req = urllib.request.Request(url, data=body, headers=hdrs, method=verb)
        try:
            resp = _OPENER.open(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location") if e.headers else ""
            if e.code in (301, 302, 303, 307, 308) and loc and hops < URL_MAX_REDIRECTS:
                hops += 1
                url = urllib.parse.urljoin(url, loc)
                if body is not None and e.code in (301, 302, 303):
                    # a body belongs to the address we chose: 303 means "ask elsewhere
                    # with a GET", and re-posting it to a redirect target would hand our
                    # request to whatever host that redirect names
                    body, verb = None, "GET"
                continue
            raise
        why = _peer_problem(resp)
        if why:
            resp.close()
            raise ValueError(why)
        return resp


class HttpResponse:
    """What http_fetch hands back: a response whose reads can never exceed the cap."""

    def __init__(self, resp, limit, url):
        self._resp = resp
        self._left = int(limit)
        self.url = url
        self.headers = resp.headers
        self.status = getattr(resp, "status", None) or getattr(resp, "code", None)

    def read(self, n=None):
        want = self._left if n is None else min(int(n), self._left)
        data = self._resp.read(max(0, want))
        self._left -= len(data)
        return data

    def close(self):
        try:
            self._resp.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


MAX_POST_BYTES = 8192        # a body we send is our own small json, never a payload


def http_fetch(target, timeout=20, headers=None, method=None, limit=URL_MAX_BYTES,
               data=None):
    """The one way out of the bot. Every outbound fetch goes through here.

    Owns the URL guard (scheme, private and link-local addresses, every redirect
    hop), the per-attempt timeout, the size cap on reads, the headers, and the
    errors: a blocked address raises ValueError with the Arabic reason, so the
    caller can tell him what happened instead of guessing. A Request object is
    accepted, so a call site keeps whatever headers it already builds.

    A body is allowed for the few sites whose player asks its own api with a POST.
    It is capped hard: the bodies we send are our own small json, never a payload,
    and a body that big is refused before a socket is opened.
    """
    body = data
    if isinstance(target, urllib.request.Request):
        url = target.full_url
        hdrs = dict(target.header_items())
        if target.data is not None:
            body = target.data                  # a POST keeps its body
        method = target.get_method() or method
    else:
        url = str(target)
        hdrs = {}
    hdrs.update(headers or {})
    if body is not None:
        if not isinstance(body, (bytes, bytearray)):
            body = str(body).encode("utf-8")
        body = bytes(body)
        if len(body) > MAX_POST_BYTES:
            raise ValueError("جسم الطلب أكبر من الحد المسموح، فمش هبعته.")
        if not method:
            method = "POST"
    resp = open_url(url, timeout=timeout, headers=hdrs, method=method, data=body)
    return HttpResponse(resp, limit, url)


class _Multipart:
    """A multipart body streamed off disk: envelope, then the file, then the tail.

    http.client reads this with read(n), so a 300 MB file never sits in memory, and
    the length is known up front so the request carries a real Content-Length.
    """

    def __init__(self, path, head, tail):
        self._path = path
        self._head = io.BytesIO(head)
        self._tail = io.BytesIO(tail)
        self._fh = None
        self._file_done = False
        self._done = False

    def read(self, n=-1):
        if self._done:
            return b""
        chunk = self._head.read(n)
        if chunk:
            return chunk
        if not self._file_done:
            if self._fh is None:
                self._fh = open(self._path, "rb")
            chunk = self._fh.read(n)
            if chunk:
                return chunk
            self._fh.close()
            self._fh = None
            self._file_done = True
        chunk = self._tail.read(n)
        if chunk:
            return chunk
        self._done = True
        return b""

    def close(self):
        if self._fh is not None:
            try:
                self._fh.close()
            except Exception:  # noqa: BLE001
                pass
            self._fh = None


def _part_head(fields):
    out = []
    for k, v in (fields or {}).items():
        out.append('Content-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (k, v))
    return "".join(out)


def upload_file(target, path, field="file", filename=None, fields=None, headers=None,
                timeout=900, raw_body=False):
    """Send a file out through the one exit: guarded, streamed, and capped by the caller.

    Two shapes, because the hosts differ: a multipart form (gofile) and a raw body
    (filebin). The address guard and the peer check are the same as every other
    request, and redirects are still refused rather than followed with the file.
    """
    url = str(target)
    why = url_problem(url)
    if why:
        raise ValueError(why)
    size = os.path.getsize(path)
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    hdrs.update(headers or {})
    if raw_body:
        body = open(path, "rb")
        hdrs.setdefault("Content-Length", str(size))
        req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
        try:
            resp = _OPENER.open(req, timeout=timeout)
        finally:
            pass
    else:
        boundary = "----bot%s" % uuid.uuid4().hex
        head = ("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\n"
                "Content-Type: application/octet-stream\r\n\r\n"
                % (boundary, field, filename or os.path.basename(path)))
        tail = "\r\n--%s--\r\n" % boundary
        body = _Multipart(path, head.encode("utf-8"), tail.encode("utf-8"))
        total = len(head.encode("utf-8")) + size + len(tail.encode("utf-8"))
        hdrs["Content-Type"] = "multipart/form-data; boundary=%s" % boundary
        hdrs["Content-Length"] = str(total)
        req = urllib.request.Request(url, data=body, headers=hdrs, method="POST")
        resp = _OPENER.open(req, timeout=timeout)
    try:
        peer = _peer_problem(resp)
        if peer:
            raise ValueError(peer)
        wrapped = HttpResponse(resp, 64 * 1024, url)
        return wrapped.read()
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass
        if hasattr(body, "close"):
            body.close()


def http_json(target, timeout=25, limit=8 * 1024 * 1024):
    """Fetch a json document through http_fetch: same guard, same cap, same errors."""
    with http_fetch(target, timeout=timeout, headers={"Accept": "application/json"},
                    limit=limit) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))
