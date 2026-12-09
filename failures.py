"""What a failed download says: one stable code, one Arabic sentence, one block to forward.

The table below is the single source of truth. A code always means the same
kind of failure, the first matching row wins, and anything unmapped gets the
generic code rather than an invented one.

Nothing here may carry a secret: redact() strips query strings, cookie headers
and token-looking values before a block is shown or copied.
"""
import re

GENERIC = "F-99"
# The page lane puts this marker in its line when the site serves its age gate
# instead of a player. It lives here so the lane and the classifier cannot drift.
AGE_GATE = "بوابة سن"
# The page lane puts this one in its line when every exit it dialled came back with
# nothing at all: the site was never reached, which is not the same as being refused.
NO_EXIT = "مفيش بروكسي"
# The page lane puts this one in its line when the page it did reach builds its video
# inside the site's own player (jwplayer, hls.js, an /api/stream call, or a second page
# we opened for nothing) and hands out no link. The site answered: the player is the
# only way in, and we do not run it. Neither a refusal nor a broken site.
PLAYER_ONLY = "مشغل جوه الصفحة"

# code, kind, patterns (lower case, first match wins)
TABLE = (
    ("F-01", "unavailable", ("private video", "is private", "has been removed", "been deleted",
                             "no longer available", "video unavailable", "does not exist",
                             "unavailable")),
    ("F-02", "copyright", ("copyright",)),
    ("F-03", "geo", ("not available in your country", "available in your country",
                     "in your country", "geo-restricted", "geo restricted")),
    ("F-04", "age", ("age-restricted", "age restricted", "confirm your age")),
    ("F-05", "members-only", ("members-only", "members only", "join this channel")),
    ("F-06", "drm", ("drm", "widevine", "playready", "fairplay", "encrypted media")),
    ("F-07", "rate-limited", ("429", "too many requests", "rate limit", "throttl", "try again later")),
    ("F-08", "sign-in", ("sign in to confirm", "not a bot", "login required", "requires authentication",
                         "account authentication", "use --cookies", "cookies-from-browser",
                         "registered users", "sign in")),
    ("F-09", "site-refused", ("403", "forbidden", "blocked", "unexpected response")),
    ("F-10", "no-link", ("unsupported url", "unable to extract", "cannot parse data", "no video",
                         "requested format is not available", "no formats", "no downloadable")),
    ("F-11", "network", ("timed out", "timeout", "connection", "dns", "network", "unreachable",
                         "reset by peer", "eof occurred", "ssl", "certificate")),
    ("F-12", "too-big", ("max-filesize", "larger than max", "file is bigger", "too large")),
    ("F-13", "tool-missing", ("could not start", "no module named", "ffmpeg", "ffprobe",
                              "not installed")),
    # The tool itself crashed on the page: the site changed under it. Kept last so a more
    # specific row above wins when the text names a real reason.
    ("F-14", "site-changed", ("an extractor error has occurred", "extractor error",
                               "traceback (most recent call last)", "keyerror", "typeerror",
                               "attributeerror", "indexerror")),
    # Not a text match: this one is read off the page itself, because the page is all
    # there is to go on. The site asks for age verification and a login, so it sends
    # no player config at all. Nothing on our side is broken and nothing changed.
    ("F-15", "age-gate", ()),
    # Also read off the lanes, never off text: nothing answered, so there is no text.
    ("F-16", "no-exit", ()),
    # Read off the lanes too: the page arrived and its player page was opened, and
    # neither carried a link we can follow. Honest name, honest next step.
    ("F-17", "player-only", ()),
)

SENTENCES = {
    "F-01": "الفيديو مش موجود خلاص (خاص أو محذوف). لو معاك نسخة على تليفونك ابعتهالي وأنا أظبطها.",
    "F-02": "الموقع شايل الفيديو بسبب حقوق نشر. جرّب مصدر تاني.",
    "F-03": "الفيديو ممنوع في بلد السيرفر. نزّله على تليفونك وابعتهولي الملف.",
    "F-04": "الفيديو محتاج تأكيد سن. نزّله من تليفونك وابعتهولي الملف.",
    "F-05": "المحتوى ده للمشتركين في القناة بس. نزّله من حسابك وابعتهولي الملف.",
    "F-06": "الفيديو محمي بحقوق رقمية (DRM) ومش بينزل أصلاً. لو معاك نسخة ابعتهالي.",
    "F-07": "الموقع رافض الطلبات الكتير دلوقتي. استنى شوية وجرّب تاني.",
    "F-08": "الموقع بيطلب تسجيل دخول، والسيرفر مش هيعرف يعملها. نزّله من تليفونك وابعتهولي الملف.",
    "F-09": "الموقع بيحجب السيرفرات المجانية. جرّب لينك تاني، أو نزّله على تليفونك وابعتهولي الملف.",
    "F-10": "مالقيتش لينك تحميل مباشر للينك ده. نزّله على تليفونك وابعتهولي الملف وأنا أظبطه.",
    "F-11": "النت أو الموقع قطع في النص. جرّب تاني بعد شوية.",
    "F-12": "الملف أكبر من الحد المسموح على السيرفر. جرّب جودة أقل أو ملف أصغر.",
    "F-13": "أداة التنزيل مش متاحة على السيرفر دلوقتي. جرّب تاني بعد شوية.",
    "F-14": "الموقع غيّر حاجة في صفحته، والأداة اللي بتنزّل محتاجة تحديث. جرّب تاني بعد شوية، "
            "ولو نفس الحكاية دوس «📋 انسخ التفاصيل» وابعتلي النص وأنا أظبطها.",
    "F-15": "الموقع بيطلب تأكيد السن وتسجيل دخول للسيرفر اللي في المنطقة دي، فبيوصل من غير "
            "بيانات الفيديو خالص، ومفيش حاجة عندنا تتصلح هنا. نزّله من تليفونك وابعتهولي الملف "
            "وأنا أبعتهولك.",
    "F-16": "الموقع مش راضي يفتح من السيرفر ده دلوقتي، وجرّبت عناوين تانية كلها فشلت. "
            "جرّب تاني بعد دقيقة، ولو نفس الحكاية نزّله من تليفونك وابعتهولي الملف وأنا أبعتهولك.",
    GENERIC: "حصل خطأ مش معروف عندي. دوس «📋 انسخ التفاصيل» وابعتلي النص ده وأنا أشوفه.",
    "F-17": "الموقع بيشغّل الفيديو بمشغل جوه صفحته، ومش بيدّي لينك جاهز ننزّله. "
            "نزّله من تليفونك وابعتهولي الملف وأنا أبعتهولك.",
}

# What he actually sees in the chat: one short line, what happened plus the single next
# step. The longer wording above is kept for the block he forwards, so nothing is lost.
SHORT = {
    "F-01": "الفيديو مش موجود خلاص. لو معاك نسخة على تليفونك ابعتهالي.",
    "F-02": "الموقع شايله بسبب حقوق نشر. جرّب مصدر تاني.",
    "F-03": "ممنوع في بلد السيرفر. نزّله من تليفونك وابعتهولي الملف.",
    "F-04": "محتاج تأكيد سن. نزّله من تليفونك وابعتهولي الملف.",
    "F-05": "للمشتركين بس. نزّله من تليفونك وابعتهولي الملف.",
    "F-06": "محمي بحقوق رقمية ومش بينزل. لو معاك نسخة ابعتهالي.",
    "F-07": "الموقع رافض الطلبات الكتير. استنى شوية وجرّب تاني.",
    "F-08": "بيطلب تسجيل دخول. نزّله من تليفونك وابعتهولي الملف.",
    "F-09": "الموقع بيحجب السيرفر. جرّب لينك تاني أو نزّله من تليفونك.",
    "F-10": "مالقيتش لينك تحميل مباشر. نزّله من تليفونك وابعتهولي الملف.",
    "F-11": "النت قطع في النص. جرّب تاني بعد شوية.",
    "F-12": "الملف أكبر من الحد. جرّب جودة أقل.",
    "F-13": "أداة التنزيل مش متاحة دلوقتي. جرّب تاني بعد شوية.",
    "F-14": "الموقع غيّر صفحته والأداة محتاجة تحديث. جرّب تاني بعد شوية.",
    "F-15": "الموقع بيطلب تأكيد السن والدخول. نزّله من تليفونك وابعتهولي الملف.",
    "F-16": "الموقع مش راضي يفتح من السيرفر. جرّب تاني بعد دقيقة، أو نزّله من تليفونك.",
    "F-17": "الفيديو جوه مشغل الموقع ومفيش لينك جاهز. نزّله من تليفونك وابعتهولي الملف.",
    GENERIC: "حصل خطأ مش معروف. دوس «📋 انسخ التفاصيل» وابعتلي النص.",
}

KINDS = {code: kind for code, kind, _ in TABLE}
KINDS[GENERIC] = "unknown"

_URL_QUERY = re.compile(r"(https?://[^\s?#]+)\?[^\s]*", re.I)
_TOKEN_PARAM = re.compile(r"(?i)\b(token|sig|signature|key|auth|authorization|expires|hdnts|hdntl|"
                          r"policy|session|sid|jwt)=[^&\s\"']+")
_LONG_SECRET = re.compile(r"\b[A-Za-z0-9_\-]{40,}\b")
_COOKIE_HEADER = re.compile(r"(?i)\bcookie\s*:\s*[^\n]*")
_COOKIE_FLAG = re.compile(r"--cookies\s+\S+")
_COOKIE_FILE = re.compile(r"\S*cookies\.txt")
_IDS = re.compile(r"(?i)\b(chat_id|user_id|from_id|message_id)=\S+")
_BEARER = re.compile(r"(?i)\bbearer\s+\S+")


def redact(text):
    """Strip anything that must not leave the bot: queries, cookies, tokens, ids."""
    t = str(text or "")
    t = _COOKIE_HEADER.sub("cookie: [hidden]", t)
    t = _BEARER.sub("Bearer [hidden]", t)
    t = _COOKIE_FLAG.sub("--cookies [hidden]", t)
    t = _COOKIE_FILE.sub("[hidden]", t)
    t = _IDS.sub(lambda m: m.group(1) + "=[hidden]", t)
    t = _URL_QUERY.sub(r"\1?[hidden]", t)
    t = _TOKEN_PARAM.sub(lambda m: m.group(1) + "=[hidden]", t)
    t = _LONG_SECRET.sub("[hidden]", t)
    return t


def classify(raw, state="error", lanes=None):
    """The code for this failure. Never invents one: unmapped text gets the generic code.

    lanes, when given, is what each lane saw. One of those lines can describe the page
    itself, which is the only way to tell an age gate apart from a site that broke: the
    gate carries no error text at all, only a page with no player in it.
    """
    if lanes:
        seen = " ".join(str(v or "") for v in (lanes.values() if hasattr(lanes, "values") else []))
        if AGE_GATE in seen:            # the site refused: it asked for age and a login
            return "F-15"
        if PLAYER_ONLY in seen:         # it answered; only its own player has the video
            return "F-17"
        if NO_EXIT in seen:             # nothing answered at all: never reached
            return "F-16"
    if state == "timeout":
        return "F-11"
    low = str(raw or "").lower()
    if not low:
        return GENERIC
    for code, _kind, patterns in TABLE:
        for p in patterns:
            if p in low:
                return code
    return GENERIC


# A site that asks for a sign-in is a dead end only when he has no session saved. With a
# session on disk the honest line is that the session went stale, and the next step is to
# send a fresh one, not to download the file by hand.
EXPIRED_SESSION = "الجلسة المحفوظة انتهت. صدّر cookies.txt جديد من الإضافة وابعتهولي."


def sentence(code, session_expired=False):
    """The one short line he sees in the chat."""
    if code == "F-08" and session_expired:
        return EXPIRED_SESSION
    return SHORT.get(code) or SHORT[GENERIC]


def explained(code):
    """The longer wording, kept for the block he forwards when he wants the why."""
    return SENTENCES.get(code) or SENTENCES[GENERIC]


def explain(raw, state="error", lanes=None, session_expired=False):
    """(code, Arabic sentence) for this failure."""
    code = classify(raw, state, lanes)
    return code, sentence(code, session_expired=session_expired)


def _error_line(raw):
    """The tool's own line, trimmed: the part a programmer would want first."""
    text = str(raw or "")
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("ERROR:") or "Error:" in s or "error" in s.lower():
            return s[:300]
    tail = [s.strip() for s in text.splitlines() if s.strip()]
    return (tail[-1] if tail else "")[:300]


def detail_block(code, raw="", host="", build="", tool="", kind="", lanes=None):
    """A plain-text block he can forward. No secrets, no chat id, no formatting.

    lanes, when given, is {lane name: what it saw}. One short line per lane: it is
    the only way to tell from his phone which lane was reached and what stopped it.
    """
    lines = [
        "كود العطل: %s" % code,
        "النوع: %s" % (kind or KINDS.get(code) or "unknown"),
        "الموقع: %s" % (host or "غير معروف"),
        "الأداة: %s" % (tool or "yt-dlp"),
        "الإصدار: %s" % (build or "غير معروف"),
        "الخطأ: %s" % (redact(_error_line(raw)) or "مفيش نص خطأ"),
        "الشرح: %s" % explained(code),
    ]
    if lanes:
        lines.append("المسارات:")
        for name, verdict in lanes.items():
            lines.append("• %s: %s" % (name, redact(verdict)[:130] or "مفيش نتيجة"))
    return "\n".join(lines)
