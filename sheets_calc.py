"""Reading a workbook: numbers, column lookups and the shape of an edit.

Moved out of bot.py without changes. Pure functions over openpyxl sheets; the
editing engine and the Arabic screens stay in bot.py.

openpyxl is imported inside the functions that need it, never at module level:
the bot imports this module at boot, and openpyxl with numpy behind it is 43 MB
of the plan's memory that a link job never touches.
"""
import logging
import re
import time

from fmt import num as _num, fmt_num as _fmt_num
from oplog import ops_log

log = logging.getLogger("bot")

_REF_RE = re.compile(r"\$?([A-Z]{1,3})\$?(\d{1,6})")

# Arabic-Indic and Persian digits, the two sets he actually types.
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_TASHKEEL = re.compile("[\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed\u0640]")


def norm_ar(text):
    """Arabic as the person means it: no tashkeel, alef/hamza/taa folded, ASCII digits.

    So «الكمية» matches «الكميه», «إجمالي» matches «اجمالى», and «١٢» is «12».
    """
    s = str(text or "").translate(_AR_DIGITS)
    s = _TASHKEEL.sub("", s)
    for a, b in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ٱ", "ا"), ("ة", "ه"),
                 ("ى", "ي"), ("ؤ", "و"), ("ئ", "ي")):
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s).strip().casefold()


def num_ar(value):
    """A number as he writes it, including Arabic-Indic digits and thousands marks."""
    if isinstance(value, str):
        value = value.translate(_AR_DIGITS).replace("\u066b", ".").replace("\u066c", ",")
    return _num(value)


def _cell_ref(ref):
    """«B2» or «b 2» -> (row, col). None when it is not a cell."""
    m = re.fullmatch(r"\s*\$?([A-Za-z]{1,3})\$?(\d{1,6})\s*", str(ref or ""))
    if not m:
        return None
    from openpyxl.utils import column_index_from_string

    try:
        return int(m.group(2)), column_index_from_string(m.group(1).upper())
    except Exception:  # noqa: BLE001
        return None


def _cell_num(ws, row, col, depth=0):
    """A number, or a simple formula (=B2*C2) evaluated against the sheet."""
    v = ws.cell(row=row, column=col).value
    n = num_ar(v)
    if n is not None:
        return n
    if not isinstance(v, str) or not v.startswith("=") or depth > 4:
        return None
    from openpyxl.utils import column_index_from_string

    expr = v[1:]
    for ref in _REF_RE.findall(expr):
        inner = _cell_num(ws, int(ref[1]), column_index_from_string(ref[0]), depth + 1)
        if inner is None:
            return None
        expr = expr.replace(ref[0] + ref[1], str(inner))
    if not re.fullmatch(r"[0-9+\-*/(). ]+", expr):
        return None
    try:
        return float(eval(expr, {"__builtins__": {}}, {}))  # noqa: S307
    except Exception:  # noqa: BLE001
        return None


def _find_col(ws, name):
    """Header name (Arabic or English), a column letter, or a 1-based number."""
    name = (name or "").strip()
    if not name:
        return None
    if name.isdigit():
        return int(name)
    if re.fullmatch(r"[A-Za-z]{1,2}", name):
        from openpyxl.utils import column_index_from_string

        try:
            return column_index_from_string(name.upper())
        except Exception:  # noqa: BLE001
            return None
    want = norm_ar(name)
    best = None
    for c in range(1, ws.max_column + 1):
        v = ws.cell(row=1, column=c).value
        if v is None:
            continue
        vs = norm_ar(v)
        if vs == want:
            return c
        if best is None and want and (want in vs or vs in want):
            best = c
    return best


def _numeric_cols(ws, limit=6):
    cols = []
    for c in range(1, ws.max_column + 1):
        vals = [ws.cell(row=r, column=c).value for r in range(2, min(ws.max_row, 60) + 1)]
        nums = [v for v in vals if num_ar(v) is not None]
        if nums and len(nums) >= max(2, len(vals) // 2):
            cols.append(c)
    return cols[:limit]


def _normalize_ops(ops):
    """Accept both {"op":"sort","by":...} and {"sort":{"by":...}}."""
    out = []
    for op in ops:
        if not isinstance(op, dict):
            continue
        if op.get("op"):
            out.append(op)
            continue
        if len(op) == 1:
            key, val = next(iter(op.items()))
            if isinstance(val, dict):
                merged = {"op": key}
                merged.update(val)
                out.append(merged)
                continue
            if isinstance(val, list) and val and isinstance(val[0], dict):
                merged = {"op": key}
                merged.update(val[0])
                out.append(merged)
                continue
        if op.get("name") and len(op) == 1:
            out.append({"op": "add_column", "name": op["name"]})
    return out


def xl_preview(path, max_rows=6, max_cols=7):
    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=False)
    out = []
    for ws in wb.worksheets[:2]:
        out.append("📄 %s — %d صف × %d عمود" % (ws.title, ws.max_row, ws.max_column))
        for row in ws.iter_rows(min_row=1, max_row=min(max_rows, ws.max_row),
                                max_col=min(max_cols, ws.max_column), values_only=True):
            out.append(" | ".join("—" if c is None else str(c)[:16] for c in row))
    return "\n".join(out)


def xl_sheets(path):
    import openpyxl

    wb = openpyxl.load_workbook(path)
    return [(ws.title, ws.max_row, ws.max_column) for ws in wb.worksheets]


def xl_to_csv(path, out_path, sheet=None):
    import csv

    import openpyxl

    wb = openpyxl.load_workbook(path)
    ws = wb[sheet] if sheet and sheet in wb.sheetnames else wb.worksheets[0]
    with open(out_path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        for row in ws.iter_rows(values_only=True):
            w.writerow(["" if v is None else v for v in row])
    return out_path


_SHEET_IN = re.compile(r"\s*(?:في|جوه|داخل)\s+"
                       r"(?:ال)?(?:شيت|ورقة|"
                       r"صفحة)\s+(.+)$")


def _sheet_from(text, sheets):
    """«في شيت المخزن» -> the real sheet name, when the workbook has it."""
    m = _SHEET_IN.search(text or "")
    if not m:
        return "", text
    want = norm_ar(m.group(1))
    for name in sheets or ():
        if norm_ar(name) == want or want.startswith(norm_ar(name)):
            return name, (text[:m.start()] + text[m.end():]).strip()
    return "", text


def _parse_one(text, headers):
    """One instruction fragment -> ops. The building block the splitter calls."""
    t = re.sub(r"\s+", " ", str(text or "").translate(_AR_DIGITS)).strip()
    low = t
    ops = []

    def done(items):
        return items

    # one cell: a cell reference, then = or the word for it, then the value
    m = re.search(r"\$?([A-Za-z]{1,3})(\d{1,6})\s*(?:=|يبقى|"
                  r"بقيمة|بـ|ب)\s*(.+)$", t)
    if m and not re.search("عمود|صف", t):
        ref = (m.group(1) + m.group(2)).upper()
        val = m.group(3).strip().strip("«»\"'")
        num = num_ar(val)
        if num is not None and re.fullmatch(r"[\s\d.,+\-]+", val):
            val = int(num) if float(num).is_integer() else num
        return done([{"op": "set_cell", "cell": ref, "value": val}])
    m = re.search(r"(?:امسح|احذف|شيل|"
                  r"فضّي|فضي)\s+(?:الخلية\s+)?"
                  r"\$?([A-Za-z]{1,3})(\d{1,6})\s*$", t)
    if m:
        return done([{"op": "set_cell", "cell": (m.group(1) + m.group(2)).upper(), "value": None}])

    def hdr(word):
        word = (word or "").strip().strip("«»\"'")
        for h in headers:
            if h and (h == word or h in word or word in h):
                return h
        return word

    m = re.search(r"(?:ضيف|أضف|اضف|زود|حط|اعمل|اعمللي)\s+عمود\s+(.+?)(?:\s+(?:بـ?|يساوي|=)\s*(.+))?$", low)
    if m:
        name = m.group(1).strip()
        expr = (m.group(2) or "").strip()
        op = {"op": "add_column", "name": hdr(name)}
        if expr:
            op["formula"] = expr
        ops.append(op)
        return ops

    m = re.search(r"(?:احسب|احسبلي|خلي)\s+(.+?)\s*(?:=|يساوي)\s*(.+)$", low)
    if m:
        return done([{"op": "add_column", "name": hdr(m.group(1)), "formula": m.group(2).strip()}])

    m = re.search(r"(?:غير|غيّر|بدل|خلي)\s+(?:اسم\s+)?(?:العمود\s+)?(.+?)\s+(?:لـ|ل|الى|إلى|يبقى)\s+(.+)$", low)
    if m:
        return done([{"op": "rename_column", "old": hdr(m.group(1)), "new": hdr(m.group(2))}])

    m = re.search(r"(?:امسح|احذف|شيل|الغي|ألغي)\s+(?:عمود\s+)?(.+)$", low)
    if m and "فاضي" not in low and "صف" not in low:
        return done([{"op": "delete_column", "column": hdr(m.group(1))}])

    if re.search(r"(?:امسح|شيل|احذف).*(?:فاضي|فاضية|الفاضية)", low):
        return done([{"op": "drop_empty"}])

    m = re.search(r"(?:رتب|رتّب|اعمل\s+ترتيب)\s+(?:حسب|على|بـ)?\s*(.+?)(?:\s+(تنازلي|بالعكس|من\s+الأكبر|من\s+الاكبر|تصاعدي|من\s+الأصغر))?$", low)
    if m:
        col = hdr(m.group(1))
        desc = bool(m.group(2) and any(w in m.group(2) for w in ("تنازلي", "بالعكس", "الأكبر", "الاكبر")))
        return done([{"op": "sort", "by": col, "desc": desc}])

    m = re.search(r"(?:اجمع|طلع)\s+(?:مجموع|إجمالي|اجمالي|total)?\s*(?:عمود\s*)?(.+)$", low)
    if m:
        return done([{"op": "sum", "column": hdr(m.group(1))}])
    m = re.search(r"(?:متوسط|average|avg)\s*(?:عمود\s*)?(.+)$", low)
    if m:
        return done([{"op": "avg", "column": hdr(m.group(1))}])
    m = re.search(r"(?:عدد|count)\s*(?:صفوف|قيم)?\s*(?:عمود\s*)?(.+)$", low)
    if m:
        return done([{"op": "count", "column": hdr(m.group(1))}])

    m = re.search(r"(?:فلتر|افلتر|فلترة|سيب|اعرض|شيل|امسح|احذف)\s+(?:بس\s+)?(?:اللي\s+)?(.+?)\s*(?:=|فيه|بيحتوي|فيها)\s*(.+)$", low)
    if m:
        invert = bool(re.match(r"(?:شيل|امسح|احذف)", low))
        return done([{"op": "filter", "column": hdr(m.group(1)), "eq": m.group(2).strip(), "invert": invert}])

    if re.search(r"(?:ماكرو|macro|vba|\.bas)", low):
        return done([{"op": "macro"}])

    if re.search(r"(?:داش\s*بورد|داشبورد|لوحة|لوحه)", low):
        return done([{"op": "dashboard"}])

    if re.search(r"(?:رسم|شارت|شكل)", low) or "chart" in low or re.search(r"(?:أعمدة|اعمدة|دائري|خط)\s*بياني", low):
        ctype = "bar"
        if re.search(r"دائري|دايري|بايند|pie", low):
            ctype = "pie"
        elif re.search(r"خط|line", low):
            ctype = "line"
        return done([{"op": "chart", "type": ctype}])

    if re.search(r"(?:جدول|شيت)\s*ملخص|sumif|ملخص", low):
        return done([{"op": "summary"}])

    m = re.search(r"(?:لون|لوّن|ظلل|علم)\s+(?:لي\s+)?(.+?)\s+(?:اللي|لو|قيمتها)?\s*"
                  r"(أقل\s+من|اقل\s+من|أكبر\s+من|اكبر\s+من)\s+(.+)$", low)
    if m:
        col = hdr(m.group(1))
        if any(w in m.group(2) for w in ("أقل", "اقل")):
            return done([{"op": "conditional", "column": col, "below": m.group(3).strip()}])
        return done([{"op": "conditional", "column": col, "above": m.group(3).strip()}])

    if re.search(r"(?:نسق|نسّق|تنسيق|بولد|bold|ثبت الهيدر)", low):
        return done([{"op": "format", "table": bool(re.search(r"جدول|table", low))}])

    if re.search(r"(?:اعكس|اقلب|عكس)\s+(?:ترتيب|الترتيب)", low):
        return done([{"op": "reverse"}])

    m = re.search(r"(?:شيل|امسح|احذف|فلتر|سيب)\s+(?:كل\s+)?(?:الصفوف\s+)?(?:اللي\s+)?"
                  r"(.+?)\s+(أقل\s+من|اقل\s+من|أكبر\s+من|اكبر\s+من|أعلى\s+من|اكتر\s+من)\s+(.+)$", low)
    if m:
        col = hdr(m.group(1))
        val = m.group(3).strip()
        invert = bool(re.match(r"(?:شيل|امسح|احذف)", low))
        if any(w in m.group(2) for w in ("أقل", "اقل")):
            return done([{"op": "filter", "column": col, "lt": val, "invert": invert}])
        return done([{"op": "filter", "column": col, "gt": val, "invert": invert}])

    if re.search(r"csv", low):
        return done([{"op": "to_csv"}])
    if re.search(r"(?:ادمج|دمج|جمع)\s+(?:ال)?شيتات", low):
        return done([{"op": "merge_sheets"}])
    m = re.search(r"(?:غير|غيّر)\s+اسم\s+الشيت\s+(?:لـ|ل|الى|إلى)\s+(.+)$", low)
    if m:
        return done([{"op": "rename_sheet", "new": m.group(1).strip()}])
    return ops


# The verbs that can start a new instruction inside one sentence. Used only to
# decide where a "و" is a conjunction and not part of a word.
_OP_VERBS = (
    "نسّق", "نسق", "تنسيق", "بولد", "اعمل", "اعمللي", "ضيف", "أضف", "اضف", "زود",
    "حط", "خلي", "غير", "غيّر", "بدل", "امسح", "احذف", "شيل", "الغي", "ألغي",
    "رتب", "رتّب", "اعكس", "اقلب", "عكس", "فلتر", "افلتر", "فلترة", "احسب",
    "احسبلي", "لون", "لوّن", "ظلل", "علم", "طلع", "اجمع", "اعرض", "سيب",
    "داشبورد", "داش بورد", "لوحة", "لوحه", "رسم", "شارت", "شكل", "ملخص", "جدول",
    "ادمج", "دمج", "جمع", "csv",
)
_SEP = re.compile(r"\s*(?:[\n;؛]|\s،\s|\sثم\s|\sوبعدها\s|\sوبعد\s|\sبعدها\s|"
                  r"\sبعد\sكده\s|\sوكمان\s|\sوبرضه\s|\sوأيضا\s)\s*")
_AND = re.compile(r"\s+و\s*(?=(?:%s))" % "|".join(re.escape(v) for v in _OP_VERBS))


# What each op is called on screen, and the ones worth telling him were left off.
OP_AR = {
    "format": "\u062a\u0646\u0633\u064a\u0642 \u0627\u0644\u0634\u064a\u062a",
    "dashboard": "\u062f\u0627\u0634\u0628\u0648\u0631\u062f",
    "chart": "\u0631\u0633\u0645 \u0628\u064a\u0627\u0646\u064a",
    "summary": "\u0645\u0644\u062e\u0635",
    "sort": "\u062a\u0631\u062a\u064a\u0628",
    "filter": "\u0641\u0644\u062a\u0631\u0629",
    "add_column": "\u0639\u0645\u0648\u062f \u062c\u062f\u064a\u062f",
    "delete_column": "\u062d\u0630\u0641 \u0639\u0645\u0648\u062f",
    "rename_column": "\u062a\u063a\u064a\u064a\u0631 \u0627\u0633\u0645 \u0639\u0645\u0648\u062f",
    "set_cell": "\u062a\u0639\u062f\u064a\u0644 \u062e\u0644\u064a\u0629",
    "sum": "\u0645\u062c\u0645\u0648\u0639",
    "avg": "\u0645\u062a\u0648\u0633\u0637",
    "count": "\u0639\u062f\u062f",
    "reverse": "\u0639\u0643\u0633 \u0627\u0644\u062a\u0631\u062a\u064a\u0628",
    "drop_empty": "\u062a\u0646\u0638\u064a\u0641 \u0627\u0644\u0641\u0627\u0636\u064a",
    "conditional": "\u062a\u0644\u0648\u064a\u0646 \u0634\u0631\u0637\u064a",
    "merge_sheets": "\u062f\u0645\u062c \u0627\u0644\u0634\u064a\u062a\u0627\u062a",
    "rename_sheet": "\u0627\u0633\u0645 \u0627\u0644\u0634\u064a\u062a",
    "to_csv": "\u062a\u0635\u062f\u064a\u0631 CSV",
    "macro": "\u0645\u0627\u0643\u0631\u0648",
}
# Only the ones a person would notice missing, so the line stays readable.
OP_BIG = ("format", "dashboard", "chart", "summary", "sort", "filter",
          "add_column", "delete_column", "conditional")


# The words that name each operation, so a mention can be told from a stray match.
# A string is a regex over the normalised sentence; a tuple is matched word by word,
# with the Arabic prefixes (و، ال، ب، ل، فال...) taken off the front of the word.
_MENTION = {
    "format": ("نسق", "تنسيق", "بولد", "عريض", "ستايل", "هيدر"),
    "dashboard": ("داشبورد", "لوحه", "داش"),
    "chart": ("رسم", "شارت", "تشارت", "chart", "بياني"),
    "summary": ("ملخص", "تقرير", "بيفوت", "pivot"),
    "sort": ("رتب", "ترتيب", "sort"),
    "filter": ("فلتر", "فلتره", "تصفيه"),
    "add_column": r"(?:^|[\sو])(?:ضيف|اضف|زود|حط|اعمل)\s+(?:لي\s+)?عمود",
    "delete_column": r"(?:^|[\sو])(?:امسح|احذف|شيل|الغي)\s+(?:لي\s+)?(?:ال)?عمود",
    "rename_column": r"اسم\s+(?:ال)?عمود",
    "set_cell": r"(?:^|[\s(])[a-z]{1,3}\s?\d{1,6}(?:$|[\s=،:])",
    "sum": ("اجمع", "مجموع", "احسب"),
    "avg": ("متوسط",),
    "count": ("عدد",),
    "reverse": ("اعكس", "عكس", "اقلب"),
    "drop_empty": ("فاضي", "فاضيه", "نضف", "نظف", "تنضيف", "تنظيف"),
    "conditional": ("تلوين", "لون", "شرطي"),
    "merge_sheets": ("ادمج", "دمج"),
    "rename_sheet": r"اسم\s+(?:ال)?شيت",
    "to_csv": ("csv",),
    "macro": ("ماكرو", "vba", "macro"),
}
_WORD_SPLIT = re.compile(r"[^\w\u0600-\u06ff]+", re.UNICODE)
_AR_PREFIX = ("وال", "بال", "فال", "كال", "لل", "ال", "و", "ب", "ف", "ل")


def _word_hit(low, words):
    """Whether one of these words is in the sentence, allowing for its Arabic prefixes."""
    for tok in _WORD_SPLIT.split(low):
        if not tok:
            continue
        # the word itself, and the word with its Arabic prefix taken off: «لون»
        # must match on its own, and «الفاضية» must match «فاضي»
        cands = [tok]
        for pre in _AR_PREFIX:
            if tok.startswith(pre) and len(tok) > len(pre) + 1:
                cands.append(tok[len(pre):])
        for cand in cands:
            for w in words:
                if cand.startswith(w):
                    return True
    return False


def op_named(kind, low):
    """Whether the sentence itself named this operation."""
    pats = _MENTION.get(str(kind or "").lower())
    if pats is None:
        return True  # no vocabulary of its own: nothing to check it against
    if isinstance(pats, str):
        return re.search(pats, low) is not None
    return _word_hit(low, pats)


def mentioned_ops(ops, text):
    """The ops the sentence actually named. A match on a word that only looks like
    an operation («خلي شكله أحلى» is not a column rename) is not an instruction."""
    low = norm_ar(text)
    return [o for o in ops or () if op_named(o.get("op"), low)]


def skipped_ops(ops, text=""):
    """The operations he asked for and did not get, named so a skip is never silent.

    Only what the sentence mentioned is named: printing the whole vocabulary after
    one operation is noise, not information.
    """
    used = {str(o.get("op") or "").lower() for o in ops or () if isinstance(o, dict)}
    if not str(text or "").strip():
        return []
    low = norm_ar(text)
    return [OP_AR[k] for k in OP_BIG if k not in used and op_named(k, low)]


def split_instruction(text):
    """«نسّق الشيت واعمل داش بورد ورسم بياني» -> three instructions, in order.

    A "و" only splits when a known verb follows it, so words that merely contain
    one (الوقود، وزن) are never cut in half.
    """
    out = []
    for chunk in _SEP.split(str(text or "")):
        chunk = (chunk or "").strip()
        if not chunk:
            continue
        for piece in _AND.split(chunk):
            piece = (piece or "").strip(" .،")
            if piece:
                out.append(piece)
    return out or [str(text or "").strip()]


def xl_parse_ar(text, headers, sheets=None):
    """One Arabic sentence -> every op it carries, in the order he said them."""
    t = re.sub(r"\s+", " ", str(text or "").translate(_AR_DIGITS)).strip()
    sheet, t = _sheet_from(t, sheets)
    ops = []
    for part in split_instruction(t):
        try:
            got = _parse_one(part, headers)
        except Exception as e:  # noqa: BLE001
            log.warning("op fragment skipped (%s): %s", part[:40], e)
            continue
        for op in got or ():
            if op not in ops:
                ops.append(op)
    if not ops:
        ops = _parse_one(t, headers) or []
    if sheet:
        for op in ops:
            op.setdefault("sheet", sheet)
    return ops


def sheet_stats(path, max_cols=30, sheet=None, budget=7000):
    """The numbers, over every row of every sheet: the model must not do arithmetic.

    It used to read the first two sheets and the first 250 rows, which is why a
    question about a 3,000 row catalogue got a confident wrong total. Every sheet
    is read now and the aggregates cover the whole column; the row cap is gone.
    """
    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=True)
    names = list(wb.sheetnames)
    sheets = [wb[sheet]] if sheet and sheet in names else [wb[n] for n in names]
    lines = ["الشيتات في الملف (%d): %s"
             % (len(names), " | ".join(names[:200]))]
    used = len(lines[0])
    skipped = 0
    for ws in sheets:
        headers, nums, texts, nrows = [], {}, {}, 0
        ncols = 0
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i == 0:
                headers = [str(c or "").strip() for c in row]
                ncols = len(headers)
                continue
            if all(v in (None, "") for v in row):
                continue
            nrows += 1
            for ci, v in enumerate(row):
                if ci >= max_cols:
                    break
                if isinstance(v, bool) or v in (None, ""):
                    continue
                if isinstance(v, (int, float)):
                    nums.setdefault(ci, []).append(float(v))
                else:
                    texts.setdefault(ci, set()).add(str(v).strip())
        block = [HDR % (ws.title, nrows, max(ncols, len(headers)))]
        block.append(COLS + " | ".join(
            (headers[ci] if ci < len(headers) and headers[ci] else COLN % (ci + 1))
            for ci in range(min(max_cols, max(ncols, len(headers))))))
        for ci in sorted(nums):
            vals = nums[ci]
            name = headers[ci] if ci < len(headers) and headers[ci] else COLN % (ci + 1)
            block.append(NUM % (name, _fmt_num(sum(vals)), _fmt_num(sum(vals) / len(vals)),
                                _fmt_num(min(vals)), _fmt_num(max(vals)), len(vals)))
        for ci in sorted(texts):
            if len(texts[ci]) < 2:
                continue
            name = headers[ci] if ci < len(headers) and headers[ci] else COLN % (ci + 1)
            sample = sorted(texts[ci])[:6]
            block.append(TXT % (name, len(texts[ci]), SEP.join(x[:20] for x in sample)))
        size = sum(len(x) + 1 for x in block)
        if used + size > budget and len(lines) > 1:
            skipped += 1
            continue
        lines.extend(block)
        used += size
    if skipped:
        lines.append(LEFT % skipped)
    return "\n".join(lines)


HDR = "== شيت «%s»: %d صف بيانات، %d عمود"
COLS = "الأعمدة: "
COLN = "عمود %d"
NUM = ("عمود «%s»: المجموع=%s، "
       "المتوسط=%s، الأقل=%s، "
       "الأكبر=%s، عدد القيم=%d")
TXT = ("عمود «%s» نصي: %d قيمة "
       "مختلفة، منها %s")
SEP = "، "
LEFT = ("وفي %d شيت كمان مش "
        "مذكورين هنا عشان "
        "الكلام يفضل مقروء.")

XL_NUM_FMT = "#,##0.##"


def _col_letter(i):
    from openpyxl.utils import get_column_letter

    return get_column_letter(i)


def _apply_one(wb, op, notes):
    """Apply one op to the workbook in memory. Notes say what happened, in Arabic."""
    kind = str(op.get("op") or "").lower()
    ws = _default_sheet(wb)
    if op.get("sheet") and op["sheet"] in wb.sheetnames:
        ws = wb[op["sheet"]]

    if kind in ("add_column", "add_col", "calc"):
        name = str(op.get("name") or op.get("column") or "عمود جديد").strip()
        col = ws.max_column + 1
        ws.cell(row=1, column=col, value=name)
        expr = op.get("formula") or op.get("expr") or ""
        fixed = op.get("value")
        for r in range(2, ws.max_row + 1):
            if all(ws.cell(row=r, column=c2).value in (None, "")
                   for c2 in range(1, col)):
                continue
            if expr:
                ws.cell(row=r, column=col, value=_formula_for(ws, expr, r))
            elif fixed is not None:
                ws.cell(row=r, column=col, value=fixed)
        notes.append("ضفت عمود «%s» في %s" % (name, ws.title))

    elif kind in ("rename_column", "rename_col"):
        old = op.get("old") or op.get("from")
        new = str(op.get("new") or op.get("to") or "").strip()
        c = _find_col(ws, str(old or ""))
        if not c or not new:
            notes.append("مش لاقي العمود «%s»" % old)
            return False
        ws.cell(row=1, column=c, value=new)
        notes.append("غيّرت اسم «%s» لـ «%s»" % (old, new))

    elif kind in ("delete_column", "delete_col", "drop_col"):
        c = _find_col(ws, str(op.get("column") or op.get("name") or ""))
        if not c:
            notes.append("مش لاقي العمود اللي عايز تمسحه")
            return False
        ws.delete_cols(c)
        notes.append("مسحت العمود «%s»" % (op.get("column") or op.get("name")))

    elif kind == "sort":
        c = _find_col(ws, str(op.get("by") or op.get("column") or ""))
        if not c:
            notes.append("مش لاقي عمود الترتيب")
            return False
        desc = bool(op.get("desc"))
        ncols = ws.max_column
        filled, blanks = [], []
        for r in range(2, ws.max_row + 1):
            payload = _row_payload(ws, r, ncols)
            num = _cell_num(ws, r, c)
            item = (r, payload, num)
            if num is None and payload[0][c - 1] in (None, ""):
                blanks.append(item)
            else:
                filled.append(item)

        def sort_key(item):
            num = item[2]
            if num is not None:
                return (0, 0, num, "")
            return (1, 0, 0.0, norm_ar(item[1][0][c - 1] or ""))

        filled.sort(key=sort_key, reverse=desc)
        moved = _reorder(ws, [(r, p) for r, p, _n in filled + blanks], 2)
        if moved < 0:
            notes.append("الشيت فيه خلايا مدمجة على أكتر من صف، مرتبتهاش عشان ماخربهاش")
            return False
        notes.append("رتبت حسب «%s» (%s)" % (op.get("by") or op.get("column"),
                                             "تنازلي" if desc else "تصاعدي"))

    elif kind in ("filter", "filter_rows"):
        c = _find_col(ws, str(op.get("column") or ""))
        if not c:
            notes.append("مش لاقي عمود الفلترة")
            return False
        want = op.get("eq", op.get("value"))
        contains = op.get("contains")
        gt, lt = op.get("gt"), op.get("lt")
        ncols = ws.max_column
        keep, dropped = [], 0
        for r in range(2, ws.max_row + 1):
            cell = ws.cell(row=r, column=c).value
            ok = True
            if contains is not None:
                ok = norm_ar(contains) in norm_ar(cell)
            elif gt is not None or lt is not None:
                num = num_ar(cell)
                ok = num is not None
                if ok and gt is not None:
                    ok = num > num_ar(gt)
                if ok and lt is not None:
                    ok = num < num_ar(lt)
            elif want is not None:
                ok = norm_ar(cell) == norm_ar(want)
            if op.get("invert"):
                ok = not ok
            if ok:
                keep.append((r, _row_payload(ws, r, ncols)))
            else:
                dropped += 1
        old_max = ws.max_row
        if _reorder(ws, keep, 2) < 0:
            notes.append("الشيت فيه خلايا مدمجة على أكتر من صف، فلترتهوش عشان ماخربهاش")
            return False
        if old_max > 1 + len(keep):
            ws.delete_rows(2 + len(keep), old_max - 1 - len(keep))
        notes.append("فلترت «%s» — سبت %d صف وشلت %d" % (op.get("column"), len(keep), dropped))

    elif kind in ("sum", "avg", "count", "aggregate"):
        c = _find_col(ws, str(op.get("column") or ""))
        if not c:
            notes.append("مش لاقي العمود اللي أحسبه")
            return False
        func = str(op.get("func") or kind).lower()
        vals = [_cell_num(ws, r, c) for r in range(2, ws.max_row + 1)]
        vals = [v for v in vals if v is not None]
        total = sum(vals) if func in ("sum", "total") else (sum(vals) / len(vals) if vals and func == "avg" else len(vals))
        r = ws.max_row + 2
        label = {"sum": "المجموع", "total": "المجموع", "avg": "المتوسط", "count": "العدد"}.get(func, func)
        ws.cell(row=r, column=max(1, c - 1), value="%s %s" % (label, op.get("column")))
        ws.cell(row=r, column=c, value=round(total, 4) if isinstance(total, float) else total)
        notes.append("%s «%s» = %s" % (label, op.get("column"), round(total, 2) if isinstance(total, float) else total))

    elif kind in ("reverse", "reverse_rows"):
        ncols = ws.max_column
        body = [(r, _row_payload(ws, r, ncols)) for r in range(2, ws.max_row + 1)]
        body.reverse()
        if _reorder(ws, body, 2) < 0:
            notes.append("الشيت فيه خلايا مدمجة على أكتر من صف، عكستهوش عشان ماخربهاش")
            return False
        notes.append("عكست ترتيب الصفوف")

    elif kind in ("drop_empty", "clean"):
        removed = 0
        for r in range(ws.max_row, 1, -1):
            empty = True
            for c2 in range(1, ws.max_column + 1):
                v = ws.cell(row=r, column=c2).value
                if v in (None, ""):
                    continue
                if isinstance(v, str) and v.startswith("=") and _cell_num(ws, r, c2) is None:
                    continue
                empty = False
                break
            if empty:
                ws.delete_rows(r)
                removed += 1
        notes.append("شلت %d صف فاضي" % removed)

    elif kind in ("merge_sheets", "merge"):
        target = ws
        for other in wb.worksheets:
            if other.title == target.title:
                continue
            for r in other.iter_rows(min_row=2, values_only=True):
                if all(v in (None, "") for v in r):
                    continue
                target.append(list(r))
        for other in list(wb.worksheets):
            if other.title != target.title:
                wb.remove(other)
        notes.append("دمجت الشيتات في «%s»" % target.title)

    elif kind in ("rename_sheet", "sheet_name"):
        new = str(op.get("new") or op.get("name") or "").strip()
        if new:
            ws.title = new[:31]
            notes.append("غيّرت اسم الشيت لـ «%s»" % ws.title)

    elif kind == "chart":
        ctype = str(op.get("type") or "bar").lower()
        ctype = {"أعمدة": "bar", "خط": "line", "دائري": "pie", "pie": "pie",
                 "line": "line", "bar": "bar"}.get(ctype, ctype)
        vcol = _find_col(ws, str(op.get("values") or op.get("value") or "")) or (
            _numeric_cols(ws) or [ws.max_column])[0]
        ccol = _find_col(ws, str(op.get("category") or op.get("by") or "")) or (
            _text_cols(ws) or [1])[0]
        if _add_chart(ws, ctype, ccol, vcol, op.get("title") or "رسم بياني"):
            notes.append("عملت رسم %s لعمود «%s»" % (
                {"bar": "أعمدة", "line": "خط", "pie": "دائري"}.get(ctype, ctype),
                ws.cell(row=1, column=vcol).value or vcol))
        else:
            notes.append("الشيت فاضي، مفيش بيانات أرسمها")

    elif kind == "dashboard":
        vcol = _find_col(ws, str(op.get("values") or "")) if op.get("values") else None
        ccol = _find_col(ws, str(op.get("category") or "")) if op.get("category") else None
        sh = _dashboard(wb, ws, vcol, ccol,
                        _find_col(ws, str(op.get("top") or "")) if op.get("top") else None)
        notes.append("عملت لوحة «%s» فيها أرقام ورسمين" % sh.title)

    elif kind in ("set_cell", "cell", "edit_cell"):
        ref = _cell_ref(op.get("cell") or op.get("ref") or op.get("where"))
        if not ref:
            notes.append("مش فاهم الخلية اللي أعدلها — اكتبها زي B2")
            return False
        row, col = ref
        if op.get("sheet") and op["sheet"] in wb.sheetnames:
            ws = wb[op["sheet"]]
        value = op.get("value")
        if value is None:
            value = op.get("text")
        if isinstance(value, str) and value.startswith("="):
            pass
        elif isinstance(value, str):
            maybe = num_ar(value)
            if maybe is not None and re.fullmatch(r"[\s\d.,+\-٠-٩۰-۹]+", value or ""):
                value = int(maybe) if float(maybe).is_integer() else maybe
        cell = ws.cell(row=row, column=col)
        before = cell.value
        cell.value = value  # the cell keeps its font, fill, border and number format
        notes.append("«%s» في %s: من %s لـ %s" % (
            (op.get("cell") or op.get("ref")), ws.title,
            "فاضي" if before in (None, "") else before, value))

    elif kind in ("format", "formatting"):
        _format_sheet(ws, header=op.get("header", True), freeze=op.get("freeze", True),
                      widths=op.get("widths", True), numfmt=op.get("numfmt", True),
                      table=bool(op.get("table")))
        notes.append("نسقت الشيت (هيدر بولد، عرض أعمدة، تثبيت الهيدر)")

    elif kind in ("conditional", "highlight"):
        col = _find_col(ws, str(op.get("column") or ""))
        if not col:
            notes.append("مش لاقي العمود اللي ألوّنه")
            return False
        rng = _conditional(ws, col, op.get("below"), op.get("above"), bool(op.get("below_avg")))
        notes.append("لوّنت الخلايا في «%s» (%s)" % (op.get("column"), rng))

    elif kind in ("summary", "sumif"):
        kcol = _find_col(ws, str(op.get("key") or op.get("group") or op.get("column") or ""))
        vcol = _find_col(ws, str(op.get("values") or op.get("value") or ""))
        # the ملخص button carries no parameters, so the columns are chosen the way a
        # person would: the first text column to group by, the first number to add up
        if not kcol:
            texts = _text_cols(ws)
            kcol = texts[0] if texts else 1
        if not vcol:
            nums = _numeric_cols(ws)
            vcol = nums[0] if nums else kcol
        if ws.max_row < 2 or all(ws.cell(row=r, column=kcol).value in (None, "")
                                 for r in range(2, ws.max_row + 1)):
            notes.append("الشيت فاضي، مفيش حاجة ألخصها")
            return False
        sh = _summary_block(wb, ws, kcol, vcol, str(op.get("func") or "sum"))
        notes.append("عملت شيت «%s» بمعادلات SUMIF" % sh.title)

    elif kind == "macro":
        notes.append("ماكرو VBA جاهز كملف .bas")

    elif kind == "to_csv":
        pass  # handled by the caller

    else:
        notes.append("عملية مش معروفة: %s" % kind)


    return True


def xl_apply(path, ops, out_path, results=None):
    """Apply a list of ops to a copy of the workbook. Returns (path, notes)."""
    import openpyxl

    wb = openpyxl.load_workbook(path, keep_vba=str(path).lower().endswith(".xlsm"))
    notes = []
    for op in _normalize_ops(ops):
        n0 = len(notes)
        ok = True
        try:
            ok = _apply_one(wb, op, notes)
        except Exception as e:  # noqa: BLE001
            # one op that cannot run must not throw away the ops that can
            log.warning("op %r failed: %s", op.get("op"), e)
            ok = False
            notes.append("العملية «%s» مش اتعملت، وكمّلت الباقي" % (op.get("op") or "؟"))
        if results is not None:
            results.append({"op": str(op.get("op") or "").lower(),
                            "ok": bool(ok),
                            "note": notes[n0] if len(notes) > n0 else ""})

    wb.save(out_path)
    try:
        done = sorted({str(o.get("op") or "op") for o in (ops or []) if isinstance(o, dict)})
        if done:
            ops_log("sheet:%s" % ",".join(done)[:36], True, 0, "ops")
    except Exception:  # noqa: BLE001
        pass
    return out_path, notes


def _add_chart(ws, kind, cat_col, val_col, title, anchor="H2", target=None):
    from openpyxl.chart import BarChart, LineChart, PieChart, Reference

    last = ws.max_row
    if last < 2:
        return None
    data = Reference(ws, min_col=val_col, min_row=1, max_row=last)
    cats = Reference(ws, min_col=cat_col, min_row=2, max_row=last)
    cls = {"bar": BarChart, "line": LineChart, "pie": PieChart}.get(kind, BarChart)
    chart = cls()
    chart.title = title or "رسم"
    chart.add_data(data, titles_from_data=True)
    chart.set_categories(cats)
    chart.height = 8
    chart.width = 16
    (target or ws).add_chart(chart, anchor)
    return chart


def _conditional(ws, col, below=None, above=None, below_avg=False):
    from openpyxl.formatting.rule import CellIsRule, FormulaRule
    from openpyxl.styles import PatternFill
    from openpyxl.utils import get_column_letter

    letter = get_column_letter(col)
    rng = "%s2:%s%d" % (letter, letter, ws.max_row)
    red = PatternFill("solid", start_color="FFC7CE", end_color="FFC7CE")
    green = PatternFill("solid", start_color="C6EFCE", end_color="C6EFCE")
    yellow = PatternFill("solid", start_color="FFEB9C", end_color="FFEB9C")
    if below is not None:
        ws.conditional_formatting.add(rng, CellIsRule(operator="lessThan", formula=[str(below)], fill=red))
    if above is not None:
        ws.conditional_formatting.add(rng, CellIsRule(operator="greaterThan", formula=[str(above)], fill=green))
    if below_avg:
        ws.conditional_formatting.add(
            rng, FormulaRule(formula=["$%s2<AVERAGE($%s$2:$%s$%d)" % (letter, letter, letter, ws.max_row)],
                             fill=yellow))
    return rng


def _dashboard(wb, ws, value_col=None, cat_col=None, top_col=None):
    from openpyxl.styles import Alignment, Font, PatternFill

    name = "لوحة"
    n = 2
    while name in wb.sheetnames:
        name = "لوحة %d" % n
        n += 1
    sh = wb.create_sheet(name, 0)
    sh.merge_cells("B2:H2")
    title = sh["B2"]
    title.value = "لوحة %s" % ws.title
    title.font = Font(bold=True, size=20, color="FFFFFF")
    title.fill = PatternFill("solid", start_color="1F4E79")
    title.alignment = Alignment(horizontal="center", vertical="center")
    sh.row_dimensions[2].height = 34

    nums = _numeric_cols(ws)
    texts = _text_cols(ws)
    value_col = value_col or (nums[0] if nums else None)
    cat_col = cat_col or (texts[0] if texts else 1)
    top_col = top_col or value_col

    sh["B4"] = "الصفوف"
    sh["C4"] = ws.max_row - 1
    row = 5
    for c in nums[:3]:
        name = ws.cell(row=1, column=c).value or "عمود"
        sh.cell(row=row, column=2, value="مجموع %s" % name)
        sh.cell(row=row, column=3, value="=SUM('%s'!%s2:%s%d)" % (
            ws.title, _col_letter(c), _col_letter(c), ws.max_row))
        sh.cell(row=row + 1, column=2, value="متوسط %s" % name)
        sh.cell(row=row + 1, column=3, value="=AVERAGE('%s'!%s2:%s%d)" % (
            ws.title, _col_letter(c), _col_letter(c), ws.max_row))
        row += 2
    for r in range(4, row):
        sh.cell(row=r, column=2).font = Font(bold=True)
        sh.cell(row=r, column=3).number_format = XL_NUM_FMT

    if value_col and ws.max_row > 1:
        label = ws.cell(row=1, column=value_col).value or ""
        _add_chart(ws, "bar", cat_col, value_col, "مقارنة %s" % label, anchor="H4", target=sh)
        _add_chart(ws, "pie", cat_col, value_col, "توزيع %s" % label, anchor="H24", target=sh)

    if top_col and ws.max_row > 2:
        pairs = []
        for r in range(2, ws.max_row + 1):
            v = _cell_num(ws, r, top_col)
            if v is not None:
                pairs.append((v, [ws.cell(row=r, column=c).value for c in range(1, min(4, ws.max_column) + 1)]))
        pairs.sort(reverse=True)
        sh.cell(row=row + 2, column=2, value="أكبر 5 صفوف").font = Font(bold=True)
        for i, (_, vals) in enumerate(pairs[:5], start=row + 3):
            for j, v in enumerate(vals, start=2):
                sh.cell(row=i, column=j, value=v)

    for col, width in (("B", 22), ("C", 14), ("D", 12), ("E", 14)):
        sh.column_dimensions[col].width = width
    sh.sheet_view.showGridLines = False
    return sh


def _default_sheet(wb):
    """The data sheet: skip the sheets we generated ourselves."""
    for ws in wb.worksheets:
        if not ws.title.startswith("لوحة") and not ws.title.startswith("ملخص"):
            return ws
    return wb.worksheets[0]


def _format_sheet(ws, header=True, freeze=True, widths=True, numfmt=True, table=False):
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    if header and ws.max_row >= 1:
        fill = PatternFill("solid", start_color="1F4E79")
        for c in range(1, ws.max_column + 1):
            cell = ws.cell(row=1, column=c)
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = fill
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    if freeze:
        ws.freeze_panes = "A2"
    if widths:
        for c in range(1, ws.max_column + 1):
            longest = 8
            for r in range(1, min(ws.max_row, 200) + 1):
                v = ws.cell(row=r, column=c).value
                if v is not None:
                    longest = max(longest, min(40, len(str(v)) + 2))
            ws.column_dimensions[get_column_letter(c)].width = longest
    if numfmt:
        for c in _numeric_cols(ws):
            for r in range(2, ws.max_row + 1):
                ws.cell(row=r, column=c).number_format = XL_NUM_FMT
    if table and ws.max_row > 1:
        from openpyxl.worksheet.table import Table, TableStyleInfo

        ref = "A1:%s%d" % (get_column_letter(ws.max_column), ws.max_row)
        try:
            t = Table(displayName="Tbl%d" % int(time.time() % 100000), ref=ref)
            t.tableStyleInfo = TableStyleInfo(name="TableStyleMedium2", showRowStripes=True)
            ws.add_table(t)
        except Exception as e:  # noqa: BLE001
            log.warning("table style skipped: %s", e)


def _formula_for(ws, expr, row):
    """=الكمية * السعر  ->  =B2*C2, using the header row to find each column."""
    expr = expr.strip().lstrip("=").strip()
    pairs = []
    for c in range(1, ws.max_column + 1):
        h = ws.cell(row=1, column=c).value
        if h is None:
            continue
        hs = str(h).strip()
        if hs and hs in expr:
            pairs.append((hs, _col_letter(c) + str(row)))
    for hs, ref in sorted(pairs, key=lambda p: -len(p[0])):
        expr = expr.replace(hs, ref)
    return "=" + expr


def _set(ws, row, col, value):
    ws.cell(row=row, column=col).value = value


def _row_payload(ws, r, ncols):
    """One row as it really is: values, the exact style of every cell, and its height."""
    from copy import copy

    values, styles = [], []
    for c in range(1, ncols + 1):
        cell = ws.cell(row=r, column=c)
        values.append(cell.value)
        styles.append(copy(cell._style))
    dim = ws.row_dimensions.get(r)
    return (values, styles, getattr(dim, "height", None) if dim is not None else None)


def _write_payload(ws, r, payload, delta=0):
    """Put a row back with its formatting intact. delta shifts relative formulas."""
    from copy import copy

    values, styles, height = payload
    for i, c in enumerate(range(1, len(values) + 1)):
        cell = ws.cell(row=r, column=c)
        try:
            cell._style = copy(styles[i])
        except Exception:  # noqa: BLE001
            pass
        v = values[i]
        if isinstance(v, str) and v.startswith("=") and delta:
            v = _shift_formula(v, delta)
        cell.value = v
    if height:
        ws.row_dimensions[r].height = height


def _body_merges(ws, first_row, last_row):
    """Merged ranges inside the data body, and how many span more than one row."""
    inside, spans = [], 0
    for rng in list(ws.merged_cells.ranges):
        if rng.max_row < first_row or rng.min_row > last_row:
            continue
        if rng.min_row != rng.max_row:
            spans += 1
        inside.append((rng.min_row, rng.min_col, rng.max_col))
    return inside, spans


def _reorder(ws, order, first_row=2):
    """Write the body back in this order, keeping every row's own formatting.

    order is a list of (original_row, payload). Returns the number of rows whose
    position changed, or -1 when a merge spans more than one data row: moving
    those rows one by one would tear the merge apart, so the caller says so
    instead of quietly wrecking the sheet.
    """
    inside, spans = _body_merges(ws, first_row, ws.max_row)
    if spans:
        return -1
    for rng in list(ws.merged_cells.ranges):
        if rng.max_row >= first_row:
            ws.unmerge_cells(str(rng))
    single = {row: (c1, c2) for row, c1, c2 in inside}
    moved = 0
    for i, (orig, payload) in enumerate(order, start=first_row):
        if orig != i:
            moved += 1
        _write_payload(ws, i, payload, delta=i - orig)
        if orig in single:
            c1, c2 = single[orig]
            ws.merge_cells(start_row=i, start_column=c1, end_row=i, end_column=c2)
    return moved


def _shift_formula(text, delta):
    if not isinstance(text, str) or not text.startswith("=") or not delta:
        return text

    def bump(m):
        return m.group(1) + str(int(m.group(2)) + delta)

    return _REF_RE.sub(bump, text)


def _summary_block(wb, ws, key_col, val_col, func="sum"):
    from openpyxl.utils import get_column_letter

    name = "ملخص"
    n = 2
    while name in wb.sheetnames:
        name = "ملخص %d" % n
        n += 1
    out = wb.create_sheet(name)
    kh = ws.cell(row=1, column=key_col).value or "المفتاح"
    vh = ws.cell(row=1, column=val_col).value or "القيمة"
    out.append(["%s" % kh, "%s %s" % ("مجموع" if func == "sum" else "عدد", vh)])
    seen = []
    for r in range(2, ws.max_row + 1):
        k = ws.cell(row=r, column=key_col).value
        if k in (None, "") or k in seen:
            continue
        seen.append(k)
    kref = "$%s$2:$%s$%d" % (get_column_letter(key_col), get_column_letter(key_col), ws.max_row)
    vref = "$%s$2:$%s$%d" % (get_column_letter(val_col), get_column_letter(val_col), ws.max_row)
    for i, k in enumerate(seen, start=2):
        out.cell(row=i, column=1, value=k)
        if func == "sum":
            out.cell(row=i, column=2, value="=SUMIF(%s,A%d,%s)" % (kref, i, vref))
        else:
            out.cell(row=i, column=2, value="=COUNTIF(%s,A%d)" % (kref, i))
    from openpyxl.styles import Font

    total = len(seen) + 2
    out.cell(row=total, column=1, value="الإجمالي").font = Font(bold=True)
    out.cell(row=total, column=2, value="=SUM(B2:B%d)" % (total - 1)).font = Font(bold=True)
    _format_sheet(out)
    return out


def _text_cols(ws, limit=3):
    cols = []
    for c in range(1, ws.max_column + 1):
        vals = [ws.cell(row=r, column=c).value for r in range(2, min(ws.max_row, 60) + 1)]
        vals = [v for v in vals if v not in (None, "")]
        if vals and all(_num(v) is None for v in vals):
            cols.append(c)
    return cols[:limit]
