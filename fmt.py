"""Formatting that every screen shares: Arabic-Indic digits, sizes, numbers, escaping.

Moved out of bot.py without changes; bot.py imports these under their old
private names, so nothing else had to change.
"""
import html as html_lib

AR_DIGITS = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")


def ar(n):
    return str(n).translate(AR_DIGITS)


def human(n):
    n = float(n or 0)
    for unit in ("بايت", "كيلو", "ميجا", "جيجا"):
        if n < 1024 or unit == "جيجا":
            out = ("%d %s" % (n, unit)) if unit == "بايت" else ("%.1f %s" % (n, unit))
            return ar(out)
        n /= 1024.0
    return ar("%d بايت" % n)


def rate(n):
    if n is None:
        return "؟"
    if abs(n) >= 100:
        return "{:,.2f}".format(n).rstrip("0").rstrip(".")
    return ("%.4f" % n).rstrip("0").rstrip(".")


def num(raw):
    """Parse one number out of a cell or a post: 1,234.50 -> 1234.5, junk -> None.

    This is the only number parser. Display goes through fmt_num, exchange rates
    through rate; they format, they do not parse, and they are not interchangeable.
    """
    if raw is None:
        return None
    try:
        return float(str(raw).replace(",", "").strip())
    except ValueError:
        return None


def fmt_num(v):
    if v is None:
        return ""
    if abs(v - round(v)) < 0.01:
        return "{:,}".format(int(round(v)))
    return "{:,.2f}".format(v)


def esc(t):
    return html_lib.escape(str(t or ""), quote=False)


def cut(text, n):
    """Shorten on a word boundary so a line never ends mid-word."""
    text = (text or "").strip()
    if len(text) <= n:
        return text
    cut = text[:n]
    if " " in cut[int(n * 0.6):]:
        cut = cut[:cut.rfind(" ")]
    return cut.rstrip(" ،-·") + "…"
