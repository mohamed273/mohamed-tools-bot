"""Reading a workbook: numbers, column lookups and the shape of an edit.

Moved out of bot.py without changes. Pure functions over openpyxl sheets; the
editing engine and the Arabic screens stay in bot.py.
"""
import re

from openpyxl.utils import column_index_from_string

from fmt import num as _num, fmt_num as _fmt_num

_REF_RE = re.compile(r"\$?([A-Z]{1,3})\$?(\d{1,6})")


def _cell_num(ws, row, col, depth=0):
    """A number, or a simple formula (=B2*C2) evaluated against the sheet."""
    v = ws.cell(row=row, column=col).value
    n = _num(v)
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
    best = None
    for c in range(1, ws.max_column + 1):
        v = ws.cell(row=1, column=c).value
        if v is None:
            continue
        vs = str(v).strip()
        if vs == name:
            return c
        if best is None and (name in vs or vs in name):
            best = c
    return best


def _numeric_cols(ws, limit=6):
    cols = []
    for c in range(1, ws.max_column + 1):
        vals = [ws.cell(row=r, column=c).value for r in range(2, min(ws.max_row, 60) + 1)]
        nums = [v for v in vals if _num(v) is not None]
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


def xl_parse_ar(text, headers):
    """Deterministic Arabic parser for the everyday edits. Returns ops or []."""
    t = re.sub(r"\s+", " ", text).strip()
    low = t
    ops = []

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
        return [{"op": "add_column", "name": hdr(m.group(1)), "formula": m.group(2).strip()}]

    m = re.search(r"(?:غير|غيّر|بدل|خلي)\s+(?:اسم\s+)?(?:العمود\s+)?(.+?)\s+(?:لـ|ل|الى|إلى|يبقى)\s+(.+)$", low)
    if m:
        return [{"op": "rename_column", "old": hdr(m.group(1)), "new": hdr(m.group(2))}]

    m = re.search(r"(?:امسح|احذف|شيل|الغي|ألغي)\s+(?:عمود\s+)?(.+)$", low)
    if m and "فاضي" not in low and "صف" not in low:
        return [{"op": "delete_column", "column": hdr(m.group(1))}]

    if re.search(r"(?:امسح|شيل|احذف).*(?:فاضي|فاضية|الفاضية)", low):
        return [{"op": "drop_empty"}]

    m = re.search(r"(?:رتب|رتّب|اعمل\s+ترتيب)\s+(?:حسب|على|بـ)?\s*(.+?)(?:\s+(تنازلي|بالعكس|من\s+الأكبر|من\s+الاكبر|تصاعدي|من\s+الأصغر))?$", low)
    if m:
        col = hdr(m.group(1))
        desc = bool(m.group(2) and any(w in m.group(2) for w in ("تنازلي", "بالعكس", "الأكبر", "الاكبر")))
        return [{"op": "sort", "by": col, "desc": desc}]

    m = re.search(r"(?:اجمع|طلع)\s+(?:مجموع|إجمالي|اجمالي|total)?\s*(?:عمود\s*)?(.+)$", low)
    if m:
        return [{"op": "sum", "column": hdr(m.group(1))}]
    m = re.search(r"(?:متوسط|average|avg)\s*(?:عمود\s*)?(.+)$", low)
    if m:
        return [{"op": "avg", "column": hdr(m.group(1))}]
    m = re.search(r"(?:عدد|count)\s*(?:صفوف|قيم)?\s*(?:عمود\s*)?(.+)$", low)
    if m:
        return [{"op": "count", "column": hdr(m.group(1))}]

    m = re.search(r"(?:فلتر|افلتر|فلترة|سيب|اعرض|شيل|امسح|احذف)\s+(?:بس\s+)?(?:اللي\s+)?(.+?)\s*(?:=|فيه|بيحتوي|فيها)\s*(.+)$", low)
    if m:
        invert = bool(re.match(r"(?:شيل|امسح|احذف)", low))
        return [{"op": "filter", "column": hdr(m.group(1)), "eq": m.group(2).strip(), "invert": invert}]

    if re.search(r"(?:ماكرو|macro|vba|\.bas)", low):
        return [{"op": "macro"}]

    if re.search(r"(?:داش\s*بورد|داشبورد|لوحة|لوحه)", low):
        return [{"op": "dashboard"}]

    if re.search(r"(?:رسم|شارت|شكل)", low) or "chart" in low or re.search(r"(?:أعمدة|اعمدة|دائري|خط)\s*بياني", low):
        ctype = "bar"
        if re.search(r"دائري|دايري|بايند|pie", low):
            ctype = "pie"
        elif re.search(r"خط|line", low):
            ctype = "line"
        return [{"op": "chart", "type": ctype}]

    if re.search(r"(?:جدول|شيت)\s*ملخص|sumif|ملخص", low):
        return [{"op": "summary"}]

    m = re.search(r"(?:لون|لوّن|ظلل|علم)\s+(?:لي\s+)?(.+?)\s+(?:اللي|لو|قيمتها)?\s*"
                  r"(أقل\s+من|اقل\s+من|أكبر\s+من|اكبر\s+من)\s+(.+)$", low)
    if m:
        col = hdr(m.group(1))
        if any(w in m.group(2) for w in ("أقل", "اقل")):
            return [{"op": "conditional", "column": col, "below": m.group(3).strip()}]
        return [{"op": "conditional", "column": col, "above": m.group(3).strip()}]

    if re.search(r"(?:نسق|نسّق|تنسيق|بولد|bold|ثبت الهيدر)", low):
        return [{"op": "format", "table": bool(re.search(r"جدول|table", low))}]

    if re.search(r"(?:اعكس|اقلب|عكس)\s+(?:ترتيب|الترتيب)", low):
        return [{"op": "reverse"}]

    m = re.search(r"(?:شيل|امسح|احذف|فلتر|سيب)\s+(?:كل\s+)?(?:الصفوف\s+)?(?:اللي\s+)?"
                  r"(.+?)\s+(أقل\s+من|اقل\s+من|أكبر\s+من|اكبر\s+من|أعلى\s+من|اكتر\s+من)\s+(.+)$", low)
    if m:
        col = hdr(m.group(1))
        val = m.group(3).strip()
        invert = bool(re.match(r"(?:شيل|امسح|احذف)", low))
        if any(w in m.group(2) for w in ("أقل", "اقل")):
            return [{"op": "filter", "column": col, "lt": val, "invert": invert}]
        return [{"op": "filter", "column": col, "gt": val, "invert": invert}]

    if re.search(r"csv", low):
        return [{"op": "to_csv"}]
    if re.search(r"(?:ادمج|دمج|جمع)\s+(?:ال)?شيتات", low):
        return [{"op": "merge_sheets"}]
    m = re.search(r"(?:غير|غيّر)\s+اسم\s+الشيت\s+(?:لـ|ل|الى|إلى)\s+(.+)$", low)
    if m:
        return [{"op": "rename_sheet", "new": m.group(1).strip()}]
    return ops


def sheet_stats(path, max_rows=250, max_cols=12):
    """Deterministic numbers: the model must not do arithmetic in its head."""
    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=True)
    lines = []
    for ws in wb.worksheets[:2]:
        rows = list(ws.iter_rows(min_row=1, max_row=min(max_rows, ws.max_row),
                                 max_col=min(max_cols, ws.max_column), values_only=True))
        if not rows:
            continue
        headers = [str(c or "").strip() or ("عمود %d" % (i + 1)) for i, c in enumerate(rows[0])]
        data = rows[1:]
        nums = {}
        for ci in range(len(headers)):
            vals = []
            for r in data:
                v = r[ci] if ci < len(r) else None
                if isinstance(v, bool):
                    continue
                if isinstance(v, (int, float)):
                    vals.append(float(v))
                elif isinstance(v, str):
                    try:
                        vals.append(float(v.replace(",", "").strip()))
                    except ValueError:
                        pass
            if vals:
                nums[ci] = vals
        lines.append("== شيت «%s»: %d صف بيانات، %d عمود" % (ws.title, len(data), len(headers)))
        lines.append("الأعمدة: " + " | ".join(headers))
        for ci, vals in nums.items():
            lines.append("عمود «%s»: المجموع=%s، المتوسط=%s، الأقل=%s، الأكبر=%s، عدد القيم=%d"
                         % (headers[ci], _fmt_num(sum(vals)),
                            _fmt_num(sum(vals) / len(vals)),
                            _fmt_num(min(vals)), _fmt_num(max(vals)), len(vals)))
        cols = sorted(nums)
        if len(cols) == 2:
            c1, c2 = cols
            pairs, tot = [], 0.0
            for r in data:
                a = r[c1] if c1 < len(r) else None
                b = r[c2] if c2 < len(r) else None
                if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                    prod = float(a) * float(b)
                    pairs.append((r[0] if r else "", prod))
                    tot += prod
            if pairs:
                lines.append("حاصل ضرب «%s × %s» لكل صف: %s"
                             % (headers[c1], headers[c2],
                                "، ".join("%s=%s" % (str(p[0])[:18], _fmt_num(p[1]))
                                          for p in pairs[:40])))
                lines.append("مجموع حاصل الضرب لكل الصفوف = %s" % _fmt_num(tot))
        for ci in nums:
            text_col = next((i for i in range(len(headers)) if i not in nums), None)
            if text_col is None:
                continue
            groups = {}
            for r in data:
                key = r[text_col] if text_col < len(r) else None
                val = r[ci] if ci < len(r) else None
                if key is None or not isinstance(val, (int, float)):
                    continue
                groups.setdefault(str(key), 0.0)
                groups[str(key)] += float(val)
            if groups and len(groups) <= 12:
                lines.append("تجميع عمود «%s» على «%s»: %s"
                             % (headers[ci], headers[text_col],
                                "، ".join("%s=%s" % (k, _fmt_num(v))
                                          for k, v in sorted(groups.items(), key=lambda x: -x[1]))))
    return "\n".join(lines)
