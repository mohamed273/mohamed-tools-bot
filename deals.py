"""The deal layer: what counts as an offer, and how one is read into a row.

Moved out of bot.py without changes, except that the directory it reads is
handed over by bot.py instead of computed here. Pure text, url and price work
plus the digest data: no telegram, no bot state.
"""
import glob
import json
import os
import re
import time

from fmt import ar as _ar, fmt_num as _fmt_num, num as _num

DEAL_DIR = None      # set by bot.py to <work dir>/groups

DEAL_WORDS = re.compile(
    r"خصم|تخفيض|عرض|عروض|كود|كوبون|كوبونات|برومو|خصومات|%|٪|جنيه|ج\.م|"
    r"EGP|coupon|promo|discount|sale|offer|deal", re.I)

DEAL_URL = re.compile(r"https?://[^\s<>\"']+|t\.me/[^\s<>\"']+")

DEAL_CODE = re.compile(
    r"(?:كود|كود الخصم|كوبون|code|coupon|promo)[\s:\-–]*([A-Za-z0-9_\-]{3,24})", re.I)

AR_TATWEEL = "\u0640"

AR_MARKS = re.compile(r"[\u0617-\u061A\u064B-\u0652\u0670\u06D6-\u06ED]")

def _norm_ar(t):
    return AR_MARKS.sub("", (t or "").replace(AR_TATWEEL, ""))

def classify_group_text(text):
    """offer / None - plain code, no model."""
    t = _norm_ar(text or "")
    has_price = bool(re.search(
        r"\d+\s*%|٪|جنيه|ج\.م|EGP|\d+\s*ج(?![ا-ي])|خصم|تخفيض|كوبون|كود|coupon|"
        r"promo|discount|code:|\boffer\b|\bdeal\b|سعر|بدلا من|بدل من", t, re.I))
    if has_price:
        return "offer"
    return None

def _deal_dir():
    if not DEAL_DIR:
        raise RuntimeError("deals.DEAL_DIR is not set")
    os.makedirs(DEAL_DIR, exist_ok=True)
    return DEAL_DIR

_EMOJI_RX = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2190-\u21FF"
    "\u2300-\u23FF\u25A0-\u25FF\u2934-\u2935\u3030\u303D\u3297\u3299"
    "\uFE0F\u20E3]")

_HASH_RX = re.compile(r"[#\uff03][^\s#]+")

_BULLET_RX = re.compile(r"[\U0001F535\U0001F539\u25AA\uFE0F\u25FE\U0001F538\u2022\u25CF\u25E6]")

_META_RX = re.compile(
    r"(?:السعر|سعر|بدل|خصم|البائع|رابط|لينك|كود|coupon|code|offer|price)\s*[:\uff1a]", re.I)

_PRICE_UNIT_RX = re.compile(
    r"(\d[\d,\.]{0,10})\s*(?:جنيه|ج\.م|ج(?![ا-ي])|EGP|LE|ريال|درهم)", re.I)

_PRICE_BSER_RX = re.compile(r"(?:بسعر|بـ|ب)\s*(\d[\d,\.]{0,10})")

_OLD_RX = re.compile(r"بدل\s*:?\s*(\d[\d,\.]{0,10})")

_DISC_RX = re.compile(r"خصم\s*(\d{1,2})\s*%|(\d{1,2})\s*%")

_AMZ_TAG_RX = re.compile(
    r"[?&](?:tag|linkCode|ascsubtag|psc|th|ref_|ref|smid|qid|sr)=[^&\s]*", re.I)

_BOILER_RXS = [re.compile(p, re.I) for p in (
    r"أضغط هنا[^\n]*", r"اضغط هنا[^\n]*", r"اشتري من هنا[^\n]*", r"اطلب من هنا[^\n]*",
    r"لينك العرض\s*:?", r"رابط العرض\s*:?", r"لينك الشراء\s*:?", r"رابط الشراء\s*:?",
    r"للطلب\s*:?[^\n]*", r"buy now[^\n]*", r"shop now[^\n]*", r"شوف العرض[^\n]*",
    r"عرض التفاصيل[^\n]*", r"البائع\s*:?[^\n]*", r"سماعا طيبا[^\n]*", r"شكرا[^\n]*",
)]

_COMPARE_FILLER = {
    "عرض", "عروض", "تخفيض", "تخفيضات", "خصم", "جديد", "جديدة", "الان", "وصل", "وصلت",
    "متوفر", "اتوفر", "كمية", "بسعر", "سعر", "جنيه", "ج", "للبيع", "امازون", "من", "في",
    "على", "مع", "الي", "او", "و", "هو", "هي", "ده", "دي", "كمان", "بس", "فقط", "جميع",
    "كل", "اقوى", "افضل", "اصلي", "جودة", "عالية", "لينك", "رابط", "كود", "كوبون", "code",
}

def _clean_url(u):
    """Drop tracking params (Amazon tag= etc.) but keep the product path."""
    import html as _html

    if not u:
        return ""
    u = _html.unescape(_html.unescape(u))
    u = u.strip().rstrip(").,،؛;]")
    if u.endswith("…") or u.endswith("..."):
        return ""
    u = _AMZ_TAG_RX.sub("", u)
    u = re.sub(r"\?&", "?", u)
    u = re.sub(r"&{2,}", "&", u)
    u = re.sub(r"[?&]$", "", u)
    return u

def _asin(u):
    m = re.search(r"/(?:dp|gp/product|product)/([A-Z0-9]{10})", u or "")
    if m:
        return "asin:" + m.group(1)
    m = re.search(r"link\.amazon/([A-Za-z0-9]+)", u or "")
    if m:
        return "lamz:" + m.group(1).lower()
    return ""

def _url_key(u):
    u = (u or "").lower()
    u = re.sub(r"^https?://", "", u)
    u = re.sub(r"^www\.", "", u)
    u = u.split("?")[0].rstrip("/")
    return u

def _tokens(text):
    t = _norm_ar(text or "").lower()
    t = (t.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
         .replace("ى", "ي").replace("ة", "ه"))
    t = re.sub(r"[^\w\u0600-\u06FF]+", " ", t)
    out = set()
    for w in t.split():
        if len(w) < 2 or w in _COMPARE_FILLER:
            continue
        out.add(w)
    return out

def _clean_body(text):
    """Strip urls, hashtags, CTA lines and seller lines, keep the words."""
    t = text or ""
    t = re.sub(r"https?://\S+", " ", t)
    t = _HASH_RX.sub(" ", t)
    lines = []
    for line in t.splitlines():
        if _META_RX.search(line) and len(re.sub(r"\D", "", line)) >= 2:
            continue
        lines.append(line)
    t = "\n".join(lines)
    for rx in _BOILER_RXS:
        t = rx.sub(" ", t)
    t = _norm_ar(t)
    t = re.sub(r"(?:بسعر|بـ|ب)\s*\d[\d,\.]*\s*(?:جنيه|ج\.م|ج(?![ا-ي]))?", " ", t)
    t = re.sub(r"\d[\d,\.]{0,10}\s*(?:جنيه|ج\.م|ج(?![ا-ي]))", " ", t)
    t = re.sub(r"(?:بدل|قبل|كان)\s*:?\s*\d[\d,\.]*\s*(?:جنيه|ج\.م|ج(?![ا-ي]))?", " ", t)
    t = re.sub(r"خصم\s*\d{1,2}\s*[%٪]", " ", t)
    t = re.sub(r"\(?\s*\d{1,2}\s*[%٪]\s*\)?", " ", t)
    t = re.sub(r"\s*[—–-]\s*$", " ", t)
    t = _EMOJI_RX.sub(" ", t)
    t = re.sub(r"[✅❌🔗💰🔥📱💥🔵🔹▪◾🔸•●◦]+", " ", t)
    t = re.sub(r"\(\s*\)", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" -–—|·•:،,.()")
    t = re.sub(r"\s*[—–-]\s*$", "", t)
    return t.strip()

def _title_of(text, limit=60):
    t = _clean_body(text)
    t = re.sub(r"^(?:عرض|عروض|جديد|وصل حديثا|متوفر|اتوفر|اتوفرت كمية)\s+", "", t).strip()
    if not t:
        return ""
    if len(t) > limit:
        cut = t[:limit + 1]
        sp = cut.rfind(" ")
        t = (cut[:sp] if sp > limit * 0.45 else cut).rstrip(" -،.,") + "…"
    return t

def _price_of(text):
    """(price, old, discount%) out of one post or one item inside it."""
    t = _norm_ar(text or "")
    price = old = disc = None
    m = _PRICE_UNIT_RX.search(t)
    if m:
        price = _num(m.group(1))
    if price is None:
        m = _PRICE_BSER_RX.search(t)
        if m:
            price = _num(m.group(1))
    m = _OLD_RX.search(t)
    if m:
        old = _num(m.group(1))
    m = _DISC_RX.search(t)
    if m:
        disc = int(m.group(1) or m.group(2))
    if disc is None and price and old and old > price:
        disc = int(round((old - price) * 100.0 / old))
    return price, old, disc

def _split_post(text, links):
    """A batch post (Mego style) -> one item per bullet."""
    parts = [p for p in _BULLET_RX.split(text or "") if p and p.strip()]
    parts = [p.strip() for p in parts if len(p.strip()) > 12]
    if len(parts) >= 2 and sum(1 for p in parts if _PRICE_UNIT_RX.search(_norm_ar(p))
                               or _PRICE_BSER_RX.search(_norm_ar(p))) >= 2:
        return parts
    return [text or ""]

def deal_items(hours=24, kind="offer", across=True):
    """Clean, de-duplicated list of what came in, newest first.

    across=True collapses the same product across sources (for the digest);
    across=False keeps one row per source, which is what comparing needs.
    """
    cutoff = time.time() - hours * 3600
    raw = []
    for path in glob.glob(os.path.join(_deal_dir(), "*.jsonl")):
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if float(row.get("t") or 0) < cutoff:
                        continue
                    text = row.get("text") or ""
                    row_kind = row.get("kind") or classify_group_text(text)
                    if row_kind != kind:
                        continue
                    raw.append(row)
        except FileNotFoundError:
            continue
    raw.sort(key=lambda r: -float(r.get("t") or 0))
    items, seen_url, seen_title = [], {}, []
    for row in raw:
        text = row.get("text") or ""
        src = row.get("title") or row.get("chat") or "جروب"
        links = [_clean_url(u) for u in (row.get("links") or []) if u]
        links = [u for u in links if u]
        if not links:
            links = [_clean_url(u) for u in DEAL_URL.findall(text)]
            links = [u for u in links if u]
        segments = _split_post(text, links)
        for idx, seg in enumerate(segments):
            seg_links = [_clean_url(u) for u in DEAL_URL.findall(seg)]
            seg_links = [u for u in seg_links if u]
            url = seg_links[0] if seg_links else ""
            if not url and links:
                url = links[idx] if idx < len(links) else links[0]
            title = _title_of(seg)
            price, old, disc = _price_of(seg)
            if not title or len(title) < 6:
                continue
            code = DEAL_CODE.search(_norm_ar(seg))
            item = {"title": title, "price": price, "old": old, "disc": disc,
                    "code": (code.group(1) if code else ""), "url": url,
                    "src": src, "t": row.get("t"),
                    "pid": row.get("pid") or re.sub(r"\W+", "", title)[:24]}
            ak = _asin(url)
            ukey = ak or (_url_key(url) if url else "")
            if ukey and not across:
                ukey = ukey + "|" + src
            if ukey and ukey in seen_url:
                continue
            tk = re.sub(r"[^\w\u0600-\u06FF]+", "", title.lower())[:40]
            if not across:
                tk = tk + "|" + src
            dup = False
            for prev in seen_title:
                if not tk or not prev:
                    continue
                if tk == prev:
                    dup = True
                    break
                if len(tk) > 12 and len(prev) > 12:
                    same = sum(1 for a, b in zip(tk, prev) if a == b)
                    if abs(len(tk) - len(prev)) <= 6 and same >= int(0.82 * max(len(tk), len(prev))):
                        dup = True
                        break
            if dup:
                continue
            if ukey:
                seen_url[ukey] = True
            seen_title.append(tk)
            items.append(item)
    return items

def _plural(n, one, few, many):
    n = int(n or 0)
    return one if n == 1 else (few if n <= 10 else many)

def compare_text(query, days=3):
    q = _tokens(query)
    if not q:
        return ""
    cands = []
    for it in deal_items(days * 24, "offer", across=False):
        if not it.get("price"):
            continue
        shared = q & _tokens(it["title"])
        if not shared:
            continue
        score = len(shared) / float(len(q))
        if score < 0.6:
            continue
        if len(q) >= 2 and len(shared) < 2:
            continue
        cands.append((score, it))
    if not cands:
        return ""
    # anchor on the best textual match, then keep only the same product:
    # a title has to look like the anchor, not just like the query
    cands.sort(key=lambda x: (-x[0], x[1]["price"]))
    anchor_toks = _tokens(cands[0][1]["title"])
    best = {}
    for score, it in cands:
        tt = _tokens(it["title"])
        common = anchor_toks & tt
        if not common or len(common) / float(max(1, min(len(anchor_toks), len(tt)))) < 0.5:
            continue
        src = it.get("src") or "مصدر"
        cur = best.get(src)
        if not cur or it["price"] < cur["price"]:
            best[src] = it
    if not best:
        return ""
    rows = sorted(best.values(), key=lambda i: i["price"])
    q_show = re.sub(r"\s+", " ", query).strip()[:40]
    if len(rows) == 1:
        one = rows[0]
        return ("🔍 لقيت عرض واحد بس لـ«%s»: %s بـ%s ج\n%s\n\n"
                "مفيش مصدر تاني عنده نفس الحاجة دلوقتي، فمفيش مقارنة."
                % (q_show, one.get("src"), _fmt_num(one["price"]), one.get("url") or ""))
    lines = ["🔍 «%s» — لقيت %s %s من %s %s:"
             % (q_show, _ar(len(rows)), _plural(len(rows), "عرض", "عروض", "عرض"),
                _ar(len(rows)), _plural(len(rows), "مصدر", "مصادر", "مصدر")), ""]
    for n, it in enumerate(rows, 1):
        lines.append("%s. %s — %s ج" % (_ar(n), (it.get("src") or "")[:30], _fmt_num(it["price"])))
        if it.get("url"):
            lines.append(it["url"])
    gap = rows[1]["price"] - rows[0]["price"]
    lines.append("")
    if gap <= 0:
        lines.append("الأرخص: %s بـ%s ج — ونفس السعر عند %s كمان."
                     % ((rows[0].get("src") or "")[:30], _fmt_num(rows[0]["price"]),
                        (rows[1].get("src") or "")[:30]))
    else:
        pct = int(round(gap * 100.0 / rows[1]["price"])) if rows[1]["price"] else 0
        lines.append("الأرخص: %s بـ%s ج — أوفر بـ%s ج (%s%%) من اللي بعده."
                     % ((rows[0].get("src") or "")[:30], _fmt_num(rows[0]["price"]),
                        _fmt_num(gap), _ar(pct)))
    return "\n".join(lines)

