"""The Pillow helpers: which image module to use, a compression pass, a collage.

Moved out of bot.py without changes. Pillow is optional in this image, so the
import is guarded: a missing Pillow raises a clear runtime error from _pil()
instead of breaking the bot at import time.
"""
try:
    from PIL import Image
except Exception:  # noqa: BLE001
    Image = None


def _pil():
    if Image is None:
        raise RuntimeError("Pillow is not installed")
    return Image

def img_compress(path, out, max_side=1600, quality=72):
    Image = _pil()
    img = Image.open(path).convert("RGB")
    w, h = img.size
    if max(w, h) > max_side:
        scale = max_side / float(max(w, h))
        img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
    img.save(out, "JPEG", quality=quality, optimize=True)
    return out

def make_collage(paths, out, cell=760):
    Image = _pil()
    import math

    n = len(paths)
    cols = int(math.ceil(math.sqrt(n)))
    rows = int(math.ceil(n / float(cols)))
    canvas = Image.new("RGB", (cols * cell, rows * cell), (255, 255, 255))
    for i, p in enumerate(paths):
        img = Image.open(p).convert("RGB")
        img.thumbnail((cell, cell), Image.LANCZOS)
        x = (i % cols) * cell + (cell - img.width) // 2
        y = (i // cols) * cell + (cell - img.height) // 2
        canvas.paste(img, (x, y))
    canvas.save(out, "JPEG", quality=88)
    return out
