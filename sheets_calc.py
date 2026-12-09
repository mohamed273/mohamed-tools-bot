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


XL_NUM_FMT = "#,##0.##"


def _col_letter(i):
    from openpyxl.utils import get_column_letter

    return get_column_letter(i)


def xl_apply(path, ops, out_path):
    """Apply a list of ops to a copy of the workbook. Returns (path, notes)."""
    import openpyxl

    wb = openpyxl.load_workbook(path)
    notes = []
    for op in _normalize_ops(ops):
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
                continue
            ws.cell(row=1, column=c, value=new)
            notes.append("غيّرت اسم «%s» لـ «%s»" % (old, new))

        elif kind in ("delete_column", "delete_col", "drop_col"):
            c = _find_col(ws, str(op.get("column") or op.get("name") or ""))
            if not c:
                notes.append("مش لاقي العمود اللي عايز تمسحه")
                continue
            ws.delete_cols(c)
            notes.append("مسحت العمود «%s»" % (op.get("column") or op.get("name")))

        elif kind == "sort":
            c = _find_col(ws, str(op.get("by") or op.get("column") or ""))
            if not c:
                notes.append("مش لاقي عمود الترتيب")
                continue
            desc = bool(op.get("desc"))
            body = [(r, [ws.cell(row=r, column=c2).value
                         for c2 in range(1, ws.max_column + 1)])
                    for r in range(2, ws.max_row + 1)]
            filled, blanks = [], []
            for item in body:
                if _cell_num(ws, item[0], c) is None and item[1][c - 1] in (None, ""):
                    blanks.append(item)
                else:
                    filled.append(item)

            def sort_key(item, c=c):
                num = _cell_num(ws, item[0], c)
                if num is not None:
                    return (0, 0, num, "")
                return (1, 0, 0.0, str(item[1][c - 1] or ""))

            filled.sort(key=sort_key, reverse=desc)
            ordered = filled + blanks
            for i, (orig, row) in enumerate(ordered, start=2):
                delta = i - orig
                for j, v in enumerate(row, start=1):
                    _set(ws, i, j, _shift_formula(v, delta))
            notes.append("رتبت حسب «%s» (%s)" % (op.get("by") or op.get("column"),
                                                 "تنازلي" if desc else "تصاعدي"))

        elif kind in ("filter", "filter_rows"):
            c = _find_col(ws, str(op.get("column") or ""))
            if not c:
                notes.append("مش لاقي عمود الفلترة")
                continue
            want = op.get("eq", op.get("value"))
            contains = op.get("contains")
            gt, lt = op.get("gt"), op.get("lt")
            keep = [list(ws.iter_rows(min_row=1, max_row=1, values_only=True))[0]]
            dropped = 0
            for r in ws.iter_rows(min_row=2, values_only=True):
                cell = r[c - 1]
                ok = True
                if contains is not None:
                    ok = str(contains) in str(cell or "")
                elif gt is not None or lt is not None:
                    num = _num(cell)
                    ok = num is not None
                    if ok and gt is not None:
                        ok = num > _num(gt)
                    if ok and lt is not None:
                        ok = num < _num(lt)
                elif want is not None:
                    ok = str(cell or "").strip() == str(want).strip()
                if op.get("invert"):
                    ok = not ok
                if ok:
                    keep.append(list(r))
                else:
                    dropped += 1
            for r in range(ws.max_row, 1, -1):
                ws.delete_rows(r)
            for i, row in enumerate(keep, start=1):
                for j, v in enumerate(row, start=1):
                    _set(ws, i, j, v)
            notes.append("فلترت «%s» — سبت %d صف وشلت %d" % (op.get("column"), len(keep) - 1, dropped))

        elif kind in ("sum", "avg", "count", "aggregate"):
            c = _find_col(ws, str(op.get("column") or ""))
            if not c:
                notes.append("مش لاقي العمود اللي أحسبه")
                continue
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
            body = [(r, [ws.cell(row=r, column=c2).value
                         for c2 in range(1, ws.max_column + 1)])
                    for r in range(2, ws.max_row + 1)]
            body.reverse()
            for i, (orig, row) in enumerate(body, start=2):
                delta = i - orig
                for j, v in enumerate(row, start=1):
                    _set(ws, i, j, _shift_formula(v, delta))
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

        elif kind in ("format", "formatting"):
            _format_sheet(ws, header=op.get("header", True), freeze=op.get("freeze", True),
                          widths=op.get("widths", True), numfmt=op.get("numfmt", True),
                          table=bool(op.get("table")))
            notes.append("نسقت الشيت (هيدر بولد، عرض أعمدة، تثبيت الهيدر)")

        elif kind in ("conditional", "highlight"):
            col = _find_col(ws, str(op.get("column") or ""))
            if not col:
                notes.append("مش لاقي العمود اللي ألوّنه")
                continue
            rng = _conditional(ws, col, op.get("below"), op.get("above"), bool(op.get("below_avg")))
            notes.append("لوّنت الخلايا في «%s» (%s)" % (op.get("column"), rng))

        elif kind in ("summary", "sumif"):
            kcol = _find_col(ws, str(op.get("key") or op.get("group") or op.get("column") or ""))
            vcol = _find_col(ws, str(op.get("values") or op.get("value") or ""))
            if not kcol:
                notes.append("مش لاقي عمود التجميع")
                continue
            if not vcol:
                nums = _numeric_cols(ws)
                vcol = nums[0] if nums else kcol
            sh = _summary_block(wb, ws, kcol, vcol, str(op.get("func") or "sum"))
            notes.append("عملت شيت «%s» بمعادلات SUMIF" % sh.title)

        elif kind == "macro":
            notes.append("ماكرو VBA جاهز كملف .bas")

        elif kind == "to_csv":
            pass  # handled by the caller

        else:
            notes.append("عملية مش معروفة: %s" % kind)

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
