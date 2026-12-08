"""Reading a workbook: numbers, column lookups and the shape of an edit.

Moved out of bot.py without changes. Pure functions over openpyxl sheets; the
editing engine and the Arabic screens stay in bot.py.
"""
import re

from openpyxl.utils import column_index_from_string

from fmt import num as _num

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
