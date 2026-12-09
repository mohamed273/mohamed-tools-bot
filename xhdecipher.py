"""xHamster ships its stream URLs as a ciphertext token instead of a URL.

Port of the decipher in yt-dlp PR #18213 "[ie/XHamster] Fix extractor" by 0xvd,
https://github.com/yt-dlp/yt-dlp/pull/18213 (opened 2026-12-08, still open when
this was written). The algorithm lives in the site's own player bundle:
https://static.xhmediacdn.com/xh-shared/js/vc63829ebee.xplayer.js

Only the decode is taken: a base64 body with a custom alphabet, a seed from the
last four bytes XOR a constant, and one of six 32-bit mixers picked by a hash of
the seed. No network, no state, pure function.
"""

TABLE = "mK5kEwoGMevnTQcqLdYz-jt394J6xy_10hSIPAROBW8lCUrZiHVDp2gNufsbX7aF"
KEY = 1237489019
ORDER = [4, 5, 1, 0, 2, 3]
M32 = 0xFFFFFFFF


def _imul(a, b):
    return (a * b) & M32


def _rotl(x, n):
    n %= 32
    return ((x << n) | (x >> (32 - n))) & M32


class _Bytes:
    def __init__(self, algo_id, seed):
        if not 0 <= algo_id <= 5:
            raise ValueError("unknown algorithm %r" % (algo_id,))
        self._algo = getattr(self, "_algo%d" % algo_id)
        self._s = seed & M32

    def _algo0(self, s):
        s = self._s = (s + 0x8164D35D) & M32
        e = _imul(s ^ (s >> 15), 0x37C82373)
        e = _imul(e ^ (e >> 13), 0x0A4955D1)
        return e ^ (e >> 16)

    def _algo1(self, s):
        s = self._s = (_imul(s, 0xC2569A5D) + 0x0299B133) & M32
        return (s ^ (s >> 17)) >> (((s >> 28) + 8) % 32)

    def _algo2(self, s):
        s = self._s = (s + 0x697D0BB7) & M32
        e = (s ^ (s << 7)) & M32
        return _imul(e ^ (e >> 11), 0xFB43A483) >> 19

    def _algo3(self, s):
        s = self._s = (s + 0xE5939839) & M32
        e = ((_rotl(s, 11) ^ s) + 0x2965C351) & M32
        return _imul(e ^ (e >> 12), 0x0228CE65) >> 21

    def _algo4(self, s):
        s = self._s = (_imul(s, 0xAADAD1E9) + 0xEC5E86A1) & M32
        return _rotl(s ^ (s >> 13), 32 - (s >> 27))

    def _algo5(self, s):
        s = self._s = (s + 0xA645B893) & M32
        e = _imul(s, 0x6A077C9D)
        e = _imul(e ^ (e >> 16), 0xD6EA4269)
        return ((e ^ (e >> 12)) + (s >> 7)) >> 8

    def __next__(self):
        return self._algo(self._s) & 0xFF


def _decode_group(group):
    value = 0
    for ch in group:
        value = value * 64 + TABLE.index(ch)
    return value


def looks_like_token(text):
    """A sources value that is a token rather than a URL."""
    if not text or len(text) < 40:
        return False
    if text.startswith(("http://", "https://", "//", "/")):
        return False
    return all(ch in TABLE for ch in text)


def decode_token(token):
    """The URL behind one token, or "" when it does not decode to one."""
    token = (token or "").strip()
    if not looks_like_token(token):
        return ""
    raw = b""
    try:
        for i in range(0, len(token), 4):
            chunk = token[i:i + 4]
            padded = chunk.ljust(4, TABLE[0])
            raw += _decode_group(padded).to_bytes(3, "big")[:len(chunk) - 1]
    except (ValueError, OverflowError):
        return ""
    if len(raw) <= 4:
        return ""
    seed = int.from_bytes(raw[-4:], "little") ^ KEY
    algo_id = ORDER[(_imul(seed, 0xE8980BA3) >> 16) % 6]
    try:
        gen = _Bytes(algo_id, (seed + KEY) & M32)
        plain = bytes(b ^ next(gen) for b in raw[:-4])[:-1]
    except (ValueError, IndexError):
        return ""
    try:
        url = plain.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    return url if url.startswith(("http://", "https://")) else ""


TOKEN_RE = r'"url"\s*:\s*"([A-Za-z0-9_-]{40,})"'


def unescape_page(text):
    """Undo the escaping a proxy can add, on a copy kept for reading only.

    A reader can hand the same page back with its JSON escaped: &quot; or &#34; for
    quotes, a backslash before each quote inside a JS string, or a \u0022 escape.
    Any of those hides every "url":"..." pair from the token pattern, which is why a
    page can carry window.initials and still yield no token.
    """
    import html as _html
    import re as _re

    bs = chr(92)                       # a backslash, spelled out so this file reads
    t = text or ""
    if "&quot;" in t or "&#34;" in t or "&#x22;" in t or "&amp;" in t:
        t = _html.unescape(t)
    if bs + "u0022" in t or bs + "u0027" in t:
        t = _re.sub(_re.escape(bs) + r"u([0-9a-fA-F]{4})",
                    lambda m: chr(int(m.group(1), 16)), t)
    if bs + '"' in t:
        t = t.replace(bs + '"', '"')
    if bs + "/" in t:
        t = t.replace(bs + "/", "/")
    return t


def _urls_in(page, limit):
    """The scan itself, on text as given."""
    import re

    out, seen = [], set()
    for m in re.finditer(TOKEN_RE, page or ""):
        url = decode_token(m.group(1))
        if url and url not in seen:
            seen.add(url)
            out.append(url)
        if len(out) >= limit:
            break
    return out


def urls_in(page, limit=4):
    """Every URL the page's tokens decode to, best kind first, deduplicated."""
    out = _urls_in(page, limit)
    if out or not page:
        return out
    bs = chr(92)
    if ("window.initials" in page or "&quot;" in page
            or (bs + '"') in page or (bs + "u0022") in page):
        return _urls_in(unescape_page(page), limit)     # an escaped copy of the page
    return out
