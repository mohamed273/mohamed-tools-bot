"""The PDF builder: a sheet rendered to pages with an Arabic-capable font.

Moved out of bot.py without changes. The font is downloaded once into WORK/fonts
and reused after that; the Arabic shaping falls back to arabic_reshaper when
Pillow was built without raqm. bot.py sets WORK at import.
"""
import logging
import os
import shutil

from imgkit import _pil
from net import UA, http_fetch

log = logging.getLogger("bot")

WORK = ""       # bot sets this at import: the durable data dir

FONT_URL = ("https://github.com/google/fonts/raw/main/ofl/notonaskharabic/"
            "NotoNaskhArabic%5Bwght%5D.ttf")

def _ensure_font():
    d = os.path.join(WORK, "fonts")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "arabic.ttf")
    if os.path.exists(p) and os.path.getsize(p) > 50000:
        return p
    import urllib.request

    req = urllib.request.Request(FONT_URL, headers={"User-Agent": UA})
    with http_fetch(req, timeout=60) as resp, open(p + ".part", "wb") as fh:
        shutil.copyfileobj(resp, fh)
    os.replace(p + ".part", p)
    log.info("font ready %s bytes", os.path.getsize(p))
    return p

def _shape_ar(text):
    """Pillow with raqm shapes Arabic itself; without it, reshape and reorder by hand."""
    try:
        from PIL import features

        if features.check("raqm"):
            return text
    except Exception:  # noqa: BLE001
        pass
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display

        return get_display(arabic_reshaper.reshape(text))
    except Exception:  # noqa: BLE001
        return text

def xl_to_pdf(path, out, max_rows=60, max_cols=8):
    """Render the first sheet as a clean PDF table (no LibreOffice on this host)."""
    from openpyxl import load_workbook

    Image = _pil()
    from PIL import ImageDraw, ImageFont

    wb = load_workbook(path, data_only=True)
    ws = wb[wb.sheetnames[0]]
    rows = []
    for r in range(1, min(ws.max_row, max_rows) + 1):
        row = []
        for c in range(1, min(ws.max_column, max_cols) + 1):
            v = ws.cell(row=r, column=c).value
            row.append("" if v is None else str(v))
        if any(x.strip() for x in row):
            rows.append(row)
    if not rows:
        raise RuntimeError("empty sheet")
    ncols = max(len(r) for r in rows)
    font_path = _ensure_font()
    font = ImageFont.truetype(font_path, 24)
    widths = []
    for i in range(ncols):
        longest = 6
        for r in rows:
            cell = r[i] if i < len(r) else ""
            longest = max(longest, min(30, len(cell)))
        widths.append(30 + longest * 13)
    total_w = sum(widths) + 60
    per_page = 20
    pages = []
    for start in range(0, len(rows), per_page):
        chunk = rows[start:start + per_page]
        height = 40 + len(chunk) * 44 + 40
        img = Image.new("RGB", (total_w, height), "white")
        draw = ImageDraw.Draw(img)
        y = 24
        for idx, row in enumerate(chunk):
            x = 30
            for i in range(ncols):
                cell = row[i] if i < len(row) else ""
                draw.text((x, y), _shape_ar(cell), font=font, fill=(20, 20, 20))
                x += widths[i]
            y += 44
            draw.line([(30, y - 10), (total_w - 30, y - 10)], fill=(225, 225, 225))
        pages.append(img)
    pages[0].save(out, "PDF", save_all=True, append_images=pages[1:], resolution=150)
    return out

