"""Functional tests with real fixtures. Offline by default; --online adds the three link lanes.

    python3 tests.py            # offline suite
    python3 tests.py --online   # + yt-dlp lane, page lane, gallery-dl lane

Every check builds its own fixtures under WORK/tests and cleans up. Exit 0 = all pass.
"""
import argparse
import asyncio
import glob
import json
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import bot as B  # noqa: E402
import net as N  # noqa: E402
import zipfile  # noqa: E402
import oplog as OL  # noqa: E402
import settings_store as SS  # noqa: E402
import ffargs as FF  # noqa: E402
import storage as ST  # noqa: E402
import keyboards as KB  # noqa: E402
import sheets_calc as SC  # noqa: E402
import failures as F  # noqa: E402
import pagelane as P  # noqa: E402
import proxylane as PL  # noqa: E402

# the suite keeps the proxy lane off the real pool; the checks below call this one
_PL_READ = PL.read

UID = 990001
ROWS = []
ONLINE = False


def check(name, fn, *args):
    t0 = time.time()
    try:
        detail = fn(*args)
        ROWS.append((name, "PASS", "%.1fs" % (time.time() - t0), str(detail or "")[:90]))
    except SkipTest as e:
        ROWS.append((name, "SKIP", "%.1fs" % (time.time() - t0), str(e)[:90]))
    except Exception as e:  # noqa: BLE001
        ROWS.append((name, "FAIL", "%.1fs" % (time.time() - t0),
                     "%s: %s" % (type(e).__name__, str(e)[:110])))
        if os.environ.get("TESTS_TRACE"):
            traceback.print_exc()


class SkipTest(Exception):
    pass


def need(path, what="file"):
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        raise AssertionError("%s missing: %s" % (what, path))
    return os.path.getsize(path)


# ---------------------------------------------------------------- fixtures
def fixture_xlsx(path):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "المخزن"
    ws.append(["الصنف", "الكمية", "السعر", "الحد"])
    for row in (("أرز", 3, 250, 6), ("سكر", 10, 40, 4), ("شاي", 1, 90, 2)):
        ws.append(list(row))
    wb.save(path)
    return path


def fixture_image(path):
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (1000, 300), "white")
    d = ImageDraw.Draw(img)
    font = None
    for cand in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                 "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf"):
        if os.path.exists(cand):
            font = ImageFont.truetype(cand, 40)
            break
    if font is None:
        raise SkipTest("no ttf font on this host")
    d.text((30, 30), "فاتورة مشتريات - متجر النور", font=font, fill="black")
    d.text((30, 110), "اسم الصنف: أرز مصري", font=font, fill="black")
    d.text((30, 190), "Total: 500 EGP", font=font, fill="black")
    img.save(path)
    return path


def fixture_mp4(path):
    src = ["-f", "lavfi", "-i", "testsrc=size=320x240:rate=15:duration=2",
           "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", path]
    subprocess.run([B.FFMPEG, "-hide_banner", "-loglevel", "error", "-y", *src],
                   check=True, timeout=120)
    need(path, "video")
    return path


# ---------------------------------------------------------------- sheets
def t_wb_create():
    got = B.wb_create(UID, "مخزن تجربة")
    assert got, "wb_create returned nothing"
    names = [w.get("name") or w.get("slug") for w in (B.wb_all(UID) or [])]
    assert any("تجربة" in str(n) for n in names), "new workbook not listed: %s" % names
    return "%d workbook(s)" % len(names)


def t_wb_save_and_open():
    src = FIX["xlsx"]
    B.wb_save(UID, src, "مخزن تجربة")
    hit = B.wb_find(UID, "مخزن تجربة")
    assert hit, "wb_find missed the saved workbook"
    path = hit.get("path") or hit.get("file")
    need(path, "saved xlsx")
    rows = B.wb_rows(path)
    assert isinstance(rows, int) and rows >= 3, "saved workbook reports %r rows" % (rows,)
    return "%d data rows back from disk" % rows


def t_xl_apply():
    out = os.path.join(TMP, "edited.xlsx")
    path, notes = B.xl_apply(FIX["xlsx"], [
        {"op": "add_column", "name": "القيمة", "formula": "=B2*C2"},
        {"op": "sort", "by": "السعر", "desc": True},
    ], out)
    import openpyxl
    wb = openpyxl.load_workbook(path)
    ws = wb[_first_sheet(wb)]
    head = [c.value for c in ws[1]]
    assert "القيمة" in head, "new column missing: %s" % head
    col = head.index("القيمة") + 1
    vals = [ws.cell(row=r, column=col).value for r in range(2, ws.max_row + 1)]
    assert any(v not in (None, "") for v in vals), "formula column is empty"
    return "column added, %d note(s)" % len(notes or [])


def _first_sheet(wb):
    return wb.sheetnames[0]


def t_xl_to_csv():
    out = os.path.join(TMP, "sheet.csv")
    B.xl_to_csv(FIX["xlsx"], out)
    size = need(out, "csv")
    with open(out, encoding="utf-8") as fh:
        head = fh.readline()
    assert "الصنف" in head, "csv header lost: %r" % head[:60]
    return "%d bytes" % size


def t_sheet_stats():
    st = B.sheet_stats(FIX["xlsx"])
    assert isinstance(st, str) and st.strip(), "sheet_stats returned %r" % (st,)
    assert "صف" in st and "الصنف" in st, "stats text missing counts/headers: %r" % st[:100]
    return st.splitlines()[0][:70]


def t_stock_shortage():
    text = B.mz_summary_text(UID) or ""
    assert "صنف" in text and "الحد" in text, "stock summary looks wrong: %r" % text[:90]
    return text.splitlines()[0][:60] if text else "empty"


# ---------------------------------------------------------------- offers engine
def t_compare():
    """Feed two real group posts through the bot's own ingestion, then compare them."""
    sandbox = os.path.join(TMP, "deals")
    os.makedirs(sandbox, exist_ok=True)
    real = B._deal_dir
    real_mod = B.deals._deal_dir
    sandbox_dir = lambda: sandbox          # never touch the live group store
    B._deal_dir = sandbox_dir
    B.deals._deal_dir = sandbox_dir        # the offer engine reads it from its own module
    try:
        B.group_store(-100777, "متجر أ", "عرض أرز مصري 5 كيلو\nالسعر: 250 جنيه", "tester")
        B.group_store(-100778, "متجر ب", "خصم على أرز مصري 5 كيلو\nالسعر: 235 جنيه", "tester")
        items = B.deal_items(2, "offer", across=False)
        prices = sorted(float(i["price"]) for i in items if i.get("price"))
        assert prices[:2] == [235.0, 250.0], "ingested prices wrong: %s" % prices
        out = B.compare_text("أرز مصري")
    finally:
        B._deal_dir = real
        B.deals._deal_dir = real_mod
    assert out and "235" in out, "comparison missed the cheaper offer: %r" % (out or "")[:120]
    return out.splitlines()[0][:70]


def t_watch():
    got = B.watch_add("أرز مصري", 300)
    assert got, "watch_add refused"
    items = (B._watch_load() or {}).get("items") or []
    assert any("أرز" in str(i.get("words")) for i in items), "watch not stored: %s" % items[:2]
    hits = B.watch_hits()
    return "%d watch(es), %d hit(s)" % (len(items), len(hits or []))


# ---------------------------------------------------------------- settings
def t_settings_persist():
    before = B.st_on(UID, "watch")
    B.st_toggle(UID, "watch")
    after = B.st_on(UID, "watch")
    assert before != after, "toggle did not change the value"
    B.st_toggle(UID, "watch")
    assert B.st_on(UID, "watch") == before, "toggle did not come back"
    page = B.st_cycle_page(UID)
    assert page in B.ST_PAGES, "page size %r not in %s" % (page, B.ST_PAGES)
    B.st_save(UID, dict(B.st_load(UID), page=8))
    return "toggle round trip, page %d" % page


def t_youtube_panel():
    text = B.yt_text(UID)
    assert "يوتيوب" in text and "الجلسة" in text, "panel text incomplete"
    kb = B.kb_yt(UID)
    labels = [b.text for row in kb.inline_keyboard for b in row]
    assert any("اختبر" in x for x in labels), "no one-tap test button: %s" % labels
    assert any("يوتيوب" in x and ("اقفل" in x or "شغّل" in x) for x in labels), "no switch: %s" % labels
    return "%d buttons, session=%s" % (len(labels), "loaded" if B.ck_status()["sites"].get("youtube") else "none")


# ---------------------------------------------------------------- deen
async def _stub_reply(fn, *args):
    out = {}

    class Msg:
        def __init__(self):
            self.sent = []
            self.edits = []

        async def reply_text(self, t, reply_markup=None, **k):
            self.sent.append(t)
            return self

        async def edit_text(self, t, reply_markup=None, **k):
            self.edits.append(t)
            return self

        async def reply_document(self, *a, **k):
            self.sent.append("[doc]")
            return self

        async def reply_photo(self, *a, **k):
            self.sent.append("[photo]")
            return self

    class Chat:
        id = UID
        type = "private"
        title = None

    class User:
        id = UID
        full_name = "tests"

    class Upd:
        def __init__(self, m):
            self.message = m
            self.effective_message = m
            self.effective_user = User()
            self.effective_chat = Chat()
            self.callback_query = None

    class Ctx:
        def __init__(self):
            self.user_data = {}
            self.chat_data = {}
            self.bot = None

    m = Msg()
    await fn(Upd(m), Ctx(), *args)
    return (m.sent + m.edits) or [""]


# ---------------------------------------------------------------- ocr / pdf / qr
def t_ocr():
    if not B.ocr_ready():
        raise SkipTest("tesseract binary not installed here")
    text = B.scan_ocr(FIX["png"], B._ensure_tessdata())
    assert "فاتورة" in text, "arabic not read: %r" % text[:100]
    assert "Total" in text or "500" in text, "english not read: %r" % text[:100]
    return text.replace("\n", " / ")[:80]


def t_pdf_roundtrip():
    pdf = os.path.join(TMP, "one.pdf")
    B.scan_make_pdf([FIX["png"]], pdf)
    pages = B.pdf_pages(pdf)
    assert pages == 1, "expected 1 page, got %r" % pages
    merged = os.path.join(TMP, "merged.pdf")
    B.pdf_merge([pdf, pdf], merged)
    assert B.pdf_pages(merged) == 2, "merge lost pages"
    return "%d bytes, 2 pages after merge" % os.path.getsize(merged)


def t_qr():
    import qrcode
    out = os.path.join(TMP, "qr.png")
    qrcode.make("https://t.me/mohamed-tools-bot").save(out)
    return "%d bytes" % need(out, "qr")


# ---------------------------------------------------------------- media
async def _run_ff(args, out):
    await B.ff(*args)          # raises on a non-zero ffmpeg exit
    need(out, "output")
    return os.path.getsize(out)


def t_media_mp3():
    out = os.path.join(TMP, "a.mp3")
    size = asyncio.run(_run_ff(B.args_audio(FIX["mp4"], out), out))
    info = asyncio.run(B.probe(out))
    assert info.get("acodec") == "mp3", "audio stream is %r" % (info.get("acodec"),)
    return "%d bytes, %.1fs audio" % (size, float(info.get("duration") or 0))


def t_media_thumb():
    out = os.path.join(TMP, "thumb.jpg")
    size = asyncio.run(_run_ff(B.args_frame(FIX["mp4"], out, 1), out))
    return "%d bytes" % size


def t_media_aspect():
    out = os.path.join(TMP, "vertical.mp4")
    asyncio.run(_run_ff(B.args_aspect(FIX["mp4"], out, "9:16"), out))
    info = asyncio.run(B.probe(out))
    w, h = info.get("width") or 0, info.get("height") or 0
    assert h >= w, "9:16 output is not vertical: %sx%s" % (w, h)
    return "%sx%s" % (w, h)


def t_media_gif():
    out = os.path.join(TMP, "clip.gif")
    size = asyncio.run(_run_ff(B.args_gif(FIX["mp4"], out, 0, 1), out))
    return "%d bytes" % size


# ---------------------------------------------------------------- online lanes
def t_lane_ytdlp():
    if not ONLINE:
        raise SkipTest("needs --online")
    info, state, raw = asyncio.run(B.ydl_probe("https://www.instagram.com/reel/Chunk8-jurw/"))
    if state != "ok":
        raise AssertionError("yt-dlp lane failed: %s" % (raw or "")[-120:])
    return "title: %s" % (info.get("title") or "")[:50]


def t_lane_page():
    if not ONLINE:
        raise SkipTest("needs --online")
    got = B.page_routes("https://www.bbc.com/arabic", deadline=time.time() + 20)
    if not got.get("routes"):
        raise AssertionError("page lane found no route on the BBC index")
    return "%d route(s)" % len(got["routes"])


def t_lane_gallery():
    if not ONLINE:
        raise SkipTest("needs --online")
    urls, secs = asyncio.run(B.gallery_resolve(
        "https://commons.wikimedia.org/wiki/Category:Big_Buck_Bunny"))
    imgs = [u for u in urls if B._is_image(u)]
    if not imgs:
        raise AssertionError("gallery-dl lane returned no images (%d urls)" % len(urls))
    return "%d image(s) in %.1fs" % (len(imgs), secs)


# ---------------------------------------------------------------- url guard
MUST_REFUSE = [
    "http://127.0.0.1:8080/x", "http://127.0.0.1/", "http://localhost/x",
    "http://0.0.0.0/", "http://10.0.0.5/a.mp4", "http://172.16.4.4/", "http://192.168.1.1/",
    "http://169.254.169.254/latest/meta-data/", "http://100.100.100.200/",
    "http://[::1]/x", "http://[::ffff:127.0.0.1]/x", "http://[fd00::1]/",
    "http://metadata.google.internal/computeMetadata/v1/",
    "http://2130706433/", "http://127.1/", "http://0177.0.0.1/",
    "file:///etc/passwd", "ftp://example.com/x.mp4", "gopher://127.0.0.1:11211/_x",
    "javascript:alert(1)", "data:text/html,hi", "//127.0.0.1/x", "",
]


def t_ssrf_refuse():
    leaked = [u for u in MUST_REFUSE if not B.url_problem(u)]
    assert not leaked, "not refused: %s" % leaked
    assert B.BLOCK_MSG.strip(), "no message for the user"
    return "%d/%d refused" % (len(MUST_REFUSE), len(MUST_REFUSE))


def t_ssrf_allow_normal():
    got = [u for u in ("https://www.bbc.com/arabic", "http://example.com/x.mp4")
           if B.url_problem(u)]
    assert not got, "normal public URLs refused: %s" % got
    return "public http/https still allowed"


def t_ssrf_handle_link():
    out = asyncio.run(_stub_reply(B.handle_link, "http://169.254.169.254/latest/meta-data/"))
    text = " ".join(out)
    assert "السيرفر" in text and "موقع عادي" in text, "user got: %r" % text[:120]
    return text.splitlines()[0][:60]


def t_ssrf_download_lane():
    out = os.path.join(TMP, "blocked.mp4")
    try:
        asyncio.run(B.download_direct("http://169.254.169.254/latest/meta-data/", out, B._Quiet()))
    except ValueError:
        assert not os.path.exists(out), "a file was written from a blocked URL"
        return "download lane refused before writing"
    raise AssertionError("download_direct fetched a metadata URL")


def _local_server(handler):
    import http.server
    import threading

    srv = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1]


def _loopback_allowed():
    """Temporarily allow 127.0.0.1 so a local server can test the *other* checks."""
    return tuple(n for n in N.PRIVATE_NETS if str(n) != "127.0.0.0/8")


def t_ssrf_redirect_hop():
    """A reachable page that 302s to the metadata endpoint must be refused at the hop."""
    import http.server

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv, port = _local_server(H)
    saved = N.PRIVATE_NETS
    try:
        N.PRIVATE_NETS = _loopback_allowed()
        try:
            B._get_text("http://127.0.0.1:%d/hop" % port, timeout=5)
        except ValueError as e:
            assert "السيرفر" in str(e), "wrong reason: %r" % str(e)[:80]
            return "redirect to 169.254.169.254 refused"
        raise AssertionError("the redirect to the metadata endpoint was followed")
    finally:
        N.PRIVATE_NETS = saved
        srv.shutdown()


def t_ssrf_size_cap():
    """A huge page is cut at the ceiling instead of filling memory."""
    import http.server

    blob = b"x" * (B.URL_MAX_BYTES + 500000)

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)

        def log_message(self, *a):
            pass

    srv, port = _local_server(H)
    saved = N.PRIVATE_NETS
    try:
        N.PRIVATE_NETS = _loopback_allowed()
        got = B._get_text("http://127.0.0.1:%d/big" % port, timeout=15, limit=99 * 1024 * 1024)
        assert len(got) <= B.URL_MAX_BYTES, "read %d bytes past the ceiling" % len(got)
        return "%d bytes, capped at %d" % (len(got), B.URL_MAX_BYTES)
    finally:
        N.PRIVATE_NETS = saved
        srv.shutdown()


def t_ssrf_normal_page():
    if not ONLINE:
        raise SkipTest("needs --online")
    page = B._get_text("https://www.bbc.com/arabic", timeout=20)
    assert len(page) > 2000, "bbc page came back %d chars" % len(page)
    return "bbc arabic: %d chars" % len(page)


# ---------------------------------------------------------------- download jobs
class _JMsg:
    def __init__(self):
        self.sent, self.edits = [], []

    async def reply_text(self, t, reply_markup=None, **k):
        self.sent.append(t)
        return self

    async def edit_text(self, t, reply_markup=None, **k):
        self.edits.append(t)
        return self

    async def reply_video(self, *a, **k):
        self.sent.append("[video]")
        return self

    async def reply_audio(self, *a, **k):
        self.sent.append("[audio]")
        return self

    async def answer(self, *a, **k):
        return True


class _JUpd:
    def __init__(self):
        self.callback_query = None
        self.effective_message = _JMsg()
        self.message = None
        self.effective_user = type("U", (), {"id": UID, "full_name": "tests"})()
        self.effective_chat = type("C", (), {"id": UID, "type": "private", "title": None})()


class _JCtx:
    def __init__(self):
        self.user_data = {}
        self.chat_data = {}
        self.bot = None


def t_files_index():
    """Everything he keeps shows up in one list, newest first, with its kind and size."""
    d = os.path.join(B.WORK, str(UID), "jobs", "j1")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "lnk_clip.mp4"), "wb") as fh:
        fh.write(b"x" * 2048)
    with open(os.path.join(B._arc_dir(UID), "قديم.pdf"), "wb") as fh:
        fh.write(b"p" * 1024)
    B.wb_save(UID, FIX["xlsx"], "ملفاتي شيت")
    rows = B.fm_index(UID)
    kinds = {r["kind"] for r in rows}
    assert {"dl", "archive", "sheet"} <= kinds, kinds
    hit = [r for r in rows if r["name"] == "lnk_clip.mp4"][0]
    assert hit["size"] == 2048 and hit["key"], hit
    assert [r["mtime"] for r in rows] == sorted([r["mtime"] for r in rows], reverse=True), \
        "not newest first"
    text = B.fm_home_text(UID)
    assert "ملفاتي" in text, text[:60]
    assert not any("0" <= ch <= "9" for ch in text), \
        "latin digits in an Arabic screen: %r" % text[:60]
    return "%d files, kinds %s" % (len(rows), sorted(kinds))


def t_files_rename_delete():
    """Rename and delete work; an empty or duplicate name is refused with a message."""
    d = os.path.join(B.WORK, str(UID), "jobs", "j1")
    row = [r for r in B.fm_index(UID) if r["name"] == "lnk_clip.mp4"][0]
    ok, note = B.fm_rename(UID, row["key"], "فيديو المخزن")
    assert ok, note
    assert os.path.exists(os.path.join(d, "فيديو المخزن.mp4")), os.listdir(d)
    assert not os.path.exists(os.path.join(d, "lnk_clip.mp4"))
    renamed = [r for r in B.fm_index(UID) if r["name"] == "فيديو المخزن.mp4"][0]
    ok2, note2 = B.fm_rename(UID, renamed["key"], "   ")
    assert not ok2 and note2, "empty name accepted"
    with open(os.path.join(d, "تاني.mp4"), "wb") as fh:
        fh.write(b"y")
    ok3, note3 = B.fm_rename(UID, renamed["key"], "تاني.mp4")
    assert not ok3 and note3, "duplicate name accepted"
    ok4, note4 = B.fm_delete(UID, renamed["key"])
    assert ok4, note4
    assert not os.path.exists(os.path.join(d, "فيديو المخزن.mp4"))
    assert B.fm_find(UID, renamed["key"]) is None
    ok5, note5 = B.fm_delete(UID, renamed["key"])
    assert not ok5 and note5, "deleting a gone file said ok"
    return "renamed, refused empty + duplicate, deleted once"


def t_files_sheet_delete():
    """Deleting a sheet from the file list removes the workbook itself, not just the row."""
    hit = B.wb_find(UID, "ملفاتي شيت")
    assert hit, "sheet fixture missing"
    rows = [r for r in B.fm_index(UID) if r["kind"] == "sheet" and r["name"] == hit["name"]]
    assert rows, [r["name"] for r in B.fm_index(UID)]
    ok, note = B.fm_delete(UID, rows[0]["key"])
    assert ok, note
    assert not B.wb_find(UID, "ملفاتي شيت"), "sheet still listed after delete"
    return "sheet folder removed"


def t_files_menu():
    """The menu offers what he has, pages a long list, and every screen has a way back."""
    top = [b.callback_data for r in B.kb_menu_files().inline_keyboard for b in r]
    assert "fm:home" in top, top
    kb = B.kb_fm_home(UID)
    datas = [b.callback_data for r in kb.inline_keyboard for b in r]
    assert any(x.startswith("fm:k:") for x in datas), datas
    assert "menu:files" in datas, datas
    d = os.path.join(B.WORK, str(UID), "jobs", "j2")
    os.makedirs(d, exist_ok=True)
    for i in range(8):
        with open(os.path.join(d, "clip%d.mp4" % i), "wb") as fh:
            fh.write(b"z")
    kb1, rows, page, pages = B.kb_fm_kind(UID, "dl")
    assert pages >= 2, "8 files fit on %d page(s)" % pages
    assert len(rows) >= 8, len(rows)
    page1 = [b.callback_data for r in kb1.inline_keyboard for b in r]
    assert any(x.startswith("fm:k:dl:1") for x in page1), page1
    item = rows[0]
    keys = [b.callback_data for r in B.kb_fm_item(item).inline_keyboard for b in r]
    for want in ("fm:s:" + item["key"], "fm:r:" + item["key"], "fm:d:" + item["key"]):
        assert want in keys, (want, keys)
    shutil.rmtree(d, ignore_errors=True)
    return "%d files over %d pages" % (len(rows), pages)


def t_files_search():
    """Finding a file by part of its name works, even with letters typed loosely."""
    d = os.path.join(B.WORK, str(UID), "jobs", "j3")
    os.makedirs(d, exist_ok=True)
    for name in ("فاتورة-مارس.pdf", "فاتورة-ابريل.pdf", "فيديو-المخزن.mp4"):
        with open(os.path.join(d, name), "wb") as fh:
            fh.write(b"q")
    hits = B.fm_search(UID, "فاتوره")
    assert len(hits) == 2, [h["name"] for h in hits]
    assert B.fm_search(UID, "فيديو"), "plain word missed"
    assert not B.fm_search(UID, "مفيش-كده"), "matched a name that is not there"
    assert B.fm_search(UID, "   ") == [], "empty query returned files"
    keys = [b.callback_data for r in B.kb_fm_search(hits).inline_keyboard for b in r]
    assert all(("fm:i:" + h["key"]) in keys for h in hits), keys
    shutil.rmtree(d, ignore_errors=True)
    return "2 of 3 found by a loosely typed name"


def t_jobs_survive_restart():
    """A download that dies with a restart leaves a note, and boot tells him instead of silence."""
    jid = "jrestart1"
    B.job_mark(UID, jid, {"url": "https://example.com/x", "title": "فيديو تجربة"})
    path = B._job_state_path(UID, jid)
    need(path, "job marker")
    assert not B.job_stale(UID), "a job started a second ago was called stale"
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"jid": jid, "url": "u", "title": "فيديو تجربة",
                   "started": time.time() - 600}, fh, ensure_ascii=False)
    assert any(p == path for p, _ in B.job_stale(UID)), "old marker not seen as stale"

    class _Bot:
        def __init__(self):
            self.sent = []

        async def send_message(self, chat_id=None, text=None, **kw):
            self.sent.append((chat_id, text))

    class _App:
        def __init__(self):
            self.bot = _Bot()

    app = _App()
    asyncio.run(B.sweep_stale_downloads(app))
    assert any(chat == UID and "ابعت اللينك تاني" in (text or "")
               for chat, text in app.bot.sent), app.bot.sent
    assert not os.path.exists(path), "stale note left behind"
    B.job_unmark(UID, jid)
    return "noticed, told him, cleaned up"


def _pin_ytdlp():
    for line in open(os.path.join(HERE, "requirements.txt"), encoding="utf-8"):
        if line.startswith("yt-dlp=="):
            return line.strip().split("==", 1)[1]
    return ""


def _same_engine(a, b):
    """2026.12.6 and 2026.12.06 are one release written two ways."""
    def parts(v):
        return [int(p) if p.isdigit() else p for p in str(v or "").split(".")]
    return parts(a) == parts(b)


def t_engine_pinned():
    """The engine that runs is the one requirements.txt pins, and nothing installs at runtime."""
    src = open(os.path.join(HERE, "bot.py"), encoding="utf-8").read()
    for bad in ("PYLIBS", "ydl_selfupdate", "ydl_use_updated", "YTDLP_SELFUPDATE"):
        assert bad not in src, "self-update machinery still in bot.py: %s" % bad
    assert '"install"' not in src, "bot.py still runs a pip install"
    env = B._ydl_env()
    assert "pylibs" not in (env.get("PYTHONPATH") or ""), env.get("PYTHONPATH")
    pin = _pin_ytdlp()
    assert pin, "yt-dlp is not pinned exactly in requirements.txt"
    if sys.version_info < (3, 11):
        # The pinned engine needs 3.11 (the host image is python:3.11-slim). On an older
        # interpreter the pin cannot be installed at all, so this check is only honest
        # on the image that runs it; say so instead of reporting a false red.
        raise SkipTest("the pinned engine needs python 3.11; run the suite under 3.11")
    running = B.ydl_version()
    assert _same_engine(running, pin), \
        "running yt-dlp %r but requirements pins %r" % (running, pin)
    return "pinned %s is what runs" % pin


def t_engine_boot_untouched():
    """A boot reads the engine's version and leaves every installed byte alone."""
    import importlib.util

    spec = importlib.util.find_spec("yt_dlp")
    pkg = os.path.dirname(spec.origin)

    def stamp():
        out = []
        for root, _dirs, files in os.walk(pkg):
            for f in files:
                st = os.stat(os.path.join(root, f))
                out.append((os.path.join(root, f), st.st_size, int(st.st_mtime)))
        return sorted(out)

    before = stamp()
    B._ydl_ver_cache["ver"] = None                 # as if the process had just started
    ver = B.ydl_version()
    rc, out, _err = asyncio.run(B.run_ydl(["--version"], 60))   # what post_init does at boot
    after = stamp()
    assert before == after, "boot changed the installed engine"
    assert rc == 0 and ver, (rc, ver)
    beside = os.path.join(os.path.dirname(B.WORK.rstrip("/")), "pylibs")
    assert not os.path.isdir(beside), "boot created a second engine at %s" % beside
    return "boot read %s, 0 files changed" % ver


def t_engine_update_job():
    """The one place the pin moves tests before it pushes, and rolls back on a red step."""
    path = os.path.join(HERE, "tools", "engine_update.py")
    need(path, "engine update script")
    text = open(path, encoding="utf-8").read()
    push = text.index('"git", "push"')
    assert text.index('("selftest"') < push, "script pushes before running selftest"
    assert text.index('("functional tests"') < push, "script pushes before running the tests"
    assert "checkout" in text and "rolled back" in text, "no rollback when a step fails"
    r = subprocess.run([sys.executable, path, "--help"], capture_output=True, text=True)
    assert r.returncode == 0, (r.stderr or "")[-200:]
    return "tests run before the push, pin rolled back on a red step"


def t_registry_sites_valid():
    """Every site file loads, is named in Arabic, and answers for its own hosts."""
    sites = B.SITES.all_sites()
    assert len(sites) >= 13, "only %d site files loaded" % len(sites)
    assert not B.SITES.errors(), B.SITES.errors()
    for sid, entry in sites.items():
        assert entry["id"] == sid
        assert entry["hosts"], "%s has no hosts" % sid
        assert any("\u0600" <= ch <= "\u06ff" for ch in entry["name"]), \
            "%s has no Arabic name: %r" % (sid, entry["name"])
    cases = {
        "https://www.youtube.com/watch?v=abc": "يوتيوب",
        "https://youtu.be/abc": "يوتيوب",
        "https://m.youtube.com/watch?v=abc": "يوتيوب",
        "https://www.instagram.com/reel/x/": "إنستجرام",
        "https://archive.org/details/BigBuckBunny_124": "أرشيف الإنترنت",
        "https://bsky.app/profile/x/post/y": "بلوسكاي",
        "https://streamable.com/moo": "ستريمبل",
        "https://www.capcut.com/template-detail/x/1": "كاب كات",
        "https://vimeo.com/76979871": "فيميو",
        "https://player.vimeo.com/video/1": "فيميو",
        "https://vk.com/video-1_2": "في كيه",
    }
    for url, want in cases.items():
        got = B.site_name(url)
        assert got == want, "%s -> %r, wanted %r" % (url, got, want)
    assert B.SITES.find("https://example.com/x") is None, "a stranger host matched a site"
    return "%d sites, %d host cases" % (len(sites), len(cases))


def t_registry_bad_file_is_skipped():
    """A broken site file is refused with a reason instead of taking the downloader down."""
    assert B.SITES.validate({"id": "x", "name": "اسم", "hosts": []}), "empty hosts accepted"
    assert B.SITES.validate({"name": "اسم", "hosts": ["a.com"]}), "missing id accepted"
    assert B.SITES.validate({"id": "x", "hosts": ["a.com"]}), "missing name accepted"
    assert B.SITES.validate({"id": "x", "name": "اسم", "hosts": ["a.com"],
                             "lanes": ["magic"]}), "unknown lane accepted"
    assert B.SITES.validate({"id": "x", "name": "اسم", "hosts": ["a.com"],
                             "cookies": "maybe"}), "bad cookies value accepted"
    assert not B.SITES.validate({"id": "x", "name": "اسم", "hosts": ["a.com"],
                                 "lanes": ["ytdlp"], "cookies": "no"}), "a good file was refused"
    return "five bad files refused, a good one accepted"


def t_registry_lanes_and_args():
    """A site's declared lanes and flags are what the engine actually uses."""
    assert B.SITES.lanes_for("https://archive.org/details/x") == ["ytdlp"]
    assert B.SITES.lanes_for("https://www.youtube.com/watch?v=x") is None, \
        "youtube should keep the default lanes"
    orig = B.SITES.ydl_args_for
    B.SITES.ydl_args_for = lambda url: ["--x-test"]
    try:
        assert B._ydl_site_args("https://example.com/a") == ["--x-test"]
        yt = B._ydl_site_args("https://youtu.be/a")
        assert "--x-test" in yt and any("player_client=" in a for a in yt), yt
    finally:
        B.SITES.ydl_args_for = orig
    return "archive: ytdlp only; site flags reach yt-dlp"


def t_registry_new_site_online():
    """The new site added through the registry resolves, and only its lane runs."""
    if not ONLINE:
        raise SkipTest("needs --online")
    url = "https://archive.org/details/BigBuckBunny_124"
    assert B.site_name(url) == "أرشيف الإنترنت", B.site_name(url)

    async def go():
        return await asyncio.wait_for(B.resolve_media(url, B.site_name(url), None), 45)

    info, how, tried, _raw = asyncio.run(go())
    assert info and info.get("url"), "no media for %s" % url
    names = [n for n, _s in tried]
    assert "الصفحة" not in names and "gallery-dl" not in names, names
    return "%s via %s (lanes tried: %s)" % (B.site_name(url), how, names)


def t_deen_removed():
    """The إسلاميات section is gone: no route, no button, no digest kind left behind."""
    for gone in ("do_ayah", "do_adhkar", "do_prayer", "kb_menu_deen", "kb_deen",
                 "prayer_times_today", "ayah_today", "do_deen_digest", "_deen_score"):
        assert not hasattr(B, gone), "%s is still in the bot" % gone
    src = open(os.path.join(HERE, "bot.py"), encoding="utf-8").read()
    for gone in ("deen:ayah", "deen:prayer", "deals:quran", "menu:deen",
                 "DEEN_WORDS", "islamic bits", "alquran.cloud", "aladhan.com"):
        assert gone not in src, "%r is still in bot.py" % gone
    assert B.classify_group_text(
        "سبحان الله وبحمده سبحان الله العظيم اللهم صل على محمد") is None, \
        "a religious post is still filed as a digest item"
    assert B.classify_group_text("خصم ٣٠٪ على كل المنتجات كود SAVE30") == "offer", \
        "offers stopped classifying"
    return "routes, buttons and the classifier kind are gone; offers still classify"


def t_samples_in_registry():
    """Every sample link belongs to a site file, so the check and the registry agree."""
    import sites as S

    assert len(S.SAMPLES) >= 9, "only %d samples" % len(S.SAMPLES)
    ids = set(B.SITES.all_sites())
    for row in S.SAMPLES:
        assert row["url"].startswith("http"), row
        assert row["site"] in ids, "%s has no sites/%s.json" % (row["site"], row["site"])
        found = B.SITES.find(row["url"]) or {}
        assert found.get("id") == row["site"], \
            "%s sample resolves to %r" % (row["site"], found.get("id"))
        assert row.get("verified"), "%s has no verified date" % row["site"]
    return "%d samples, all in the registry" % len(S.SAMPLES)


def t_samples_resolve_online():
    """The samples that need no session still resolve today, one fresh lookup each."""
    if not ONLINE:
        raise SkipTest("needs --online")
    import sites as S

    orig = B.LINK_MEMO
    B.LINK_MEMO = os.path.join(B.WORK, "tests", "memo_samples.json")
    bad, checked = [], 0

    async def one(url, name):
        return await asyncio.wait_for(B.resolve_media(url, name, None), 45)

    try:
        for row in S.SAMPLES:
            if row.get("needs_cookies"):
                continue
            try:
                os.remove(B.LINK_MEMO)      # a fresh lookup, not a remembered host
            except OSError:
                pass
            checked += 1
            try:
                info, how, _tried, _raw = asyncio.run(one(row["url"], row["name"]))
            except Exception as e:  # noqa: BLE001
                bad.append("%s (%s)" % (row["site"], type(e).__name__))
                continue
            if not (info or {}).get("url"):
                bad.append(row["site"])
    finally:
        B.LINK_MEMO = orig
    assert checked >= 7, "only %d samples were checked" % checked
    assert not bad, "samples that stopped resolving: %s" % ", ".join(bad)
    return "%d samples resolved, cookies-only ones skipped" % checked


def t_real_download_online():
    """One real file end to end: resolve it, fetch the bytes, land them on disk.

    The sample checks prove a link still resolves; this proves the download path
    behind it works against a real server, which is the thing local tests cannot.
    """
    if not ONLINE:
        raise SkipTest("needs --online")
    import sites as S

    row = next((r for r in S.SAMPLES if r.get("site") == "capcut"), None)
    assert row, "the capcut sample is missing from the registry samples"
    outdir = os.path.join(B.WORK, "tests", "real")
    shutil.rmtree(outdir, ignore_errors=True)
    os.makedirs(outdir)

    async def go():
        info, _how, _t, _r = await asyncio.wait_for(
            B.resolve_media(row["url"], row["name"], None), 60)
        assert (info or {}).get("url"), "nothing resolved for %s" % row["site"]
        return await asyncio.wait_for(
            B._grab(info, "v", outdir, int(time.time() * 1000), B._Quiet()), 150)

    path, err = asyncio.run(go())
    assert path and os.path.exists(path), "the download made no file: %s" % (err or "")[:80]
    size = os.path.getsize(path)
    assert size > 50000, "the file is too small to be the real video: %d bytes" % size
    shutil.rmtree(outdir, ignore_errors=True)
    return "one real file downloaded: %s, %.2f MB" % (path.rsplit(".", 1)[-1], size / 1e6)


def t_cache_keyed_by_url():
    """Two links on the same site never share a cached result, and old host rows are dropped."""
    orig = B.LINK_MEMO
    B.LINK_MEMO = os.path.join(B.WORK, "tests", "memo_key.json")
    try:
        try:
            os.remove(B.LINK_MEMO)
        except OSError:
            pass
        a = "https://www.youtube.com/watch?v=AAA"
        b = "https://www.youtube.com/watch?v=BBB"
        assert B._memo_key(a) != B._memo_key(b), "two videos share one cache key"
        assert B._memo_key(a) == B._memo_key(a + "&utm_source=tg&t=30"), \
            "tracking junk made a second key for the same link"
        B._memo_write(a, {"how": "ytdlp", "media": a, "title": "A"})
        data = B._memo_read()
        assert list(data) == [B._memo_key(a)], data
        assert B._memo_read().get(B._memo_key(b)) is None, "one link answered for another"
        with open(B.LINK_MEMO, "w", encoding="utf-8") as fh:
            json.dump({"www.youtube.com": {"how": "ytdlp", "media": a},
                       B._memo_key(a): data[B._memo_key(a)]}, fh)
        assert list(B._memo_read()) == [B._memo_key(a)], "an old host-keyed row survived"
    finally:
        B.LINK_MEMO = orig
    return "one entry per link, old host rows dropped"


def t_cache_ttl_and_cap():
    """An entry expires, the file stays under its cap, and clearing empties it."""
    orig = B.LINK_MEMO
    B.LINK_MEMO = os.path.join(B.WORK, "tests", "memo_cap.json")
    try:
        try:
            os.remove(B.LINK_MEMO)
        except OSError:
            pass
        B._memo_write("https://a.example/old", {"how": "x", "media": "m"})
        data = B._memo_read()
        key = B._memo_key("https://a.example/old")
        data[key]["t"] = time.time() - B.MEMO_TTL - 10
        with open(B.LINK_MEMO, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        assert not B._memo_read(), "an expired entry was kept"
        for i in range(B.MEMO_MAX + 30):
            B._memo_write("https://b.example/%d" % i, {"how": "x", "media": "m"})
        got = B._memo_read()
        assert len(got) <= B.MEMO_MAX, "%d entries kept" % len(got)
        assert os.path.getsize(B.LINK_MEMO) <= B.MEMO_MAX_BYTES, "cache file over its cap"
        n = B.memo_clear()
        assert n == len(got), (n, len(got))
        assert B.memo_stats()["count"] == 0
    finally:
        B.LINK_MEMO = orig
    return "ttl drops old rows, cap keeps %d, clear empties it" % B.MEMO_MAX


def t_cache_visible_and_clearable():
    """He can see the cache in the stats screen and clear it from Settings."""
    keys = [b.callback_data for r in B.kb_set_data().inline_keyboard for b in r]
    assert "set:ask:memo" in keys, keys
    assert "memo" in B.CLEAR_ASKS, list(B.CLEAR_ASKS)
    text = B.ops_text()
    assert "كاش اللينكات" in text, text[:200]
    assert "محرك التنزيل" in text, text[:200]
    return "stats line + a confirm-guarded clear button"


def _hot(**kw):
    base = {"ram_mb": 240.0, "ram_pct": 0.94, "work_mb": 100.0, "disk_pct": 0.1,
            "free_mb": 900.0, "ram_limit": B.RAM_LIMIT_MB, "disk_limit": B.DISK_LIMIT_MB}
    base.update(kw)
    return base


def t_res_usage_numbers():
    """The numbers exist, are sane, and reach the stats screen."""
    u = B.res_usage()
    for key in ("ram_mb", "ram_pct", "work_mb", "disk_pct", "free_mb", "ram_limit", "disk_limit"):
        assert key in u, key
    assert u["ram_mb"] > 0, u
    assert u["ram_limit"] == B.RAM_LIMIT_MB and u["disk_limit"] == B.DISK_LIMIT_MB
    assert 0 <= u["ram_pct"] < 100, u
    assert u["work_mb"] >= 0, u
    text = B.ops_text()
    assert "الذاكرة" in text and "مساحة البوت" in text, text[-200:]
    return "ram %d MB of %d, bot folder %d MB" % (u["ram_mb"], u["ram_limit"], u["work_mb"])


def t_res_warns_once():
    """One warning per crossing, re-armed only after usage drops well below the line."""
    orig = B.RES_STATE
    B.RES_STATE = os.path.join(B.WORK, "tests", "res_state.json")
    try:
        out, st = B.res_warnings(_hot(), {})
        assert [k for k, _t in out] == ["ram"], out
        out2, st2 = B.res_warnings(_hot(), st)
        assert out2 == [], "the same crossing warned twice"
        out3, st3 = B.res_warnings(_hot(ram_mb=60.0, ram_pct=0.25), st2)
        assert out3 == [] and st3["ram_warned"] is False, (out3, st3)
        out4, _st4 = B.res_warnings(_hot(), st3)
        assert [k for k, _t in out4] == ["ram"], "a second crossing was swallowed"
        out5, _st5 = B.res_warnings(_hot(ram_pct=0.2, work_mb=2900.0, disk_pct=0.97), {})
        assert [k for k, _t in out5] == ["disk"], out5
    finally:
        B.RES_STATE = orig
    return "one per crossing, re-armed after it drops"


def t_res_message_has_next_step():
    """A crossing actually reaches him, with what to do about it."""
    class _Bot:
        def __init__(self):
            self.sent = []

        async def send_message(self, chat_id=None, text=None, **kw):
            self.sent.append((chat_id, text))

    class _App:
        def __init__(self):
            self.bot = _Bot()

    orig_state, orig_owner = B.RES_STATE, B._owner_uid
    B.RES_STATE = os.path.join(B.WORK, "tests", "res_state2.json")
    B._owner_uid = lambda: UID
    try:
        app = _App()
        got = asyncio.run(B.res_check(app, usage=_hot(ram_pct=0.2, work_mb=2900.0, disk_pct=0.97)))
        assert got == ["disk"], got
        assert app.bot.sent, "no message went out"
        chat_id, text = app.bot.sent[0]
        assert chat_id == UID and "ملفاتي" in text, (chat_id, text[:80])
        app2 = _App()
        assert asyncio.run(B.res_check(app2, usage=_hot(ram_pct=0.2, work_mb=2900.0,
                                                       disk_pct=0.97))) == [], "it warned twice"
        assert not app2.bot.sent
    finally:
        B.RES_STATE, B._owner_uid = orig_state, orig_owner
    return "one message, with the files screen as the next step"


def t_display_name():
    """The name Telegram shows is the video's title, not our lnk_<stamp> file name."""
    got = B.display_name("أغنية / حلوة: 100%", "/x/lnk_123.mp4")
    assert got.endswith(".mp4"), got
    assert "/" not in got and ":" not in got, "unsafe character kept: %r" % got
    assert got.startswith("أغنية"), got
    assert B.display_name("", "/x/a.mp3") == "ملف.mp3", B.display_name("", "/x/a.mp3")
    assert B.display_name("...", "/x/a.mp4") == "ملف.mp4", B.display_name("...", "/x/a.mp4")
    long = B.display_name("ا" * 200, "/x/a.mp4")
    assert len(long) <= 84, len(long)
    return "title kept, separators stripped, empty and dots fall back"


def t_ops_single_home():
    """The ops log lives in one place now, and bot.py still exposes the same objects."""
    src = open(os.path.join(HERE, "bot.py"), encoding="utf-8").read()
    layer = open(os.path.join(HERE, "oplog.py"), encoding="utf-8").read()
    assert "def ops_log(" not in src, "bot.py still defines the ops log"
    assert "def ops_log(" in layer, "oplog.py is missing the log"
    assert B.ops_log is OL.ops_log and B.ops_stats is OL.ops_stats, "a copy, not the same object"
    assert OL.OPS_FILE.endswith("ops.jsonl") and os.path.isabs(OL.OPS_FILE), OL.OPS_FILE
    return "one writer, same objects"


def t_jsonld_route():
    """A publisher that names its stream only in JSON-LD, with no file extension, is still found."""
    import http.server

    body = (b'<html><head><title>page</title>'
            b'<script type="application/ld+json">'
            b'{"@type":"VideoObject","name":"Clip","contentUrl":"/stream/abc123"}'
            b'</script></head><body></body></html>')

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/p":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *a):
            pass

    srv, port = _local_server(H)
    saved = N.PRIVATE_NETS
    try:
        N.PRIVATE_NETS = _loopback_allowed()
        got = B.page_routes("http://127.0.0.1:%d/p" % port)
        urls = [u for _, u in got["routes"]]
        assert any(u.endswith("/stream/abc123") for u in urls), urls
        assert ("jsonld", "http://127.0.0.1:%d/stream/abc123" % port) in got["routes"], got["routes"]
    finally:
        N.PRIVATE_NETS = saved
        srv.shutdown()
    return "extension-less contentUrl found through json-ld"


def t_sheets_calc_home():
    """The workbook reading helpers live in one module now, and they still read a sheet."""
    src = open(os.path.join(HERE, "bot.py"), encoding="utf-8").read()
    layer = open(os.path.join(HERE, "sheets_calc.py"), encoding="utf-8").read()
    for name in ("_cell_num", "_find_col", "_numeric_cols", "_normalize_ops"):
        assert ("def %s(" % name) not in src, "%s is still in bot.py" % name
        assert ("def %s(" % name) in layer, "%s is missing from sheets_calc.py" % name
    assert B._cell_num is SC._cell_num, "a copy, not the same object"
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"], ws["B1"], ws["C1"] = "الصنف", "سعر", "كمية"
    ws["A2"], ws["B2"], ws["C2"] = "شاي", 25, 3
    ws["D2"] = "=B2*C2"
    assert B._cell_num(ws, 2, 2) == 25, "a plain number did not come back"
    assert B._cell_num(ws, 2, 4) == 75, "a simple formula did not evaluate"
    assert B._find_col(ws, "سعر") == 2, "column lookup broke"
    return "helpers moved, sheet still read"


def t_keyboards_single_home():
    """The static keyboards live in one module, the state-bound ones stayed with their state."""
    src = open(os.path.join(HERE, "bot.py"), encoding="utf-8").read()
    layer = open(os.path.join(HERE, "keyboards.py"), encoding="utf-8").read()
    for name in ("kb_main", "kb_video", "kb_playlist", "_btn"):
        assert ("def %s(" % name) not in src, "%s is still defined in bot.py" % name
        assert ("def %s(" % name) in layer, "%s is missing from keyboards.py" % name
    for name in ("kb_quals", "kb_fm_home", "kb_yt", "kb_set"):
        assert ("def %s(" % name) in src, "%s should have stayed with its state" % name
    assert B.kb_main is KB.kb_main and B._btn is KB._btn, "a copy, not the same object"
    kb = B.kb_main()
    assert kb.inline_keyboard, "the main menu built no buttons"
    return "%d builders moved, %d stayed" % (len([n for n in dir(KB) if n.startswith("kb_")]), 5)


def t_storage_single_home():
    """Paths and backup live in one module now, and the numbers still come out."""
    src = open(os.path.join(HERE, "bot.py"), encoding="utf-8").read()
    layer = open(os.path.join(HERE, "storage.py"), encoding="utf-8").read()
    assert "def backup_make(" not in src, "bot.py still owns the backup"
    assert "def backup_make(" in layer, "storage.py is missing it"
    assert B.backup_make is ST.backup_make and B.storage_info is ST.storage_info
    info = B.storage_info()
    assert info["path"] and isinstance(info["durable"], bool), info
    assert ST.WORK == B.WORK, "the module points somewhere else"
    return "one home, data at %s" % info["path"]


def t_ffargs_single_home():
    """The ffmpeg recipes live in one module now, and the recipes still build what ffmpeg needs."""
    src = open(os.path.join(HERE, "bot.py"), encoding="utf-8").read()
    layer = open(os.path.join(HERE, "ffargs.py"), encoding="utf-8").read()
    assert "def args_mp4(" not in src, "bot.py still defines the recipes"
    assert "def args_mp4(" in layer, "ffargs.py is missing the recipes"
    assert B.args_mp4 is FF.args_mp4, "a copy, not the same object"
    a = B.args_mp4("in.mp4", "out.mp4")
    assert a[0] == "-i" and a[-1] == "out.mp4" and "libx264" in a, a
    assert B.args_audio("in.mp4", "out.mp3")[-1] == "out.mp3"
    return "one home, recipes intact"


def t_settings_single_home():
    """Settings storage lives in one module now, and bot.py exposes the same objects."""
    src = open(os.path.join(HERE, "bot.py"), encoding="utf-8").read()
    layer = open(os.path.join(HERE, "settings_store.py"), encoding="utf-8").read()
    assert "def st_load(" not in src, "bot.py still owns the settings loader"
    assert "def st_load(" in layer, "settings_store.py is missing it"
    assert B.st_load is SS.st_load and B.st_save is SS.st_save, "a copy, not the same object"
    assert SS.ST_DIR.endswith("settings") and os.path.isabs(SS.ST_DIR), SS.ST_DIR
    return "one store, same objects"


def t_playlist_cap_offline():
    """The count is his, cycles through the allowed set, and a playlist probe stays bounded."""
    assert B.pl_max(UID) == 5, B.pl_max(UID)
    seen = [B.st_cycle_pl(UID) for _ in range(len(B.PL_CHOICES))]
    assert sorted(seen) == sorted(B.PL_CHOICES), seen
    d = B.st_load(UID)
    d["plmax"] = 5
    B.st_save(UID, d)
    cmd = B._ydl_cmd()
    assert "--playlist-end" in cmd, "a playlist probe is unbounded"
    assert cmd[cmd.index("--playlist-end") + 1] == str(B.PL_PROBE_MAX)
    assert "--no-playlist" in cmd, "a single video inside a playlist must stay a single video"
    return "default 5, cycles %s, probe bounded at %d" % (B.PL_CHOICES, B.PL_PROBE_MAX)


def t_playlist_resolve():
    """A real set comes back as a playlist with a bounded, ordered item list."""
    if not ONLINE:
        raise SkipTest("needs --online")
    info, how, tried, raw = asyncio.run(
        B.resolve_media("https://soundcloud.com/forss/sets/soulhack", "ساوند كلاود"))
    pl = (info or {}).get("playlist") or {}
    items = pl.get("items") or []
    assert items, "no playlist captured (how=%s)" % how
    assert len(items) <= B.PL_PROBE_MAX, len(items)
    assert all(i.get("url") for i in items), "an item has no URL"
    assert (pl.get("count") or 0) >= len(items), pl.get("count")
    return "%d items via %s, count %s" % (len(items), how, pl.get("count"))


def t_helpers_single_and_same():
    """One number parser, one escaper: no shadowed copy can change behaviour behind a call site."""
    src = open(os.path.join(HERE, "bot.py"), encoding="utf-8").read()
    fmt_src = open(os.path.join(HERE, "fmt.py"), encoding="utf-8").read()
    assert src.count("\ndef _num(") == 0, "a _num copy is still in bot.py"
    assert src.count("\ndef _esc(") == 0, "an _esc copy is still in bot.py"
    assert fmt_src.count("\ndef num(") == 1, "more than one num definition"
    assert fmt_src.count("\ndef esc(") == 1, "more than one esc definition"
    import fmt as F

    assert B._num is F.num and B._esc is F.esc, "bot.py does not use the one home"
    assert B._num("1,234.50") == 1234.5
    assert B._num(" 12 ") == 12.0
    assert B._num(7) == 7.0
    assert B._num(None) is None and B._num("abc") is None and B._num("") is None
    assert B._fmt_num(1234.5) == "1,234.50", B._fmt_num(1234.5)
    assert B._fmt_num(1234) == "1,234", B._fmt_num(1234)
    assert B._fmt_num(None) == ""
    assert B._esc("<b>&x") == "&lt;b&gt;&amp;x", B._esc("<b>&x")
    stats = B.sheet_stats(FIX["xlsx"])
    assert "None" not in stats, "a missing number leaked as None into a screen"
    assert stats.strip(), "sheet stats came back empty"
    return "one _num, one _esc, sheet stats clean"


def t_http_layer_single():
    """One way out: no raw urlopen left, the guard applies, and reads stay under the cap."""
    src = open(os.path.join(HERE, "bot.py"), encoding="utf-8").read()
    layer = open(os.path.join(HERE, "net.py"), encoding="utf-8").read()
    assert "urllib.request.urlopen(" not in src, "a call site still bypasses the HTTP layer"
    assert "def http_fetch(" in layer, "the HTTP layer is missing"
    assert "urllib.request.urlopen(" not in layer, "the layer itself skips the guard"
    assert B.http_fetch is N.http_fetch, "bot.py kept a copy instead of importing it"
    try:
        B.http_fetch("http://127.0.0.1:9/x", timeout=2)
    except ValueError as exc:
        assert str(exc).strip(), "blocked without a reason"
    else:
        raise AssertionError("a loopback address went through the layer")

    import http.server

    blob = b"y" * 5000

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(blob)))
            self.end_headers()
            self.wfile.write(blob)

        def log_message(self, *a):
            pass

    srv, port = _local_server(H)
    saved = N.PRIVATE_NETS
    try:
        N.PRIVATE_NETS = _loopback_allowed()
        with B.http_fetch("http://127.0.0.1:%d/x" % port, timeout=10, limit=100) as resp:
            got = resp.read()
        assert len(got) == 100, "cap let %d bytes through" % len(got)
    finally:
        N.PRIVATE_NETS = saved
        srv.shutdown()
    return "no raw urlopen, guard applies, reads capped"


def _link(n):
    return {"url": "https://example.com/%d" % n, "site": "تست", "title": "t%d" % n,
            "dur": 1, "fmts": []}


def t_job_quality_binding():
    """A quality button carries its own download id, so a newer link cannot hijack it."""
    quals = [{"k": "q720", "t": "720p", "size": 1000000}, {"k": "q480", "t": "480p"}]
    jid = B.job_new(UID, _link(1), "v")
    bound = [b.callback_data for row in B.kb_quals(quals, jid).inline_keyboard for b in row]
    assert all(d.startswith("lnk:%s:" % jid) for d in bound), bound
    legacy = [b.callback_data for row in B.kb_quals(quals).inline_keyboard for b in row]
    assert legacy == ["lnk:q720", "lnk:q480"], legacy   # old cards in his chat still work
    return "%s, legacy kept" % bound[0]


def t_jobs_capped_and_queued():
    """Three downloads at once: own link each, never more than JOB_SLOTS running, third queued."""
    running = {"now": 0, "max": 0}
    started = []
    orig = B._download_and_send

    async def fake(update, ctx, job, status, outdir, stamp):
        running["now"] += 1
        running["max"] = max(running["max"], running["now"])
        started.append((job["id"], job["link"]["url"], outdir))
        try:
            await asyncio.sleep(0.5)
            await status.edit_text("خلص ✅")
        finally:
            running["now"] -= 1

    async def go():
        ups, tasks, jids = [], [], []
        for i in range(3):
            up = _JUpd()
            jid = B.job_new(UID, _link(i), "v")
            ups.append(up)
            jids.append(jid)
            tasks.append(asyncio.create_task(B.do_link_download(up, _JCtx(), "v", jid=jid)))
        await asyncio.gather(*tasks)
        return ups, jids

    B._download_and_send = fake
    try:
        ups, jids = asyncio.run(go())
    finally:
        B._download_and_send = orig
    assert running["max"] == B.JOB_SLOTS, "ran %d at once, cap is %d" % (running["max"], B.JOB_SLOTS)
    assert len(started) == 3, "only %d downloads ran" % len(started)
    urls = sorted(u for _, u, _ in started)
    assert urls == ["https://example.com/0", "https://example.com/1", "https://example.com/2"], urls
    dirs = {d for _, _, d in started}
    assert len(dirs) == 3, "downloads shared a folder: %s" % dirs
    assert all(os.path.isdir(d) for d in dirs), "job folder missing"
    queued = [u for u in ups if any("الطابور" in e for e in u.effective_message.edits)]
    assert queued, "the waiting download never showed its place in the queue"
    pos = [e for u in queued for e in u.effective_message.edits if "الطابور" in e][0]
    return "max %d at once, 3 own folders, queue card: %s" % (running["max"], pos[:28])


def t_job_cancel_isolated():
    """A cancel stops only its own download; the one next to it still finishes."""
    result = {}
    orig = B._download_and_send

    async def fake(update, ctx, job, status, outdir, stamp):
        try:
            await asyncio.sleep(1.0)
            result[job["id"]] = "done"
            await status.edit_text("خلص ✅")
        except asyncio.CancelledError:
            result[job["id"]] = "cancelled"
            raise

    async def go():
        up1, up2 = _JUpd(), _JUpd()
        j1 = B.job_new(UID, _link(7), "v")
        j2 = B.job_new(UID, _link(8), "v")
        t1 = asyncio.create_task(B.do_link_download(up1, _JCtx(), "v", jid=j1))
        t2 = asyncio.create_task(B.do_link_download(up2, _JCtx(), "v", jid=j2))
        await asyncio.sleep(0.25)
        ok = await B.job_cancel(j1)
        await asyncio.gather(t1, t2, return_exceptions=True)
        return ok, j1, j2, up1, up2

    B._download_and_send = fake
    try:
        ok, j1, j2, up1, up2 = asyncio.run(go())
    finally:
        B._download_and_send = orig
    assert ok, "job_cancel refused a live download"
    assert result.get(j1) == "cancelled", "the cancelled download reported %r" % result.get(j1)
    assert result.get(j2) == "done", "the other download was hit too: %r" % result.get(j2)
    card1 = " ".join(up1.effective_message.edits)
    card2 = " ".join(up2.effective_message.edits)
    assert "اتلغى" in card1, "no cancel card: %r" % card1[:80]
    assert "خلص" in card2 and "اتلغى" not in card2, "the other card was overwritten: %r" % card2[:80]
    assert B.job_get(j1)["cancelled"] and not B.job_get(j2)["cancelled"]
    return "cancel stayed on its own download; neighbour finished"


# ---------------------------------------------------------------- storage + backup
def t_ops_log():
    """The operations log records what ran, how it went, and shows it in Settings."""
    B.ops_log("test:ok", True, 1.5, "x")
    B.ops_log("test:fail", False, 0.5, "boom")
    per, rows = B.ops_stats()
    assert per.get("test:ok", {}).get("ok", 0) >= 1, "success not recorded: %s" % per.get("test:ok")
    assert per.get("test:fail", {}).get("fail", 0) >= 1, "failure not recorded: %s" % per.get("test:fail")
    text = B.ops_text()
    assert "إحصائيات" in text and "test:ok" in text, "stats text: %r" % text[:120]
    labels = [b.text for row in B.kb_set(UID).inline_keyboard for b in row]
    assert any("إحصائيات" in x for x in labels), "no stats button: %s" % labels
    return "%d kinds, %d rows logged" % (len(per), len(rows))


def t_storage_route():
    """The bot states where his data lives and whether that place survives a redeploy."""
    info = B.storage_info()
    assert info["path"], "no storage path"
    line = B.storage_line()
    assert "التخزين" in line and ("دائم" in line or "مؤقتة" in line), line
    text = B.st_build_text(UID)
    assert line in text, "settings page does not show the storage line"
    return line[:70]


def t_backup_roundtrip():
    """A backup holds his data (never the cookie file) and puts it back after a loss."""
    import zipfile

    B.wb_save(UID, FIX["xlsx"], "مخزن تجربة")
    B.st_save(UID, dict(B.st_load(UID), page=20))
    zpath, n = B.backup_make(os.path.join(TMP, "backup-test.zip"))
    assert n > 0, "the backup is empty"
    with zipfile.ZipFile(zpath) as z:
        names = z.namelist()
    assert not any(nm.endswith("cookies.txt") for nm in names), "cookies leaked into the backup"
    assert any(nm.startswith("settings/") for nm in names), "settings missing: %s" % names[:6]
    assert any("makhzan" in nm for nm in names), "sheets missing: %s" % names[:6]

    # the backup button's own path: no argument, the timestamped temp name
    zpath2, n2 = B.backup_make()
    assert n2 > 0 and os.path.exists(zpath2), "the default-path backup did not land"
    os.remove(zpath2)

    hit = B.wb_find(UID, "مخزن تجربة")
    assert hit, "test workbook missing before the loss"
    B.wb_delete(UID, hit.get("slug") or hit.get("name"))
    B.st_save(UID, dict(B.st_load(UID), page=8))
    assert not B.wb_find(UID, "مخزن تجربة"), "the workbook was not really deleted"

    put = B.backup_restore(zpath)
    assert put > 0, "restore wrote nothing"
    assert B.wb_find(UID, "مخزن تجربة"), "the workbook did not come back"
    assert B.st_load(UID).get("page") == 20, "settings did not come back: %r" % B.st_load(UID)
    return "%d files zipped, %d restored, cookies excluded" % (n, put)


def t_backup_silent():
    """A backup that works says nothing; only a failed one reaches him."""
    import asyncio
    import storage as ST

    sent = []

    class FakeBot:
        async def send_document(self, *a, **kw):
            sent.append("doc")

        async def send_message(self, *a, **kw):
            sent.append("msg")

    app = type("A", (), {"bot": FakeBot()})()
    work = os.path.join(TMP, "work-backup-silent")
    os.makedirs(work, exist_ok=True)
    with open(os.path.join(work, "notes.txt"), "w", encoding="utf-8") as fh:
        fh.write("x")
    saved = (B.WORK, ST.WORK, B._owner_uid, B.backup_make)
    B.WORK = ST.WORK = work
    B._owner_uid = lambda: 42
    try:
        path = asyncio.run(B.backup_once(app))
        assert path and os.path.exists(path), "the backup did not land"
        assert os.path.abspath(path).startswith(os.path.abspath(work)), "kept outside WORK"
        assert sent == [], "he was told about a backup that worked: %r" % sent
        # three cycles in a row: the old zips go, and still nothing is said
        for _ in range(2):
            asyncio.run(B.backup_once(app))
        zips = [n for n in os.listdir(os.path.join(work, B.BACKUP_DIR)) if n.endswith(".zip")]
        assert len(zips) <= B.BACKUP_KEEP, "old backups pile up: %r" % zips
        assert sent == [], "a working backup spoke: %r" % sent
        # the one thing he does hear about
        def boom(*_a, **_kw):
            raise OSError("disk full")

        B.backup_make = boom
        asyncio.run(B.backup_once(app))
        assert sent == ["msg"], "a failed backup did not reach him: %r" % sent
        # and no path in the bot ever sends the daily document again
        src = io.open(os.path.join(HERE, "bot.py"), encoding="utf-8").read()
        assert "نسخة احتياطية يومية —" not in src, "the daily backup caption is still there"
        assert B.BACKUP_EVERY >= 24 * 3600, "the backup runs more than once a day"
    finally:
        (B.WORK, ST.WORK, B._owner_uid, B.backup_make) = saved


def t_backup_refuses_traversal():
    """A zip that tries to write outside the work dir is refused, not cleaned up after."""
    import zipfile

    evil = os.path.join(TMP, "evil.zip")
    with zipfile.ZipFile(evil, "w") as z:
        z.writestr("../escaped.txt", "x")
        z.writestr("/etc/escaped.txt", "x")
    outside = os.path.abspath(os.path.join(B.WORK, "..", "escaped.txt"))
    try:
        B.backup_restore(evil)
    except ValueError:
        assert not os.path.exists(outside), "wrote outside the work dir: %s" % outside
        return "../ refused"
    raise AssertionError("a zip with ../ was restored")


# ---------------------------------------------------------------- tool matrix
SHEET_OPS = [
    ("dashboard", {"op": "dashboard"}),
    ("chart", {"op": "chart", "type": "bar"}),
    ("summary", {"op": "summary"}),
    ("format", {"op": "format", "table": True}),
    ("drop_empty", {"op": "drop_empty"}),
    ("merge_sheets", {"op": "merge_sheets"}),
    ("macro", {"op": "macro"}),
    ("sort", {"op": "sort", "by": "السعر", "desc": True}),
    ("filter", {"op": "filter", "column": "الصنف", "eq": "أرز"}),
    ("sum", {"op": "sum", "column": "الكمية"}),
    ("avg", {"op": "avg", "column": "السعر"}),
    ("count", {"op": "count", "column": "الصنف"}),
    ("add_column", {"op": "add_column", "name": "القيمة", "formula": "=B2*C2"}),
    ("delete_column", {"op": "delete_column", "column": "الحد"}),
    ("rename_column", {"op": "rename_column", "old": "الحد", "new": "الحد الأدنى"}),
    ("conditional", {"op": "conditional", "column": "الكمية", "below": "5"}),
    ("reverse", {"op": "reverse"}),
    ("to_csv", None),   # the op is a marker; the caller writes the csv
    ("rename_sheet", {"op": "rename_sheet", "new": "مخزن"}),
]


def t_sheet_ops():
    """Every sheet tool in the menu, run for real on one workbook."""
    import openpyxl

    done, bad = [], []
    for name, op in SHEET_OPS:
        out = os.path.join(TMP, "op_%s.xlsx" % name)
        try:
            if op is None:
                path = B.xl_to_csv(FIX["xlsx"], os.path.join(TMP, "op_to_csv.csv"))
                with open(path, encoding="utf-8-sig") as fh:
                    assert "الصنف" in fh.readline(), "csv header lost"
            else:
                path, _notes = B.xl_apply(FIX["xlsx"], [op], out)
                assert os.path.exists(path) and os.path.getsize(path) > 0, "no output file"
                wb = openpyxl.load_workbook(path)
                assert wb.sheetnames, "workbook has no sheets"
            done.append(name)
        except Exception as e:  # noqa: BLE001
            bad.append("%s: %s" % (name, str(e)[:70]))
    assert not bad, "sheet tools failed: %s" % bad
    return "%d/%d sheet tools" % (len(done), len(SHEET_OPS))


def _ff_check(tag, args_fn, ext="mp4", probe_it=True, **kw):
    out = os.path.join(TMP, "m_%s.%s" % (tag, ext))
    asyncio.run(B.ff(*args_fn(FIX["mp4"], out, **kw)))
    size = need(out, "output")
    if probe_it:
        info = asyncio.run(B.probe(out))
        assert (info.get("duration") or info.get("size")), "output is not playable"
    return size


def t_media_ops():
    """Every video/audio button that does not need Telegram."""
    done, bad = [], []

    def run(name, fn, *a, **k):
        try:
            fn(*a, **k)
            done.append(name)
        except Exception as e:  # noqa: BLE001
            bad.append("%s: %s" % (name, str(e)[:70]))

    run("mp4", _ff_check, "mp4", B.args_mp4)
    run("compress", _ff_check, "compress", B.args_compress)
    run("trim", _ff_check, "trim", B.args_trim, start=0, dur=1, kind="v")
    run("speed", _ff_check, "speed", B.args_speed, factor=1.5)
    run("mute", _ff_check, "mute", B.args_mute)
    run("rotate", _ff_check, "rotate", B.args_rotate, deg=90)
    run("voice", _ff_check, "voice", B.args_voice, ext="ogg")
    run("convert-mp3", lambda: _ff_check("cvt", lambda i, o: B.convert_cmd(i, o, "mp3", "v"), ext="mp3"))

    def merge():
        audio = os.path.join(TMP, "m_merge_src.mp3")
        asyncio.run(B.ff(*B.args_audio(FIX["mp4"], audio)))
        out = os.path.join(TMP, "m_merged.mp4")
        asyncio.run(B.ff(*B.args_merge(FIX["mp4"], audio, out)))
        return need(out, "merged")

    run("merge-audio", merge)
    assert not bad, "media tools failed: %s" % bad
    return "%d/%d media tools" % (len(done), 9)


def t_image_ops():
    """Collage and image compression, the two photo buttons that are pure local work."""
    from PIL import Image

    second = os.path.join(TMP, "second.png")
    Image.new("RGB", (600, 400), "navy").save(second)
    collage = os.path.join(TMP, "collage.jpg")
    B.make_collage([FIX["png"], second], collage)
    csize = need(collage, "collage")
    small = os.path.join(TMP, "small.jpg")
    B.img_compress(FIX["png"], small)
    ssize = need(small, "compressed image")
    im = Image.open(small)
    assert max(im.size) <= 1600, "compressed image is %s" % (im.size,)
    return "collage %d B, compress %d B" % (csize, ssize)


def t_pdf_ops():
    """PDF tools: pages -> images, merge, sheet -> pdf, text extraction."""
    pdf = os.path.join(TMP, "one.pdf")
    B.scan_make_pdf([FIX["png"]], pdf)
    outdir = os.path.join(TMP, "pdfimg")
    os.makedirs(outdir, exist_ok=True)
    imgs = B.pdf_to_images(pdf, outdir, dpi=100, max_pages=2)
    assert imgs, "pdf_to_images returned nothing"
    xlpdf = os.path.join(TMP, "sheet.pdf")
    B.xl_to_pdf(FIX["xlsx"], xlpdf)
    assert B.pdf_pages(xlpdf) >= 1, "sheet to pdf made no pages"
    text = B.pdf_text(pdf)
    assert isinstance(text, str), "pdf_text returned %r" % type(text)
    return "%d page image(s), sheet pdf %d B" % (len(imgs), os.path.getsize(xlpdf))


def t_misc_tools():
    """Calculator, archive, and the table-from-image reader."""
    title, body = B.calc_text("12*3+4")
    assert "40" in "%s %s" % (title, body), "calculator said %r" % (body[:80],)
    saved = B.archive_save(FIX["png"], UID, "arch_test.png")
    assert os.path.exists(saved), "archive did not keep the file"
    assert "arch_test.png" in B.archive_list(UID), "archive list missed the file"
    csv = os.path.join(TMP, "table.csv")
    try:
        B.table_from_image(FIX["png"], csv)
        got = need(csv, "table csv")
        note = "%d B csv" % got
    except SkipTest:
        raise
    except Exception as e:  # noqa: BLE001
        raise AssertionError("table_from_image: %s" % str(e)[:90])
    return "calc 40, archive ok, %s" % note


def t_net_tts():
    """Text to speech through edge-tts: the voice file he actually gets."""
    if not ONLINE:
        raise SkipTest("needs --online")
    out = os.path.join(TMP, "tts.mp3")
    asyncio.run(B.tts("مرحبا بيك يا محمد، البوت شغال", "ar-EG-SalmaNeural", out))
    size = need(out, "tts mp3")
    info = asyncio.run(B.probe(out))
    assert float(info.get("duration") or 0) > 1, "tts produced %.1fs" % float(info.get("duration") or 0)
    return "%d B, %.1fs arabic speech" % (size, float(info["duration"]))


def t_net_translate():
    if not ONLINE:
        raise SkipTest("needs --online")
    out, src = B.translate_text("good morning my friend", "ar")
    assert out and any("\u0600" <= ch <= "\u06ff" for ch in out), "not arabic: %r" % out[:60]
    return "%r" % out[:50]


def t_net_ai():
    if not ONLINE:
        raise SkipTest("needs --online")
    try:
        answer = B.ai_ask("Answer in one short sentence.", "What is 2+2?")
    except Exception as e:  # noqa: BLE001
        if "limit" in str(e).lower():
            raise SkipTest("model endpoint rate limit right now")
        raise
    assert answer and len(answer.strip()) > 1, "empty answer"
    return answer.strip().splitlines()[0][:60]


def t_net_image():
    if not ONLINE:
        raise SkipTest("needs --online")
    out = os.path.join(TMP, "gen.png")
    try:
        B.gen_image("a red apple on a wooden table", out)
    except Exception as e:  # noqa: BLE001
        # the free image providers rate-limit; that is not a broken button
        if "limit" in str(e).lower():
            raise SkipTest("image provider rate limit right now")
        raise
    size = need(out, "generated image")
    from PIL import Image

    im = Image.open(out)
    assert min(im.size) >= 256, "generated image is %s" % (im.size,)
    return "%s, %d B" % (im.size, size)


UNTESTED = [
    ("ai", "سكريبت / تلخيص / خطاب / كلام / إدارة قناة / فيديو من نص", "the model call itself is covered by ai_ask; these four need Telegram text state"),
    ("ai", "ترجمة صورة / وصف صورة", "needs Telegram photo context (translate_text is covered)"),
    ("photos", "اكتب على الصورة", "needs Telegram photo context"),
    ("photos", "اطلع إطارات", "needs the album context (frame grab itself is covered)"),
    ("video", "فيديو من صور", "needs the album context"),
    ("settings", "دخول المواقع (cookies) واختباره", "needs his browser and a logged-in session"),
    ("settings", "مسح المتابعات / الجروبات / الشيتات / إعادة الضبط", "destructive: needs his tap, not a test"),
    ("links", "تنزيل فعلي من يوتيوب/ريديت/فيسبوك", "needs his cookie file"),
]


def write_tools_md(path):
    """The table main asked for: what works, what is untested, what is broken."""
    works = [r for r in ROWS if r[1] == "PASS"]
    broken = [r for r in ROWS if r[1] == "FAIL"]
    skipped = [r for r in ROWS if r[1] == "SKIP"]
    lines = ["# أدوات البوت — إيه الشغال وإيه لأ", "",
             "اتولّد من `python3 tests.py --online` في %s." % time.strftime("%Y-%m-%d %H:%M"),
             "", "## شغال (%d)" % len(works), "", "| الأداة | الدليل |", "| --- | --- |"]
    for name, _res, dur, detail in works:
        lines.append("| %s | %s (%s) |" % (name, str(detail).replace("|", "/")[:70], dur))
    lines += ["", "## مش متجرب (%d)" % (len(UNTESTED) + len(skipped)), "",
              "| الأداة | ليه |", "| --- | --- |"]
    for group, tool, why in UNTESTED:
        lines.append("| %s — %s | %s |" % (group, tool, why))
    for name, _res, _dur, detail in skipped:
        lines.append("| %s | %s |" % (name, detail))
    lines += ["", "## مكسور (%d)" % len(broken), ""]
    if broken:
        for name, _res, _dur, detail in broken:
            lines.append("- %s — %s" % (name, detail))
    else:
        lines.append("مفيش حاجة مكسورة في آخر تشغيل.")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return len(works), len(UNTESTED) + len(skipped), len(broken)


# ---------------------------------------------------------------- menu suite
def t_selftest():
    rc = subprocess.run([sys.executable, os.path.join(HERE, "selftest.py")],
                        capture_output=True, text=True, timeout=180)
    tail = (rc.stdout or "").strip().splitlines()[-1:] or [""]
    assert rc.returncode == 0, "selftest failed: %s" % tail[0]
    return tail[0]


def t_boot_registers():
    """A cold start must build the app and register every handler.

    Import and selftest both stop short of main(), so a handler that a module
    move forgot to keep only blew up in production. This walks the same path
    main() does, with a fake token and no network, and stops before polling.
    """
    app = B.build_app("123456:TESTTOKEN")
    handlers = app.handlers[0]
    assert handlers, "no handlers registered"
    for h in handlers:
        cb = getattr(h, "callback", None)
        assert callable(cb), "handler without a callable callback: %r" % (h,)
    return "%d handler(s) registered, every callback resolves" % len(handlers)


def t_a_conflict_keeps_the_bot_alive():
    """A Conflict is counted and survived, never raised, and he hears about it once."""
    from telegram.error import Conflict
    sent = []

    class Bot:
        async def send_message(self, chat, text, **k):
            sent.append((chat, text))
            return None

    class App:
        bot = Bot()

    async def go():
        B._NET.update({"conflicts": 0, "fails": 0, "noticed_at": 0.0})
        saved = B._owner_uid
        B._owner_uid = lambda: 770001
        try:
            exc = Conflict("terminated by other getUpdates request")
            B._poll_error(exc, App())                  # must not raise
            assert B._NET["conflicts"] == 1, B._NET
            assert not sent, "he was told before it had lasted a moment"
            B._poll_error(exc, App())
            B._poll_error(exc, App())                  # third: the line goes out
            await asyncio.sleep(0.05)
            assert len(sent) == 1, sent
            assert "نسخة تانية" in sent[0][1], sent
            B._poll_error(exc, App())                  # inside the quiet window
            await asyncio.sleep(0.05)
            assert len(sent) == 1, "the notice repeated inside its own window"
            await B._net_ok(None, None)                # a real update arrived
            assert B._NET["conflicts"] == 0, B._NET
        finally:
            B._owner_uid = saved

    asyncio.run(go())
    B._NET["fails"] = 0
    B._poll_error(RuntimeError("boom"))                # any other failure: counted, no raise
    assert B._NET["fails"] == 1, B._NET
    return "Conflict survived, one Arabic line once it persists, the count resets"


def t_polling_restarts_instead_of_leaving_him_deaf():
    """A crash out of run_polling restarts polling at 5 s then 15 s; a clean stop is respected."""
    calls, sleeps = [], []

    import inspect
    real = inspect.signature(B.Application.run_polling)

    class App:
        def __init__(self, n):
            self.n = n

        def run_polling(self, **k):
            real.bind(self, **k)          # a keyword the real method rejects fails here
            calls.append(True)
            if self.n < 2:
                raise RuntimeError("polling died %d" % self.n)
            return None

    seq = iter([0, 1, 2])
    saved = (B.build_app, B.time.sleep)
    B.build_app = lambda *a, **k: App(next(seq))
    B.time.sleep = lambda secs: sleeps.append(secs)
    try:
        B._poll_until_stopped()
    finally:
        B.build_app, B.time.sleep = saved
    assert len(calls) == 3, calls
    assert sleeps == [5, 15], sleeps
    return "restarted at 5 s then 15 s, stopped on a clean return, call signature bound"


def t_run_polling_starts_and_survives_a_conflict():
    """The real Application.run_polling, started and stopped, with Conflict on the wire.

    A wrong keyword here put the phone in a crash loop, so this calls the same method
    main() calls, with the same arguments, and lets PTB's real polling loop run: the
    Conflict has to reach our error handler, the Arabic line has to go out once, and the
    application has to shut down cleanly.
    """
    from telegram.error import Conflict
    app = B.build_app("123456:TESTTOKEN")
    bot_cls = type(app.bot)
    saved = (bot_cls.get_updates, bot_cls.delete_webhook, bot_cls.set_my_commands,
             bot_cls.send_message, bot_cls.get_me)
    seen = {"conflicts": 0, "notices": 0}

    async def fake_get_me(self, *a, **k):
        from telegram import User
        self._bot_user = User(id=123456, first_name="test", is_bot=True, username="testbot")
        return self._bot_user

    async def fake_get_updates(self, *a, **k):
        await asyncio.sleep(0.05)
        seen["conflicts"] += 1
        raise Conflict("terminated by other getUpdates request")

    async def fake_ok(self, *a, **k):
        return True

    async def fake_send(self, chat, text, **k):
        seen["notices"] += 1
        return None

    async def short_life(application):
        # the real loop stops the way PTB documents: from inside the running loop
        asyncio.get_running_loop().call_later(3.6, application.stop_running)

    app.post_init = short_life
    bot_cls.get_updates = fake_get_updates
    bot_cls.delete_webhook = fake_ok
    bot_cls.set_my_commands = fake_ok
    bot_cls.send_message = fake_send
    bot_cls.get_me = fake_get_me
    saved_owner = B._owner_uid
    B._owner_uid = lambda: 770001
    B._NET.update({"conflicts": 0, "fails": 0, "noticed_at": 0.0})
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        app.run_polling(allowed_updates=B.Update.ALL_TYPES, drop_pending_updates=False,
                        stop_signals=None)
    finally:
        (bot_cls.get_updates, bot_cls.delete_webhook, bot_cls.set_my_commands,
         bot_cls.send_message, bot_cls.get_me) = saved
        B._owner_uid = saved_owner
        asyncio.set_event_loop(None)
    assert seen["conflicts"] >= 3, seen
    assert seen["notices"] == 1, seen
    assert B._NET["conflicts"] >= 3, B._NET
    return "%d Conflicts survived in a real run_polling, one line sent, clean shutdown" % seen["conflicts"]


def t_the_reader_never_gets_the_query():
    """A third-party reader gets the page, not the trackers and tokens after it."""
    got = []
    saved = B.pageproxy._fetch
    saved_on = B.pageproxy.READER_ON

    def fake_fetch(tpl, hdr, url, timeout):
        got.append(url)
        return {"ok": True, "status": 200, "bytes": 1, "error": "", "body": "",
                "initials": False, "sources": 0, "script": 0, "head": "", "final": "", "ms": 1}

    try:
        B.pageproxy._fetch = fake_fetch
        B.pageproxy.READER_ON = True
        assert B.pageproxy.reader_url("https://s.test/v/abc?token=1&utm=x#t") == \
            "https://s.test/v/abc", B.pageproxy.reader_url("https://s.test/v/abc?token=1")
        B.pageproxy.read("https://s.test/v/abc?token=secret", lambda body: None, budget=2.0)
        assert got, "the reader was never called"
        assert all("secret" not in u and "token" not in u for u in got), got
        assert all(u.endswith("/v/abc") for u in got), got
    finally:
        B.pageproxy._fetch = saved
        B.pageproxy.READER_ON = saved_on
    return "the reader is asked for the page only, never the query"


def t_the_reader_can_be_switched_off():
    """PAGE_READER=off: nothing leaves the phone, and the lane reports why."""
    saved = (B.pageproxy._fetch, B.pageproxy.READER_ON)
    called = []

    def fake_fetch(*a, **k):
        called.append(a)
        return {"ok": False}

    try:
        B.pageproxy._fetch = fake_fetch
        B.pageproxy.READER_ON = False
        report = []
        name, value = B.pageproxy.read("https://s.test/v/1", lambda b: {"routes": [1]},
                                       budget=2.0, report=report)
        assert (name, value) == ("", None), (name, value)
        assert not called, "a reader was dialled with the lane switched off"
        assert report and report[0].get("error") == "lane off", report
    finally:
        B.pageproxy._fetch, B.pageproxy.READER_ON = saved
    import importlib
    mod = importlib.reload(B.pageproxy)
    assert mod.READER_ON is True, "the reader lane must default to on"
    return "off means no request at all; the default stays on"


def t_a_proxy_must_be_a_public_address():
    """A poisoned list cannot point the bot at this machine or a private range."""
    text = "\n".join([
        "8.8.8.8:8080", "127.0.0.1:80", "10.1.2.3:3128", "192.168.1.1:8080",
        "169.254.169.254:80", "0.0.0.0:80", "172.16.0.1:8000", "1.1.1.1:443",
    ])
    kept = B.proxylane.parse_pool(text)
    assert "8.8.8.8:8080" in kept and "1.1.1.1:443" in kept, kept
    for bad in ("127.0.0.1:80", "10.1.2.3:3128", "192.168.1.1:8080",
                "169.254.169.254:80", "0.0.0.0:80", "172.16.0.1:8000"):
        assert bad not in kept, "a private address was kept as a proxy: %s" % bad
    return "public exits only, %d kept" % len(kept)


def t_a_restore_that_would_not_fit_is_refused():
    """A small zip that expands past the disk is refused before anything is written."""
    d = os.path.join(TMP, "restorecap")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    zpath = os.path.join(d, "b.zip")
    with zipfile.ZipFile(zpath, "w") as z:
        for i in range(4):
            z.writestr("settings/s%d.json" % i, "{}")
    saved = (B.storage.RESTORE_MAX_FILES, B.storage.RESTORE_MAX_BYTES, B.storage.WORK)
    work = os.path.join(d, "work")
    os.makedirs(work, exist_ok=True)
    try:
        B.storage.WORK = work
        B.storage.RESTORE_MAX_FILES = 2
        try:
            B.storage.backup_restore(zpath)
        except B.storage.RestoreTooBig:
            pass
        else:
            raise AssertionError("a 4-file archive passed a 2-file cap")
        B.storage.RESTORE_MAX_FILES = 5000
        B.storage.RESTORE_MAX_BYTES = 3
        try:
            B.storage.backup_restore(zpath)
        except B.storage.RestoreTooBig:
            pass
        else:
            raise AssertionError("the total size cap did not fire")
        B.storage.RESTORE_MAX_BYTES = 400 * 1024 * 1024
        assert B.storage.backup_restore(zpath) == 4, "a normal restore stopped working"
    finally:
        B.storage.RESTORE_MAX_FILES, B.storage.RESTORE_MAX_BYTES, B.storage.WORK = saved
    return "file count and total size are capped, a normal restore still lands"


def t_a_declined_restore_leaves_nothing_behind():
    """The archive is his data: it leaves the disk when he says no."""
    d = os.path.join(TMP, "restore_declined")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "restore_9.zip")
    with open(path, "wb") as fh:
        fh.write(b"PK\x03\x04")

    class Msg:
        async def reply_text(self, *a, **k):
            return self

        async def edit_text(self, *a, **k):
            return self

    class Q:
        data = "set:restore_no"

        def __init__(self):
            self.message = Msg()

        async def answer(self, *a, **k):
            return None

    class U:
        def __init__(self):
            self.callback_query = Q()
            self.effective_user = type("U", (), {"id": UID})()

    ctx = type("C", (), {"user_data": {"restore_zip": path}})()
    saved = B._show_settings

    async def fake_show(update, ctx, note=None):
        return None

    try:
        B._show_settings = fake_show
        asyncio.run(B.on_callback(U(), ctx))
    finally:
        B._show_settings = saved
    assert not os.path.exists(path), "the declined archive is still on disk"
    return "declined restore removes the archive"


def t_a_broken_zip_is_not_kept():
    """A zip that will not open does not stay in the work folder."""
    tmpdir = os.path.join(B.WORK, "tmp")
    before = set(glob.glob(os.path.join(tmpdir, "restore_*.zip"))) if os.path.isdir(tmpdir) else set()

    class F:
        async def download_to_drive(self, path):
            with open(path, "wb") as fh:
                fh.write(b"this is not a zip")

    class Doc:
        file_size = 16

        async def get_file(self):
            return F()

    class Msg:
        document = Doc()

        async def reply_text(self, *a, **k):
            return self

        async def edit_text(self, *a, **k):
            return self

    upd = type("U", (), {"message": Msg()})()
    asyncio.run(B.on_backup_zip(upd, type("C", (), {"user_data": {}})()))
    after = set(glob.glob(os.path.join(tmpdir, "restore_*.zip"))) if os.path.isdir(tmpdir) else set()
    assert not (after - before), "a broken archive was left behind: %s" % (after - before)
    return "a zip that will not open is deleted"


def t_a_leftover_partial_is_never_the_download():
    """A file already at the target path is cleared first, so it cannot pass as done."""
    d = os.path.join(TMP, "partial")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "lnk_1.mp4")
    with open(path, "wb") as fh:
        fh.write(b"x" * 500)                       # a stale half file
    saved = (B.dlseg.probe, B.url_problem)

    def fake_probe(url):
        raise RuntimeError("probe failed")

    B.dlseg.probe = fake_probe
    B.url_problem = lambda url: ""
    try:
        try:
            asyncio.run(B.download_direct("https://cdn.test/v.mp4", path, B._Quiet()))
        except RuntimeError:
            pass
        else:
            raise AssertionError("the failed download reported success")
    finally:
        B.dlseg.probe, B.url_problem = saved
    assert not os.path.exists(path), "the stale file survived and could be sent as the video"
    body = open(B.__file__, encoding="utf-8").read()
    lane = body.split("async def download_direct")[1].split("def _offer_text")[0]
    assert "resume_usable" not in lane, "the dead resume branch is still there"
    return "stale partial cleared, no resume claim left in the lane"


def t_an_address_that_cannot_be_verified_is_refused():
    """A name that will not resolve, or a peer we cannot read, is not opened."""
    why = N.url_problem("http://no-such-host-4f9a1.invalid/x")
    assert why, "an unresolvable name was allowed through"
    assert why != N.BLOCK_MSG, "it should say it could not verify, not that it is blocked"

    class Sock:
        def getpeername(self):
            raise OSError("no peer")

    class Resp:
        class fp:
            class raw:
                _sock = Sock()

    assert N._peer_problem(Resp()) == N.UNVERIFIED_MSG, "an unreadable peer was allowed"
    return "unverifiable address refused, with its own line"


def t_the_app_has_an_error_handler():
    """PTB's 'No error handlers are registered' line is gone, and recovery is watched."""
    app = B.build_app("123456:TESTTOKEN")
    assert app.error_handlers, "no error handler registered"
    names = [getattr(cb, "__name__", "?") for cb in app.error_handlers]
    assert "on_error" in names, names
    assert -1 in app.handlers, "no group -1 hook to notice polling recovering"
    return "on_error registered, recovery hook on every update"


def t_failure_codes():
    """Every kind of failure gets its own fixed code, and nothing else invents one."""
    F = B.failures
    cases = [
        ("ERROR: [youtube] x: Private video", "F-01"),
        ("ERROR: [youtube] x: This video is unavailable", "F-01"),
        ("ERROR: Video blocked on copyright grounds", "F-02"),
        ("ERROR: The uploader has not made this video available in your country", "F-03"),
        ("ERROR: Sign in to confirm your age. This video may be inappropriate", "F-04"),
        ("ERROR: Join this channel to get access", "F-05"),
        ("ERROR: This video is DRM protected (widevine)", "F-06"),
        ("ERROR: HTTP Error 429: Too Many Requests", "F-07"),
        ("ERROR: Sign in to confirm you're not a bot", "F-08"),
        ("ERROR: HTTP Error 403: Forbidden", "F-09"),
        ("ERROR: Unsupported URL: https://example.com/x", "F-10"),
        ("ERROR: unable to extract player response", "F-10"),
        ("ERROR: connection reset by peer", "F-11"),
        ("ERROR: File is larger than max-filesize", "F-12"),
        ("ERROR: ffmpeg is not installed", "F-13"),
        ("ERROR: something nobody has seen before", "F-99"),
        ("", "F-99"),
    ]
    seen = {}
    for raw, want in cases:
        code, text = F.explain(raw, "error")
        assert code == want, "for %r expected %s, got %s" % (raw[:44], want, code)
        assert text and len(text) > 20, "empty sentence for %s" % code
        seen.setdefault(code, set()).add(text)
    for code, texts in seen.items():
        assert len(texts) == 1, "code %s means two different things" % code
    assert F.explain("", "timeout")[0] == "F-11"
    return "%d failure kinds, %d codes, one sentence each" % (len(cases) + 1, len(seen))


def t_failure_redaction():
    """The block he forwards carries the code and the error, never a secret."""
    F = B.failures
    raw = ("ERROR: [generic] unable to download: HTTP Error 403 for "
           "https://cdn.example.com/v.mp4?token=SECRET123&sig=abc&expires=99 "
           "Cookie: session=abcdef1234567890; auth=zzz --cookies /data/cookies.txt "
           "Authorization: Bearer abcdefabcdefabcdefabcdefabcdef")
    block = F.detail_block("F-09", raw, "cdn.example.com", "a7a2e3b", "yt-dlp 2026.01.01")
    assert "F-09" in block and "cdn.example.com" in block and "a7a2e3b" in block, block
    for secret in ("SECRET123", "sig=abc", "abcdef1234567890", "zzz", "Bearer",
                   "cookies.txt", "expires=99"):
        assert secret not in block, "leaked %r into the block: %s" % (secret, block)
    assert "?[hidden]" in block or "[hidden]" in block
    red = F.redact(raw)
    assert "SECRET123" not in red and "cookies.txt" not in red and "abcdef1234567890" not in red
    # a short, ordinary error line survives whole
    plain = F.detail_block("F-01", "ERROR: [youtube] abc: Private video", "youtube.com", "b1", "yt-dlp")
    assert "Private video" in plain, plain
    # the button exists and points at the one handler
    markup = B.kb_fail()
    data = markup.inline_keyboard[0][0].callback_data
    assert data == "fd:1", data
    assert B.build_id(), "no build id"
    return "code + host + build kept, query and cookies stripped, button wired"


class _Resp:
    """A stand-in response: the probe only reads status, headers and closes."""

    def __init__(self, status=200, headers=None):
        self.status = status
        self.headers = headers or {}
        self.closed = False

    def read(self, n=None):
        return b""

    def close(self):
        self.closed = True


def t_a_file_with_a_local_api_comes_from_the_local_server():
    """With LOCAL_BOT_API set, every file is fetched from the local server, never the cloud."""
    import functools
    import http.server
    import threading

    serve = os.path.join(TMP, "apiserver")
    shutil.rmtree(serve, ignore_errors=True)
    os.makedirs(os.path.join(serve, "file", "botTOK"), exist_ok=True)
    with open(os.path.join(serve, "file", "botTOK", "y.xlsx"), "wb") as fh:
        fh.write(b"LOCAL-ONLY-BYTES")

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=serve)
    handler.log_message = lambda *a, **k: None
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    env_key = B.LOCAL_API_ENV
    saved_env = {k: os.environ.get(k) for k in (env_key, B.LOCAL_API_PATH_ENV)}

    class FakeFile:
        """What get_file hands back, with the path PTB built for it.

        Its download really fetches whatever URL it now holds, so a wrong base
        shows up as a failed request instead of a passed assertion.
        """

        def __init__(self, path):
            self.file_path = path
            self.seen = []

        async def download_to_drive(self, dest):
            import urllib.request

            self.seen.append(self.file_path)
            with urllib.request.urlopen(self.file_path, timeout=5) as resp, \
                    open(dest, "wb") as fh:
                fh.write(resp.read())
            return dest

    try:
        os.environ.pop(B.LOCAL_API_PATH_ENV, None)
        os.environ[env_key] = "http://127.0.0.1:%d/bot" % port
        local = "http://127.0.0.1:%d/file/botTOK" % port
        dest = os.path.join(TMP, "apifile.xlsx")

        # a) the double slash a local server's absolute path produces
        f = FakeFile("http://127.0.0.1:%d/file/botTOK//y.xlsx" % port)
        assert B.api_file_url(f) == local + "/y.xlsx", B.api_file_url(f)
        asyncio.run(B.save_api_file(f, dest))
        with open(dest, "rb") as fh:
            assert fh.read() == b"LOCAL-ONLY-BYTES", "the bytes did not come from the server"
        assert f.seen and f.seen[-1].startswith(local), "the fetch left the local server: %r" % f.seen

        # b) a path that still carries the cloud host must be rebuilt on the local one
        g = FakeFile("https://api.telegram.org/file/botTOK/y.xlsx")
        url = B.api_file_url(g)
        assert url == local + "/y.xlsx", url
        assert url.startswith(local) and "api.telegram.org" not in url, url
        os.remove(dest)
        asyncio.run(B.save_api_file(g, dest))
        with open(dest, "rb") as fh:
            assert fh.read() == b"LOCAL-ONLY-BYTES", "a cloud URL was fetched"

        # c) unset: exactly the cloud path the bot has always used
        del os.environ[env_key]
        assert B.api_file_url(FakeFile("https://api.telegram.org/file/botTOK/y.xlsx")) == ""
        assert "api.telegram.org/file" not in io.open(B.__file__, encoding="utf-8").read(), \
            "a cloud file URL is hardcoded somewhere in the bot"
    finally:
        httpd.shutdown()
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return "local base for both shapes, cloud untouched when unset"


def t_dlseg_decisions():
    """The probe reads the server's answer, and the plan only splits when it is safe."""
    import dlseg as DS

    ok = DS.Target("https://x/f.mp4", size=10 * 1024 * 1024, ranges_ok=True, etag='"abc"')
    plan = DS.plan(ok, conns=3)
    assert plan.mode == "parts" and plan.conns == 3, plan
    spans = DS.parts_for(ok.size, 3)
    assert DS.covers(ok.size, spans), spans
    assert sum(e - s + 1 for s, e in spans) == ok.size, spans

    assert DS.plan(ok, conns=1).mode == "single", "SEG_CONNS=1 must still turn the split off"
    assert DS.plan(DS.Target("u", size=10 << 20, ranges_ok=False), conns=3).mode == "single"
    assert DS.plan(DS.Target("u", size=1 << 20, ranges_ok=True), conns=3).mode == "single"
    assert DS.plan(DS.Target("u", size=60 << 20, ranges_ok=True), conns=3).mode == "single"
    assert DS.plan(DS.Target("u"), conns=3).mode == "single"

    def head(url, headers=None, method=None, timeout=20):
        return _Resp(206, {"Accept-Ranges": "bytes", "Content-Range": "bytes 0-0/12345",
                           "ETag": '"v1"', "Content-Type": "video/mp4"})

    t1 = DS.probe("https://x/f.mp4", fetch=head)
    assert t1.size == 12345 and t1.ranges_ok, t1
    assert t1.validator == 'etag:"v1"', t1.validator

    def plain(url, headers=None, method=None, timeout=20):
        return _Resp(200, {"Content-Length": "500",
                           "Last-Modified": "Tue, 01 Jan 2030 00:00:00 GMT"})

    t2 = DS.probe("https://x/f.mp4", fetch=plain)
    assert t2.size == 500 and not t2.ranges_ok, t2
    assert t2.validator.startswith("lm:"), t2.validator

    calls = []

    def tricky(url, headers=None, method=None, timeout=20):
        calls.append(method)
        if method == "HEAD":
            raise ValueError("HEAD refused")
        return _Resp(206, {"Content-Range": "bytes 0-0/999", "Accept-Ranges": "bytes"})

    t3 = DS.probe("https://x/f.mp4", fetch=tricky)
    assert calls == ["HEAD", "GET"], calls
    assert t3.size == 999 and t3.ranges_ok, t3

    def dead(url, headers=None, method=None, timeout=20):
        raise ValueError("blocked address")

    t4 = DS.probe("https://x/f.mp4", fetch=dead)
    assert t4.size == 0 and not t4.ranges_ok, t4
    assert DS.plan(t4, conns=3).mode == "single"

    assert DS.file_name_for("https://x/a/../../etc/passwd") == "passwd"
    return "probe + plan: every path decided, parts tile the file exactly"


class _SliceResp:
    """A response that hands back one byte range of a payload, like a real 206."""

    def __init__(self, payload, start, end, status=206):
        self.status = status
        self._data = payload[start:end + 1]
        self._at = 0
        self.closed = False

    def read(self, n=None):
        n = len(self._data) if n is None else n
        out = self._data[self._at:self._at + n]
        self._at += len(out)
        return out

    def close(self):
        self.closed = True


def t_a_killed_download_ends_in_one_line():
    """A child killed at 83% is never probed or sent: pieces go, one line, retry offered."""
    d = os.path.join(TMP, "killed")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    for name in ("lnk_9.mp4", "lnk_9.mp4.part", "lnk_9.mp4.ytdl"):
        with open(os.path.join(d, name), "wb") as fh:
            fh.write(b"truncated" * 100)
    saved = (B.run_ydl_smart, B.probe)

    async def killed_run(args, timeout, on_line=None, url="", should_stop=None):
        return -9, ("[download]  83.6% of ~494.09MiB at 288.71KiB/s ETA 04:12 "
                    "(frag 52/62)"), True

    async def never_probe(path):
        raise AssertionError("a killed download was probed: %s" % os.path.basename(path))

    B.run_ydl_smart, B.probe = killed_run, never_probe
    try:
        try:
            asyncio.run(B._grab({"url": "https://cdn.test/v", "site": "test"}, "v", d, "9",
                                B._Quiet()))
        except B.Cut as e:
            assert int(e.percent or 0) == 83, "the line lost the percentage: %r" % (e.percent,)
        else:
            raise AssertionError("a killed download was treated as a finished file")
    finally:
        B.run_ydl_smart, B.probe = saved
    left = [n for n in os.listdir(d) if n.startswith("lnk_9.")]
    assert not left, "the killed pieces were left on disk: %r" % left
    # 494 MB at 300 KiB/s needs about 28 minutes: the outer timeout must not be the killer
    assert B.YDL_TIMEOUT >= 1800 and B.DL_TIMEOUT >= 1800, \
        "the total timeout still kills a big file that is moving"

    # and what he sees: one clean line with the retry button, never a traceback
    seen = {}
    saved2 = (B._grab, B.edit_status, B.dl_history_add, B.ram_problem,
              B.free_space_problem)

    async def cut_grab(link, want, outdir, stamp, status, stop=None):
        raise B.Cut(83.6, "killed rc=-9")

    async def record_status(status, text, markup=None):
        seen["text"] = text
        seen["markup"] = markup

    B._grab, B.edit_status = cut_grab, record_status
    B.dl_history_add = lambda *a, **k: None
    B.ram_problem = lambda: ""
    B.free_space_problem = lambda: ""
    job = {"id": "k1", "uid": UID, "link": {"url": "https://cdn.test/v"},
           "want": "v", "cancelled": False}
    upd = type("U", (), {"callback_query": None,
                         "effective_message": type("M", (), {"chat_id": UID})()})()
    ctx = type("C", (), {"user_data": {}})()
    try:
        asyncio.run(B._download_and_send(upd, ctx, job, B._Quiet(), TMP, "9"))
    finally:
        (B._grab, B.edit_status, B.dl_history_add, B.ram_problem,
         B.free_space_problem) = saved2
    text = seen.get("text") or ""
    assert text == B.cut_line(83.6), "he did not get the cut line: %r" % text
    assert "\n" not in text and "Traceback" not in text, text
    buttons = [b.callback_data for row in seen["markup"].inline_keyboard for b in row]
    assert buttons == ["job:again:k1"], "the retry button is missing: %r" % buttons
    return "kill at 83%: no probe, pieces gone, one line with retry"


def t_an_unreadable_file_is_never_a_download():
    """ffprobe cannot read it: no raise, no send, one line with the retry button."""
    d = os.path.join(TMP, "broken")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "lnk_1_fallback.mp4")
    with open(path, "wb") as fh:                      # an error page under a video name
        fh.write(b"<html><body>404 not found</body></html>" * 200)

    info = asyncio.run(B.probe(path))
    assert isinstance(info, dict), info
    assert not B._usable_media(info), "a text file passed as media: %r" % info
    assert info.get("vcodec") == "" and not info.get("duration"), info

    seen = {}
    saved = (B._grab, B.edit_status, B.dl_history_add, B.ram_problem,
             B.free_space_problem)

    async def good_grab(link, want, outdir, stamp, status, stop=None):
        return path, None

    async def record_status(status, text, markup=None):
        seen["text"] = text
        seen["markup"] = markup

    B._grab, B.edit_status = good_grab, record_status
    B.dl_history_add = lambda *a, **k: None
    B.ram_problem = lambda: ""
    B.free_space_problem = lambda: ""
    job = {"id": "b1", "uid": UID, "link": {"url": "https://cdn.test/v"},
           "want": "v", "cancelled": False}
    upd = type("U", (), {"callback_query": None,
                         "effective_message": type("M", (), {"chat_id": UID})()})()
    ctx = type("C", (), {"user_data": {}})()
    try:
        asyncio.run(B._download_and_send(upd, ctx, job, B._Quiet(), TMP, "1"))
    finally:
        (B._grab, B.edit_status, B.dl_history_add, B.ram_problem,
         B.free_space_problem) = saved
    assert seen.get("text") == B.cut_line(), "he did not get the cut line: %r" % seen.get("text")
    buttons = [b.callback_data for row in seen["markup"].inline_keyboard for b in row]
    assert buttons == ["job:again:b1"], buttons
    assert not os.path.exists(path), "the broken file was left behind"
    return "an unreadable file: empty probe, one line, retry, deleted"


def t_a_silent_ytdlp_run_is_cut_but_a_merge_is_not():
    """yt-dlp that says nothing is stalled; a merge that says nothing is healthy."""
    d = os.path.join(TMP, "ydlstall")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    saved = (B.run_ydl_smart, B.probe, B.STALL_SECONDS, B._rss_mb)
    B.STALL_SECONDS = 1.0
    B._rss_mb = lambda: 10.0                       # never the memory guard
    B.probe = lambda path: None                    # not reached

    # a) silence: the child is stopped and the pieces are dropped
    async def silent_run(args, timeout, on_line=None, url="", should_stop=None):
        end = time.time() + 6
        while time.time() < end:
            if should_stop is not None and should_stop():
                return -9, "", True
            await asyncio.sleep(0.05)
        return 0, "", False

    for name in ("lnk_5.mp4.part",):
        with open(os.path.join(d, name), "wb") as fh:
            fh.write(b"half" * 100)
    B.run_ydl_smart = silent_run
    try:
        try:
            asyncio.run(B._grab({"url": "https://cdn.test/v", "site": "test"}, "v", d, "5",
                                B._Quiet()))
        except B.Stalled:
            pass
        else:
            raise AssertionError("a silent yt-dlp run was not stopped")
        assert not [n for n in os.listdir(d) if n.startswith("lnk_5.")], "pieces were left"
    finally:
        B.run_ydl_smart = saved[0]

    # b) a merge that prints nothing for longer than the window is left alone
    asked = {"stop": False}

    async def merging_run(args, timeout, on_line=None, url="", should_stop=None):
        if on_line is not None:
            await on_line("[Merger] Merging formats into \"out.mp4\"")
        end = time.time() + 2.5
        while time.time() < end:                   # longer than the 1s stall window
            if should_stop is not None and should_stop():
                asked["stop"] = True
                return -9, "", True
            await asyncio.sleep(0.05)
        with open(os.path.join(d, "lnk_6.mp4"), "wb") as fh:
            fh.write(b"merged" * 1000)
        return 0, "", False

    B.run_ydl_smart = merging_run
    try:
        path, err = asyncio.run(B._grab({"url": "https://cdn.test/v", "site": "test"}, "v", d,
                                        "6", B._Quiet()))
    finally:
        (B.run_ydl_smart, B.probe, B.STALL_SECONDS, B._rss_mb) = saved
    assert not asked["stop"], "a merge was killed as if it were a stall"
    assert path and os.path.exists(path), "the merged file was lost: %r" % (err,)
    return "silent run cut, a long merge kept"


def t_a_stalled_download_is_cut_and_told():
    """No bytes for a while: the transfer is stopped, the partial is gone, he is told once."""
    import dlseg as DS

    d = os.path.join(TMP, "stall")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "v.mp4")
    saved = (B.dlseg.probe, B.dlseg.download_parts, B._download_to, B.url_problem,
             B.STALL_SECONDS, B.PROGRESS_EVERY)
    B.STALL_SECONDS, B.PROGRESS_EVERY = 1.0, 0.2
    B.url_problem = lambda u: ""

    def dead_stream(url, p, state, stop=None):
        with open(p, "wb") as fh:            # what it managed to write, then nothing
            fh.write(b"x" * 4096)
        state["got"] = 4096
        end = time.time() + 20
        while time.time() < end:
            if stop is not None and stop():
                raise B.dlseg.Stopped("stalled")
            time.sleep(0.05)
        return state["got"]

    def dead_parts(url, p, target, conns, state=None, fetch=None, chunk=65536, stop=None):
        with open(p, "wb") as fh:
            fh.write(b"y" * 8192)
        end = time.time() + 20
        while time.time() < end:
            if stop is not None and stop():
                return False
            time.sleep(0.05)
        return False

    def never_single(url, p, state, stop=None):
        raise AssertionError("a stalled part download fell back to one stream")

    try:
        # a) one stream that stops producing bytes is aborted, not left hanging
        B.dlseg.probe = lambda url: DS.Target(url, size=0, ranges_ok=False)
        B._download_to = dead_stream
        t0 = time.time()
        try:
            asyncio.run(B.download_direct("https://cdn.test/v.mp4", path, B._Quiet()))
        except B.Stalled:
            pass
        else:
            raise AssertionError("a download with no new bytes was not stopped")
        assert time.time() - t0 < 8, "the stall took too long to notice"
        assert not os.path.exists(path), "the stalled partial was left behind"

        # b) the same on the parts path, and it never falls back to one stream
        B.dlseg.probe = lambda url: DS.Target(url, size=20 << 20, ranges_ok=True)
        B.dlseg.download_parts, B._download_to = dead_parts, never_single
        try:
            asyncio.run(B.download_direct("https://cdn.test/v.mp4", path, B._Quiet()))
        except B.Stalled:
            pass
        else:
            raise AssertionError("a stalled parts download was not stopped")
        assert not os.path.exists(path), "the stalled parts file was left behind"
    finally:
        (B.dlseg.probe, B.dlseg.download_parts, B._download_to, B.url_problem,
         B.STALL_SECONDS, B.PROGRESS_EVERY) = saved

    # c) what he sees: one line, and the retry button on it
    seen = {}
    saved2 = (B._grab, B.edit_status, B.dl_history_add, B.ram_problem,
              B.free_space_problem)

    async def stalled_grab(link, want, outdir, stamp, status, stop=None):
        raise B.Stalled("no bytes")

    async def record_status(status, text, markup=None):
        seen["text"] = text
        seen["markup"] = markup

    B._grab, B.edit_status = stalled_grab, record_status
    B.dl_history_add = lambda *a, **k: None
    B.ram_problem = lambda: ""
    B.free_space_problem = lambda: ""
    job = {"id": "abc123", "uid": UID, "link": {"url": "https://cdn.test/v.mp4"},
           "want": "v", "cancelled": False}
    upd = type("U", (), {"callback_query": None,
                         "effective_message": type("M", (), {"chat_id": UID})()})()
    ctx = type("C", (), {"user_data": {}})()
    try:
        asyncio.run(B._download_and_send(upd, ctx, job, B._Quiet(), TMP, "1"))
    finally:
        (B._grab, B.edit_status, B.dl_history_add, B.ram_problem,
         B.free_space_problem) = saved2
    text = seen.get("text") or ""
    assert text == B.stall_line(), "he did not get the stall line: %r" % text
    assert "\n" not in text, "the stall message is more than one line"
    buttons = [b.callback_data for row in seen["markup"].inline_keyboard for b in row]
    assert buttons == ["job:again:abc123"], "the retry button is missing: %r" % buttons
    return "stall cut on both paths, partial gone, one line and a retry"


def t_a_slow_download_is_never_cut():
    """Slow is not stalled: bytes that keep arriving are left to finish."""
    import dlseg as DS

    d = os.path.join(TMP, "slow")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "v.mp4")
    saved = (B.dlseg.probe, B._download_to, B.url_problem, B.STALL_SECONDS,
             B.PROGRESS_EVERY)
    B.STALL_SECONDS, B.PROGRESS_EVERY = 1.0, 0.2
    B.url_problem = lambda u: ""

    def slow_stream(url, p, state, stop=None):
        with open(p, "wb") as fh:
            for _ in range(8):               # a trickle, but never a second of silence
                if stop is not None and stop():
                    raise B.dlseg.Stopped("cancelled")
                fh.write(b"z" * 65536)
                state["got"] += 65536
                time.sleep(0.25)
        return state["got"]

    B.dlseg.probe = lambda url: DS.Target(url, size=8 * 65536, ranges_ok=False)
    B._download_to = slow_stream
    try:
        got = asyncio.run(B.download_direct("https://cdn.test/v.mp4", path, B._Quiet()))
    finally:
        (B.dlseg.probe, B._download_to, B.url_problem, B.STALL_SECONDS,
         B.PROGRESS_EVERY) = saved
    assert got == path and os.path.getsize(path) == 8 * 65536, "a slow download was cut"
    return "8 slow ticks over 2s with a 1s stall window finished whole"


def t_download_uses_parts_when_the_site_allows_it():
    """A server that takes byte ranges gets parallel parts, and nothing else moves."""
    import dlseg as DS

    big = DS.Target("https://cdn.test/f.mp4", size=20 << 20, ranges_ok=True)
    plan = DS.plan(big)
    assert plan.mode == "parts" and plan.conns >= 2, "the default is still one stream: %r" % (plan,)
    # every case that was one stream before is still one stream, for the same reasons
    assert DS.plan(DS.Target("u", size=20 << 20, ranges_ok=False)).mode == "single"
    assert DS.plan(DS.Target("u", size=2 << 20, ranges_ok=True)).mode == "single"
    assert DS.plan(DS.Target("u", size=200 << 20, ranges_ok=True)).mode == "single"
    assert DS.plan(DS.Target("u")).mode == "single"
    saved = DS.SEG_CONNS
    try:
        for off in (1, 0, -3):
            DS.SEG_CONNS = off
            assert DS.plan(big).mode == "single", "the off switch stopped working at %r" % off
    finally:
        DS.SEG_CONNS = saved
    # a raised ceiling (the local Bot API server) lets a big file split too
    lifted = DS.plan(DS.Target("u", size=200 << 20, ranges_ok=True), max_bytes=1900 << 20)
    assert lifted.mode == "parts", lifted
    # a broken SEG_CONNS never takes the bot down
    os.environ["SEG_CONNS"] = "three"
    try:
        assert DS._env_conns() == DS.SEG_CONNS_DEFAULT, "a bad value was not survived"
    finally:
        del os.environ["SEG_CONNS"]

    # the lane itself: parts are used, and the file is exactly right
    d = os.path.join(TMP, "parts_lane")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "v.mp4")
    body = b"R" * (5 << 20)
    seen = {}
    saved_all = (B.dlseg.probe, B.dlseg.download_parts, B._download_to, B.url_problem)

    def fake_probe(url):
        return DS.Target(url, size=len(body), ranges_ok=True)

    def fake_parts(url, p, target, conns, state=None, fetch=None, chunk=65536, stop=None):
        seen["conns"] = conns
        with open(p, "wb") as fh:
            fh.write(body)
        return True

    def single_never(url, p, state, stop=None):
        raise AssertionError("the single stream ran although the parts worked")

    B.dlseg.probe, B.dlseg.download_parts = fake_probe, fake_parts
    B._download_to, B.url_problem = single_never, lambda u: ""
    try:
        got = asyncio.run(B.download_direct("https://cdn.test/v.mp4", path, B._Quiet()))
    finally:
        B.dlseg.probe, B.dlseg.download_parts, B._download_to, B.url_problem = saved_all
    assert seen.get("conns", 0) >= 2, "the lane did not use parts: %r" % seen
    assert got == path and os.path.getsize(path) == len(body), "the parts file is wrong"
    return "%d connections by default, every old case still one stream" % seen["conns"]


def t_download_falls_back_without_a_word():
    """Parts that fail, or a server without ranges: the same file over one stream, no error."""
    import dlseg as DS

    d = os.path.join(TMP, "parts_fallback")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "v.mp4")
    body = b"F" * (5 << 20)
    seen = {}
    saved_all = (B.dlseg.probe, B.dlseg.download_parts, B._download_to, B.url_problem)

    def single(url, p, state, stop=None):
        seen["single"] = seen.get("single", 0) + 1
        with open(p, "wb") as fh:
            fh.write(body)
        return p

    def no_parts(url, p, target, conns, state=None, fetch=None, chunk=65536, stop=None):
        raise AssertionError("parts were tried on a server that refuses ranges")

    # a) the server does not take ranges: the parts path is never even tried
    B.dlseg.probe = lambda url: DS.Target(url, size=len(body), ranges_ok=False)
    B.dlseg.download_parts = no_parts
    B._download_to, B.url_problem = single, lambda u: ""
    try:
        got = asyncio.run(B.download_direct("https://cdn.test/v.mp4", path, B._Quiet()))
    finally:
        B.dlseg.probe, B.dlseg.download_parts, B._download_to, B.url_problem = saved_all
    assert got == path and os.path.getsize(path) == len(body), "the plain download broke"
    assert seen.get("single") == 1, seen

    # b) ranges offered but the split fails: the half file is thrown away, one stream follows
    seen.clear()
    os.remove(path)

    def failing_parts(url, p, target, conns, state=None, fetch=None, chunk=65536, stop=None):
        with open(p, "wb") as fh:                  # a half file, like a real failed split
            fh.write(body[:1000])
        return False

    B.dlseg.probe = lambda url: DS.Target(url, size=len(body), ranges_ok=True)
    B.dlseg.download_parts = failing_parts
    B._download_to, B.url_problem = single, lambda u: ""
    try:
        got = asyncio.run(B.download_direct("https://cdn.test/v.mp4", path, B._Quiet()))
    finally:
        B.dlseg.probe, B.dlseg.download_parts, B._download_to, B.url_problem = saved_all
    assert got == path, "a failed split turned into a failure"
    assert os.path.getsize(path) == len(body), "the fallback file is the half file"
    assert seen.get("single") == 1, seen
    return "no ranges: never tried; failed split: silent one stream, whole file"


def t_dlseg_parts():
    """Parts land byte for byte, and any doubt falls back instead of stitching."""
    import re as _re

    import dlseg as DS

    payload = bytes(range(256)) * 1200          # 307200 bytes
    size = len(payload)
    path = os.path.join(TMP, "parts.bin")
    target = DS.Target("https://x/f.bin", size=size, ranges_ok=True, etag='"v1"')
    asked = []

    def fetch(url, headers=None, method=None, timeout=20, limit=None):
        rng = (headers or {}).get("Range", "")
        m = _re.match(r"bytes=(\d+)-(\d+)", rng)
        assert m, rng
        start, end = int(m.group(1)), int(m.group(2))
        asked.append((start, end))
        return _SliceResp(payload, start, end)

    state = {"got": 0, "total": size}
    ok = DS.download_parts("https://x/f.bin", path, target, 3, state, fetch=fetch)
    assert ok, "parts download reported failure"
    with open(path, "rb") as fh:
        got = fh.read()
    assert got == payload, "file does not match the payload"
    assert state["got"] == size, state
    assert len(asked) == 3 and DS.covers(size, asked), asked

    def plain200(url, headers=None, method=None, timeout=20, limit=None):
        return _SliceResp(payload, 0, size - 1, status=200)

    assert DS.download_parts("https://x/f.bin", path, target, 3,
                             {"got": 0, "total": size}, fetch=plain200) is False

    def short(url, headers=None, method=None, timeout=20, limit=None):
        rng = (headers or {}).get("Range", "")
        m = _re.match(r"bytes=(\d+)-(\d+)", rng)
        start, end = int(m.group(1)), int(m.group(2))
        return _SliceResp(payload[:max(0, end - start - 10)], 0, end - start)

    assert DS.download_parts("https://x/f.bin", path, target, 3,
                             {"got": 0, "total": size}, fetch=short) is False
    return "3 parts byte-identical, a 200 and a short read both refused"


def t_dlseg_resume():
    """A partial file is only continued when it belongs to this exact file."""
    import dlseg as DS

    payload = bytes(range(256)) * 400           # 102400 bytes
    size = len(payload)
    path = os.path.join(TMP, "resume.bin")
    target = DS.Target("https://x/f.bin", size=size, ranges_ok=True, etag='"v9"')

    half = size // 2
    with open(path, "wb") as fh:
        fh.write(payload[:half])
    DS.write_journal(path, "https://x/f.bin", target)
    journal = DS.read_journal(path)
    assert DS.resume_usable(journal, target, half), "a matching partial must be usable"
    assert not DS.resume_usable(journal, DS.Target("https://x/f.bin", size=size,
                                                   ranges_ok=True, etag='"other"'), half), \
        "a different file must not be resumed into"
    assert not DS.resume_usable(journal, DS.Target("https://x/f.bin", size=size + 1,
                                                   ranges_ok=True, etag='"v9"'), half), \
        "a changed size must not be resumed into"
    assert not DS.resume_usable(journal, DS.Target("https://x/f.bin", size=size,
                                                   ranges_ok=False, etag='"v9"'), half), \
        "a server without ranges must not be resumed from"
    assert not DS.resume_usable(journal, target, size), "a complete file needs no resume"

    asked = []

    def tail(url, headers=None, method=None, timeout=20, limit=None):
        rng = (headers or {}).get("Range", "")
        assert rng.startswith("bytes=%d-" % half), rng
        asked.append(rng)
        return _SliceResp(payload, half, size - 1)

    state = {"got": 0, "total": size}
    assert DS.download_resume("https://x/f.bin", path, target, state, fetch=tail) is True
    with open(path, "rb") as fh:
        assert fh.read() == payload, "the resumed file does not match"
    assert state["got"] == size, state
    assert not os.path.exists(DS.journal_path(path)), "the journal outlived a finished file"

    def whole(url, headers=None, method=None, timeout=20, limit=None):
        return _SliceResp(payload, 0, size - 1, status=200)

    with open(path, "wb") as fh:
        fh.write(payload[:half])
    assert DS.download_resume("https://x/f.bin", path, target, {"got": 0, "total": size},
                              fetch=whole) is False, "a 200 is not a resume"
    return "resume only on a matching validator, and only from a 206"


def t_old_job_dirs_swept():
    """A redeploy's leftovers go by age; a running job, his archive and odd names stay."""
    root = os.path.join(B.WORK, "tests", "sweep")
    shutil.rmtree(root, ignore_errors=True)
    uid = os.path.join(root, "424242")
    os.makedirs(uid)
    old = os.path.join(uid, "a1b2c3")          # an old job folder
    running = os.path.join(uid, "0f0f0f")      # old, but still owned by a live job
    fresh = os.path.join(uid, "d4e5f6")        # a job folder from a moment ago
    odd = os.path.join(uid, "archive")         # not a job name, so not ours to delete
    saved = os.path.join(root, "archive", "424242")   # his saved files
    for d in (old, running, fresh, odd, saved):
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "f.bin"), "wb") as fh:
            fh.write(b"x" * 2048)
    past = time.time() - 30 * 3600
    for p in (old, running, odd, saved):
        os.utime(p, (past, past))

    real_work, real_jobs = B.WORK, dict(B.DL_JOBS)
    B.WORK = root
    B.DL_JOBS["zzzzzz"] = {"id": "0f0f0f", "uid": 424242, "created": time.time()}
    try:
        removed, freed = B.sweep_old_jobs(keep_hours=6)
    finally:
        B.WORK = real_work
        B.DL_JOBS.clear()
        B.DL_JOBS.update(real_jobs)

    assert removed == 1, "swept %d folders, wanted exactly the one old job folder" % removed
    assert not os.path.exists(old), "the old job folder survived"
    assert os.path.isdir(running), "a folder a live job still owns was deleted"
    assert os.path.isdir(fresh), "a folder from a moment ago was deleted"
    assert os.path.isdir(odd), "a folder that is not a job name was deleted"
    assert os.path.isdir(saved), "the archive was touched"
    assert freed >= 2048, "the freed size was not counted: %r" % freed
    shutil.rmtree(root, ignore_errors=True)
    return "1 old folder swept (%d bytes); live, fresh, odd and archive kept" % freed


def t_cancel_stops_the_copy():
    """Cancelling a direct download stops the bytes in flight, not just the task."""
    import dlseg as D

    root = os.path.join(B.WORK, "tests", "cancel")
    shutil.rmtree(root, ignore_errors=True)
    os.makedirs(root)
    size = 8 * 1024 * 1024
    blob = b"x" * (64 * 1024)

    class Resp:
        status = 206

        def __init__(self, want):
            self.left = want

        def read(self, n):
            n = min(n, self.left)
            if n <= 0:
                return b""
            self.left -= n
            return blob[:n]

        def close(self):
            pass

    def fetch(url, headers, method, timeout, limit=None):
        a, b = headers["Range"].split("=")[1].split("-")
        start = int(a)
        end = int(b) if b else size - 1
        return Resp(end - start + 1)

    # one stream: the copy loop must notice the flag between chunks
    class One:
        headers = {"Content-Length": str(size)}

        def __init__(self):
            self.left = size

        def read(self, n):
            n = min(n, self.left)
            if n <= 0:
                return b""
            self.left -= n
            return blob[:n]

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    out = os.path.join(root, "one.bin")
    real_open = B.open_url
    B.open_url = lambda url, timeout=60: One()
    state = {"got": 0, "total": 0}
    try:
        B._download_to("http://example.com/f.bin", out, state,
                       lambda: state["got"] > 512 * 1024)
    except D.Stopped:
        pass
    except Exception as e:  # noqa: BLE001
        raise AssertionError("the copy raised %s instead of stopping" % type(e).__name__)
    else:
        raise AssertionError("the copy ran to the end after a cancel")
    finally:
        B.open_url = real_open
    assert 0 < state["got"] < size, "copied %d of %d bytes" % (state["got"], size)

    # parts: same flag, reported as a failure rather than a finished file
    tgt = D.Target("http://example.com/f.bin", size, True)
    part_out = os.path.join(root, "parts.bin")
    pstate = {"got": 0, "total": 0}
    ok = D.download_parts(tgt.url, part_out, tgt, 2, pstate, fetch=fetch,
                          stop=lambda: pstate["got"] > 512 * 1024)
    assert not ok, "a cancelled part download reported success"
    assert pstate["got"] < size, "the parts copied the whole file after a cancel"

    # resume: the same flag, and it raises so the caller does not start over
    res_out = os.path.join(root, "resume.bin")
    with open(res_out, "wb") as fh:
        fh.write(b"x" * (size // 2))
    D.write_journal(res_out, tgt.url, tgt)
    rstate = {"got": size // 2, "total": size}
    try:
        D.download_resume(tgt.url, res_out, tgt, rstate, fetch=fetch,
                          stop=lambda: True)
    except D.Stopped:
        pass
    else:
        raise AssertionError("a cancelled resume did not raise")

    # and the helper that cleans up after it takes both the file and the note
    B._drop_partial(res_out)
    assert not os.path.exists(res_out), "the partial file survived the cancel"
    assert not os.path.exists(D.journal_path(res_out)), "the resume note survived"
    shutil.rmtree(root, ignore_errors=True)
    return "stream, parts and resume all stop; the partial and its note are gone"


def t_download_history():
    """Every attempt lands in his own history, without the link's secrets."""
    uid = 900001
    scratch = os.path.join(B.WORK, "tests", "hist")
    shutil.rmtree(scratch, ignore_errors=True)
    os.makedirs(scratch)
    real = B.WORK
    B.WORK = scratch
    try:
        link = {"url": "https://www.youtube.com/watch?v=abc&token=SECRET123",
                "title": "فيديو تجريبي", "site": "youtube"}
        B.dl_history_add(uid, link, "failed", note="timeout")
        B.dl_history_add(uid, dict(link, title="تاني"), "done", path="/x/y.mp4", size=1234)
        B.dl_history_add(uid, dict(link, title="تالت"), "cancelled")
        rows = B.dl_history_read(uid, 5)
        assert len(rows) == 3, "history kept %d rows" % len(rows)
        assert [r["state"] for r in rows] == ["failed", "done", "cancelled"], rows
        assert rows[1]["size"] == 1234 and rows[1]["file"] == "y.mp4", rows[1]
        with open(B._history_path(uid), encoding="utf-8") as fh:
            raw = fh.read()
        assert "SECRET123" not in raw and "token=" not in raw, \
            "the link's query string leaked into the history"
        assert "youtube.com/watch" in rows[0]["url"], "the plain link was lost: %r" % rows[0]["url"]
        _removed, _freed = B.sweep_old_jobs(keep_hours=1, now=time.time() + 90 * 86400)
        assert os.path.exists(B._history_path(uid)), "the age sweep ate his history"
        screen = B.fm_home_text(uid)
        assert "آخر التنزيلات" in screen, "the files screen does not show the history"
        listed = [r["name"] for r in B.fm_index(uid)]
        assert "history.jsonl" not in listed, \
            "the history file itself shows up in his files: %r" % listed
    finally:
        B.WORK = real
        shutil.rmtree(scratch, ignore_errors=True)
    return "3 attempts newest last, query stripped, survives the sweep, shows on the files screen"


def _crash_page_server():
    """A page whose only stream is named in JSON-LD, plus the file itself."""
    import http.server

    body = (b'<html><head><title>page</title>'
            b'<script type="application/ld+json">'
            b'{"@type":"VideoObject","name":"Clip","contentUrl":"/stream/clip.mp4"}'
            b'</script></head><body></body></html>')

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/v/test-123":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *a):
            pass

    return _local_server(H)


CRASH_TEXT = ("ERROR: [xhamster] test-123: An extractor error has occurred. "
              "(caused by KeyError('videoModel'))")


def _stub_lanes(port, page_works):
    """yt-dlp crashes on the page, exactly as it did on his link; the stream itself is fine."""
    saved = {"probe": B.ydl_probe, "gallery": B.gallery_resolve, "ok": B._media_ok,
             "nets": N.PRIVATE_NETS, "lanes": B.SITES.lanes_for}
    calls = {"gallery": 0}

    async def probe(target, *a, **k):
        if "/stream/" in target:
            return ({"title": "Clip", "duration": 5, "formats": []}, "ok", "")
        if page_works:
            return ({"title": "Clip", "duration": 5, "formats": []}, "ok", "")
        raise RuntimeError(CRASH_TEXT)

    async def gallery(url, timeout=0, **k):
        calls["gallery"] += 1
        return ([], 0.0)

    B.ydl_probe = probe
    B.gallery_resolve = gallery
    B._media_ok = lambda u, **k: True
    N.PRIVATE_NETS = _loopback_allowed()
    return saved, calls


def _restore_lanes(saved):
    B.ydl_probe = saved["probe"]
    B.gallery_resolve = saved["gallery"]
    B._media_ok = saved["ok"]
    N.PRIVATE_NETS = saved["nets"]
    B.SITES.lanes_for = saved["lanes"]



def t_a_blocked_page_is_read_through_the_reader():
    """When the site hands back a stub, the page is read through a reader instead."""
    MASTER = "https://cdn.example.test/v/abc/master.m3u8"
    saved = {k: getattr(B, k) for k in ("ydl_probe", "page_routes", "gallery_resolve",
                                        "_probe_generic", "_memo_read", "_memo_write")}
    saved["read"] = B.pageproxy.read
    seen = {"direct": 0, "reader": 0, "take": 0}

    async def probe(target, *a, **k):
        if target == MASTER:
            return ({"title": "Clip", "duration": 300, "url": target}, "ok", "")
        raise RuntimeError("nope")

    def page(url, deadline=None, headers=None, page=""):
        if page:                        # the html the reader handed us
            seen["take"] += 1
            return {"title": "Clip", "dur": 300, "routes": [("token", MASTER)],
                    "size": len(page), "head": ""}
        seen["direct"] += 1             # his host: a stub with no media in it
        return {"title": "xHamster", "dur": 0, "routes": [], "size": 33000,
                "head": "<html>shell"}

    def read(url, take, budget=9.0, report=None, keep=None):
        seen["reader"] += 1
        body = "<html>" + "x" * 40000 + ' "sources" window.initials '
        got = take(body)
        if report is not None:
            report.append({"proxy": "jina", "ok": True, "status": 200,
                           "bytes": len(body), "error": "", "initials": True,
                           "validated": True, "ms": 40,
                           "routes": len((got or {}).get("routes") or [])})
        return ("jina", got) if got else ("", None)

    async def gallery(u, timeout=0, **k):
        return ([], 0.0)

    async def generic(u):
        return None

    try:
        B.ydl_probe = probe
        B.page_routes = page
        B.gallery_resolve = gallery
        B._probe_generic = generic
        B._memo_read = lambda: {}
        B._memo_write = lambda *a, **k: None
        B.pageproxy.read = read
        link, how, tried, raw = asyncio.run(asyncio.wait_for(
            B.resolve_media("https://xhamster.com/videos/some-clip-abc123", "", None), 60))
        assert link, "a blocked page resolved to nothing even with a reader"
        assert how == "proxy:token", "resolved by %r" % how
        assert seen["direct"] >= 1, "the direct page was never tried first"
        assert seen["reader"] == 1, "the reader ran %d times" % seen["reader"]
        assert seen["take"] == 1, "the reader body was not parsed"
    finally:
        B.ydl_probe = saved["ydl_probe"]
        B.page_routes = saved["page_routes"]
        B.gallery_resolve = saved["gallery_resolve"]
        B._probe_generic = saved["_probe_generic"]
        B._memo_read = saved["_memo_read"]
        B._memo_write = saved["_memo_write"]
        B.pageproxy.read = saved["read"]


def t_a_reader_that_gives_no_page_is_not_trusted():
    """A reader that hands back a challenge or nothing leaves the honest failure."""
    saved = {k: getattr(B, k) for k in ("ydl_probe", "page_routes", "gallery_resolve",
                                        "_probe_generic", "_memo_read", "_memo_write")}
    saved["read"] = B.pageproxy.read
    seen = {"reader": 0}

    async def probe(target, *a, **k):
        raise RuntimeError("nope")

    def page(url, deadline=None, headers=None, page=""):
        return {"title": "xHamster", "dur": 0, "routes": [], "size": 33000, "head": "<html>"}

    def read(url, take, budget=9.0, report=None, keep=None):
        seen["reader"] += 1
        if report is not None:
            report.append({"proxy": "jina", "ok": False, "status": 0, "bytes": 0,
                           "error": "URLError: timed out", "initials": False,
                           "validated": False, "routes": 0, "ms": 20000})
        return ("", None)

    async def gallery(u, timeout=0, **k):
        return ([], 0.0)

    async def generic(u):
        return None

    try:
        B.ydl_probe = probe
        B.page_routes = page
        B.gallery_resolve = gallery
        B._probe_generic = generic
        B._memo_read = lambda: {}
        B._memo_write = lambda *a, **k: None
        B.pageproxy.read = read
        diag = {}
        link, how, tried, raw = asyncio.run(asyncio.wait_for(
            B.resolve_media("https://xhamster.com/videos/some-clip-abc123", "", None, diag), 60))
        assert link is None, "a reader that gave nothing still produced a link"
        assert how == "", "how was %r" % how
        assert seen["reader"] >= 1, "the reader was never tried"
        line = diag.get("reader:jina") or ""
        assert "مش موصل" in line, "the failure block says nothing about the reader: %r" % line
    finally:
        B.ydl_probe = saved["ydl_probe"]
        B.page_routes = saved["page_routes"]
        B.gallery_resolve = saved["gallery_resolve"]
        B._probe_generic = saved["_probe_generic"]
        B._memo_read = saved["_memo_read"]
        B._memo_write = saved["_memo_write"]
        B.pageproxy.read = saved["read"]


def t_reader_body_must_look_like_a_page():
    """A reader's own error page or a stub is never taken as the page."""
    import pageproxy as PP
    assert not PP.looks_real(""), "empty accepted"
    assert not PP.looks_real("<html>" + "x" * 40000), "a page with no media in it accepted"
    assert not PP.looks_real("<html>Just a moment..." + "x" * 40000), "a challenge accepted"
    assert PP.looks_real("<html>" + "x" * 40000 + "window.initials"), "a real page refused"
    assert PP.looks_real("<html>" + "x" * 40000 + '".m3u8"'), "a page with a stream refused"



def t_a_stream_link_says_how_long_it_lives():
    """A link that carries an expiry epoch says how long he has, in his own words."""
    import time as T
    soon = int(T.time()) + 3 * 3600 + 19 * 60
    url = "https://cdn.example.test/A==,%d/media=hls4/x.m3u8" % soon
    note = B._expiry_note(url)
    assert note, "a link with an expiry said nothing"
    assert "ساع" in note and "⏳" in note, note
    assert B._expiry_note("https://cdn.example.test/plain/x.m3u8") == "", \
        "a link with no epoch in it still got a note"
    dead = "https://cdn.example.test/A==,%d/x.m3u8" % (int(T.time()) - 3600)
    assert "خلص" in B._expiry_note(dead), B._expiry_note(dead)
    text = B._offer_text("Clip", "site", 300, 0, ask="اختار الجودة:", note=note)
    assert note in text, text
    assert text.index(note) < text.index("اختار الجودة:"), "the note came after the question"


def t_reader_never_gets_an_inside_address():
    """The reader gate looks at the shape only: a name is fine, an inside address is not."""
    ok = ("https://xhamster.com/videos/x-abc", "http://example.com/a",
          "https://no-such-host.invalid/x")
    for u in ok:
        assert B._reader_safe(u), "a public link was refused: " + u
    bad = ("http://127.0.0.1:8000/x", "http://10.1.2.3/x", "http://192.168.1.1/x",
           "http://169.254.169.254/latest/meta-data/", "http://metadata.google.internal/x",
           "ftp://example.com/x", "http://localhost.local/x", "")
    for u in bad:
        assert not B._reader_safe(u), "an inside address was allowed: " + u


def t_reader_attempt_is_one_readable_line():
    """What a reader attempt did, in one line he can forward."""
    dead = B._reader_line({"proxy": "jina", "ok": False, "error": "URLError: timed out"})
    assert "مش موصل" in dead and "timed out" in dead, dead
    stub = B._reader_line({"proxy": "jina", "ok": True, "status": 200, "bytes": 34000,
                           "validated": False})
    assert "مش صفحة" in stub and "٣٣" in stub, stub
    page = B._reader_line({"proxy": "jina", "ok": True, "status": 200, "bytes": 578394,
                           "validated": True, "routes": 0})
    assert "مفيش مسارات" in page and "٥٦٤" in page, page
    win = B._reader_line({"proxy": "jina", "ok": True, "status": 200, "bytes": 578394,
                          "validated": True, "routes": 4})
    assert "٤ مسار" in win, win


def t_the_deploy_probe_answers_the_reader_question():
    """The startup probe writes one line, and every failure block carries it."""
    saved = {k: getattr(B, k) for k in ("ydl_probe", "_probe_url", "page_routes",
                                        "gallery_resolve", "_probe_generic",
                                        "_memo_read", "_memo_write")}
    saved["read"] = B.pageproxy.read
    saved["line"] = dict(B._READER_PROBE)
    MASTER = "https://cdn.example.test/v/abc/master.m3u8"
    body = "<html>" + "x" * 40000 + "window.initials"

    def read(url, take, budget=9.0, report=None):
        got = take(body)
        if report is not None:
            report.append({"proxy": "jina", "ok": True, "status": 200, "bytes": len(body),
                           "error": "", "initials": True, "validated": True, "ms": 300,
                           "routes": len((got or {}).get("routes") or [])})
        return ("jina", got) if got else ("", None)

    def page(url, deadline=None, headers=None, page=""):
        if page:
            return {"title": "Clip", "dur": 300, "routes": [("token", MASTER)],
                    "size": len(page), "head": ""}
        return {"title": "xHamster", "dur": 0, "routes": [], "size": 33000, "head": "<html>"}

    async def probe(target, *a, **k):
        if target == MASTER:
            return ({"title": "Clip", "duration": 300, "url": target}, "ok", "")
        raise RuntimeError("nope")

    async def gallery(u, timeout=0, **k):
        return ([], 0.0)

    async def generic(u):
        return None

    try:
        B._probe_url = lambda: "https://xhamster.com/videos/some-clip-abc123"
        B.pageproxy.read = read
        B.page_routes = page
        B.ydl_probe = probe
        B.gallery_resolve = gallery
        B._probe_generic = generic
        B._memo_read = lambda: {}
        B._memo_write = lambda *a, **k: None
        line = asyncio.run(asyncio.wait_for(B.reader_selfcheck(), 60))
        assert "reachable=yes" in line and "status=200" in line, line
        assert "initials=yes" in line and "validated=yes" in line, line
        assert "routes=1" in line and "master=ok" in line, line
        assert B._READER_PROBE["line"] == line, "the probe line was not kept"
        diag = {}
        asyncio.run(asyncio.wait_for(
            B.resolve_media("https://xhamster.com/videos/some-clip-abc123", "", None, diag), 60))
        assert "reader:probe" in diag, "the failure block does not carry the probe line: %r" % diag
    finally:
        for k, v in saved.items():
            if k == "read":
                B.pageproxy.read = v
            elif k == "line":
                B._READER_PROBE.clear()
                B._READER_PROBE.update(v)
            else:
                setattr(B, k, v)


def t_the_reader_asks_for_a_fresh_render_after_an_empty_body():
    """A cached body without the player config is followed by a fresh render."""
    import pageproxy as PP
    saved = (PP._fetch, PP.PROXIES)
    bodies = {"jina": "<html>" + "x" * 40000 + "xhcdn",
              "jina-fresh": "<html>" + "x" * 40000 + ' "sources" window.initials '}

    def fake(tpl, hdr, url, timeout):
        name = "jina-fresh" if hdr.get("x-no-cache") else "jina"
        body = bodies[name]
        return {"ok": True, "status": 200, "bytes": len(body), "error": "",
                "body": body, "initials": "window.initials" in body,
                "sources": body.count('"sources"'), "script": 1, "ms": 50}

    def take(body):
        return ({"routes": [("token", "https://cdn.example.test/m.m3u8")]}
                if '"sources"' in body else None)

    report = []
    try:
        PP._fetch = fake
        name, got = PP.read("https://xhamster.com/videos/x-abc", take, 9.0, report)
        assert name == "jina-fresh", name
        assert got and got["routes"], got
        assert len(report) == 2, report
        assert report[0]["proxy"] == "jina" and report[0]["routes"] == 0, report[0]
        assert report[1]["winner"] is True, report[1]
    finally:
        PP._fetch, PP.PROXIES = saved


def t_the_reader_tries_the_phone_page_last():
    """Desktop, then a fresh render, then the phone version: each labelled."""
    import pageproxy as PP
    saved = (PP._fetch, PP.PROXIES)
    real = "<html>" + "x" * 40000 + ' "sources" window.initials '

    def fake(tpl, hdr, page, timeout):
        mobile = "//m." in page
        body = real if mobile else "<html>" + "x" * 40000 + "xhcdn"
        return {"ok": True, "status": 200, "bytes": len(body), "error": "",
                "body": body, "initials": "window.initials" in body,
                "sources": body.count('"sources"'), "script": 1, "ms": 40,
                "head": " ".join(body[:400].split())[:200]}

    def take(body):
        return ({"routes": [("token", "https://cdn.example.test/m.m3u8")]}
                if '"sources"' in body else None)

    report = []
    try:
        PP._fetch = fake
        name, got = PP.read("https://xhamster.com/videos/x-abc", take, 12.0, report)
        assert name == "jina-mobile", name
        assert got and got["routes"], got
        assert [r["proxy"] for r in report] == ["jina", "jina-fresh", "jina-mobile"], report
        assert all(r.get("head") for r in report), "a body head was not kept for the log"
    finally:
        PP._fetch, PP.PROXIES = saved


def t_an_escaped_page_still_gives_its_routes():
    """A proxy can escape the page's JSON; the token is still in there."""
    import json as J
    TOKEN = ("SsYWoZGKkSYYxmkLE8z4F_shkaSvNGiJNfcf9XEuOhi3-l7NXflD7JnyzzvDAWcETeAXUqzzsiXqw2aoswvQKVxCl"
             "-NLWmL80uZ-laf2La8N2FKnQ387_VU1NWFx6Dg3fa7MOyIgpcUmTEHTNZ-mgTKKC3B1fejo2rQqQD8psa76SYO"
             "-GV3aqpFwaYQwm3ZN3BlSY1yMfhGXOm4cgtCH7fWgxr8_0reSVj-CEtYYWj8fyL5-URyjlRo2aSiYICeM")
    data = {"xplayerSettings": {"sources": {"hls": [{"url": TOKEN, "label": "720p"}]}}}
    js = J.dumps(data)
    bs = chr(92)
    plain = "<html><script>window.initials = %s;</script></html>" % js
    variants = {
        "plain": plain,
        "entity": plain.replace("&", "&amp;").replace(chr(34), "&quot;"),
        "backslash": plain.replace(chr(34), bs + chr(34)),
        "unicode": plain.replace(chr(34), bs + "u0022"),
    }
    url = "https://xhamster.com/videos/x-abc"
    for name, body in variants.items():
        got = B.page_routes(url, time.time() + 3, None, body)
        routes = [m for r, m in got["routes"] if r == "token"]
        assert routes, "no token route out of the %s page" % name
        assert routes[0].startswith("https://video-nss-h.xhcdn.com/"), routes[0]
    bare = B.page_routes(url, time.time() + 3, None, plain.replace(TOKEN, ""))
    assert not bare["routes"], "a page with no token still gave routes: %r" % (bare["routes"],)


def t_the_probe_says_so_when_there_is_no_link():
    """With no link on file the probe says it skipped, instead of testing a made-up page."""
    saved = dict(B._READER_PROBE)
    old = B._probe_url
    try:
        B._probe_url = lambda: ""
        line = asyncio.run(asyncio.wait_for(B.reader_selfcheck(), 30))
        assert "skipped" in line and "no-link-in-history" in line, line
        assert B._READER_PROBE["line"] == line, "the skipped line was not kept"
    finally:
        B._probe_url = old
        B._READER_PROBE.clear()
        B._READER_PROBE.update(saved)

def t_extractor_crash_falls_through():
    """A yt-dlp extractor crash is not the end: the page lane still gets the file."""
    srv, port = _crash_page_server()
    saved, _calls = _stub_lanes(port, page_works=False)
    try:
        url = "http://127.0.0.1:%d/v/test-123" % port
        info, how, tried, raw = asyncio.run(
            asyncio.wait_for(B.resolve_media(url, "xhamster", None), 60))
        assert info, "the cascade gave up on a yt-dlp crash: tried=%s" % (tried,)
        assert str(info.get("url") or "").endswith("/stream/clip.mp4"), info
        assert how != "ytdlp", "it did not come through the page lane: %r" % (how,)
        assert any(n == "yt-dlp" for n, _ in tried), tried
    finally:
        _restore_lanes(saved)
        srv.shutdown()
    return "yt-dlp crashed, the page lane still resolved the file"


def t_crashed_ytdlp_opens_the_held_lanes():
    """A site file that says yt-dlp only is not a wall: a crash opens the page lane."""
    srv, port = _crash_page_server()
    saved, calls = _stub_lanes(port, page_works=False)
    url = "http://127.0.0.1:%d/v/test-123" % port
    try:
        B.SITES.lanes_for = lambda u: ["ytdlp"]
        info, how, _tried, _raw = asyncio.run(
            asyncio.wait_for(B.resolve_media(url, "xhamster", None), 60))
        assert info, "a yt-dlp-only site file left him with nothing when the tool crashed"
        assert how != "ytdlp", how

        calls["gallery"] = 0
        B.ydl_probe = saved["probe"]
        async def fine(target, *a, **k):
            return ({"title": "Clip", "duration": 5, "formats": []}, "ok", "")
        B.ydl_probe = fine
        info2, how2, _t2, _r2 = asyncio.run(
            asyncio.wait_for(B.resolve_media(url + "?again=1", "xhamster", None), 60))
        assert info2 and how2 == "ytdlp", (info2, how2)
        assert calls["gallery"] == 0, "the held lanes ran even though yt-dlp worked"
    finally:
        _restore_lanes(saved)
        srv.shutdown()
    return "crash opened the held page lane; a working yt-dlp keeps it closed"


def t_extractor_crash_is_named():
    """The text he forwards from a yt-dlp crash gets its own code, not F-99."""
    code, sentence = F.explain(CRASH_TEXT)
    assert code == "F-14", "a yt-dlp extractor crash still reports %s" % code
    assert "تحديث" in sentence, "the sentence does not say the tool needs updating: %r" % sentence
    for raw in ("An extractor error has occurred.", "KeyError: 'videoModel'",
                "Traceback (most recent call last):"):
        assert F.classify(raw) == "F-14", "unmapped: %r -> %s" % (raw, F.classify(raw))
    assert F.classify("") == "F-99", "an empty error lost the generic code"
    assert F.classify("something nobody has seen") == "F-99", "F-99 must stay for the unmapped"
    assert F.classify("Private video") == "F-01", "a known reason was shadowed"
    return "extractor crash -> F-14 with the update sentence, F-99 kept for the rest"



def t_playlist_named_mp4_beats_the_thumbnail():
    """A site that serves its HLS master under an .mp4 name: the video, not the preview."""
    import http.server

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            port = self.server.server_address[1]
            if self.path == "/v/clip":
                body = ('<html><head><title>clip</title>'
                        '<meta property="og:title" content="Clip"></head><body>'
                        '<script>window.initials={"sources":{'
                        '"auto":"https:\\/\\/127.0.0.1:%d\\/hls\\/multi=1080p\\/_TPL_.av1.mp4",'
                        '"thumb":"https:\\/\\/127.0.0.1:%d\\/t\\/526x298.94.t.mp4"}};</script>'
                        '</body></html>' % (port, port)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/hls/"):
                body = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\n480p.m3u8\n"
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/t/"):
                body = b"\0" * 200000
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *a):
            pass

    srv, port = _local_server(H)
    saved = {"nets": N.PRIVATE_NETS, "probe": B.ydl_probe, "gallery": B.gallery_resolve}
    try:
        N.PRIVATE_NETS = _loopback_allowed()
        url = "http://127.0.0.1:%d/v/clip" % port
        master = "https://127.0.0.1:%d/hls/multi=1080p/_TPL_.av1.mp4" % port
        assert P._media_ok(master), \
            "a 60-byte playlist served as .mp4 was refused for being small"

        got = P.page_routes(url, deadline=time.time() + 20)
        routes = [m for _r, m in got["routes"]]
        assert routes, "the page lane found nothing on a page that names its stream"
        assert routes[0] == master, "the wrong route won: %s" % (routes,)

        async def probe(target, *a, **k):
            if "/hls/" in target:
                return ({"title": "Clip", "duration": 492, "formats": []}, "ok", "")
            raise RuntimeError("An extractor error has occurred. (caused by KeyError('videoModel'))")

        async def gallery(u, timeout=0, **k):
            return ([], 0.0)

        B.ydl_probe = probe
        B.gallery_resolve = gallery
        info, how, _tried, _raw = asyncio.run(
            asyncio.wait_for(B.resolve_media(url, "xhamster", None), 40))
        assert info, "the cascade produced nothing on a page that names its stream"
        assert info.get("url") == master, info.get("url")
        assert how != "ytdlp", how
    finally:
        N.PRIVATE_NETS = saved["nets"]
        B.ydl_probe = saved["probe"]
        B.gallery_resolve = saved["gallery"]
        srv.shutdown()
    return "HLS master named .mp4 chosen over the thumbnail, through the page lane"


def t_xhamster_prefers_the_page_lane():
    """The site file exists, and it does not lean on the extractor that is broken upstream."""
    row = B.SITES.find("https://xhamster.com/videos/anything-xh1")
    assert row, "xhamster has no site file"
    lanes = row.get("lanes") or []
    assert "page" in lanes, "the page lane is not listed for xhamster: %s" % lanes
    assert lanes[0] == "page", "the broken extractor is tried first: %s" % lanes
    return "xhamster: page lane first, extractor not relied on"



def t_failure_block_names_every_lane():
    """The block he forwards says which lanes ran, what each one saw, and what the
    site's own api paths answered — and it carries the body's paste link when the
    page arrived with a player config and no sources in it."""
    saved = {"probe": B.ydl_probe, "page": B.page_routes, "gallery": B.gallery_resolve,
             "generic": B._probe_generic, "get": B._get_text, "read": B.pageproxy.read,
             "api": B.apiprobe.run, "paste": B.paste.upload, "deep": dict(B.DEEP_DIAG)}

    async def probe(target, *a, **k):
        raise RuntimeError("ERROR: [xhamster] 1: An extractor error has occurred. "
                           "(caused by KeyError('videoModel'))")

    def page(url, deadline=None, headers=None):
        return {"title": "Clip", "dur": 0, "routes": [], "size": 245120,
                "head": "<html><head><title>Clip</title></head><body>loading</body></html>",
                "initials": True, "sources": 0, "script": 20,
                "page": "<html>window.initials = {};</html>"}

    async def gallery(u, timeout=0, **k):
        return ([], 0.0)

    async def generic(u):
        return None

    def reader(url, take, budget=9.0, report=None, keep=None):
        return "", None

    def api(url, timeout=2.5, budget=3.0):
        return [("/api/v1/videos/{id}",
                 {"path": "/api/v1/videos/xh1", "tpl": "/api/v1/videos/{id}",
                  "status": 404, "bytes": 0, "kind": "", "hint": False,
                  "error": "", "ms": 4})]

    B.ydl_probe = probe
    B.page_routes = page
    B.gallery_resolve = gallery
    B._probe_generic = generic
    B._get_text = lambda *a, **k: ""
    B.pageproxy.read = reader
    B.apiprobe.run = api
    B.paste.upload = lambda body, timeout=8.0: "https://dpaste.org/test1"
    B.DEEP_DIAG["on"] = True
    try:
        diag = {}
        out = asyncio.run(asyncio.wait_for(
            B.resolve_media("https://xhamster.com/videos/x-xh1", "xhamster", None, diag), 60))
        assert out[0] is None, "the cascade claimed a link with every lane broken"
        for lane in ("yt-dlp", "الصفحة", "gallery-dl", "مباشر",
                     "api:/api/v1/videos/xh1", "نسخة الصفحة"):
            assert lane in diag, "%s left no trace in the report: %s" % (lane, diag)
        assert "كيلو" in diag["الصفحة"], diag["الصفحة"]
        assert "initials=أيوه" in diag["مباشر"], diag["مباشر"]

        code = F.classify(diag["yt-dlp"])
        block = F.detail_block(code, diag["yt-dlp"], "xhamster.com", "5aebcd4",
                               "yt-dlp 2026.12.6", lanes=diag)
        assert "المسارات:" in block, block
        for lane in ("yt-dlp", "الصفحة", "gallery-dl", "مباشر",
                     "api:/api/v1/videos/xh1", "نسخة الصفحة"):
            assert "• %s:" % lane in block, "the block does not name %s:\n%s" % (lane, block)
        assert "https://dpaste.org/test1" in block, block
        assert "token=" not in block and "cookie" not in block.lower(), block
        assert code == "F-14", code
    finally:
        B.ydl_probe = saved["probe"]
        B.page_routes = saved["page"]
        B.gallery_resolve = saved["gallery"]
        B._probe_generic = saved["generic"]
        B._get_text = saved["get"]
        B.pageproxy.read = saved["read"]
        B.apiprobe.run = saved["api"]
        B.paste.upload = saved["paste"]
        B.DEEP_DIAG.clear()
        B.DEEP_DIAG.update(saved["deep"])
        B._get_text = saved["get"]
    return "every lane reports one line into the forwarded block"



def t_compressed_page_is_still_read():
    """A server that compresses anyway must not hand us a page with nothing in it."""
    import gzip as _gzip
    import http.server

    seen = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen["ae"] = self.headers.get("Accept-Encoding") or ""
            page = ('<html><head><title>Clip</title>'
                    '<script type="application/ld+json">'
                    '{"@type":"VideoObject","contentUrl":"https://cdn.example.test/clip.mp4"}'
                    "</script></head><body></body></html>").encode()
            if self.path == "/gz":
                body = _gzip.compress(page)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)

        def log_message(self, *a):
            pass

    srv, port = _local_server(H)
    saved = N.PRIVATE_NETS
    try:
        N.PRIVATE_NETS = _loopback_allowed()
        url = "http://127.0.0.1:%d/gz" % port
        text = P._get_text(url)
        assert "<title>Clip</title>" in text, "a gzip body came back as unreadable bytes"
        got = P.page_routes(url, deadline=time.time() + 20)
        assert any(m.endswith("/clip.mp4") for _r, m in got["routes"]), got["routes"]
        assert "identity" in seen["ae"].lower(), \
            "we no longer ask for a plain body: %r" % seen["ae"]
    finally:
        N.PRIVATE_NETS = saved
        srv.shutdown()
    return "gzip page decoded, plain body requested"



class _FakeMsg:
    async def reply_photo(self, *a, **k):
        return None

    async def reply_media_group(self, *a, **k):
        return None

    async def reply_text(self, *a, **k):
        return None


class _FakeUpd:
    def __init__(self, uid=770001):
        self.effective_user = type("U", (), {"id": uid})()
        self.callback_query = type("C", (), {"message": _FakeMsg()})()
        self.effective_message = _FakeMsg()


class _FakeStatus:
    def __init__(self):
        self.lines = []

    async def edit_text(self, text, **k):
        self.lines.append(str(text))


def t_gallery_takes_a_slot_and_stops_at_the_cap():
    """A gallery is a download: it waits for a slot, and the size cap stops it mid-way."""
    saved = {"lock": B.JOB_LOCK, "dd": B.download_direct, "cap": B.GALLERY_TOTAL_BYTES}
    calls, labels = [], []

    async def dd(url, path, status, stop=None, label="بنزّل"):
        calls.append(url)
        labels.append(label)
        with open(path, "wb") as fh:
            fh.write(b"\0" * (40 * 1024 * 1024))

    async def go():
        B.JOB_LOCK = asyncio.Semaphore(1)
        await B.JOB_LOCK.acquire()
        link = {"gallery": ["https://c.example.test/%d.jpg" % i for i in range(5)],
                "title": "set"}
        task = asyncio.create_task(B.send_gallery(_FakeUpd(), None, link, _FakeStatus()))
        await asyncio.sleep(0.4)
        assert not calls, "the gallery downloaded while the only slot was taken"
        B.JOB_LOCK.release()
        await asyncio.wait_for(task, 30)

    B.download_direct = dd
    B.GALLERY_TOTAL_BYTES = 60 * 1024 * 1024
    try:
        asyncio.run(go())
        assert len(calls) == 2, "the size cap did not stop the gallery: %d files" % len(calls)
        assert all("من" in lb for lb in labels), \
            "a gallery item did not say which one it is: %r" % labels
    finally:
        B.JOB_LOCK = saved["lock"]
        B.download_direct = saved["dd"]
        B.GALLERY_TOTAL_BYTES = saved["cap"]
    return "waited for the slot, then stopped at the size cap after 2 files"


def t_job_refuses_when_the_disk_is_full():
    """A job does not start on a full disk: he gets the reason and a next step."""
    saved = {"storage": B.storage_info, "grab": B._grab, "hist": B.dl_history_add}
    grabbed = []

    async def grab(*a, **k):
        grabbed.append(1)
        return None, "should not run"

    B.storage_info = lambda: {"free": 10 * 1024 * 1024, "total": 10 ** 9, "path": "/x"}
    B._grab = grab
    B.dl_history_add = lambda *a, **k: None
    status = _FakeStatus()
    job = {"id": "aaaaaa", "uid": 770001, "want": "v", "cancelled": False,
           "link": {"url": "https://cdn.example.test/a.mp4",
                    "direct": "https://cdn.example.test/a.mp4", "site": "x"}}
    try:
        asyncio.run(asyncio.wait_for(
            B._download_and_send(_FakeUpd(), None, job, status, "/tmp/nowhere", 1), 20))
        assert not grabbed, "the job downloaded on a full disk"
        assert status.lines, "he was told nothing"
        assert "ملفاتي" in status.lines[-1], "no next step in the message: %r" % status.lines[-1]
    finally:
        B.storage_info = saved["storage"]
        B._grab = saved["grab"]
        B.dl_history_add = saved["hist"]
    return "refused before starting, with a next step"


def t_plain_fallback_when_the_tool_fails():
    """yt-dlp failing on a plain file URL does not lose the file: we fetch it ourselves."""
    saved = {"run": B.run_ydl_smart, "dd": B.download_direct}
    out = os.path.join(B.WORK, "tests", "fallback")
    shutil.rmtree(out, ignore_errors=True)
    os.makedirs(out)

    async def run_ydl(args, timeout, on_line=None, url="", should_stop=None):
        return (1, "ERROR: [generic] boom", False)

    real = os.path.join(out, "real.mp4")
    asyncio.run(B.ff("-f", "lavfi", "-i", "testsrc=size=1280x720:rate=25:duration=10",
                     "-pix_fmt", "yuv420p", real))
    assert os.path.getsize(real) > 60000, "the fixture clip is too small to test with"

    async def dd(url, path, status, stop=None):
        shutil.copyfile(real, path)

    B.run_ydl_smart = run_ydl
    B.download_direct = dd
    try:
        path, err = asyncio.run(asyncio.wait_for(
            B._grab({"url": "https://cdn.example.test/clip.mp4", "site": "x"},
                    "v", out, 42, _FakeStatus()), 30))
        assert path and os.path.exists(path), "the plain fetch never ran: %r" % (err,)
        assert err is None, err
        path2, err2 = asyncio.run(asyncio.wait_for(
            B._grab({"url": "https://cdn.example.test/live.m3u8", "site": "x"},
                    "v", out, 43, _FakeStatus()), 30))
        assert path2 is None and err2, "a playlist must still go through the tool"
    finally:
        B.run_ydl_smart = saved["run"]
        B.download_direct = saved["dd"]
        shutil.rmtree(out, ignore_errors=True)
    return "plain file recovered by our own fetch, playlists still left to yt-dlp"



def t_site_can_ask_for_a_desktop_page():
    """A site file may ask for a desktop agent, and the page lane sends it."""
    ua = B.SITES.ua_for("https://xhamster.com/videos/x-xh1")
    assert ua.startswith("Mozilla/5.0 (Windows NT"), "xhamster has no desktop agent: %r" % ua
    assert B.SITES.ua_for("https://vimeo.com/76979871") == "", "a site without the flag got one"
    import http.server

    seen = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen["ua"] = self.headers.get("User-Agent") or ""
            body = b"<html><head><title>t</title></head><body></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv, port = _local_server(H)
    saved = N.PRIVATE_NETS
    try:
        N.PRIVATE_NETS = _loopback_allowed()
        P.page_routes("http://127.0.0.1:%d/v" % port, None, {"User-Agent": ua})
        assert seen["ua"] == ua, "the lane did not send the agent it was given: %r" % seen["ua"]
    finally:
        N.PRIVATE_NETS = saved
        srv.shutdown()
    return "xhamster asks for a desktop agent and the lane sends it"


def t_page_shell_is_logged():
    """A page with nothing in it leaves its first characters in the log, not in his message."""
    import http.server

    shell = ('<html><head><title>xHamster</title></head><body>'
             '<div id="app-root" data-state="loading"></div>'
             '<script src="/static/app.js"></script></body></html>')

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = shell.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv, port = _local_server(H)
    saved = {"nets": N.PRIVATE_NETS, "ops": B.ops_log, "probe": B.ydl_probe,
             "gallery": B.gallery_resolve, "generic": B._probe_generic}
    recs = []

    async def probe(target, *a, **k):
        raise RuntimeError("no extractor")

    async def gallery(u, timeout=0, **k):
        return ([], 0.0)

    async def generic(u):
        return None

    try:
        N.PRIVATE_NETS = _loopback_allowed()
        B.ops_log = lambda kind, ok=True, secs=0.0, note="": recs.append((kind, note))
        B.ydl_probe = probe
        B.gallery_resolve = gallery
        B._probe_generic = generic
        url = "http://127.0.0.1:%d/v/xh1" % port
        diag = {}
        out = asyncio.run(asyncio.wait_for(B.resolve_media(url, "xhamster", None, diag), 40))
        assert out[0] is None, "a shell resolved to something"
        kinds = [k for k, _n in recs]
        assert "page:shell" in kinds, "the shell never reached the log: %s" % kinds
        note = [n for k, n in recs if k == "page:shell"][0]
        assert "xHamster" in note or "app-root" in note, "the log line says nothing about it: %r" % note
        assert "app-root" not in (diag.get("الصفحة") or ""), "page content leaked into his message"
    finally:
        N.PRIVATE_NETS = saved["nets"]
        B.ops_log = saved["ops"]
        B.ydl_probe = saved["probe"]
        B.gallery_resolve = saved["gallery"]
        B._probe_generic = saved["generic"]
        srv.shutdown()
    return "shell logged with its first characters, nothing of it in his message"



def t_page_shell_tries_other_domains_and_the_phone_page():
    """A shell is not the end: the site's other domains and its phone page get a turn."""
    alts = B.SITES.alt_urls("https://xhamster.com/videos/x-xhWOtYe")
    assert alts == ["https://xhvid.com/videos/x-xhWOtYe",
                    "https://xhamster.desi/videos/x-xhWOtYe",
                    "https://xhamster2.com/videos/x-xhWOtYe"], alts
    assert B.SITES.alt_urls("https://vimeo.com/76979871") == [], "vimeo grew alternate domains"
    mob = B.SITES.fallback_ua("https://xhamster.com/videos/x-xhWOtYe")
    assert mob.startswith("Mozilla/5.0 (iPhone"), "xhamster has no phone agent: %r" % mob
    assert B.SITES.fallback_ua("https://vimeo.com/76979871") == "", "a site without it got one"

    calls = []
    recs = []
    saved = {"probe": B.ydl_probe, "page": B.page_routes, "gallery": B.gallery_resolve,
             "generic": B._probe_generic, "ops": B.ops_log}

    def page(u, deadline=None, headers=None):
        ua = (headers or {}).get("User-Agent") or ""
        calls.append((u, ua))
        if ua.startswith("Mozilla/5.0 (iPhone"):
            return {"title": "Clip", "dur": 492, "size": 255926, "head": "",
                    "routes": [("hls", "https://cdn.example.invalid/x.m3u8")]}
        return {"title": "xHamster", "dur": 0, "size": 34792, "head": "<html>shell",
                "routes": []}

    async def probe(target, *a, **k):
        if "cdn.example.invalid" in target:
            return ({"title": "Clip", "duration": 492, "url": target}, "ok", "")
        raise RuntimeError("ERROR: [xhamster] x: An extractor error has occurred.")

    async def gallery(u, timeout=0, **k):
        return ([], 0.0)

    async def generic(u):
        return None

    B.ydl_probe = probe
    B.page_routes = page
    B.gallery_resolve = gallery
    B._probe_generic = generic
    B.ops_log = lambda kind, ok=True, secs=0.0, note="": recs.append((kind, note))
    try:
        diag = {}
        info, how, tried, raw = asyncio.run(asyncio.wait_for(
            B.resolve_media("https://xhamster.com/videos/zzz-xh" + os.urandom(3).hex(), "xhamster", None, diag), 40))
        assert info, "the lane gave up on a shell"
        assert how == "hls", "resolved by %r, not the page" % how
        hosts = [u.split("/")[2] for u, _ua in calls]
        assert hosts[0] == "xhamster.com" and hosts[1] == "xhvid.com", "order was %s" % hosts
        assert calls[-1][1].startswith("Mozilla/5.0 (iPhone"), "the phone agent never got a turn"
        assert "page:shell" in [k for k, _n in recs], "the shell was not logged"
    finally:
        B.ydl_probe = saved["probe"]
        B.page_routes = saved["page"]
        B.gallery_resolve = saved["gallery"]
        B._probe_generic = saved["generic"]
        B.ops_log = saved["ops"]
    return "shell -> other domains -> phone page, resolved by the page lane"



def t_page_shell_names_every_domain_it_tried():
    """Every retry after a shell leaves a line in the log, even when all of them fail."""
    import logging as _lg
    lines = []

    class _Grab(_lg.Handler):
        def emit(self, rec):
            try:
                lines.append(rec.getMessage())
            except Exception:  # noqa: BLE001
                pass

    saved = {"probe": B.ydl_probe, "page": B.page_routes, "gallery": B.gallery_resolve,
             "generic": B._probe_generic, "ops": B.ops_log}

    def page(u, deadline=None, headers=None):
        return {"title": "xHamster", "dur": 0, "size": 34790, "head": "<html>shell",
                "routes": []}

    async def probe(target, *a, **k):
        raise RuntimeError("ERROR: [xhamster] x: An extractor error has occurred.")

    async def gallery(u, timeout=0, **k):
        return ([], 0.0)

    async def generic(u):
        return None

    h = _Grab()
    B.ydl_probe = probe
    B.page_routes = page
    B.gallery_resolve = gallery
    B._probe_generic = generic
    B.ops_log = lambda *a, **k: None
    B.log.addHandler(h)
    try:
        diag = {}
        out = asyncio.run(asyncio.wait_for(
            B.resolve_media("https://xhamster.com/videos/zzz-xh" + os.urandom(3).hex(),
                            "xhamster", None, diag), 40))
        assert out[0] is None, "a shell resolved to something"
    finally:
        B.log.removeHandler(h)
        B.ydl_probe = saved["probe"]
        B.page_routes = saved["page"]
        B.gallery_resolve = saved["gallery"]
        B._probe_generic = saved["generic"]
        B.ops_log = saved["ops"]
    alt_lines = [ln for ln in lines if ln.startswith("page alt ")]
    assert len(alt_lines) >= 2, "the other domains left no trace: %s" % lines
    assert any("xhvid.com" in ln for ln in alt_lines), "xhvid.com was not tried: %s" % alt_lines
    assert any(ln.startswith("page phone agent xhamster.com") for ln in lines), \
        "the phone agent was not tried: %s" % lines
    return "every domain and the phone agent leave a log line"



def t_token_page_gives_a_stream_url():
    """A page that ships its stream as a token still yields a url we can use."""
    import xhdecipher as X
    token = "nWnIH4KKWJsW2ZDoaa8zBIkNPEgNvWSPbpsxuN1MbJtxVLGtvLQYWJN_lVmma1cyxwPMPlbWBsPUHEeRemGvjIWcZd8YYhqaLPEWoIcDqP6cmlAr0lMqPODUTY3qcaoyDEDhSPFA6jWyKTFjP1wkx_UQSL4ZmuM-MS_SNnd-5X5EhYagUmXNoax7zEM4t9X-BjME30pgATRIj9js984cG3Nx0W_5hZwkwRKAL_eGGfSPfLNXx7n2JIRPFkdzTtRh"
    url = X.decode_token(token)
    assert url.startswith("https://video-nss-h.xhcdn.com/"), url[:80]
    assert "media=hls4" in url, url[:80]
    assert X.decode_token("https://example.com/a.mp4") == "", "a plain url was read as a token"
    assert X.decode_token("") == "", "an empty value decoded to something"
    assert X.decode_token("nope") == "", "a short value decoded to something"
    page = '<script>{"sources":{"hls":{"av1":{"url":"' + token + '"}}}}</script>'
    got = X.urls_in(page, limit=3)
    assert got and got[0].startswith("https://"), got
    return "one token decodes to its stream url"


def t_page_lane_reads_token_urls():
    """The page lane asks the decipher when a page carries tokens."""
    import pagelane, xhdecipher
    saved = {"get": pagelane._get_text, "urls": xhdecipher.urls_in,
             "ok": pagelane._media_ok, "find": pagelane._find_media}
    hits = []

    def fake_urls(page, limit=4):
        hits.append(limit)
        return ["https://cdn.example.invalid/stream.m3u8"]

    pagelane._get_text = lambda *a, **k: (
        '<html><head><title>t</title></head><body>xhcdn "sources"</body></html>')
    xhdecipher.urls_in = fake_urls
    pagelane._media_ok = lambda *a, **k: True
    pagelane._find_media = lambda *a, **k: ""
    try:
        got = pagelane.page_routes("https://xhamster.com/videos/x-xh1", time.time() + 5)
        assert any(r[0] == "token" for r in got["routes"]), got["routes"]
        assert hits, "the decipher was never asked"
    finally:
        pagelane._get_text = saved["get"]
        xhdecipher.urls_in = saved["urls"]
        pagelane._media_ok = saved["ok"]
        pagelane._find_media = saved["find"]
    return "a token route is read before the generic sweep"


def t_matrix_shape_and_ranking():
    """The matrix has 38 methods, and a thumbnail never outranks a real stream."""
    import probe_matrix as P
    p = P.Prober("https://site.example/v/x", fetch=lambda *a: {"html": ""},
                 ydl=lambda *a: [], download=lambda *a: (False, "no"),
                 log=lambda line: None)
    c = p.counts()
    assert c["techniques"] == 23, c
    assert c["methods"] == (c["techniques"] + c["domains"] + c["agents"]
                            + c["cookie_states"] + c["referers"]), c
    assert c["shapes"] == 10 and c["ydl_profiles"] == 8 and c["download_paths"] == 3
    ranked = P.rank_media([
        "https://cdn.example/a/526x298.94.3.3.t.av1.mp4",
        "https://cdn.example/b/720/_TPL_.av1.mp4",
        "https://cdn.example/c/master.m3u8",
    ])
    assert ranked[0].endswith("master.m3u8"), ranked
    assert ranked[-1].startswith("https://cdn.example/a/"), ranked
    return "38 methods, best stream first"


def t_matrix_stops_at_the_first_win():
    """The first usable media URL ends the pass: no yt-dlp after a page win."""
    import probe_matrix as P
    calls = []

    def fetch(url, agent, cookies, referer, timeout):
        return {"status": 200,
                "html": '<video src="https://cdn.example.invalid/a.mp4">'}

    def download(path, media):
        calls.append(("dl", path))
        return True, "200 65536 bytes"

    def ydl(profile, url):
        calls.append(("ydl", profile))
        return []

    res = P.Prober("https://site.example/v/x", fetch=fetch, ydl=ydl, download=download,
                   log=lambda line: None).run()
    assert res["winner"], res["rows"][:3]
    assert not [c for c in calls if c[0] == "ydl"], "yt-dlp ran after a page win"
    assert res["winner"]["method"].startswith("page:"), res["winner"]
    return "the pass stops at the first win"


def t_matrix_budget_stops_the_pass():
    """An empty site cannot make the matrix run forever."""
    import probe_matrix as P

    def fetch(url, agent, cookies, referer, timeout):
        return {"status": 200, "html": "<html>nothing here</html>"}

    res = P.Prober("https://site.example/v/x", fetch=fetch, ydl=lambda *a: [],
                   download=lambda *a: (False, "no"), log=lambda line: None,
                   budget=0.5, attempt_timeout=0.2).run()
    assert res["winner"] is None, "an empty site produced a winner"
    assert res["counts"]["attempts"] < 150, res["counts"]
    return "the budget ends the pass"


def t_matrix_winner_is_stored_per_host():
    """A winner is remembered for its host, case-insensitively."""
    import shutil
    import probe_matrix as P
    saved = P.WORK
    P.WORK = "/tmp/pm-" + str(os.getpid())
    try:
        win = {"host": "xhamster.com", "method": "page:token", "url": "https://x/a.m3u8",
               "domain": "xhamster.com", "agent": "android", "cookies": "cold",
               "referer": "none"}
        assert P.save_winner(win), "the winner was not written"
        got = P.winner_for("XHAMSTER.com")
        assert got and got["method"] == "page:token", got
        assert P.winner_for("other.example") is None
    finally:
        P.WORK = saved
        shutil.rmtree("/tmp/pm-" + str(os.getpid()), ignore_errors=True)
    return "the winner is kept per host"



def t_pasted_playlist_is_read_directly():
    """A supplied master downloads without any page read, cookies or referer."""
    import http.server
    import urllib.parse as up

    MASTER = ("#EXTM3U\n#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=722959,"
              "RESOLUTION=1280x720\n720p.av1.mp4.m3u8\n")

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = MASTER.encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv, port = _local_server(H)
    saved = {"probe": B.ydl_probe, "page": B.page_routes, "gallery": B.gallery_resolve,
             "generic": B._probe_generic, "nets": N.PRIVATE_NETS}
    seen = {"page": 0}

    async def probe(target, *a, **k):
        if target.endswith(".m3u8"):
            return ({"title": "Clip", "duration": 492, "url": target}, "ok", "")
        raise RuntimeError("nope")

    def page(*a, **k):
        seen["page"] += 1
        raise AssertionError("the page lane ran on a playlist link")

    async def gallery(u, timeout=0, **k):
        return ([], 0.0)

    async def generic(u):
        return None

    try:
        N.PRIVATE_NETS = _loopback_allowed()
        B.ydl_probe = probe
        B.page_routes = page
        B.gallery_resolve = gallery
        B._probe_generic = generic
        url = "http://127.0.0.1:%d/master.m3u8" % port
        assert B._is_playlist_url(url) and B._playlist_ok(url), "the master was not recognised"
        link, how, tried, raw = asyncio.run(asyncio.wait_for(
            B.resolve_media(url, "", None), 30))
        assert link, "a plain master resolved to nothing"
        assert how == "playlist", "resolved by %r" % how
        assert seen["page"] == 0, "the page lane ran on a playlist link"
    finally:
        N.PRIVATE_NETS = saved["nets"]
        B.ydl_probe = saved["probe"]
        B.page_routes = saved["page"]
        B.gallery_resolve = saved["gallery"]
        B._probe_generic = saved["generic"]
        srv.shutdown()
    return "a pasted master goes straight to the file"


def t_a_link_that_only_looks_like_a_playlist_falls_through():
    """A .m3u8 link that is not a playlist must not skip the other lanes."""
    assert B._is_playlist_url("https://cdn.example/v/master.m3u8") is True
    assert B._is_playlist_url("https://example.com/videos/x-xh1") is False
    assert B._is_playlist_url("https://cdn.example/v/master.m3u8?token=1") is True
    return "only a real .m3u8 link is treated as a playlist"



def t_the_script_selector_is_the_fourth_reader():
    """A fourth shape asks the reader for the page's own <script> contents, and the
    largest body it saw is kept, because that is the one a paste would carry."""
    import pageproxy as PP
    names = [p[0] for p in PP.PROXIES]
    assert names[:3] == ["jina", "jina-fresh", "jina-mobile"], names
    assert names[-1] == "jina-script", names
    hdr = [p[2] for p in PP.PROXIES if p[0] == "jina-script"][0]
    assert hdr.get("x-target-selector") == "script", hdr
    assert hdr.get("x-respond-with") == "html", hdr

    saved = PP._fetch
    real = "<html>" + "x" * 40000 + ' "sources" window.initials '

    def fake(tpl, hdr, page, timeout):
        body = real if hdr.get("x-target-selector") else "<html>" + "y" * 30000 + "xhcdn"
        return {"ok": True, "status": 200, "bytes": len(body), "error": "", "body": body,
                "initials": "window.initials" in body, "sources": body.count('"sources"'),
                "script": 1, "ms": 40}

    keep, report = {}, []
    try:
        PP._fetch = fake
        name, got = PP.read("https://xhamster.com/videos/x-abc", lambda b: None, 9.0,
                            report, keep)
        assert name == "" and got is None, (name, got)
        assert len(report) == 4, report
        assert keep.get("proxy") == "jina-script", keep.get("proxy")
        assert '"sources"' in (keep.get("body") or ""), "the largest body was not kept"
    finally:
        PP._fetch = saved
    return "four shapes, script selector last, largest body kept"


def t_the_page_line_says_what_the_body_had():
    """A page that arrives with initials and no sources must be visible in one line."""
    body = ('<html><script>window.initials = {"xplayerSettings": {}};</script>'
            '<script>a</script><script>b</script></html>')
    got = B.page_routes("https://xhamster.com/videos/x-abc", time.time() + 3, None, body)
    assert got["initials"] is True, got.get("initials")
    assert got["sources"] == 0, got.get("sources")
    assert got["script"] == 3, got.get("script")
    assert got["page"] == body, "the body itself was not kept for the paste"
    line = B._page_line(got)
    assert "initials=أيوه" in line and "sources=٠" in line, line
    empty = B._page_line(B.page_routes("https://xhamster.com/videos/x-abc",
                                       time.time() + 3, None, ""))
    assert "initials=لا" in empty, empty
    return "initials, sources and scripts in one line"


def t_the_api_probes_are_listed_per_site():
    """Each api path the site's player could call is asked once, and says what came back."""
    url = "https://xhamster.com/videos/step-sis-and-step-mom-crash-xhoKPRJ"
    assert B.apiprobe.video_id(url) == "xhoKPRJ", B.apiprobe.video_id(url)
    cands = B.apiprobe.candidates(url)
    assert len(cands) == 4, cands
    assert cands[0][1] == "https://xhamster.com/api/v1/videos/xhoKPRJ", cands[0]
    assert not B.apiprobe.candidates("https://example.test/watch/abc"), \
        "a site with no probe list must cost nothing"

    import urllib.error

    class R:
        status = 404
        headers = {"Content-Type": "text/html"}

        def __init__(self, body):
            self._b = body

        def read(self, n=None):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    asked = []
    saved = N.http_fetch

    def fake(target, timeout=20, headers=None, method=None, limit=None):
        asked.append(target)
        if "sources" in target:
            return R(b'{"sources": [{"url": "https://cdn.example.test/m.m3u8"}]}')
        raise urllib.error.HTTPError(target, 404, "Not Found", {}, None)

    try:
        N.http_fetch = fake
        rows = B.apiprobe.run(url, 1.0, 2.0)
    finally:
        N.http_fetch = saved
    assert len(rows) == 4 and len(asked) == 4, (rows, asked)
    first = rows[0][1]
    assert first["status"] == 404 and first["path"].endswith("/api/v1/videos/xhoKPRJ"), first
    js = [f for t, f in rows if "sources" in t][0]
    assert js["kind"] == "json" and js["hint"] is True, js
    assert js["media"].endswith(".m3u8"), js
    line = B._api_line(first)
    assert "٤٠٤" in line, line
    assert "فيه لينك" in B._api_line(js), B._api_line(js)
    return "4 api paths asked, status and body kept"


def t_an_api_that_hands_back_a_stream_is_a_download():
    """When one of the site's own api paths answers with a stream, the lane uses it
    instead of only writing it in the block."""
    MASTER = "https://cdn.example.test/v/api/master.m3u8"
    saved = {k: getattr(B, k) for k in ("ydl_probe", "page_routes", "gallery_resolve",
                                        "_probe_generic", "_memo_read", "_memo_write")}
    saved["api"] = B.apiprobe.run
    saved["read"] = B.pageproxy.read
    saved["deep"] = dict(B.DEEP_DIAG)

    async def probe(target, *a, **k):
        if target == MASTER:
            return ({"title": "Clip", "duration": 60, "url": target}, "ok", "")
        raise RuntimeError("nope")

    def page(url, deadline=None, headers=None, page=""):
        return {"title": "xHamster", "dur": 0, "routes": [], "size": 33000,
                "head": "<html>", "initials": True, "sources": 0, "script": 20,
                "page": "<html>window.initials</html>"}

    async def gallery(u, timeout=0, **k):
        return ([], 0.0)

    async def generic(u):
        return None

    try:
        B.ydl_probe = probe
        B.page_routes = page
        B.gallery_resolve = gallery
        B._probe_generic = generic
        B._memo_read = lambda: {}
        B._memo_write = lambda *a, **k: None
        B.pageproxy.read = lambda *a, **k: ("", None)
        B.apiprobe.run = lambda url, t=2.5, b=3.0: [("/api/v1/videos/{id}", {
            "path": "/api/v1/videos/xh1", "status": 200, "bytes": 900, "kind": "json",
            "hint": True, "media": MASTER, "error": "", "ms": 5})]
        B.DEEP_DIAG["on"] = True
        link, how, _tried, _raw = asyncio.run(asyncio.wait_for(
            B.resolve_media("https://xhamster.com/videos/x-xh1", "xhamster", None), 60))
        assert link and link.get("url") == MASTER, (link, how)
        assert how == "api", how
    finally:
        B.ydl_probe = saved["ydl_probe"]
        B.page_routes = saved["page_routes"]
        B.gallery_resolve = saved["gallery_resolve"]
        B._probe_generic = saved["_probe_generic"]
        B._memo_read = saved["_memo_read"]
        B._memo_write = saved["_memo_write"]
        B.pageproxy.read = saved["read"]
        B.apiprobe.run = saved["api"]
        B.DEEP_DIAG.clear()
        B.DEEP_DIAG.update(saved["deep"])
    return "an api answer became the file"


def t_the_body_paste_is_bounded_and_gives_a_url():
    """The paste carries the page whole, asks for a one-hour link, and invents nothing."""
    from urllib.parse import parse_qs
    saved = N.http_fetch
    seen = {}

    class R:
        status = 200
        headers = {}

        def __init__(self, body):
            self._b = body

        def read(self, n=None):
            return self._b

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake(req, timeout=20, headers=None, method=None, limit=None):
        seen.update({"data": req.data, "url": req.full_url, "timeout": timeout,
                     "method": req.get_method()})
        return R(b"https://dpaste.org/abc123\n")

    body = "<html>" + "x" * 30000 + "window.initials</html>"
    try:
        N.http_fetch = fake
        link = B.paste.upload(body, 7.0)
        assert link == "https://dpaste.org/abc123", link
        assert seen["url"] == "https://dpaste.org/api/" and seen["method"] == "POST", seen
        assert seen["timeout"] == 7.0, seen
        form = parse_qs(seen["data"].decode())
        assert form["expiry"] == ["3600"], form.get("expiry")
        assert len(form["content"][0]) == len(body), "the body did not arrive whole"
        assert B.paste.upload("tiny", 5.0) == "", "a stub page went up for a paste"
        N.http_fetch = lambda *a, **k: R(b"<html>error</html>")
        assert B.paste.upload(body, 5.0) == "", "a non-url answer became a link"
    finally:
        N.http_fetch = saved
    return "one-hour link, capped, no invented url"


def t_boot_logs_the_real_engine():
    """The version that actually runs is written to the log on every boot."""
    src = open(os.path.join(HERE, "bot.py"), encoding="utf-8").read()
    assert 'log.warning("engine yt-dlp %s (rc=%s)"' in src, \
        "the boot does not log the engine it runs"
    ver = B.ydl_version()
    assert ver, "no engine version to log"
    return "boot logs yt-dlp %s" % ver


def t_the_age_gate_has_its_own_code():
    """A page that asks for age verification is not a site that broke, and the block
    must not send him looking for a bug that does not exist."""
    gate = ('<html><script>window.initials = {"avPlaceholderComponent": {"title": '
            '"To watch this video, you must verify your age and be logged in"}, '
            '"xplayerSettings":null};</script></html>')
    got = B.page_routes("https://xhamster.com/videos/x-abc", time.time() + 3, None, gate)
    assert got["gate"] == "age", got.get("gate")
    assert not got["routes"], got["routes"]
    plain = B.page_routes("https://xhamster.com/videos/x-abc", time.time() + 3, None,
                          '<html><script>window.initials = {"x": 1};</script></html>')
    assert plain["gate"] == "", plain.get("gate")
    spaced = B.page_routes("https://xhamster.com/videos/x-abc", time.time() + 3, None,
                           '<html><script>{"xplayerSettings": null}</script></html>')
    assert spaced["gate"] == "age", spaced.get("gate")
    healthy = B.page_routes("https://xhamster.com/videos/x-abc", time.time() + 3, None,
                            '<html><script>{"xplayerSettings": {"sources": {}}}</script></html>')
    assert healthy["gate"] == "", healthy.get("gate")

    lanes = {"الصفحة": "%s: الموقع بيطلب تأكيد السن والدخول" % F.AGE_GATE}
    assert F.classify("ERROR: [xhamster] An extractor error has occurred.", "error",
                      lanes) == "F-15"
    code, text = F.explain("", "error", lanes)
    assert code == "F-15" and "تأكيد السن" in text and "تليفونك" in text, (code, text)
    # without the lane line nothing changed: a real crash is still F-14
    assert F.classify("ERROR: [xhamster] An extractor error has occurred.") == "F-14"
    block = F.detail_block("F-15", "", "xhamster.com", "b", "yt-dlp 2026.12.6", lanes=lanes)
    assert "age-gate" in block and "site-changed" not in block, block
    return "F-15 age-gate, not site-changed"


def t_a_gated_page_fails_as_F_15_end_to_end():
    """The whole cascade on a gated page: no link, the page line names the gate, and the
    crash text from the tool does not outvote it."""
    saved = {k: getattr(B, k) for k in ("ydl_probe", "page_routes", "gallery_resolve",
                                        "_probe_generic", "_memo_read", "_memo_write")}
    saved["read"] = B.pageproxy.read

    async def probe(target, *a, **k):
        raise RuntimeError("ERROR: [xhamster] 1: An extractor error has occurred. "
                           "(caused by KeyError('videoModel'))")

    def page(url, deadline=None, headers=None, page=""):
        return {"title": "xHamster", "dur": 0, "routes": [], "size": 341257,
                "head": "<html>", "initials": True, "sources": 0, "script": 20,
                "gate": "age", "page": "<html>window.initials</html>"}

    async def gallery(u, timeout=0, **k):
        return ([], 0.0)

    async def generic(u):
        return None

    try:
        B.ydl_probe = probe
        B.page_routes = page
        B.gallery_resolve = gallery
        B._probe_generic = generic
        B._memo_read = lambda: {}
        B._memo_write = lambda *a, **k: None
        B.pageproxy.read = lambda *a, **k: ("", None)
        diag = {}
        link, how, _tried, raw = asyncio.run(asyncio.wait_for(
            B.resolve_media("https://xhamster.com/videos/xhf7GPD", "xhamster", None, diag), 60))
        assert link is None and how == "", (link, how)
        assert F.AGE_GATE in diag.get("الصفحة", ""), diag
        code = F.classify(raw if isinstance(raw, str) else "", "error", diag)
        assert code == "F-15", (code, diag)
        block = F.detail_block(code, raw if isinstance(raw, str) else "", "xhamster.com",
                               "b", "yt-dlp 2026.12.6", lanes=diag)
        assert "age-gate" in block and "site-changed" not in block, block
    finally:
        B.ydl_probe = saved["ydl_probe"]
        B.page_routes = saved["page_routes"]
        B.gallery_resolve = saved["gallery_resolve"]
        B._probe_generic = saved["_probe_generic"]
        B._memo_read = saved["_memo_read"]
        B._memo_write = saved["_memo_write"]
        B.pageproxy.read = saved["read"]
    return "gated page -> F-15 with the page line, no link"


def t_the_image_carries_every_module():
    """A Docker build from this repo must contain everything bot.py imports.

    The image copied bot.py alone, which dies at the first import, before a single
    line is logged: an image built from it could not run any feature at all.
    """
    src = open(os.path.join(HERE, "Dockerfile"), encoding="utf-8").read()
    assert "COPY bot.py ." not in src, "the image still copies bot.py alone"
    assert "COPY . ." in src, "the image does not copy the source tree"
    ignore = os.path.join(HERE, ".dockerignore")
    assert os.path.isfile(ignore), "no .dockerignore: .git, caches and secrets would ship"
    rules = [ln.strip() for ln in open(ignore, encoding="utf-8")
             if ln.strip() and not ln.strip().startswith("#")]
    for needed in ("sites", "bot.py", "pageproxy.py", "xhdecipher.py", "sites/"):
        assert needed not in rules, "%s is excluded from the image" % needed
    for secret in ("cookies.txt", ".env"):
        assert secret in rules, "%s would be baked into the image" % secret

    import ast as _ast
    tree = _ast.parse(open(os.path.join(HERE, "bot.py"), encoding="utf-8").read())
    local = {f[:-3] for f in os.listdir(HERE) if f.endswith(".py")}
    need = set()
    for n in _ast.walk(tree):
        if isinstance(n, _ast.Import):
            need |= {a.name.split(".")[0] for a in n.names} & local
        elif isinstance(n, _ast.ImportFrom) and n.module and n.level == 0:
            need |= {n.module.split(".")[0]} & local
    need.discard("bot")
    missing = [m for m in sorted(need) if not os.path.isfile(os.path.join(HERE, m + ".py"))]
    assert not missing, missing
    assert os.path.isdir(os.path.join(HERE, "sites")), "no sites/ folder to copy"
    return "%d modules + sites/ in the image, secrets and data out" % len(need)


GOOD_PAGE = '<html><script>window.initials = {"sources": {"hls": "a"}}</script></html>'
GATE_PAGE = ('<html><script>{"avPlaceholderComponent": {"title": "verify your age"}, '
             '"xplayerSettings":null}</script></html>')


def _pl_setup():
    """A scratch dir for the pool and the winners file, and nothing on the network."""
    root = os.path.join(TMP, "proxylane")
    shutil.rmtree(root, ignore_errors=True)
    os.makedirs(root, exist_ok=True)
    saved = {"work": ST.WORK, "dial": PL._dial, "pool": PL.pool, "batch": PL.BATCH}
    ST.WORK = root
    PL.BATCH = 1
    return saved


def _pl_restore(saved):
    ST.WORK = saved["work"]
    PL._dial = saved["dial"]
    PL.pool = saved["pool"]
    PL.BATCH = saved["batch"]


def _pl_dial(bodies):
    """One fake exit per address: a body means it answered, no body means it is dead."""
    def dial(proxy, url, timeout):
        body = bodies.get(proxy) or ""
        got = {"proxy": proxy, "ok": bool(body), "status": 200 if body else 0,
               "bytes": len(body), "error": "" if body else "URLError: refused",
               "body": body, "gate": "", "initials": False, "sources": 0, "script": 0,
               "head": "", "ms": 1}
        if body:
            got["gate"] = "age" if "avPlaceholderComponent" in body else ""
            got["initials"] = "window.initials" in body
            got["sources"] = body.count('"sources"')
        return got
    return dial


def _pl_take(body):
    return {"routes": [("hls", "https://cdn.example/x.m3u8")]} if '"sources"' in (body or "") else None


def t_a_gated_exit_is_never_a_win():
    """A proxy whose exit the site gates is a miss, even for a parser that would take it."""
    saved = _pl_setup()
    try:
        PL._dial = _pl_dial({"1.1.1.1:80": GATE_PAGE})
        PL.pool = lambda refresh=False: ["1.1.1.1:80"]
        report = []
        # this take would accept anything at all: the lane still must not call it a win
        name, value = _PL_READ("https://xhamster.com/videos/x-abc",
                               lambda body: {"routes": [("hls", "u")]}, 3.0, report)
        assert name == "" and value is None, (name, value)
        rows = [r for r in report if not r.get("summary")]
        assert rows and rows[0]["gate"] == "age" and rows[0]["validated"] is False, rows
        assert not PL.winner("xhamster.com"), "a gated exit was remembered"
        summary = [r for r in report if r.get("summary")][-1]
        assert summary["answered"] == 1 and summary["gate"] == 1, summary
        line = B._proxy_line(rows[0])
        assert F.AGE_GATE in line, line
        assert F.classify("", "error", {"proxy:1.1.1.1:80": line}) == "F-15"
    finally:
        _pl_restore(saved)
    return "gated exit counted as a miss, F-15 in the block"


def t_the_winning_exit_is_remembered():
    """Three exits, one dead, one gated, one real: the real one wins and is kept."""
    saved = _pl_setup()
    try:
        PL._dial = _pl_dial({"1.1.1.1:80": GATE_PAGE, "3.3.3.3:80": GOOD_PAGE})
        PL.pool = lambda refresh=False: ["1.1.1.1:80", "2.2.2.2:80", "3.3.3.3:80"]
        report = []
        name, value = _PL_READ("https://xhamster.com/videos/x-abc", _pl_take, 5.0, report)
        assert name == "3.3.3.3:80", (name, [r.get("proxy") for r in report])
        assert value and value["routes"], value
        rows = [r for r in report if not r.get("summary")]
        assert all(r["validated"] is False for r in rows if r.get("gate")), rows
        assert PL.winner("xhamster.com") == "3.3.3.3:80", PL.winner("xhamster.com")
        assert "مسار" in B._proxy_line([r for r in rows if r.get("winner")][0])
    finally:
        _pl_restore(saved)
    return "third exit won, winner kept for this host"


def t_the_remembered_exit_is_dialled_first():
    """Next link for the same host goes straight at the exit that worked, no sweep."""
    saved = _pl_setup()
    try:
        PL.remember("xhamster.com", "9.9.9.9:80")
        inner = _pl_dial({"9.9.9.9:80": GOOD_PAGE})
        calls = []

        def dial(proxy, url, timeout):
            calls.append(proxy)
            return inner(proxy, url, timeout)
        PL._dial = dial
        PL.pool = lambda refresh=False: ["5.5.5.5:80", "6.6.6.6:80"]
        name, value = _PL_READ("https://xhamster.com/videos/x-abc", _pl_take, 5.0, [])
        assert name == "9.9.9.9:80", (name, calls)
        assert calls == ["9.9.9.9:80"], calls
    finally:
        _pl_restore(saved)
    return "remembered exit first, one dial"


def t_a_dead_winner_is_dropped():
    """When the remembered exit dies the lane sweeps, and the new winner replaces it."""
    saved = _pl_setup()
    try:
        PL.remember("xhamster.com", "9.9.9.9:80")
        PL._dial = _pl_dial({"5.5.5.5:80": GOOD_PAGE})
        PL.pool = lambda refresh=False: ["5.5.5.5:80"]
        report = []
        name, value = _PL_READ("https://xhamster.com/videos/x-abc", _pl_take, 5.0, report)
        assert name == "5.5.5.5:80", (name, [r.get("proxy") for r in report])
        assert PL.winner("xhamster.com") == "5.5.5.5:80", PL.winner("xhamster.com")
        assert [r for r in report if not r.get("summary")][0]["proxy"] == "9.9.9.9:80"
    finally:
        _pl_restore(saved)
    return "dead winner swept past and replaced"


def t_a_proxy_redirect_is_checked():
    """The short link answers with a 301. Follow it, but never into the host's network."""
    import urllib.request
    saved = N.url_problem
    try:
        N.url_problem = lambda u: "blocked" if "169.254" in str(u) else ""
        guard = PL._GuardRedirect()
        req = urllib.request.Request("https://xhamster.com/videos/abc")
        bad = guard.redirect_request(req, None, 301, "Moved", {},
                                     "http://169.254.169.254/latest/meta-data/")
        assert bad is None, "a redirect into the metadata address was followed"
        ok = guard.redirect_request(req, None, 301, "Moved", {},
                                    "https://xhamster.com/videos/abc-canonical")
        assert ok is not None and "canonical" in ok.full_url, ok
    finally:
        N.url_problem = saved
    return "301 followed to the site, refused into the host"


def t_the_good_exit_is_kept_for_next_time():
    """An exit that answered goes to the front of the list, and the list stays short."""
    saved = _pl_setup()
    try:
        for i in range(20):
            PL.remember("xhamster.com", "93.184.216.%d:80" % i)
        rows = PL.good()
        assert rows[0] == "93.184.216.19:80", rows[:3]
        assert len(rows) == PL.GOOD_KEEP, len(rows)
        PL.remember("xhamster.com", "93.184.216.19:80")  # same one again: still one row
        assert PL.good().count("93.184.216.19:80") == 1, PL.good()
    finally:
        _pl_restore(saved)
    return "newest first, %d kept, no duplicates" % PL.GOOD_KEEP


def t_no_exit_at_all_is_its_own_code():
    """Every exit dead is not a site that broke: it is its own code, with a next step."""
    saved = _pl_setup()
    try:
        PL._dial = _pl_dial({})
        PL.pool = lambda refresh=False: ["1.1.1.1:80", "2.2.2.2:80"]
        report = []
        name, value = _PL_READ("https://xhamster.com/videos/x-abc", _pl_take, 3.0, report)
        assert name == "" and value is None, (name, value)
        summary = [r for r in report if r.get("summary")][-1]
        assert summary["tried"] == 2 and summary["answered"] == 0, summary
        line = B._proxy_line(summary)
        assert F.NO_EXIT in line, line
        code, text = F.explain("", "error", {"proxy:sum": line})
        assert code == "F-16" and "تليفونك" in text, (code, text)
        block = F.detail_block("F-16", "", "xhamster.com", "b", "yt-dlp 2026.12.6",
                              lanes={"proxy:sum": line})
        assert "no-exit" in block, block
        # the gate still outranks it: the site refused, that is the truer diagnosis
        assert F.classify("", "error", {"proxy:1.1.1.1:80": F.AGE_GATE,
                                       "proxy:sum": line}) == "F-15"
    finally:
        _pl_restore(saved)
    return "no exit -> F-16, gate still outranks it"


def t_a_player_only_page_is_its_own_code():
    """vidara.to answers, and its video lives inside the site's own player: jwplayer and
    an /api/stream call, or a second page we open and get nothing out of. That is not
    "the site never answered" (F-16) and not a broken site, so it has its own code."""
    player = ('<html><title>vidara</title><script '
              'src="https://ssl.p.jwpcdn.com/player/v/8.36.2/jwplayer.js"></script>'
              '<script>jwplayer("v").setup({file: "/api/stream"});</script></html>')
    got = P.page_routes("https://vidara.to/e/ZD8Q6C28OpPsY", time.time() + 5, None, player)
    assert not got["routes"], got["routes"]
    assert got.get("player") == "jwplayer", got.get("player")
    # a page that carries the stream itself is a route, never this marker
    good = P.page_routes("https://x.example/v/1", time.time() + 5, None,
                         '<html><script src="/jwplayer.js"></script>'
                         '<meta property="og:video" content="https://cdn.x/v.mp4"></html>')
    assert good["routes"] and good.get("player") == "", (good["routes"], good.get("player"))
    # a player page we opened and got nothing out of counts the same
    saved = P._get_text
    P._get_text = lambda u, **k: '<html><script src="/player.js"></script></html>'
    try:
        frame = P.page_routes("https://vidara.to/e/x", time.time() + 5, None,
                              '<html><iframe src="https://vabiou.com/e/ZD8Q6C28OpPsY">'
                              '</iframe></html>')
    finally:
        P._get_text = saved
    assert not frame["routes"], frame["routes"]
    assert frame.get("player") == "iframe vabiou.com", frame.get("player")
    quiet = P.page_routes("https://plain.example/v/1", time.time() + 5, None,
                          '<html><body>nothing here</body></html>')
    assert quiet.get("player") == "", quiet.get("player")

    lanes = {"اللاعب": "%s (jwplayer) ومفيش لينك جاهز" % F.PLAYER_ONLY,
             "proxy:sum": "%s: جرّبت ٤٩ عنوان" % F.NO_EXIT}
    assert F.classify("", "error", lanes) == "F-17", F.classify("", "error", lanes)
    code, text = F.explain("", "error", lanes)
    assert code == "F-17" and "تليفونك" in text and "\n" not in text, (code, text)
    block = F.detail_block("F-17", "", "vidara.to", "b", "yt-dlp 2026.12.6", lanes=lanes)
    assert "player-only" in block and "no-exit" not in block, block
    # a real dead end is still F-16 when no player was found
    assert F.classify("", "error", {"proxy:sum": lanes["proxy:sum"]}) == "F-16"
    return "F-17 player-only, F-16 no longer claims it"


def t_every_failure_is_one_short_line():
    """He asked not to see failures: the chat line is short, and the longer wording and
    the lane-by-lane breakdown survive in the block behind the details button."""
    for code in list(F.KINDS) + [F.GENERIC]:
        text = F.sentence(code)
        assert "\n" not in text, "code %s is more than one line" % code
        assert len(text) <= 95, (code, len(text))
        assert F.explained(code), code
    assert len({F.sentence(c) for c in F.KINDS}) == len(F.KINDS), "two codes share a line"
    block = F.detail_block("F-16", "ERROR: x", "site.example", "b", "yt-dlp",
                           lanes={"الصفحة": "وصل ١٨ كيلو"})
    assert F.explained("F-16") in block, "the long wording must survive in the block"
    assert "المسارات" in block and "الصفحة" in block, block
    assert "الشرح:" in block, block
    return "%d codes, one short line each, detail kept in the block" % len(F.KINDS)


def t_link_failed_sends_one_line_and_keeps_the_detail():
    """The message on a dead link is one line plus the button; the block is stored for
    the button and written to the log, not pushed into his chat."""
    sent = {}
    saved_edit = B.edit_status

    async def fake_edit(msg, text, markup=None):
        sent["text"] = text
        sent["markup"] = markup

    class _U:
        effective_user = type("u", (), {"id": UID})()

    B.edit_status = fake_edit
    try:
        asyncio.run(B.link_failed(_U(), object(), "https://vidara.to/e/ZD8Q6C28OpPsY", "",
                                  lanes={"اللاعب": "%s (jwplayer)" % F.PLAYER_ONLY}))
    finally:
        B.edit_status = saved_edit
    text = sent.get("text") or ""
    assert text.startswith("❌ F-17 · "), text
    assert "\n" not in text, repr(text)
    assert len(text) <= 120, len(text)
    assert sent.get("markup") is not None, "the details button must stay"
    block = B._FAIL_BLOCKS.get(UID) or ""
    assert "اللاعب" in block and "المسارات" in block, block
    return "one line in the chat, the block kept for the button"


def t_engine_version_comes_from_the_index():
    """The newest installable version is read from the PyPI JSON, and a release this
    Python cannot install is never proposed. No `pip index versions` anywhere."""
    import engineauto as EA
    src = open(os.path.join(HERE, "engineauto.py"), encoding="utf-8").read()
    assert '"index"' not in src, "the phone's pip cannot run that"

    def payload(ver, req=">=3.10", wheel=True):
        files = [{"packagetype": "bdist_wheel", "requires_python": req, "filename": "x.whl"}]
        if not wheel:
            files = [{"packagetype": "sdist", "requires_python": req, "filename": "x.tar.gz"}]
        return {"info": {"version": ver}, "releases": {ver: files}}

    assert EA.newest_from_pypi(payload("2026.12.20"), (3, 11, 18))[0] == "2026.12.20"
    ver, why = EA.newest_from_pypi(payload("2027.01.05", ">=3.15"), (3, 11, 18))
    assert ver == "" and "3.15" in why, (ver, why)
    assert EA.newest_from_pypi(payload("2027.01.05", wheel=False))[0] == ""
    assert EA.newest_from_pypi({})[0] == ""
    assert EA.newest_from_pypi(None)[0] == ""
    assert EA.py_allows("", (3, 11, 18)) and EA.py_allows(">=3.10", (3, 11, 18))
    assert not EA.py_allows(">=3.12", (3, 11, 18))
    assert EA.py_allows(">=3.10,<3.12", (3, 11, 18))
    assert not EA.py_allows(">=3.10,<3.11", (3, 11, 18))
    assert EA.py_allows(">=3.9", (3, 11, 18)) and not EA.py_allows("==3.12", (3, 11, 18))
    return "index read, incompatible release skipped, pip index never used"


def t_engine_update_is_daily_and_waits_for_a_quiet_moment():
    """A day between attempts, never during a download, never for the same version,
    and never on top of an update that a restart interrupted."""
    import engineauto as EA
    now = 1_800_000_000.0
    st = {"engine": "2026.12.06"}
    assert EA.should_try(st, now, "2026.12.20", True)[0]
    assert not EA.should_try(st, now, "2026.12.06", True)[0]
    assert not EA.should_try(st, now, "2026.12.20", False)[0], "a running job must stop it"
    assert not EA.should_try(st, now, "", True)[0], "no answer from the index is a no-op"
    busy = dict(st, last_try=now - 3600)
    assert not EA.should_try(busy, now, "2026.12.20", True)[0], "once a day, not once an hour"
    old = dict(st, last_try=now - 25 * 3600)
    assert EA.should_try(old, now, "2026.12.20", True)[0]
    pending = dict(st, installing={"to": "2026.12.20", "from": "2026.12.06"})
    assert not EA.should_try(pending, now, "2026.12.20", True)[0]
    return "daily, quiet, newer only, interrupted update left to the repair"


def t_engine_a_regression_rolls_back_and_a_green_one_stays():
    """The new engine must hold the sample set: one lost site sends the old one back,
    and a clean run keeps it. Either way the state file says what really happened."""
    import engineauto as EA
    path = os.path.join(TMP, "engine_auto_test.json")
    lock = asyncio.Lock()
    calls = []
    notes = []

    def install(ver, run=None):
        calls.append(ver)
        return True, "installed %s" % ver

    def version():
        return calls[-1] if calls else "2026.12.06"

    async def samples_bad():
        return [{"site": "youtube", "ok": True, "needs_cookies": False},
                {"site": "instagram", "ok": False, "needs_cookies": False}]

    async def samples_good():
        return [{"site": "youtube", "ok": True, "needs_cookies": False},
                {"site": "instagram", "ok": True, "needs_cookies": False}]

    async def tell(text):
        notes.append(text)

    state = {"engine": "2026.12.06", "baseline": {"youtube": True, "instagram": True}}
    EA.save_state(state, path)
    res = asyncio.run(EA.attempt(lock=lock, samples=samples_bad, tell=tell, path=path,
                                 newest="2026.12.20", install=install, version=version))
    assert res["action"] == "rolled-back" and res["lost"] == ["instagram"], res
    assert calls == ["2026.12.20", "2026.12.06"], calls
    assert not lock.locked(), "the lock must be handed back"
    after = EA.load_state(path)
    assert after.get("engine") == "2026.12.06" and not after.get("installing"), after
    assert notes and "رجّعته" in notes[-1], notes

    calls.clear()
    notes.clear()
    res = asyncio.run(EA.attempt(lock=lock, samples=samples_good, tell=tell, path=path,
                                 newest="2026.12.20", install=install, version=version))
    assert res["action"] == "moved", res
    after = EA.load_state(path)
    assert after["engine"] == "2026.12.20" and after["baseline"]["instagram"] is True, after
    assert notes and "اتحدّث" in notes[-1], notes
    os.remove(path)
    return "a lost site rolls back, a clean set keeps the new engine"


def t_engine_a_failed_update_is_a_noop():
    """When pip or the install does not take, nothing changes: the old version stays,
    the state file records no move, and the samples are never even asked."""
    import engineauto as EA
    path = os.path.join(TMP, "engine_auto_noop.json")
    calls = []
    asked = []
    notes = []

    def install(ver, run=None):
        calls.append(ver)
        return (False, "no network") if len(calls) == 1 else (True, "ok")

    def version():
        return "2026.12.06"

    async def samples():
        asked.append(1)
        return []

    async def tell(text):
        notes.append(text)

    EA.save_state({"engine": "2026.12.06"}, path)
    res = asyncio.run(EA.attempt(lock=asyncio.Lock(), samples=samples, tell=tell, path=path,
                                 newest="2026.12.20", install=install, version=version))
    assert res["action"] == "failed", res
    assert EA.load_state(path).get("engine") == "2026.12.06"
    assert not asked, "a failed install must not spend the sample run"
    assert notes and "زي ما هو" in notes[-1], notes

    # install says ok but the running version never changed: still a no-op, and the
    # old pin is put back so the venv cannot be left half-swapped
    calls.clear()
    notes.clear()

    def install_liar(ver, run=None):
        calls.append(ver)
        return True, "ok"

    res = asyncio.run(EA.attempt(lock=asyncio.Lock(), samples=samples, tell=tell, path=path,
                                 newest="2026.12.20", install=install_liar, version=version))
    assert res["action"] == "failed", res
    assert calls == ["2026.12.20", "2026.12.06"], calls
    assert EA.load_state(path).get("engine") == "2026.12.06"
    os.remove(path)
    return "pip failure and a silent no-swap are both no-ops"


def t_engine_boot_repairs_an_interrupted_update():
    """A phone killed mid-install must not boot into a half-written package: the boot
    repair puts the version that was running back, before polling starts."""
    import engineauto as EA
    path = os.path.join(TMP, "engine_auto_repair.json")
    calls = []

    def install(ver, run=None):
        calls.append(ver)
        return True, "installed %s" % ver

    EA.save_state({"engine": "2026.12.06",
                   "installing": {"to": "2026.12.20", "from": "2026.12.06"}}, path)
    got = EA.boot_check(path=path, install=install, version=lambda: "2026.12.06")
    assert got["repaired"] and got["engine"] == "2026.12.06", got
    assert calls == ["2026.12.06"], calls
    after = EA.load_state(path)
    assert not after.get("installing") and after["engine"] == "2026.12.06", after
    # nothing pending, nothing done
    calls.clear()
    got = EA.boot_check(path=path, install=install, version=lambda: "2026.12.06")
    assert got.get("repaired") is False and not calls, (got, calls)
    os.remove(path)
    return "a half-install is put back at boot, a clean boot does nothing"


def t_engine_a_redeploy_puts_the_kept_engine_back():
    """A kept update must not be undone by the next deploy: the host installs the repo's
    pin, so the boot check puts the engine that passed the samples back."""
    import engineauto as EA
    path = os.path.join(TMP, "engine_auto_repin.json")
    calls = []

    def install(ver, run=None):
        calls.append(ver)
        return True, "installed %s" % ver

    EA.save_state({"engine": "2026.12.20", "baseline": {"youtube": True}}, path)
    got = EA.boot_check(path=path, install=install, version=lambda: "2026.12.06")
    assert got.get("repinned") and got["engine"] == "2026.12.20", got
    assert calls == ["2026.12.20"], calls
    # already on it: nothing to do, nothing installed
    calls.clear()
    got = EA.boot_check(path=path, install=install, version=lambda: "2026.12.20")
    assert not got.get("repinned") and not calls, (got, calls)
    os.remove(path)
    return "a downgrade by redeploy is put back, a clean boot installs nothing"


def t_engine_wiring():
    """The bot starts the updater at boot and the loop is the only caller of attempt."""
    src = open(os.path.join(HERE, "bot.py"), encoding="utf-8").read()
    assert "engineauto.loop(app)" in src, "the loop is not started at boot"
    assert "engineauto.boot_check" in src, "the boot check is not wired"
    assert "engine_task" in src
    ea = open(os.path.join(HERE, "engineauto.py"), encoding="utf-8").read()
    assert "urlopen" not in ea and "net.http_json" in ea, "every fetch goes through net"
    assert "CHECK_EVERY" in ea and "TRY_EVERY" in ea
    assert "asyncio.sleep(CHECK_EVERY)" in ea, "the loop must sleep between checks"
    return "loop started at boot, repair wired, one way out for the fetch"


def t_gallery_reads_the_same_cookies_file():
    """gallery-dl is handed the cookies file yt-dlp already uses: a site that answers
    only with his session must not be a dead end just because it is a gallery."""
    saved = {"exec": B.asyncio.create_subprocess_exec, "cookies": B._ydl_cookies}
    seen = {}

    class _Proc:
        returncode = 0

        async def communicate(self):
            return b"https://cdn.example/a.jpg\n", b""

    async def fake_exec(*args, **kwargs):
        seen["args"] = list(args)
        return _Proc()

    B.asyncio.create_subprocess_exec = fake_exec
    B._ydl_cookies = lambda: ["--cookies", "/data/botwork/cookies.txt"]
    try:
        urls, _secs = asyncio.run(B.gallery_resolve("https://www.instagram.com/reel/x/", timeout=20))
    finally:
        B.asyncio.create_subprocess_exec = saved["exec"]
        B._ydl_cookies = saved["cookies"]
    args = seen.get("args") or []
    assert "--cookies" in args, "gallery-dl was not given the cookies file: %r" % (args,)
    assert "/data/botwork/cookies.txt" in args, args
    assert args.index("--cookies") < args.index("https://www.instagram.com/reel/x/"), args
    assert urls == ["https://cdn.example/a.jpg"], urls
    seen.clear()
    B.asyncio.create_subprocess_exec = fake_exec
    B._ydl_cookies = lambda: []
    try:
        asyncio.run(B.gallery_resolve("https://www.instagram.com/reel/x/", timeout=20))
    finally:
        B.asyncio.create_subprocess_exec = saved["exec"]
        B._ydl_cookies = saved["cookies"]
    assert "--cookies" not in (seen.get("args") or []), seen.get("args")
    return "gallery-dl takes --cookies when a session exists, and only then"


def t_the_cookie_steps_work_on_android():
    """The steps he reads in the bot must name an extension that exists on Firefox for
    Android: the desktop one he was told about cannot be installed on his phone."""
    text = B.ck_text(UID)
    assert "Lennon Hill" in text, text
    assert "cookies.txt" in text, text
    assert "LOCALLY" not in text.upper(), "the desktop-only extension is still named"
    assert "Firefox" in text and "التليفون" in text, text
    for n in ("١.", "٢.", "٣.", "٤."):
        assert n in text, (n, text)
    return "the steps name the Android extension, not the desktop one"


def t_an_expired_session_is_its_own_line():
    """On a site he has a session for, a sign-in failure is not "log in": it is the saved
    session that went stale, and the next step is a fresh export, not a manual download."""
    path = os.path.join(TMP, "ck_expired.txt")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("# Netscape HTTP Cookie File\n")
        fh.write(".youtube.com\tTRUE\t/\tTRUE\t0\tSID\tabc\n")
    saved = {"path": B.ck_path, "env": os.environ.get("COOKIES_FILE")}
    B.ck_path = lambda: path
    os.environ.pop("COOKIES_FILE", None)
    sent = {}
    saved_edit = B.edit_status

    async def fake_edit(msg, text, markup=None):
        sent["text"] = text

    class _U:
        effective_user = type("u", (), {"id": UID})()

    B.edit_status = fake_edit
    try:
        asyncio.run(B.link_failed(_U(), object(), "https://www.youtube.com/watch?v=x",
                                  "ERROR: Sign in to confirm you're not a bot",
                                  lanes={}))
        with_session = sent.get("text") or ""
        os.remove(path)
        asyncio.run(B.link_failed(_U(), object(), "https://www.youtube.com/watch?v=x",
                                  "ERROR: Sign in to confirm you're not a bot",
                                  lanes={}))
        without = sent.get("text") or ""
    finally:
        B.edit_status = saved_edit
        B.ck_path = saved["path"]
        if saved["env"] is not None:
            os.environ["COOKIES_FILE"] = saved["env"]
    assert with_session.startswith("❌ F-08 · "), with_session
    assert "الجلسة المحفوظة انتهت" in with_session, with_session
    assert "cookies.txt" in with_session and "\n" not in with_session, with_session
    assert "الجلسة المحفوظة انتهت" not in without, without
    assert without.startswith("❌ F-08 · "), without
    assert F.sentence("F-08") != F.sentence("F-08", session_expired=True)
    return "a stale session says so, and only when a session is saved"


class _Peer:
    def __init__(self, ip="93.184.216.34"):
        self.ip = ip

    def getpeername(self):
        return (self.ip, 443)


class _Raw:
    def __init__(self, ip):
        self._sock = _Peer(ip)


class _Fp:
    def __init__(self, ip):
        self.raw = _Raw(ip)


class _FakeResp:
    """A response shaped like the one open_url hands back, socket and all."""

    def __init__(self, body=b'{"ok":1}', ip="93.184.216.34", status=200):
        self.fp = _Fp(ip)
        self.status = status
        self.headers = {"Content-Type": "application/json"}
        self._body = body
        self.closed = False

    def read(self, n=None):
        return self._body

    def close(self):
        self.closed = True


def t_a_body_goes_out_through_the_one_exit():
    """A site whose player asks its api with a POST needs a body on the single way out.
    The body is capped, and every existing check still runs around it."""
    import urllib.error

    seen = []
    saved = N._OPENER
    saved_peer = N._peer_problem

    class _Opener:
        def open(self, req, timeout=None):
            seen.append({"method": req.get_method(), "data": req.data,
                         "headers": dict(req.header_items()), "url": req.full_url})
            return _FakeResp()

    N._OPENER = _Opener()
    N._peer_problem = lambda resp: ""
    try:
        with N.http_fetch("https://93.184.216.34/api/stream", data=b'{"filecode":"x"}',
                          headers={"Content-Type": "application/json"}) as resp:
            assert resp.read()
        assert seen[-1]["method"] == "POST", seen[-1]["method"]
        assert seen[-1]["data"] == b'{"filecode":"x"}', seen[-1]["data"]
        assert seen[-1]["headers"].get("Content-type") == "application/json" or \
            seen[-1]["headers"].get("Content-Type") == "application/json", seen[-1]["headers"]
        seen.clear()
        with N.http_fetch("https://93.184.216.34/api/stream", data='{"a":1}') as resp:
            resp.read()
        assert seen[-1]["method"] == "POST" and seen[-1]["data"] == b'{"a":1}', seen[-1]
        seen.clear()
        with N.http_fetch("https://93.184.216.34/e/x") as resp:
            resp.read()
        assert seen[-1]["method"] == "GET" and not seen[-1]["data"], seen[-1]

        seen.clear()
        try:
            N.http_fetch("https://93.184.216.34/api/stream", data=b"x" * (N.MAX_POST_BYTES + 1))
            raise AssertionError("an oversized body was sent")
        except ValueError as e:
            assert "الحد" in str(e), e
        assert not seen, "an oversized body reached the opener"

        try:
            N.http_fetch("http://169.254.169.254/latest/meta-data/", data=b'{"a":1}')
            raise AssertionError("a body to a link-local address was sent")
        except ValueError:
            pass
        assert not seen, seen
    finally:
        N._OPENER = saved
        N._peer_problem = saved_peer

    hops = []
    hdrs = {"Location": "https://93.184.216.35/elsewhere"}

    class _Redirecting:
        def __init__(self, code):
            self.code = code
            self.n = 0

        def open(self, req, timeout=None):
            self.n += 1
            hops.append({"method": req.get_method(), "data": req.data, "url": req.full_url})
            if self.n == 1:
                raise urllib.error.HTTPError(req.full_url, self.code, "go", hdrs, None)
            return _FakeResp()

    N._peer_problem = lambda resp: ""
    try:
        for code, want_method, want_data in ((303, "GET", None), (307, "POST", b'{"a":1}')):
            hops.clear()
            N._OPENER = _Redirecting(code)
            with N.http_fetch("https://93.184.216.34/api/stream", data=b'{"a":1}') as resp:
                resp.read()
            assert hops[-1]["method"] == want_method, (code, hops[-1])
            assert hops[-1]["data"] == want_data, (code, hops[-1]["data"])
            assert hops[-1]["url"] == "https://93.184.216.35/elsewhere", hops[-1]["url"]
    finally:
        N._OPENER = saved
        N._peer_problem = saved_peer
    return "body sent, capped, guarded, and dropped on a 303 but kept on a 307"


def t_the_player_api_answers_a_post():
    """vidara keeps its stream behind a POST the page's own player makes. The site file
    says which path, which body and which field, so the probe is not a guess."""
    assert B.SITES.find("https://vidara.to/v/ZD8Q6C28OpPsY"), "the site file does not match"
    row = B.SITES.find("https://vidara.to/v/ZD8Q6C28OpPsY")
    assert row["id"] == "vidara", row
    assert B.SITES.lanes_for("https://vidara.to/v/ZD8Q6C28OpPsY") == ["page"], row
    import apiprobe as A
    assert A.video_id("https://vidara.to/v/ZD8Q6C28OpPsY") == "ZD8Q6C28OpPsY"
    posts = A.post_candidates("https://vidara.to/v/ZD8Q6C28OpPsY")
    assert len(posts) == 1, posts
    path, target, body, pick = posts[0]
    assert path == "/api/stream" and target == "https://vidara.to/api/stream", posts[0]
    assert body["filecode"] == "ZD8Q6C28OpPsY", body
    assert body["device"] == "android" and isinstance(body["codecs"], list), body
    assert pick == "streaming_url", pick
    assert A.post_candidates("https://vidara.to/") == []
    assert A.post_candidates("https://www.youtube.com/watch?v=abc") == []

    seen = {}
    saved = A.net.http_fetch

    class _Resp:
        status = 200
        headers = {"Content-Type": "application/json"}

        def read(self, n=None):
            return ('{"streaming_url":"https://cdn.example/master.m3u8?token=abc",'
                    '"title":"x","subtitles":null}').encode()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_fetch(target, timeout=20, headers=None, method=None, limit=0, data=None):
        seen["target"] = target
        seen["headers"] = headers or {}
        seen["data"] = data
        return _Resp()

    A.net.http_fetch = fake_fetch
    try:
        rows = A.run("https://vidara.to/v/ZD8Q6C28OpPsY", 2.5, 5.0)
    finally:
        A.net.http_fetch = saved
    assert rows, "the post probe did not run"
    facts = rows[0][1]
    assert facts["post"] is True, facts
    assert facts["media"] == "https://cdn.example/master.m3u8?token=abc", facts["media"]
    assert facts["status"] == 200 and facts["kind"] == "json", facts
    assert b"ZD8Q6C28OpPsY" in (seen.get("data") or b""), seen.get("data")
    assert "vidara.to" in (seen.get("headers") or {}).get("Referer", ""), seen.get("headers")
    return "the post body carries the id and the answer's streaming_url is the media"


def t_a_dead_player_api_is_not_a_dead_end():
    """When the site's own api refuses, the probe says so in the block, the cascade ends
    with the honest line, and nothing hands a bad url to the download."""
    saved = {"probe": B.ydl_probe, "page": B.page_routes, "gallery": B.gallery_resolve,
             "generic": B._probe_generic, "api": B.apiprobe.run, "read": B.pageproxy.read,
             "memo": B._memo_read, "memo_w": B._memo_write, "deep": dict(B.DEEP_DIAG)}

    async def probe(target, *a, **k):
        return None

    def page(url, deadline=None, headers=None, page=""):
        return {"title": "vidara", "dur": 0, "routes": [], "size": 46000, "head": "<html>",
                "initials": False, "sources": 0, "script": 20, "gate": "",
                "player": "jwplayer", "page": "<html>jwplayer</html>"}

    async def gallery(u, timeout=0, **k):
        return ([], 0.0)

    async def generic(u):
        return None

    def api(url, timeout=2.5, budget=4.0):
        return [("/api/stream", {"path": "/api/stream", "tpl": "/api/stream", "post": True,
                                 "status": 403, "bytes": 12, "kind": "json", "hint": False,
                                 "media": "", "error": "", "ms": 30})]

    B.ydl_probe = probe
    B.page_routes = page
    B.gallery_resolve = gallery
    B._probe_generic = generic
    B.apiprobe.run = api
    B.pageproxy.read = lambda *a, **k: ("", None)
    B._memo_read = lambda: {}
    B._memo_write = lambda *a, **k: None
    B.DEEP_DIAG["on"] = True          # the api probe lives behind this switch
    try:
        diag = {}
        link, how, _tried, raw = asyncio.run(asyncio.wait_for(
            B.resolve_media("https://vidara.to/v/ZD8Q6C28OpPsY", "vidara", None, diag), 90))
        assert link is None and how == "", (link, how)
        assert any(k.startswith("api:") for k in diag), diag
        api_line = [v for k, v in diag.items() if k.startswith("api:")][0]
        assert "٤٠٣" in api_line or "403" in api_line, api_line
        code = F.classify(raw if isinstance(raw, str) else "", "error", diag)
        assert code == "F-17", (code, diag)
        line = "❌ %s · %s" % (code, F.sentence(code))
        assert "\n" not in line, line
        block = F.detail_block(code, "", "vidara.to", "b", "yt-dlp", lanes=diag)
        assert "api:/api/stream" in block, block
    finally:
        B.ydl_probe = saved["probe"]
        B.page_routes = saved["page"]
        B.gallery_resolve = saved["gallery"]
        B._probe_generic = saved["generic"]
        B.apiprobe.run = saved["api"]
        B.pageproxy.read = saved["read"]
        B._memo_read = saved["memo"]
        B._memo_write = saved["memo_w"]
        B.DEEP_DIAG.clear()
        B.DEEP_DIAG.update(saved["deep"])
    return "a refused player api is named in the block and ends as F-17"


def t_the_link_route_only_for_big_files():
    """Nothing goes up for a file the chat can take, and the threshold keeps headroom
    under Telegram's 50 MB so a header never pushes a part over."""
    import upbox as U
    assert U.LINK_AT < 50 * 1024 * 1024, U.LINK_AT
    assert U.LINK_AT >= 40 * 1024 * 1024, U.LINK_AT
    small = os.path.join(TMP, "small.bin")
    with open(small, "wb") as fh:
        fh.write(b"x" * 1024)
    called = []
    saved = U.HOSTS
    U.HOSTS = (("fake", lambda p: called.append(p) or (True, "https://x/y", 0, "")),)
    try:
        got = U.upload(small)
    finally:
        U.HOSTS = saved
    assert got["ok"] is False and "أصغر" in got["reason"], got
    assert not called, "a small file was uploaded"
    os.remove(small)
    return "under the threshold nothing leaves the phone"


def t_the_second_host_is_the_fallback():
    """gofile first, filebin when it fails, and a failure that names both reasons: one
    outage is not a dead end, and a failure is never silent."""
    import upbox as U
    path = os.path.join(TMP, "big.bin")
    with open(path, "wb") as fh:
        fh.truncate(U.LINK_AT + 1024)
    order = []

    def bad(p):
        order.append("gofile")
        return False, "", 0, "gofile: no server offered"

    def good(p):
        order.append("filebin")
        return True, "https://filebin.net/x/big.bin", time.time() + 7 * 86400, ""

    saved = U.HOSTS
    U.HOSTS = (("gofile.io", bad), ("filebin.net", good))
    try:
        got = U.upload(path)
        assert got["ok"] and got["host"] == "filebin.net", got
        assert order == ["gofile", "filebin"], order
        text = U.link_message(path, got)
        lines = text.split("\n")
        assert len(lines) == 3, text
        assert "big.bin" in lines[0] and "MB" in lines[0], lines[0]
        assert "ينفع لحد" in lines[0], lines[0]
        assert lines[1] == "https://filebin.net/x/big.bin", lines[1]
        assert "مفتوح لأي حد" in lines[2], lines[2]
        # both dead: the message says so with both reasons, and no link
        U.HOSTS = (("gofile.io", bad), ("filebin.net", bad))
        dead = U.upload(path)
        assert not dead["ok"] and "gofile" in dead["reason"], dead
        msg = U.too_big_message(path, dead["reason"])
        assert "فشل" in msg and "MB" in msg and "https://" not in msg, msg
    finally:
        U.HOSTS = saved
        os.remove(path)
    return "gofile then filebin, the link on its own line, both reasons when both fail"


def t_the_upload_body_is_built_right():
    """The multipart envelope, the length, and the guard: a 60 MB file is streamed off
    disk, never held in memory, and the address check still runs first."""
    path = os.path.join(TMP, "up.bin")
    with open(path, "wb") as fh:
        fh.truncate(3 * 1024 * 1024)
    seen = {}
    saved = N._OPENER
    saved_peer = N._peer_problem

    class _Opener:
        def open(self, req, timeout=None):
            body = req.data
            chunks, total = [], 0
            while True:
                piece = body.read(65536)
                if not piece:
                    break
                chunks.append(piece)
                total += len(piece)
            seen["body"] = b"".join(chunks)
            seen["total"] = total
            seen["headers"] = {k.lower(): v for k, v in req.header_items()}
            seen["method"] = req.get_method()
            seen["url"] = req.full_url
            return _FakeResp(b'{"status":"ok"}')

    N._OPENER = _Opener()
    N._peer_problem = lambda resp: ""
    try:
        out = N.upload_file("https://93.184.216.34/contents/uploadfile", path,
                            field="file", filename="up.bin")
    finally:
        N._OPENER = saved
        N._peer_problem = saved_peer
    assert seen["method"] == "POST" and seen["url"].startswith("https://93.184.216.34"), seen
    assert seen["total"] == int(seen["headers"]["content-length"]), (
        seen["total"], seen["headers"].get("content-length"))
    assert seen["headers"]["content-type"].startswith("multipart/form-data; boundary="), \
        seen["headers"]["content-type"]
    body = seen["body"]
    assert b'name="file"; filename="up.bin"' in body, body[:200]
    assert body.rstrip().endswith(b"--"), body[-40:]
    assert len(body) == os.path.getsize(path) + (seen["total"] - os.path.getsize(path)), "length"
    assert out == b'{"status":"ok"}', out

    # a link-local address is refused before the file is read
    try:
        N.upload_file("http://169.254.169.254/x", path)
        raise AssertionError("an upload to a link-local address was attempted")
    except ValueError:
        pass
    os.remove(path)
    return "streamed multipart, honest Content-Length, guard first"


def t_a_big_result_sends_a_link_not_a_failure():
    """The finished-file path: over the threshold the chat gets the link line, and a
    failed upload never pretends the file was sent."""
    import upbox as U
    sent = []
    saved_upload = U.upload
    saved_at = U.LINK_AT

    class _Msg:
        async def reply_text(self, text, **k):
            sent.append(text)

        async def reply_document(self, **k):
            sent.append("DOCUMENT")

        async def reply_voice(self, **k):
            sent.append("VOICE")

    class _Update:
        effective_message = _Msg()

    path = os.path.join(TMP, "res.bin")
    with open(path, "wb") as fh:
        fh.truncate(U.LINK_AT + 2048)
    try:
        U.upload = lambda p: {"ok": True, "url": "https://gofile.io/d/abc",
                              "host": "gofile.io", "size": os.path.getsize(p),
                              "expires_at": time.time() + 10 * 86400}
        asyncio.run(B.send_result(_Update(), path, "caption"))
        assert len(sent) == 1 and "https://gofile.io/d/abc" in sent[0], sent
        assert "DOCUMENT" not in sent, sent
        assert sent[0].split("\n")[1] == "https://gofile.io/d/abc", sent[0]
        # the upload fails but the chat can still take it: the file goes through
        sent.clear()
        U.upload = lambda p: {"ok": False, "reason": "gofile: down · filebin: down"}
        asyncio.run(B.send_result(_Update(), path, "caption"))
        assert sent == ["DOCUMENT"], sent
        # over the chat limit and the upload failed: say so, never a silent drop
        sent.clear()
        with open(path, "wb") as fh:
            fh.truncate(B.MAX_OUT + 2048)
        asyncio.run(B.send_result(_Update(), path, "caption"))
        assert len(sent) == 1 and "DOCUMENT" not in sent, sent
        assert "فشل" in sent[0] and "down" in sent[0], sent[0]
        # under the threshold nothing is uploaded and the file goes through the chat
        sent.clear()
        U.upload = lambda p: (_ for _ in ()).throw(AssertionError("uploaded a small file"))
        with open(path, "wb") as fh:
            fh.write(b"x" * 2048)
        asyncio.run(B.send_result(_Update(), path, "caption"))
        assert sent == ["DOCUMENT"], sent
    finally:
        U.upload = saved_upload
        U.LINK_AT = saved_at
        os.remove(path)
    return "a link for a big file, a real reason when it fails, the chat for a small one"


def t_the_parts_go_out_in_order_and_are_cleaned_up():
    """Both hosts refused: the file arrives in parts under the cap, named so they order
    in his chat, with a line when the last one has gone, and nothing left on the disk.
    A part that will not go is named rather than dropped."""
    import upbox as U
    sent = []
    saved_split = U.split
    saved = {k: getattr(B, k) for k in ("FFMPEG", "FFPROBE")}
    parts_dir = os.path.join(TMP, "parts_check")
    os.makedirs(parts_dir, exist_ok=True)
    src = os.path.join(TMP, "whole.mp4")
    with open(src, "wb") as fh:
        fh.truncate(B.MAX_OUT + 4096)
    parts = []
    for i in range(2):
        p = os.path.join(parts_dir, "part_%03d.mp4" % i)
        with open(p, "wb") as fh:
            fh.write(b"p" * 4096)
        parts.append(p)

    class _Msg:
        async def reply_text(self, text, **k):
            sent.append(("text", text))

        async def reply_document(self, **k):
            sent.append(("doc", k.get("filename"), k.get("caption"), k["document"].name))

        async def reply_voice(self, **k):
            sent.append(("voice", k.get("caption")))

    class _Update:
        effective_message = _Msg()

    U.split = lambda *a, **k: {"ok": True, "parts": parts, "sizes": [4096, 4096],
                               "durations": [10.0, 10.0]}
    try:
        ok, why = asyncio.run(B.send_parts(_Update(), src, "اتضغط ✅"))
        assert ok and why == "", (ok, why)
        docs = [row for row in sent if row[0] == "doc"]
        assert len(docs) == 2, sent
        assert "جزء ١ من ٢" in docs[0][1] and "whole" in docs[0][1], docs[0][1]
        assert "جزء ٢ من ٢" in docs[1][1], docs[1][1]
        assert "اتضغط ✅" in docs[0][2] and "جزء ١ من ٢" in docs[0][2], docs[0][2]
        assert docs[0][3].endswith("part_000.mp4") and docs[1][3].endswith("part_001.mp4"), docs
        closing = [row[1] for row in sent if row[0] == "text"]
        assert len(closing) == 1 and "وصلت كل الأجزاء" in closing[0], closing
        assert "جزء ٢ من ٢" in closing[0], closing[0]
        for p in parts:
            assert not os.path.exists(p), "a part was left on the disk: %s" % p

        # a part that will not go is named, and the others are still sent
        sent.clear()
        os.makedirs(parts_dir, exist_ok=True)
        parts2 = []
        for i in range(2):
            p = os.path.join(parts_dir, "part_%03d.mp4" % i)
            with open(p, "wb") as fh:
                fh.write(b"p" * 4096)
            parts2.append(p)
        U.split = lambda *a, **k: {"ok": True, "parts": parts2, "sizes": [4096, 4096],
                                   "durations": [10.0, 10.0]}

        class _Bad(_Msg):
            async def reply_document(self, **k):
                if "جزء ١ من ٢" in k.get("filename", ""):
                    raise RuntimeError("telegram said no")
                await _Msg.reply_document(self, **k)

        class _BadUpdate:
            effective_message = _Bad()

        saved_tries = B._retry_net
        B._retry_net = _one_try(saved_tries)
        try:
            ok, why = asyncio.run(B.send_parts(_BadUpdate(), src, "cap"))
        finally:
            B._retry_net = saved_tries
        assert ok is False and why == "", (ok, why)
        texts = [row[1] for row in sent if row[0] == "text"]
        assert len(texts) == 1 and "جزء ١ من ٢" in texts[0], texts
        assert "جرّب تاني" in texts[0], texts[0]
        for p in parts2:
            assert not os.path.exists(p), "a part was left on the disk: %s" % p

        # nothing at all: a plain line with a next step, not a stack of them
        sent.clear()
        U.split = lambda *a, **k: {"ok": False, "reason": "الملف مش صوت ولا فيديو"}
        ok, why = asyncio.run(B.send_parts(_Update(), src, "cap"))
        assert ok is False and "مش صوت" in why, (ok, why)
        assert not sent, sent
    finally:
        U.split = saved_split
        for k, v in saved.items():
            setattr(B, k, v)
        shutil.rmtree(parts_dir, ignore_errors=True)
        if os.path.exists(src):
            os.remove(src)
    return "two parts in order, the last one announced, the disk clean, a bad part named"


def _one_try(real):
    """The real retry with a single attempt, so a test does not wait three times."""
    async def go(make, tries=3, pause=1.5):
        return await real(make, tries=1, pause=0)

    return go


def t_a_part_over_the_cap_is_cut_again():
    """A stream copy cuts on keyframes, so a part can come out over the cap. The sizes
    are measured and the cut is made smaller until every part fits."""
    import upbox as U
    work = os.path.join(TMP, "retry_split")
    os.makedirs(work, exist_ok=True)
    src = os.path.join(TMP, "retry_src.mp4")
    with open(src, "wb") as fh:
        fh.truncate(60 * 1024 * 1024)
    log = os.path.join(work, "calls.txt")
    ff = os.path.join(work, "fake_ffmpeg.py")
    fp = os.path.join(work, "fake_ffprobe.py")
    ff_src = f"""#!{sys.executable}
import sys
a = sys.argv[1:]
seg = int(a[a.index('-segment_time') + 1])
open({log!r}, 'a').write('%d\\n' % seg)
pat = a[-1]
for n in range(4):
    open(pat % n, 'wb').write(b'y' * (seg * 1024 * 1024))
"""
    fp_src = f"""#!{sys.executable}
import sys, json
p = sys.argv[-1]
d = 600.0 if p.endswith('retry_src.mp4') else 60.0
print(json.dumps({{'format': {{'duration': str(d)}},
                 'streams': [{{'codec_type': 'video', 'codec_name': 'h264'}}]}}))
"""
    with open(ff, "w") as fh:
        fh.write(ff_src)
    with open(fp, "w") as fh:
        fh.write(fp_src)
    os.chmod(ff, 0o755)
    os.chmod(fp, 0o755)
    try:
        got = U.split(src, ff, fp, 4 * 1024 * 1024, os.path.join(work, "out"))
        assert got.get("ok"), got
        segs = [int(x) for x in open(log).read().split()]
        assert len(segs) >= 2, segs
        assert segs[1] < segs[0], "the cut was not made smaller: %s" % segs
        assert max(got["sizes"]) <= 4 * 1024 * 1024, got["sizes"]
        assert len(got["parts"]) == 4, got["parts"]
        U.cleanup(got["parts"])
        for p in got["parts"]:
            assert not os.path.exists(p), p
        # a document is not media: a clear reason, never a crash
        doc = os.path.join(TMP, "doc.bin")
        with open(doc, "wb") as fh:
            fh.truncate(60 * 1024 * 1024)
        bad = U.split(doc, ff, B.FFPROBE, 4 * 1024 * 1024, os.path.join(work, "out2"))
        os.remove(doc)
    finally:
        shutil.rmtree(work, ignore_errors=True)
        if os.path.exists(src):
            os.remove(src)
    assert bad.get("ok") is False and bad.get("reason"), bad
    return "the cut shrank %s and every part fits" % segs


def t_the_download_lane_takes_the_link_and_the_parts():
    """The lane he actually hit the limit on: a big download goes to a link with the
    quality buttons still on it, parts when no host takes it, and a reason only when
    both are gone."""
    saved = {"hist": B.dl_history_add, "grab": B._grab, "probe": B.probe,
             "upload": B.upbox.upload, "parts": B.send_parts}
    rows = []
    d = os.path.join(TMP, "lane_big")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    big = os.path.join(d, "big.mp4")
    with open(big, "wb") as fh:
        fh.truncate(B.MAX_OUT + 4096)

    async def fake_probe(path):
        return {"width": 1280, "height": 720, "duration": 600.0,
                "size": os.path.getsize(path)}

    async def fake_grab(*a, **k):
        return big, None

    class Msg:
        def __init__(self):
            self.said = []
            self.markup = []

        async def edit_text(self, text, *a, **k):
            self.said.append(text)
            self.markup.append(k.get("reply_markup"))
            return self

        async def reply_video(self, *a, **k):
            self.said.append("VIDEO")
            return self

        async def reply_audio(self, *a, **k):
            self.said.append("AUDIO")
            return self

    def upd():
        return type("U", (), {"callback_query": None, "effective_message": Msg()})()

    ctx = type("C", (), {"user_data": {}})()
    job = {"uid": UID, "link": {"url": "https://vidara.to/v/x", "title": "t",
                                "site": "vidara", "dur": 600.0}, "want": "v"}
    try:
        B.dl_history_add = lambda *a, **k: rows.append((a, k))
        B._grab = fake_grab
        B.probe = fake_probe

        # a host takes it: the link, and the quality buttons are still there
        B.upbox.upload = lambda p: {"ok": True, "url": "https://gofile.io/d/big",
                                    "host": "gofile.io", "size": os.path.getsize(p),
                                    "expires_at": time.time() + 10 * 86400}
        status = Msg()
        asyncio.run(B._download_and_send(upd(), ctx, job, status, d, 21))
        line = status.said[-1]
        assert line.split("\n")[1] == "https://gofile.io/d/big", line
        assert "ينفع لحد" in line.split("\n")[0], line
        assert status.markup[-1] is not None, "the quality buttons were dropped"
        assert status.markup[-1].inline_keyboard, "the quality buttons were dropped"
        assert "VIDEO" not in status.said and "AUDIO" not in status.said, status.said
        assert rows[-1][1].get("note") == "link", rows[-1:]

        # no host takes it: parts, and the buttons ride on the closing line
        B.upbox.upload = lambda p: {"ok": False, "reason": "gofile: down · filebin: down"}
        asked = {}

        async def fake_parts(update, path, caption, as_voice=False, markup=None, take_lock=True):
            asked.update({"path": path, "caption": caption, "as_voice": as_voice,
                          "markup": markup, "take_lock": take_lock})
            return True, ""

        B.send_parts = fake_parts
        status = Msg()
        asyncio.run(B._download_and_send(upd(), ctx, job, status, d, 22))
        assert asked.get("path") == big, asked
        assert asked.get("take_lock") is False, "the lane already holds the slot: %r" % asked
        assert asked.get("markup") is not None and asked["markup"].inline_keyboard, asked
        assert "خلص" in status.said[-1], status.said
        assert rows[-1][1].get("note") == "parts", rows[-1:]

        # nothing at all: one line with both reasons and a next step
        async def no_parts(*a, **k):
            return False, "مش قادر أقسّم الملف"

        B.send_parts = no_parts
        status = Msg()
        asyncio.run(B._download_and_send(upd(), ctx, job, status, d, 23))
        said = status.said[-1]
        assert "فشل" in said and "down" in said and "مش قادر" in said, said
        assert "جرّب تاني" in said, said
        assert rows[-1][1].get("note") == "big", rows[-1:]
    finally:
        B.dl_history_add, B._grab, B.probe = saved["hist"], saved["grab"], saved["probe"]
        B.upbox.upload, B.send_parts = saved["upload"], saved["parts"]
        shutil.rmtree(d, ignore_errors=True)
    return "a link with the buttons, then parts, then one honest line"


def t_the_same_file_takes_the_link_without_the_local_server():
    """No local server: 80 MB is still over the chat limit, so it takes the link path
    exactly as it does today."""
    saved = {"upload": B.upbox.upload, "parts": B.send_parts, "grab": B._grab,
             "probe": B.probe, "hist": B.dl_history_add}
    d = os.path.join(TMP, "ceiling_off")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    big = os.path.join(d, "eighty.mp4")
    with open(big, "wb") as fh:
        fh.truncate(80 * 1024 * 1024)
    said = []

    class Msg:
        async def edit_text(self, text, *a, **k):
            said.append(("status", text))
            return self

        async def reply_text(self, text, *a, **k):
            said.append(("text", text))
            return self

        async def reply_video(self, *a, **k):
            said.append(("video",))
            return self

        async def reply_audio(self, *a, **k):
            said.append(("audio",))
            return self

        async def reply_document(self, **k):
            said.append(("doc",))
            return self

    async def fake_grab(*a, **k):
        return big, None

    async def fake_probe(path):
        return {"width": 1280, "height": 720, "duration": 600.0,
                "size": os.path.getsize(path)}

    async def no_parts(*a, **k):
        raise AssertionError("split a file the link should have taken")

    job = {"uid": UID, "link": {"url": "https://x/y", "title": "t", "site": "x",
                                "dur": 600.0}, "want": "v"}
    try:
        assert os.environ.get(B.LOCAL_API_ENV) in (None, ""), "the suite must run without it"
        assert B.MAX_OUT == 49 * 1024 * 1024, B.MAX_OUT
        assert B.upbox.LINK_AT == 45 * 1024 * 1024, B.upbox.LINK_AT
        B._grab, B.probe = fake_grab, fake_probe
        B.dl_history_add = lambda *a, **k: None
        B.send_parts = no_parts
        B.upbox.upload = lambda p: {"ok": True, "url": "https://gofile.io/d/eighty",
                                    "host": "gofile.io", "size": os.path.getsize(p),
                                    "expires_at": time.time() + 10 * 86400}
        upd = type("U", (), {"callback_query": None, "effective_message": Msg()})()
        asyncio.run(B._download_and_send(upd, type("C", (), {"user_data": {}})(), job,
                                         Msg(), d, 31))
        assert "video" not in [row[0] for row in said], said
        assert any("gofile.io/d/eighty" in str(row) for row in said), said
    finally:
        B.upbox.upload, B.send_parts = saved["upload"], saved["parts"]
        B._grab, B.probe = saved["grab"], saved["probe"]
        B.dl_history_add = saved["hist"]
        shutil.rmtree(d, ignore_errors=True)
    return "80 MB takes the link while the ceiling is 49 MB"


def t_a_big_file_goes_native_when_the_local_server_is_on():
    """With a local Bot API server the ceiling is 1900 MB, so the same 80 MB file is
    sent as a normal video and never touches a host or the splitter. Runs in a child
    process, because the ceiling is read once at import."""
    d = os.path.join(TMP, "ceiling_on")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    big = os.path.join(d, "eighty.mp4")
    with open(big, "wb") as fh:
        fh.truncate(80 * 1024 * 1024)
    code = """
import asyncio, json, os, sys
sys.path.insert(0, %r)
import bot as B
said = []


class Msg:
    async def edit_text(self, text, *a, **k):
        said.append(("status", text)); return self
    async def reply_text(self, text, *a, **k):
        said.append(("text", text)); return self
    async def reply_video(self, *a, **k):
        said.append(("video",)); return self
    async def reply_audio(self, *a, **k):
        said.append(("audio",)); return self
    async def reply_document(self, **k):
        said.append(("doc",)); return self


async def fake_grab(*a, **k):
    return %r, None


async def fake_probe(path):
    return {"width": 1280, "height": 720, "duration": 600.0, "size": os.path.getsize(path)}


def boom(*a, **k):
    raise AssertionError("uploaded to a file host")


async def boom_parts(*a, **k):
    raise AssertionError("split the file")


B._grab, B.probe = fake_grab, fake_probe
B.upbox.upload = boom
B.send_parts = boom_parts
B.dl_history_add = lambda *a, **k: None
job = {"uid": 0, "link": {"url": "https://x/y", "title": "t", "site": "x",
                          "dur": 600.0}, "want": "v"}
upd = type("U", (), {"callback_query": None, "effective_message": Msg()})()
asyncio.run(B._download_and_send(upd, type("C", (), {"user_data": {}})(), job, Msg(), %r, 32))
print("VERDICT " + json.dumps({"max_out_mb": B.MAX_OUT // 1048576,
                               "link_at_mb": B.upbox.LINK_AT // 1048576,
                               "said": [row[0] for row in said]}))
""" % (HERE, big, d)
    env = dict(os.environ)
    env[B.LOCAL_API_ENV] = "http://127.0.0.1:8081/bot"
    try:
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                             timeout=180, env=env)
        assert out.returncode == 0, (out.stderr or out.stdout)[-400:]
        line = [x for x in out.stdout.splitlines() if x.startswith("VERDICT ")][-1]
        got = json.loads(line[len("VERDICT "):])
        assert got["max_out_mb"] == 1900, got
        assert got["link_at_mb"] == 1850, got
        assert "video" in got["said"], got
        assert "text" not in got["said"] and "doc" not in got["said"], got
    finally:
        shutil.rmtree(d, ignore_errors=True)
    return "80 MB goes out as a video at a 1900 MB ceiling, no host, no split"


def t_a_button_is_acked_before_any_work():
    """The ack is the first thing on every button, and a late or refused ack must not
    stop the button from doing its job - that was a real failure on his phone."""
    from telegram.error import BadRequest
    events = []

    class Msg:
        async def reply_text(self, text, *a, **k):
            events.append("reply")
            return self

    class Q:
        data = "help:cmds"
        message = Msg()

        async def answer(self, *a, **k):
            events.append("answer")

    class QLate(Q):
        async def answer(self, *a, **k):
            events.append("answer")
            raise BadRequest("Query is too old and response timeout expired or "
                             "query ID is invalid")

    def run(q):
        events.clear()
        upd = type("U", (), {"callback_query": q})()
        ctx = type("C", (), {"user_data": {}})()
        asyncio.run(B.on_callback(upd, ctx))
        return list(events)

    got = run(Q())
    assert got[:2] == ["answer", "reply"], got
    # the answer came first, before a single line of work
    assert got[0] == "answer", got

    # the same press, answered too late: the work still happens, nothing raises
    late = run(QLate())
    assert late[0] == "answer" and "reply" in late, late

    # a second answer on the same press is swallowed by the shared helper
    class QTwice(Q):
        def __init__(self):
            self.calls = 0

        async def answer(self, *a, **k):
            self.calls += 1
            events.append("answer")
            if self.calls > 1:
                raise BadRequest("query is too old")

    twice = QTwice()
    asyncio.run(B.ack(twice))
    asyncio.run(B.ack(twice))
    assert twice.calls == 2 and events[-2:] == ["answer", "answer"], events

    # and the error handler keeps it to one log line: it never raises, so a rejected
    # answer cannot reach the polling loop
    class Ctx:
        error = BadRequest("Query is too old and response timeout expired")

    asyncio.run(B.on_error(type("U", (), {"effective_message": None})(), Ctx()))
    return "acked first, and a refused or repeated ack never stops the button"


def t_the_local_api_is_off_until_asked():
    """A local Bot API server only when the variable is set: the cloud default keeps the
    same base url, the same file url and local_mode off."""
    keys = (B.LOCAL_API_ENV, B.LOCAL_API_PATH_ENV, B.LOCAL_API_MODE_ENV)
    saved = {k: os.environ.get(k) for k in keys}
    for k in keys:
        os.environ.pop(k, None)
    try:
        cloud = B.build_app("123456:TESTTOKEN")
        assert cloud.bot.base_url.startswith("https://api.telegram.org/bot"), cloud.bot.base_url
        assert cloud.bot.base_file_url.startswith("https://api.telegram.org/file/bot"), \
            cloud.bot.base_file_url
        assert cloud.bot.local_mode is False, cloud.bot.local_mode

        os.environ[B.LOCAL_API_ENV] = "http://127.0.0.1:8081/bot"
        local = B.build_app("123456:TESTTOKEN")
        assert local.bot.base_url.startswith("http://127.0.0.1:8081/bot"), local.bot.base_url
        assert local.bot.base_file_url.startswith("http://127.0.0.1:8081/file/bot"), \
            local.bot.base_file_url
        # the address alone must not turn on local_mode: a server in Termux cannot
        # read a file:// path inside proot, so that stays a separate decision
        assert local.bot.local_mode is False, "local_mode came on with the address alone"
        os.environ[B.LOCAL_API_MODE_ENV] = "1"
        both = B.build_app("123456:TESTTOKEN")
        assert both.bot.local_mode is True, both.bot.local_mode
        assert both.bot.base_url.startswith("http://127.0.0.1:8081/bot"), both.bot.base_url
        os.environ.pop(B.LOCAL_API_MODE_ENV, None)

        # a bare host is enough: /bot and /file/bot are filled in
        os.environ[B.LOCAL_API_ENV] = "http://127.0.0.1:8081"
        bare = B.build_app("123456:TESTTOKEN")
        assert bare.bot.base_url.startswith("http://127.0.0.1:8081/bot"), bare.bot.base_url
        assert bare.bot.base_file_url.startswith("http://127.0.0.1:8081/file/bot"), \
            bare.bot.base_file_url
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return "cloud untouched when unset, localhost only when asked"


def t_a_termux_path_is_mapped_for_the_bot():
    """The server runs in Termux and the bot inside proot: the same file has two names,
    and unset must leave every path exactly as it arrived."""
    root = "/data/data/com.termux/files/usr/var/lib/proot-distro/installed-rootfs/ubuntu"
    key = B.LOCAL_API_PATH_ENV
    saved = os.environ.get(key)
    work = os.path.join(TMP, "pathmap")
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(os.path.join(work, "proot", "root", "tba"), exist_ok=True)
    real = os.path.join(work, "proot", "root", "tba", "f.mp4")
    with open(real, "wb") as fh:
        fh.write(b"video bytes")
    termux_side = os.path.join(work, "termux", "root", "tba", "f.mp4")

    class _File:
        file_path = termux_side

        async def download_to_drive(self, dest):
            raise AssertionError("pulled it over HTTP instead of copying the local file")

    try:
        os.environ.pop(key, None)
        assert B.map_api_path(termux_side) == termux_side, "unset changed a path"
        os.environ[key] = os.path.join(work, "termux") + ":" + os.path.join(work, "proot")
        assert B.map_api_path(termux_side) == real, B.map_api_path(termux_side)
        assert B.map_api_path(os.path.join(work, "termux")) == os.path.join(work, "proot")
        assert B.map_api_path("/etc/passwd") == "/etc/passwd", "a foreign path was touched"
        assert B.map_api_path("") == ""
        dest = os.path.join(work, "saved.mp4")
        asyncio.run(B.save_api_file(_File(), dest))
        assert open(dest, "rb").read() == b"video bytes", "the mapped file was not copied"
        # the real proot shape, with the root mapped to /
        os.environ[key] = root + ":"
        assert B.map_api_path(root + "/root/tba/f.mp4") == "/root/tba/f.mp4", \
            B.map_api_path(root + "/root/tba/f.mp4")
        assert B.map_api_path(root) == "/", B.map_api_path(root)
    finally:
        if saved is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = saved
        shutil.rmtree(work, ignore_errors=True)
    return "termux paths become proot paths, unset changes nothing"


def t_the_pool_is_parsed_clean():
    """A public list is text from the internet: only real addresses come out of it."""
    text = ("1.1.1.1:80\n\n# a comment\n1.1.1.1:80\nbad:port\n"
            "2.2.2.2:3128\n3.3.3.3:99999\n4.4.4.4:8080\r\nnot-an-ip:80\n")
    got = PL.parse_pool(text)
    assert got == ["1.1.1.1:80", "2.2.2.2:3128", "4.4.4.4:8080"], got
    assert PL.parse_pool("") == [] and PL.parse_pool(None) == []
    return "%d of the lines were addresses" % len(got)


def t_the_page_lane_takes_the_proxy_exit():
    """The bot's page lane uses an exit when the site refuses this host."""
    saved = {k: getattr(B, k) for k in ("ydl_probe", "page_routes", "gallery_resolve",
                                        "_probe_generic", "_memo_read", "_memo_write")}
    saved["read"] = PL.read

    async def probe(target, *a, **k):
        raise RuntimeError("ERROR: [xhamster] An extractor error has occurred.")

    def page(url, deadline=None, headers=None, page=""):
        return {"title": "xHamster", "dur": 0, "routes": [], "size": 341257,
                "head": "<html>", "initials": True, "sources": 0, "script": 20,
                "gate": "age", "page": "<html>window.initials</html>"}

    async def gallery(u, timeout=0, **k):
        return ([], 0.0)

    async def generic(u):
        return None

    async def media(target):
        return {"title": "clip", "duration": 30, "formats": []}

    def page_read(url, take, budget=0, report=None, keep=None):
        report.append({"proxy": "20.235.56.94:8080", "ok": True, "status": 200,
                       "bytes": 400000, "error": "", "gate": "", "initials": True,
                       "sources": 1, "script": 20, "head": "", "ms": 3700,
                       "validated": True, "routes": 1, "winner": True})
        return "20.235.56.94:8080", {"title": "xHamster", "dur": 0, "size": 400000,
                                     "page": GOOD_PAGE, "gate": "",
                                     "routes": [("hls", "https://cdn.example/x.m3u8")]}

    try:
        B.ydl_probe = probe
        B.page_routes = page
        B.gallery_resolve = gallery
        B._probe_generic = generic
        B._memo_read = lambda: {}
        B._memo_write = lambda *a, **k: None
        B._plain_ok = lambda u: True
        B._media_ok = lambda u, min_bytes=0: True
        PL.read = page_read
        diag = {}
        link, how, _tried, _raw = asyncio.run(asyncio.wait_for(
            B.resolve_media("https://xhamster.com/videos/xhf7GPD", "xhamster", None, diag), 60))
        assert link, (link, how, diag)
        assert how.startswith("proxy:"), how
        assert any(k.startswith("proxy:20.235") for k in diag), diag
    finally:
        B.ydl_probe = saved["ydl_probe"]
        B.page_routes = saved["page_routes"]
        B.gallery_resolve = saved["gallery_resolve"]
        B._probe_generic = saved["_probe_generic"]
        B._memo_read = saved["_memo_read"]
        B._memo_write = saved["_memo_write"]
        PL.read = saved["read"]
    return "the page lane took the exit and named it in the block"


MASTER_TEXT = ("#EXTM3U\n"
               "#EXT-X-STREAM-INF:PROGRAM-ID=1,AVERAGE-BANDWIDTH=1315675,BANDWIDTH=1586280,"
               "RESOLUTION=1280x720,CODECS=\"avc1.4d401f,mp4a.40.2\"\n720p.h264.mp4.m3u8\n"
               "#EXT-X-STREAM-INF:PROGRAM-ID=1,AVERAGE-BANDWIDTH=573128,BANDWIDTH=700000,"
               "RESOLUTION=854x480,CODECS=\"avc1.4d401e,mp4a.40.2\"\n480p.h264.mp4.m3u8\n"
               "#EXT-X-STREAM-INF:PROGRAM-ID=1,AVERAGE-BANDWIDTH=3607706,BANDWIDTH=4200000,"
               "RESOLUTION=1920x1080,CODECS=\"avc1.640028,mp4a.40.2\"\n1080p.h264.mp4.m3u8\n")


def t_a_master_gives_the_quality_card():
    """A page-lane master hands the tool one format, so the picker is read off the
    master itself: heights, rough sizes, and the variant each choice downloads."""
    saved = P._get_text
    base = "https://cdn.example/v/abc/_TPL_.h264.mp4.m3u8"
    try:
        P._get_text = lambda url, **k: MASTER_TEXT
        variants = P.master_variants(base)
        assert [v["h"] for v in variants] == [1080, 720, 480], variants
        assert variants[0]["url"].endswith("1080p.h264.mp4.m3u8"), variants[0]["url"]
        assert variants[0]["codec"] == "h264", variants[0]
        assert variants[0]["tbr"] == 3607706, variants[0]
        rec = {"url": base, "dur": 790.0, "fmts": []}
        B._add_master_qualities(rec, base)
        assert len(rec["fmts"]) == 3, rec["fmts"]
        assert rec["codec"] == "h264", rec.get("codec")
        assert set(rec["hls"]) == {"1080", "720", "480"}, rec["hls"]
        quals = B._quality_menu(rec)
        assert [q["k"] for q in quals][:3] == ["q1080", "q720", "q480"], quals
        assert quals[0]["t"] == "1080p", quals[0]
        assert quals[0]["size"] > quals[1]["size"] > 0, quals
        kb = B.kb_quals(quals, "j1")
        labels = [b.text for row in kb.inline_keyboard for b in row]
        assert labels[0].startswith("1080p · "), labels
        assert any(t.startswith("صوت MP3") for t in labels), labels
    finally:
        P._get_text = saved
    return "3 heights with sizes, first button %s" % quals[0]["t"]


def t_boot_does_not_load_what_only_one_feature_needs():
    """A 256 MB plan: the modules a link job never touches must not load at boot."""
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "def r():\n"
        "    for l in open('/proc/self/status'):\n"
        "        if l.startswith('VmRSS:'):\n"
        "            return int(l.split()[1]) / 1024.0\n"
        "    return 0.0\n"
        "base = r()\n"
        "import bot\n"
        "heavy = [m for m in ('openpyxl', 'numpy', 'edge_tts', 'fitz', 'pymupdf',\n"
        "                    'pytesseract', 'static_ffmpeg', 'qrcode') if m in sys.modules]\n"
        "print('%%.1f|%%.1f|%%s' %% (base, r(), ','.join(heavy)))\n"
    ) % HERE
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, (out.stderr or out.stdout)[-300:]
    base, after, heavy = out.stdout.strip().splitlines()[-1].split("|")
    assert not heavy, "these load at boot and a link job never uses them: %s" % heavy
    grew = float(after) - float(base)
    assert grew < 45, "import floor is %.1f MB, over the 45 MB budget" % grew
    return "boot floor %.1f MB (+%.1f over bare python)" % (float(after), grew)


def t_a_full_plan_is_one_line_not_a_dead_bot():
    """Memory above the guard: one Arabic line with a next step, and no download starts."""
    saved = {"rss": B._rss_mb, "grab": B._grab, "limit": B.RAM_LIMIT_MB,
             "hist": B.dl_history_add}
    started = {"grab": 0}

    async def fake_grab(*a, **k):
        started["grab"] += 1
        return None, ""

    class FakeMsg:
        def __init__(self):
            self.said = []

        async def edit_text(self, text, *a, **k):
            self.said.append(text)
            return self

    job = {"uid": UID, "link": {"url": "https://xhamster.com/videos/x", "title": "t",
                                "site": "xhamster", "dur": 60.0}, "want": "v"}
    status = FakeMsg()
    try:
        B.RAM_LIMIT_MB = 256
        B._rss_mb = lambda: 240.0
        B._grab = fake_grab
        B.dl_history_add = lambda *a, **k: None      # no rows in his real history
        assert B.ram_problem(), "240 MB of 256 should refuse a job"
        asyncio.run(B._download_and_send(None, None, job, status, TMP, 1))
        line = status.said[-1]
        assert "ذاكرة" in line, line
        assert any(ch in line for ch in "٠١٢٣٤٥٦٧٨٩"), "no Arabic-Indic digits: %r" % line
        assert "جرّب تاني" in line or "جرب تاني" in line, "no next step: %r" % line
        assert started["grab"] == 0, "the download started anyway"
        B._rss_mb = lambda: 60.0
        assert B.ram_problem() is None, "60 MB of 256 must not refuse a job"
    finally:
        B._rss_mb, B._grab, B.RAM_LIMIT_MB = saved["rss"], saved["grab"], saved["limit"]
        B.dl_history_add = saved["hist"]
    return "refused at 240/256 with one line, allowed at 60/256"


def t_a_job_that_crosses_the_line_mid_download_stops():
    """The guard reaches the yt-dlp child: it is killed, and he gets the line, not a crash."""
    saved = {k: getattr(B, k) for k in ("run_ydl_smart", "_ydl_site_args", "_rss_mb",
                                       "RAM_LIMIT_MB")}
    seen = {"asked": 0}

    async def fake_run(args, timeout, on_line=None, url="", should_stop=None):
        assert should_stop is not None, "the download path must pass the guard down"
        while should_stop():
            seen["asked"] += 1
            return 1, "", True
        return 0, "", False

    link = {"url": "https://cdn.example/v/abc.m3u8", "title": "t", "site": "x",
            "dur": 60.0, "hls": {"720": "https://cdn.example/v/abc_720.m3u8"}}
    outdir = os.path.join(TMP, "ramstop")
    shutil.rmtree(outdir, ignore_errors=True)
    os.makedirs(outdir, exist_ok=True)
    try:
        B.run_ydl_smart = fake_run
        B._ydl_site_args = lambda u: []
        B.RAM_LIMIT_MB = 256                  # 250 MB of 256 is over the guard
        B._rss_mb = lambda: 250.0
        path, err = asyncio.run(B._grab(link, "q720", outdir, 777, None))
    finally:
        B.run_ydl_smart = saved["run_ydl_smart"]
        B._ydl_site_args = saved["_ydl_site_args"]
        B._rss_mb = saved["_rss_mb"]
        B.RAM_LIMIT_MB = saved["RAM_LIMIT_MB"]
    assert path is None, path
    assert err and "ذاكرة" in err, err
    assert seen["asked"] == 1, seen
    return "child killed on the guard, line returned instead of a retry"


def t_the_proxy_pool_is_capped():
    """The pool is a list in memory: it keeps a bounded number of addresses."""
    assert PL.POOL_MAX <= 2000, PL.POOL_MAX
    saved = {"parse": PL.parse_pool, "write": PL._write_file}
    wrote = {"n": 0}

    def keep(name, text):
        wrote["n"] += 1

    try:
        PL.parse_pool = lambda text: ["10.0.0.%d:80" % i for i in range(PL.POOL_MAX * 3)]
        PL._write_file = keep                      # never touch the real pool on disk
        rows = PL.pool(refresh=True)
    finally:
        PL.parse_pool, PL._write_file = saved["parse"], saved["write"]
    assert wrote["n"] == 1, wrote
    assert len(rows) == PL.POOL_MAX, len(rows)
    return "pool capped at %d addresses" % PL.POOL_MAX



def t_the_memory_ceiling_is_read_not_guessed():
    """The ceiling comes from the box (cgroup, then meminfo), never from a constant."""
    saved = {k: getattr(B, k) for k in ("CGROUP_V2_MAX", "CGROUP_V1_MAX", "MEMINFO")}
    d = os.path.join(TMP, "ceiling")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    v2, v1, mi = (os.path.join(d, n) for n in ("memory.max", "memory.limit_in_bytes", "meminfo"))
    try:
        with open(v2, "w", encoding="utf-8") as fh:
            fh.write("1073741824\n")
        B.CGROUP_V2_MAX, B.CGROUP_V1_MAX, B.MEMINFO = v2, v1, mi
        mb, src = B._mem_ceiling_mb()
        assert (mb, src) == (1024, "memory.max"), (mb, src)

        with open(v2, "w", encoding="utf-8") as fh:
            fh.write("max\n")                       # v2 spells "no limit" as max
        with open(mi, "w", encoding="utf-8") as fh:
            fh.write("MemTotal:       2097152 kB\nMemFree: 1000 kB\n")
        mb, src = B._mem_ceiling_mb()
        assert (mb, src) == (2048, "MemTotal"), (mb, src)

        with open(v1, "w", encoding="utf-8") as fh:
            fh.write("9223372036854771712\n")       # the v1 "no limit" sentinel
        mb, src = B._mem_ceiling_mb()
        assert src == "MemTotal", (mb, src)

        B.CGROUP_V2_MAX = os.path.join(d, "missing")
        B.CGROUP_V1_MAX = os.path.join(d, "missing2")
        B.MEMINFO = os.path.join(d, "missing3")
        mb, src = B._mem_ceiling_mb()
        assert (mb, src) == (B.RAM_FALLBACK_MB, "fallback"), (mb, src)
    finally:
        for k, v in saved.items():
            setattr(B, k, v)
    assert B.RAM_LIMIT_FROM in ("memory.max", "memory.limit_in_bytes", "MemTotal",
                               "fallback", "RAM_LIMIT_MB"), B.RAM_LIMIT_FROM
    assert B.RAM_LIMIT_MB > 0, B.RAM_LIMIT_MB
    return "cgroup v2, meminfo and the sentinel all read; limit %d MB from %s" % (
        B.RAM_LIMIT_MB, B.RAM_LIMIT_FROM)



def t_a_loop_exists_before_polling():
    """Python 3.14 has no implicit loop; polling needs one installed first."""
    code = (
        "import asyncio, sys\n"
        "sys.path.insert(0, %r)\n"
        "import bot\n"
        "asyncio.set_event_loop(None)\n"
        "try:\n"
        "    asyncio.get_event_loop()\n"
        "    raise SystemExit('a loop existed, the check would prove nothing')\n"
        "except RuntimeError:\n"
        "    pass\n"
        "bot._ensure_event_loop()\n"
        "loop = asyncio.get_event_loop()\n"
        "bot._ensure_event_loop()\n"
        "print('ok' if asyncio.get_event_loop() is loop else 'replaced')\n"
    ) % HERE
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, (out.stderr or out.stdout)[-300:]
    assert out.stdout.strip().splitlines()[-1] == "ok", out.stdout[-200:]
    return "no current loop reproduced, guard installs one, second call keeps it"



def t_an_upload_failure_names_its_cause():
    """A failed upload retries once, then says which kind of failure it was."""
    saved = {"hist": B.dl_history_add, "grab": B._grab, "probe": B.probe}
    rows = []

    class TimedOut(Exception):
        pass

    class Msg:
        def __init__(self, fail_times):
            self.calls = 0
            self.fail_times = fail_times
            self.said = []

        async def reply_video(self, *a, **k):
            self.calls += 1
            if self.calls <= self.fail_times:
                raise TimedOut("timed out")
            return self

        async def reply_audio(self, *a, **k):
            return await self.reply_video()

        async def edit_text(self, text, *a, **k):
            self.said.append(text)
            return self

    d = os.path.join(TMP, "upload")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    clip = os.path.join(d, "clip.mp4")
    with open(clip, "wb") as fh:
        fh.write(b"x" * 4096)

    async def fake_probe(path):
        return {"width": 1280, "height": 720, "duration": 26.0, "size": 4096}

    async def fake_grab(*a, **k):
        return clip, None

    job = {"uid": UID, "link": {"url": "https://vt.tiktok.com/x", "title": "t", "site": "tiktok",
                                "dur": 26.0}, "want": "v"}
    try:
        B.dl_history_add = lambda *a, **k: rows.append((a, k))
        B._grab = fake_grab
        B.probe = fake_probe

        msg, status = Msg(1), Msg(0)                  # fails once, then succeeds
        upd = type("U", (), {"callback_query": None, "effective_message": msg})()
        ctx = type("C", (), {"user_data": {}})()
        asyncio.run(B._download_and_send(upd, ctx, job, status, d, 11))
        assert msg.calls == 2, msg.calls
        assert status.said and "خلص" in status.said[-1], status.said

        msg2, status2 = Msg(99), Msg(0)               # never succeeds
        upd2 = type("U", (), {"callback_query": None, "effective_message": msg2})()
        asyncio.run(B._download_and_send(upd2, type("C", (), {"user_data": {}})(), job,
                                         status2, d, 12))
        assert msg2.calls == 3, msg2.calls
        said = status2.said[-1]
        assert "النت" in said and "VPN" in said, said
        assert rows and rows[-1][1].get("note") == "upload:TimedOut", rows[-1:]
    finally:
        B.dl_history_add, B._grab, B.probe = saved["hist"], saved["grab"], saved["probe"]
    return "one retry on a network error, and the line names the cause"



def t_progress_is_read_not_invented():
    """Every number comes off the downloader; no total means no percentage."""
    line = "[download]  45.3% of ~  121.55MiB at    2.34MiB/s ETA 00:38"
    hit = B._DL_LINE.search(line)
    assert hit, "yt-dlp's own progress line did not parse: %r" % line
    pct = float(hit.group(1))
    total = float(hit.group(2)) * B._DL_UNITS.get(hit.group(3), 1)
    speed = float(hit.group(4)) * B._DL_UNITS.get(hit.group(5), 1)
    assert abs(pct - 45.3) < 0.01, pct
    assert abs(total / 1048576.0 - 121.55) < 0.01, total
    assert abs(speed / 1048576.0 - 2.34) < 0.01, speed
    assert B._eta_secs(hit.group(6)) == 38, hit.group(6)
    assert B._eta_secs("01:00:38") == 3638, "an hour-long ETA"
    shown = B._prog_line(pct, total * pct / 100.0, total, speed, 38)
    assert "٤٥٪" in shown and "من" in shown and "/ث" in shown, shown
    assert "فاضل" in shown, shown
    # the site does not say how big it is: bytes and speed, never a made-up bar
    unknown = B._prog_line(None, 12.5 * 1048576.0, 0, 1.1 * 1048576.0)
    assert "٪" not in unknown and "١٢.٥" in unknown and "/ث" in unknown, unknown
    first = B._prog_line(None, 3 * 1048576.0, 0, 0)
    assert "٪" not in first and "ميجا" in first, first
    return "real fields off yt-dlp's line, no percentage without a total"


def t_progress_falls_back_to_the_bytes_on_disk():
    """No total from the site: bytes on disk, and the disk goes quiet once a percent shows."""
    d = os.path.join(TMP, "diskprog")
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    part = os.path.join(d, "lnk_1.mp4.part")

    class Live:
        def __init__(self):
            self.last, self.said = "", []

        async def say(self, text, force=False):
            self.last = text
            self.said.append(text)

    async def go():
        saved = B.PROGRESS_EVERY
        B.PROGRESS_EVERY = 0.05
        live = Live()
        task = asyncio.create_task(B._disk_progress(d, "lnk_1.", live))
        try:
            for step in range(3):
                with open(part, "ab") as fh:
                    fh.write(b"\0" * (2 * 1024 * 1024))
                await asyncio.sleep(0.65)          # the watcher's own floor is one second
            said_while_unknown = list(live.said)
            live.last = "بنزّل... ٤٥٪ ⏳"          # a real percentage took over the message
            before = len(live.said)
            with open(part, "ab") as fh:
                fh.write(b"\0" * (2 * 1024 * 1024))
            await asyncio.sleep(1.3)
            return said_while_unknown, len(live.said) - before
        finally:
            task.cancel()
            B.PROGRESS_EVERY = saved

    said, after = asyncio.run(go())
    assert said, "the disk watcher never spoke while the size was unknown"
    assert not any("٪" in t for t in said), "it invented a percentage: %r" % said
    assert any("ميجا" in t for t in said), said
    assert after == 0, "the disk watcher kept overwriting a real percentage (%d edits)" % after
    return "bytes on disk when the site hides the size, silent once a percent arrives"


def t_progress_edits_are_throttled_and_never_break_the_job():
    """One edit per window, a refused edit mutes the ticker, and the text stays honest."""
    class Status:
        def __init__(self, fail=False):
            self.said, self.fail = [], fail

        async def edit_text(self, text, *a, **k):
            if self.fail:
                raise RuntimeError("Too Many Requests: retry after 7")
            self.said.append(text)
            return self

    async def run():
        st = Status()
        live = B._Live(st, every=0.0)
        for _ in range(3):
            await live.say("بنزّل... ١٠٪ ⏳")
        assert len(st.said) == 1, "the same text was edited %d times" % len(st.said)
        tight = B._Live(st, every=30.0)
        await tight.say("بنزّل... ٢٠٪ ⏳")
        await tight.say("بنزّل... ٢١٪ ⏳")
        await tight.say("بنزّل... ٢٢٪ ⏳", force=True)
        assert len(st.said) == 3, st.said
        bad = Status(fail=True)
        muted = B._Live(bad, every=0.0)
        for _ in range(3):
            await muted.say("بنزّل... ٣٠٪ ⏳")      # must not raise
        assert muted.muted, "a refused edit did not mute the ticker"
        tick = Status()
        task = asyncio.create_task(B._upload_ticker(tick))
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert tick.said and "بنرفع" in tick.said[0], tick.said
        assert "٪" not in tick.said[0], "the upload drew a bar it cannot know: %r" % tick.said[0]
        return True

    assert asyncio.run(run())
    src = open(B.__file__, encoding="utf-8").read()
    assert "_watch_progress(state, status, label," in src, "the label is not passed through"
    assert 'label="بنزّل %s من %s"' in src, "a gallery item does not say which one it is"
    return "one edit per window, mute instead of raise, upload shows elapsed only"


def t_the_picked_height_is_the_file():
    """Choosing 720p downloads the 720p variant, not whatever happens to be biggest."""
    saved = {k: getattr(B, k) for k in ("run_ydl_smart", "_ydl_site_args")}
    seen = {}

    async def fake_run(args, timeout, on_line=None, url="", should_stop=None):
        seen["args"], seen["url"] = list(args), url
        out = args[args.index("-o") + 1] % {"ext": "mp4"}
        with open(out, "wb") as f:
            f.write(b"\0" * 1000)
        return 0, "", False

    base = "https://cdn.example/v/abc/_TPL_.h264.mp4.m3u8"
    link = {"url": base, "title": "t", "site": "xhamster", "dur": 790.0,
            "hls": {"1080": base.replace("_TPL_", "1080p"),
                    "720": base.replace("_TPL_", "720p")},
            "fmts": [{"h": 1080, "v": True, "a": True, "tbr": 3607.0, "size": 0}]}
    outdir = os.path.join(TMP, "pick720")
    shutil.rmtree(outdir, ignore_errors=True)
    os.makedirs(outdir, exist_ok=True)
    try:
        B.run_ydl_smart = fake_run
        B._ydl_site_args = lambda u: []
        path, err = asyncio.run(B._grab(link, "q720", outdir, 4242, None))
    finally:
        B.run_ydl_smart = saved["run_ydl_smart"]
        B._ydl_site_args = saved["_ydl_site_args"]
    assert path, err
    assert seen["url"] == link["hls"]["720"], seen["url"]
    assert "720p" in seen["args"][-1], seen["args"][-1]
    assert seen["args"][seen["args"].index("-f") + 1] == "b", seen["args"]
    return "the 720p variant is the one downloaded"


def _fake_brain_server(replies):
    """A local stand-in for the providers: one canned reply per request, in order."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n)
            seen.append({"path": self.path, "body": body,
                         "auth": self.headers.get("x-goog-api-key")
                         or self.headers.get("Authorization") or ""})
            code, payload = replies[min(len(seen) - 1, len(replies) - 1)]
            raw = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):  # keep the suite output clean
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen


def _oa_reply(text):
    return (200, {"choices": [{"message": {"content": text}}]})


def _gem_reply(text):
    return (200, {"candidates": [{"content": {"parts": [{"text": text}]}}]})


def t_brain_falls_through_a_spent_quota():
    """A 429 on the first tier answers from the second, instead of leaving him with nothing."""
    import brain as BR
    srv, seen = _fake_brain_server([(429, {"error": "rate limit"}), _oa_reply("من التاني")])
    saved = (BR._FETCH, BR.LAST_USED)
    try:
        BR.configure(B.WORK, None)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        provs = ({"name": "one", "kind": "openai", "url": base + "/one", "env": "", "model": "m1"},
                 {"name": "two", "kind": "openai", "url": base + "/two", "env": "", "model": "m2"})
        out = BR.chat("sys", "user", timeout=10, providers=provs)
        assert out == "من التاني", out
        assert BR.LAST_USED == "two", BR.LAST_USED
        assert [x["path"] for x in seen] == ["/one", "/two"], seen
    finally:
        srv.shutdown()
        BR.configure(B.WORK, saved[0])
        BR.LAST_USED = saved[1]
    return "429 on tier one, answer from tier two"


def t_brain_all_spent_says_limit():
    """When every tier is spent the caller gets 'limit', which the bot turns into the retry line."""
    import brain as BR
    srv, _seen = _fake_brain_server([(429, {"error": "quota"})])
    saved = BR._FETCH
    try:
        BR.configure(B.WORK, None)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        provs = ({"name": "one", "kind": "openai", "url": base + "/1", "env": "", "model": "m"},
                 {"name": "two", "kind": "openai", "url": base + "/2", "env": "", "model": "m"})
        try:
            BR.chat("s", "u", timeout=10, providers=provs)
        except RuntimeError as e:
            assert str(e) == "limit", e
        else:
            raise AssertionError("a spent chain answered anyway")
    finally:
        srv.shutdown()
        BR.configure(B.WORK, saved)
    return "every tier spent -> limit"


def t_brain_gemini_shape_and_key_header():
    """Gemini answers in its own shape and takes its key in x-goog-api-key, not a bearer."""
    import brain as BR
    srv, seen = _fake_brain_server([_gem_reply("من جوجل")])
    saved = BR._FETCH
    os.environ["GEMINI_API_KEY"] = "AIzaTESTKEY"
    try:
        BR.configure(B.WORK, None)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        provs = ({"name": "gemini", "kind": "gemini", "url": base + "/{model}:generateContent",
                  "env": "GEMINI_API_KEY", "model": "gem-x"},)
        out = BR.chat("sys", "user", timeout=10, providers=provs)
        assert out == "من جوجل", out
        assert seen[0]["path"] == "/gem-x:generateContent", seen[0]["path"]
        assert seen[0]["auth"] == "AIzaTESTKEY", seen[0]["auth"]
        sent = json.loads(seen[0]["body"])
        assert sent["contents"][0]["parts"][0]["text"] == "user", sent
        assert sent["systemInstruction"]["parts"][0]["text"] == "sys", sent
    finally:
        os.environ.pop("GEMINI_API_KEY", None)
        srv.shutdown()
        BR.configure(B.WORK, saved)
    return "gemini url, header and body shape"


def t_brain_key_is_stored_privately_and_used():
    """A pasted key lands in the store at 0600 and is picked up without a restart."""
    import brain as BR
    saved = BR._KEYS_FILE
    path = os.path.join(TMP, "brain_keys.json")
    try:
        BR.configure(TMP, None)
        assert BR.save_key("groq", "gsk_TEST") is True
        assert os.stat(path).st_mode & 0o777 == 0o600, oct(os.stat(path).st_mode)
        prov = {"name": "groq", "kind": "openai", "url": "http://x/y", "env": "GROQ_API_KEY"}
        os.environ.pop("GROQ_API_KEY", None)
        assert BR._key(prov) == "gsk_TEST", BR._key(prov)
        os.environ["GROQ_API_KEY"] = "gsk_ENV"
        assert BR._key(prov) == "gsk_ENV", "an env key must win over the stored one"
        os.environ.pop("GROQ_API_KEY", None)
        assert BR.save_key("groq", "") is False
        assert BR._key(prov) == "", "deleting the key must leave nothing behind"
    finally:
        os.environ.pop("GROQ_API_KEY", None)
        for f in (path, path + ".tmp"):
            try:
                os.remove(f)
            except OSError:
                pass
        BR.configure(B.WORK, BR._FETCH)
        BR._KEYS_FILE = saved
    return "stored 0600, env wins, delete works"


def t_ai_ask_goes_through_the_chain():
    """The bot's own ai_ask is the chain, not the old single keyless endpoint."""
    import brain as BR
    srv, seen = _fake_brain_server([_oa_reply("رد من الموديل")])
    saved = BR._FETCH
    try:
        BR.configure(B.WORK, None)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        provs = ({"name": "one", "kind": "openai", "url": base + "/chat", "env": "", "model": "m"},)
        old = BR.PROVIDERS
        BR.PROVIDERS = provs
        try:
            assert B.ai_ask("sys", "user") == "رد من الموديل"
        finally:
            BR.PROVIDERS = old
        assert seen and seen[0]["path"] == "/chat", seen
    finally:
        srv.shutdown()
        BR.configure(B.WORK, saved)
    return "ai_ask asks the chain"


def t_xl_ops_come_from_the_chain_as_cell_edits():
    """The sheet op list is asked of the chain, and a cell-level edit survives the parse."""
    import brain as BR
    payload = {"ops": [{"op": "set_cell", "cell": "B4", "value": 12, "sheet": "البيانات"}]}
    saved = BR.chat
    try:
        BR.chat = lambda system, user, timeout=70: json.dumps(payload, ensure_ascii=False)
        ops = B.xl_model_ops("خلي B4 = 12", ["الكمية"], [["الكمية", 1]])
        assert ops == payload["ops"], ops
        assert "set_cell" in B.XL_SYSTEM and "sheet" in B.XL_SYSTEM
    finally:
        BR.chat = saved
    return "model op list parsed, set_cell allowed"


def t_av1_is_labelled_and_never_the_default():
    """An av1 master says so on every button, and h264 is the route taken first."""
    import xhdecipher as X
    saved = (P._get_text, X.urls_in)
    base = "https://cdn.example/v/abc/_TPL_.av1.mp4.m3u8"
    try:
        P._get_text = lambda url, **k: MASTER_TEXT.replace("avc1", "av01")
        rec = {"url": base, "dur": 100.0, "fmts": []}
        B._add_master_qualities(rec, base)
        assert rec["codec"] == "av1", rec.get("codec")
        quals = B._quality_menu(rec)
        assert quals[0]["t"] == "1080p (AV1)", quals[0]
        # both codecs on the page: h264 is the route the default comes from
        av1 = "https://c.example/x/_TPL_.av1.mp4"
        h264 = "https://c.example/x/_TPL_.h264.mp4"
        X.urls_in = lambda page, limit=0: [av1, h264]
        got = B.page_routes("https://example.test/v/1", time.time() + 3, None,
                            '<script>window.initials={"x": 1}</script>')
        tokens = [u for r, u in got["routes"] if r == "token"]
        assert tokens and tokens[0] == h264, tokens
    finally:
        P._get_text, X.urls_in = saved
    return "av1 labelled, h264 first"


def _fmt_book(name="fmt.xlsx"):
    """A tiny book with real formatting: a red row, a bold row, a formula, row heights."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill

    path = os.path.join(TMP, name)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "المخزن"
    ws.append(["الصنف", "الكمية", "السعر"])
    rows = [("أ", 1, 300), ("ب", 2, 100), ("ج", 3, 200)]
    for i, (n, q, pr) in enumerate(rows, start=2):
        ws.cell(row=i, column=1, value=n).font = Font(bold=(n == "ب"))
        ws.cell(row=i, column=2, value=q).fill = PatternFill(
            "solid", start_color="FF0000" if n == "ب" else "00FF00")
        c = ws.cell(row=i, column=3, value=pr)
        c.number_format = "#,##0.00"
        ws.cell(row=i, column=4, value="=B%d*C%d" % (i, i)).number_format = "0.000"
        ws.row_dimensions[i].height = 20 + i
    ws.column_dimensions["B"].width = 27
    wb.save(path)
    return path


def t_xl_sort_keeps_each_rows_own_formatting():
    """Sorting moves whole rows: the red row stays red, its number format and height too."""
    import openpyxl

    src = _fmt_book("sort_fmt.xlsx")
    out = os.path.join(TMP, "sort_fmt_out.xlsx")
    path, notes = B.xl_apply(src, [{"op": "sort", "by": "السعر", "desc": True}], out)
    wb = openpyxl.load_workbook(path)
    ws = wb["المخزن"]
    names = [ws.cell(row=r, column=1).value for r in range(2, 5)]
    assert names == ["أ", "ج", "ب"], names          # 300, 200, 100
    row_b = names.index("ب") + 2
    assert ws.cell(row=row_b, column=2).fill.start_color.rgb.endswith("FF0000"), \
        "the red fill did not travel with its row"
    assert ws.cell(row=row_b, column=1).font.bold, "the bold font did not travel with its row"
    assert ws.cell(row=row_b, column=3).number_format == "#,##0.00", \
        ws.cell(row=row_b, column=3).number_format
    assert ws.cell(row=row_b, column=4).number_format == "0.000"
    assert ws.cell(row=row_b, column=4).value == "=B4*C4", \
        "the formula did not follow its own row: %r" % (ws.cell(row=row_b, column=4).value,)
    assert ws.row_dimensions[row_b].height == 20 + 3, ws.row_dimensions[row_b].height
    assert ws.column_dimensions["B"].width == 27, "column width was lost"
    assert "58" not in str(notes), notes
    return "rows moved with fill, font, format, formula and height"


def t_xl_filter_keeps_formulas_and_format():
    """A kept row keeps its formula (pointing at itself) and its look; dropped rows go."""
    import openpyxl

    src = _fmt_book("filter_fmt.xlsx")
    out = os.path.join(TMP, "filter_fmt_out.xlsx")
    path, notes = B.xl_apply(src, [{"op": "filter", "column": "السعر",
                                    "gt": "150"}], out)
    wb = openpyxl.load_workbook(path)
    ws = wb["المخزن"]
    names = [ws.cell(row=r, column=1).value for r in range(2, ws.max_row + 1)
             if ws.cell(row=r, column=1).value]
    assert names == ["أ", "ج"], names
    assert ws.cell(row=2, column=2).fill.start_color.rgb.endswith("00FF00")
    assert ws.cell(row=2, column=3).number_format == "#,##0.00"
    return "kept rows kept their format, %d dropped" % (3 - len(names))


def t_xl_set_cell_keeps_the_cell_style():
    """A cell edit changes the value only: font, fill, number format and width stay."""
    import openpyxl

    src = _fmt_book("cell_fmt.xlsx")
    out = os.path.join(TMP, "cell_fmt_out.xlsx")
    path, notes = B.xl_apply(src, [{"op": "set_cell", "cell": "c3", "value": 77}], out)
    wb = openpyxl.load_workbook(path)
    ws = wb["المخزن"]
    cell = ws.cell(row=3, column=3)
    assert cell.value == 77, cell.value
    assert cell.number_format == "#,##0.00", cell.number_format
    assert ws.cell(row=3, column=2).fill.start_color.rgb.endswith("FF0000")
    assert ws.column_dimensions["B"].width == 27
    return "value changed, style untouched"


def t_xl_arabic_headers_and_digits():
    """«الكميه» finds «الكمية», and ١٢٣ is a number."""
    import openpyxl

    assert SC.norm_ar("الكمية") == SC.norm_ar("الكميه")
    assert SC.norm_ar("الكميّة") == SC.norm_ar("الكمية")
    assert SC.num_ar("١٢٣") == 123.0, SC.num_ar("١٢٣")
    assert SC.num_ar("1٬234") == 1234.0
    src = _fmt_book("ar.xlsx")
    wb = openpyxl.load_workbook(src)
    ws = wb["المخزن"]
    assert SC._find_col(ws, "الكميه") == 2
    assert SC._find_col(ws, "السعر") == 3
    return "taa/alef/tashkeel folded, arabic digits parsed"


def t_xl_cell_edit_parsed_from_arabic():
    """«خلي B2 = ١٢» is one cell edit, and a named sheet is honoured."""
    ops = SC.xl_parse_ar("خلي B2 = ١٢", ["الكمية"])
    assert ops == [{"op": "set_cell", "cell": "B2", "value": 12}], ops
    ops = SC.xl_parse_ar("خلي C4 = الكمية", [])
    assert ops and ops[0]["value"] == "الكمية", ops
    ops = SC.xl_parse_ar("امسح B7", [])
    assert ops == [{"op": "set_cell", "cell": "B7", "value": None}], ops
    ops = SC.xl_parse_ar("خلي B2 = 5 في شيت المخزن",
                         [], ["المخزن", "الخام"])
    assert ops and ops[0].get("sheet") == "المخزن", ops
    return "cell edit, delete cell, sheet name"


def t_xl_edit_only_the_named_sheet():
    """An op carrying a sheet name changes that sheet and leaves the other one alone."""
    import openpyxl

    src = os.path.join(TMP, "two.xlsx")
    wb = openpyxl.Workbook()
    a = wb.active
    a.title = "المخزن"
    a.append(["الصنف"])
    a.append(["أ"])
    b = wb.create_sheet("الخام")
    b.append(["الصنف"])
    b.append(["ب"])
    wb.save(src)
    out = os.path.join(TMP, "two_out.xlsx")
    path, _n = B.xl_apply(src, [{"op": "set_cell", "cell": "A2",
                                 "value": "تعديل",
                                 "sheet": "الخام"}], out)
    wb = openpyxl.load_workbook(path)
    assert wb["الخام"]["A2"].value == "تعديل"
    assert wb["المخزن"]["A2"].value == "أ"
    return "named sheet edited, the other untouched"


def t_sheet_stats_cover_every_sheet_and_every_row():
    """300 rows on the third sheet: the total is right and the sheet is named."""
    import openpyxl

    path = os.path.join(TMP, "big.xlsx")
    wb = openpyxl.Workbook()
    for i in range(3):
        ws = wb.active if i == 0 else wb.create_sheet()
        ws.title = "s%d" % (i + 1)
        ws.append(["القيمة"])
        n = 300 if i == 2 else 5
        for k in range(1, n + 1):
            ws.append([k])
    wb.save(path)
    st = B.sheet_stats(path)
    assert "s3" in st, st[:200]
    assert "45,150" in st, "the 300 row total is missing: %s" % st[-300:]
    dump = B.sheet_dump(path)
    assert all(n in dump for n in ("s1", "s2", "s3")), dump[:200]
    return "every sheet named, 300 row total = 45150"


def t_sheet_dump_reads_the_sheet_he_names():
    """A named sheet is dumped in full; without a name every sheet gets a taste."""
    import openpyxl

    path = os.path.join(TMP, "named.xlsx")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "التقارير"
    ws.append(["البند"])
    for k in range(1, 21):
        ws.append(["بند %d" % k])
    ws2 = wb.create_sheet("الخام")
    ws2.append(["البند"])
    ws2.append(["شيء"])
    wb.save(path)
    full = B.sheet_dump(path, "التقارير")
    assert "بند 20" in full, full[-200:]
    taste = B.sheet_dump(path)
    assert "بند 20" not in taste, "the taste dump read everything"
    assert "الخام" in taste and "التقارير" in taste
    return "named sheet in full, others bounded"


class _FakeMsg:
    """The two things cmd_brain touches: reply_text and delete."""

    def __init__(self):
        self.texts = []
        self.deleted = False

    async def reply_text(self, text, **kw):
        self.texts.append(text)
        return self

    async def delete(self):
        self.deleted = True


class _FakeCtx:
    def __init__(self, args):
        self.args = args


def _run_brain(args):
    m = _FakeMsg()
    upd = type("U", (), {"effective_message": m})()
    asyncio.run(B.cmd_brain(upd, _FakeCtx(args)))
    return m


def _brain_sandbox():
    import brain as BR

    saved = (BR._FETCH, BR.PROVIDERS, BR._KEYS_FILE)
    BR.configure(TMP, None)
    return saved


def _brain_restore(saved):
    import brain as BR

    BR.configure(B.WORK, saved[0])
    BR.PROVIDERS = saved[1]
    BR._KEYS_FILE = saved[2]
    for f in (os.path.join(TMP, "brain_keys.json"), os.path.join(TMP, "brain_keys.json.tmp")):
        try:
            os.remove(f)
        except OSError:
            pass


def t_brain_key_paste_detects_the_provider():
    """One pasted key, whichever it is: the shape picks the provider and the message goes."""
    import brain as BR

    saved = _brain_sandbox()
    try:
        for arg, want in (("AIzaTESTKEY0123456789", "gemini"),
                          ("gsk_TESTKEY0123456789", "groq"),
                          ("sk-or-v1-TESTKEY0123456789", "openrouter"),
                          ("AQ.Ab8RN6TESTKEY0123456789abcdefghijklmnop", "gemini")):
            m = _run_brain([arg])
            assert BR.saved_keys().get(want) == arg, (want, BR.saved_keys())
            assert m.deleted, "the message carrying the key must be deleted"
            assert want in m.texts[0], m.texts[0]
        m = _run_brain(["nonsense-key"])
        assert not m.deleted, "an unknown key must not be stored"
        assert "\u0645\u0641\u062a\u0627\u062d" in m.texts[0], m.texts[0]
        assert BR.saved_keys() == {} or "nonsense-key" not in str(BR.saved_keys())
    finally:
        _brain_restore(saved)
    return "AIza/gsk_/sk-or- each land on their own provider"


def t_gemini_is_tier_one_and_answers_the_bot():
    """A pasted Gemini key answers ai_ask end to end, through the flash-lite url."""
    import brain as BR

    srv, seen = _fake_brain_server([_gem_reply("\u0645\u0646 \u062c\u064a\u0645\u064a\u0646\u0627\u064a")])
    saved = _brain_sandbox()
    try:
        BR.save_key("gemini", "AIzaLOCAL")
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        provs = [dict(p) for p in BR.PROVIDERS]
        assert provs[0]["name"] == "gemini", provs[0]["name"]
        provs[0]["url"] = base + "/{model}:generateContent"
        BR.PROVIDERS = tuple(provs)
        out = B.ai_ask("sys", "user")
        assert out == "\u0645\u0646 \u062c\u064a\u0645\u064a\u0646\u0627\u064a", out
        assert "flash-lite" in seen[0]["path"], seen[0]["path"]
        assert seen[0]["auth"] == "AIzaLOCAL", seen[0]["auth"]
    finally:
        srv.shutdown()
        _brain_restore(saved)
    return "gemini flash-lite answers the bot"


def t_the_chain_starts_at_gemini_and_always_ends_somewhere():
    """Tier one is Gemini flash-lite; the last tier needs no key, so the chain can always answer."""
    import brain as BR

    assert BR.PROVIDERS[0]["name"] == "gemini"
    assert "flash-lite" in BR.model_of(BR.PROVIDERS[0])
    last = BR.PROVIDERS[-1]
    assert not last.get("env"), "the last tier must need no key"
    saved = os.environ.get("GEMINI_MODEL")
    try:
        os.environ["GEMINI_MODEL"] = "gemini-test-model"
        assert BR.model_of(BR.PROVIDERS[0]) == "gemini-test-model"
    finally:
        if saved is None:
            os.environ.pop("GEMINI_MODEL", None)
        else:
            os.environ["GEMINI_MODEL"] = saved
    return "gemini flash-lite first, keyless last, model overridable"


def t_gemini_spent_falls_to_the_next_tier():
    """A 429 from Gemini is answered by the next tier that has a key, not by an error."""
    import brain as BR

    srv, seen = _fake_brain_server([(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED"}}),
                                   _oa_reply("\u0645\u0646 \u0627\u0644\u062a\u0627\u0646\u064a")])
    saved = _brain_sandbox()
    try:
        BR.save_key("gemini", "AIzaLOCAL")
        BR.save_key("groq", "gsk_LOCAL")
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        provs = [dict(p) for p in BR.PROVIDERS]
        provs[0]["url"] = base + "/{model}:generateContent"
        provs[1]["url"] = base + "/chat/completions"
        BR.PROVIDERS = tuple(provs)
        out = B.ai_ask("sys", "user")
        assert out == "\u0645\u0646 \u0627\u0644\u062a\u0627\u0646\u064a", out
        assert len(seen) == 2, seen
    finally:
        srv.shutdown()
        _brain_restore(saved)
    return "gemini 429 -> groq answers"


AQ_KEY = "AQ.Ab8RN6LioTESTkey0123456789abcdefghijklmnopqrs"


def t_aq_key_shape_is_a_gemini_key():
    """Every AI Studio key shape lands on Gemini; junk is still refused."""
    import brain as BR

    assert len(AQ_KEY) >= 45
    assert BR.provider_for_key(AQ_KEY) == "gemini", BR.provider_for_key(AQ_KEY)
    assert BR.provider_for_key("AIzaSyTESTKEY0123456789") == "gemini"
    assert BR.provider_for_key("gsk_TESTKEY0123456789") == "groq"
    assert BR.provider_for_key("sk-or-v1-TESTKEY0123456789") == "openrouter"
    assert BR.provider_for_key("hello there") == "", "prose is not a key"
    assert BR.provider_for_key("short") == ""
    return "AQ./AIza -> gemini, gsk_/sk-or- named, junk refused"


def t_aq_key_pasted_answers_the_bot_end_to_end():
    """A 54 character AQ. key pasted through /brain answers ai_ask on the native route."""
    import brain as BR

    srv, seen = _fake_brain_server([_gem_reply("\u0645\u0646 \u062c\u064a\u0645\u064a\u0646\u0627\u064a")])
    saved = _brain_sandbox()
    try:
        m = _run_brain([AQ_KEY])
        assert BR.saved_keys().get("gemini") == AQ_KEY, BR.saved_keys()
        assert m.deleted and "gemini" in m.texts[0], m.texts
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        provs = [dict(p) for p in BR.PROVIDERS]
        provs[0]["url"] = base + "/{model}:generateContent"
        BR.PROVIDERS = tuple(provs)
        out = B.ai_ask("sys", "user")
        assert out == "\u0645\u0646 \u062c\u064a\u0645\u064a\u0646\u0627\u064a", out
        assert len(seen) == 1, "one request, no second auth attempt: %d" % len(seen)
        assert seen[0]["path"].endswith(":generateContent"), seen[0]["path"]
        assert seen[0]["auth"] == AQ_KEY, seen[0]["auth"]
        assert "openai" not in seen[0]["path"], "the OpenAI-compatible route refuses AQ. keys"
    finally:
        srv.shutdown()
        _brain_restore(saved)
    return "AQ. key pasted, native route, one request"


def t_a_refused_key_reports_its_status():
    """An AQ. key that Google refuses comes back as 401 in the error, not as a guess."""
    import brain as BR

    srv, seen = _fake_brain_server([(401, {"error": {"code": 401, "status": "UNAUTHENTICATED"}})])
    saved = _brain_sandbox()
    try:
        BR.save_key("gemini", AQ_KEY)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        provs = [dict(BR.PROVIDERS[0])]
        provs[0]["url"] = base + "/{model}:generateContent"
        BR.PROVIDERS = tuple(provs)
        try:
            B.ai_ask("sys", "user")
        except RuntimeError as e:
            assert "401" in str(e), e
        else:
            raise AssertionError("a refused key answered anyway")
        assert len(seen) == 1, "a refused key must not be retried on another auth shape"
    finally:
        srv.shutdown()
        _brain_restore(saved)
    return "refused key reports 401, single attempt"


def t_one_sentence_carries_several_ops():
    """One Arabic sentence becomes format + dashboard + chart, in the order he said them."""
    ops = SC.xl_parse_ar("نسّق الشيت واعمل داشبورد ورسم بياني للأعمدة",
                         ["الصنف", "الكمية", "السعر"])
    kinds = [o["op"] for o in ops]
    assert kinds == ["format", "dashboard", "chart"], kinds
    ops2 = SC.xl_parse_ar("ضيف عمود الإجمالي = الكمية * السعر ثم رتب حسب الإجمالي تنازلي",
                          ["الصنف", "الكمية", "السعر"])
    assert [o["op"] for o in ops2] == ["add_column", "sort"], ops2
    assert "الوقود" in SC.split_instruction("امسح عمود الوقود")[0]
    return "one sentence -> %d ops, order kept" % len(kinds)


def _pick_book(name="pick.xlsx"):
    import openpyxl

    path = os.path.join(TMP, name)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "البيانات"
    ws.append(["الصنف", "الكمية", "السعر"])
    for i in range(1, 7):
        ws.append(["صنف %d" % i, i, i * 10])
    wb.save(path)
    return path


def t_apply_reports_each_op_and_keeps_the_rest():
    """A bad op is marked failed and named; the ops after it still run."""
    src = _pick_book("report.xlsx")
    out = os.path.join(TMP, "report_out.xlsx")
    results = []
    path, notes = B.xl_apply(src, [{"op": "delete_column", "column": "مش موجود"},
                                   {"op": "format"},
                                   {"op": "set_cell", "cell": "B2", "value": 99}], out,
                             results=results)
    assert [r["ok"] for r in results] == [False, True, True], results
    import openpyxl

    wb = openpyxl.load_workbook(path)
    assert wb["البيانات"]["B2"].value == 99
    assert wb["البيانات"]["A1"].font.bold, "format did not run after the failed op"
    assert "مش لاقي" in results[0]["note"], results[0]
    return "failed op named, the other two ran"


def t_picker_runs_every_ticked_op_in_one_pass():
    """Tick format + chart + dashboard, one pass, one file, one summary naming all three."""
    src = _pick_book("multi.xlsx")
    out = os.path.join(TMP, "multi_out.xlsx")
    ops = [{"op": "format"}, {"op": "chart", "type": "bar"}, {"op": "dashboard"}]
    path, results = B.xl_run_ops(src, ops, out)
    import openpyxl

    wb = openpyxl.load_workbook(path)
    assert all(r["ok"] for r in results), results
    assert len(wb["البيانات"]._charts) == 1, "no chart on the data sheet"
    assert any(n.startswith("لوحة") for n in wb.sheetnames), wb.sheetnames
    assert wb["البيانات"]["A1"].font.bold
    summary = B.xl_summary(results)
    assert "3 من 3" in summary and summary.count("✓") == 3, summary
    return "three ops in one pass, one file, one summary"


def t_picker_keeps_a_live_set():
    """Ticking adds, ticking again removes, and the screen shows what is chosen."""
    class Ctx:
        user_data = {}

    ctx = Ctx()

    class Q:
        message = None

        async def edit_message_text(self, text, **kw):
            self.text = text
            self.kb = kw.get("reply_markup")

    class Upd:
        callback_query = None

    class Msg:
        async def reply_text(self, text, **kw):
            self.text = text
            self.kb = kw.get("reply_markup")
            return self

    m = Msg()
    upd = Upd()
    upd.effective_message = m
    asyncio.run(B.do_xl_pick(upd, ctx, "format"))
    asyncio.run(B.do_xl_pick(upd, ctx, "chart"))
    assert B._xl_picks(ctx) == ["format", "chart"], B._xl_picks(ctx)
    asyncio.run(B.do_xl_pick(upd, ctx, "format"))
    assert B._xl_picks(ctx) == ["chart"], B._xl_picks(ctx)
    labels = [b.text for row in m.kb.inline_keyboard for b in row]
    assert any(x.startswith("✅") and "رسم" in x for x in labels), labels
    assert any(x.startswith("▫️") and "تنسيق" in x for x in labels), labels
    return "live set: tick, tick, untick"




class _XlMsg:
    """A message that records what the bot said, and the keyboard it said it with."""

    def __init__(self):
        self.texts = []
        self.kb = None
        self.docs = []

    async def reply_text(self, text, **kw):
        self.texts.append(text)
        if kw.get("reply_markup") is not None:
            self.kb = kw["reply_markup"]
        return self

    async def edit_text(self, text, **kw):
        self.texts.append(text)
        return self

    async def edit_message_text(self, text, **kw):
        self.texts.append(text)
        return self

    async def reply_document(self, document=None, filename=None, caption=None, **kw):
        self.docs.append(filename)
        return self

    def joined(self):
        return "\n".join(self.texts)


class _XlQ:
    def __init__(self, data, msg):
        self.data = data
        self.message = msg
        self.from_user = type("U", (), {"id": UID})()

    async def answer(self, *a, **kw):
        return True


class _XlCtx:
    def __init__(self, path=None):
        self.user_data = {"xlsx": path} if path else {}


def _xl_update(data, path=None):
    msg = _XlMsg()
    upd = type("Upd", (), {})()
    upd.callback_query = _XlQ(data, msg)
    upd.effective_message = msg
    upd.effective_user = type("U", (), {"id": UID})()
    return upd, _XlCtx(path), msg


# What each sheet button must produce, by the words in its own note. A button that
# is wired to another op fails here instead of on his phone.
XL_BUTTON_EXPECT = {
    "xl:fmt": ("نسقت الشيت", ("لوحة", "SUMIF", "عملت رسم", "دمجت")),
    "xl:dash": ("عملت لوحة", ("نسقت الشيت", "SUMIF", "عملت رسم")),
    "xl:chart": ("عملت رسم", ("نسقت الشيت", "لوحة", "SUMIF")),
    "xl:sum": ("SUMIF", ("نسقت الشيت", "لوحة", "عملت رسم")),
    "xl:clean": ("شلت", ("نسقت الشيت", "لوحة", "SUMIF")),
    "xl:merge": ("دمجت الشيتات", ("نسقت الشيت", "لوحة", "SUMIF")),
    "xl:macro": ("ماكرو", ("نسقت الشيت", "لوحة", "SUMIF")),
}
XL_PICK_EXPECT = {"format": "نسقت الشيت", "dashboard": "عملت لوحة", "chart": "عملت رسم",
                  "summary": "SUMIF", "drop_empty": "شلت", "reverse": "عكست ترتيب"}


def t_every_sheet_button_runs_its_own_op():
    """Every xl: button on every sheet keyboard runs its own op, through the real router."""
    seen = set()
    for build in (KB.kb_xlsx, KB.kb_menu_makhzan, KB.kb_menu_makhzan2, KB.kb_sheets):
        for row in build().inline_keyboard:
            for b in row:
                if not (b.callback_data or "").startswith("xl:"):
                    continue
                if b.callback_data.split(":")[1] in ("pick", "go", "menu", "ask", "view",
                                                     "csv", "pdf"):
                    seen.add(b.callback_data.split(":")[1])
                    continue
                seen.add(b.callback_data)
                want, never = XL_BUTTON_EXPECT[b.callback_data]
                src = _pick_book("btn_%s.xlsx" % b.callback_data.replace(":", "_"))
                upd, ctx, msg = _xl_update(b.callback_data, src)
                asyncio.run(B.on_callback(upd, ctx))
                text = msg.joined()
                assert "الزرار ده مش متاح" not in text, (b.callback_data, text)
                assert want in text, (b.callback_data, "ran something else", text)
                for other in never:
                    assert other not in text, (b.callback_data, "also ran " + other, text)
                assert "سيبت من غير" not in text, (b.callback_data, "noise on a button", text)
                assert text.count("1. ") == 1 and "2. " not in text, (b.callback_data, text)
    missing = set(XL_BUTTON_EXPECT) - seen
    assert not missing, "a sheet button has no expectation: %s" % missing
    for act in ("ask", "view", "csv", "pdf", "pick"):
        assert act in seen, "the %s button vanished from the sheet keyboards" % act
    return "%d sheet buttons, each on its own op" % len(XL_BUTTON_EXPECT)


def t_every_tick_runs_its_own_op():
    """Each ticked op runs exactly itself when تم is pressed."""
    for kind, want in XL_PICK_EXPECT.items():
        src = _pick_book("pick_%s.xlsx" % kind)
        upd, ctx, msg = _xl_update("xl:pick:" + kind, src)
        asyncio.run(B.on_callback(upd, ctx))
        assert B._xl_picks(ctx) == [kind], (kind, B._xl_picks(ctx))
        upd2, _ctx2, msg2 = _xl_update("xl:go", src)
        _ctx2.user_data["xl_pick"] = [kind]
        asyncio.run(B.on_callback(upd2, _ctx2))
        text = msg2.joined()
        assert want in text, (kind, text)
        assert "(1 من 1)" in text, (kind, "more than one op ran", text)
        assert "سيبت من غير" not in text, (kind, "the picker invented a skip", text)
    return "%d ticked ops, each one alone" % len(XL_PICK_EXPECT)


def t_a_partial_upload_asks_for_a_resend():
    """A file that did not arrive whole is named as such, not opened and blamed."""
    whole = _pick_book("whole.xlsx")
    data = open(whole, "rb").read()
    cut = data[:max(64, len(data) // 2)]
    real_save, real_sheets = B.save_api_file, B.xl_sheets

    async def short_save(tg_file, dest):
        with open(dest, "wb") as fh:
            fh.write(cut)
        return dest

    def never(path):
        raise AssertionError("openpyxl was handed a partial file")

    B.save_api_file = short_save
    B.xl_sheets = never
    try:
        upd = type("Upd", (), {})()
        msg = _XlMsg()
        upd.message = msg
        upd.effective_message = msg
        upd.effective_user = type("U", (), {"id": UID})()
        doc = type("Doc", (), {})()
        doc.file_name = "whole.xlsx"
        doc.file_size = len(data)

        async def get_file():
            return object()

        doc.get_file = get_file
        msg.document = doc
        asyncio.run(B.on_xlsx(upd, _XlCtx()))
        text = msg.joined()
        assert "مش وصل كامل" in text, text
        assert "ابعته تاني" in text, text
        assert "مش فاهم" not in text and "مش قادر" not in text, text
    finally:
        B.save_api_file, B.xl_sheets = real_save, real_sheets
    return "partial upload named, openpyxl never opened it"


def t_a_partial_workbook_asks_for_a_resend():
    """A workbook already on disk that is cut short asks for a resend, not a rephrase."""
    whole = _pick_book("whole2.xlsx")
    data = open(whole, "rb").read()
    cut = os.path.join(TMP, "cut2.xlsx")
    with open(cut, "wb") as fh:
        fh.write(data[:max(64, len(data) // 2)])
    upd, ctx, msg = _xl_update("", cut)
    asyncio.run(B.do_xl_edit(upd, ctx, "نسّق الشيت"))
    text = msg.joined()
    assert "مش وصل كامل" in text, text
    assert "مش فاهم" not in text, text
    return "partial workbook asks for a resend"


def t_a_stray_parse_match_goes_to_the_model():
    """«خلي شكله أحلى» is not a column rename: the model decides instead."""
    assert [o["op"] for o in SC.xl_parse_ar("خلي الملف يبقى أحلى شكله", ["الصنف"])] == [
        "rename_column"], "the parser changed: this check needs a stray match"
    real = B.brain.chat
    calls = []

    def fake(system, user, timeout=90):
        calls.append(system)
        return '{"ops":[{"op":"format"}]}'

    B.brain.chat = fake
    try:
        ops = B._xl_ops_for("خلي الملف يبقى أحلى شكله", ["الصنف"], ["البيانات"], [])
    finally:
        B.brain.chat = real
    assert [o["op"] for o in ops] == ["format"], ops
    assert len(calls) == 1, calls
    return "a stray match hands the sentence to the model"


def t_an_unread_sentence_is_asked_twice_then_answered():
    """An empty answer from the model gets one stricter ask, not a demand to rephrase."""
    real = B.brain.chat
    calls = []

    def fake(system, user, timeout=90):
        calls.append(system)
        if len(calls) == 1:
            return '{"ops":[]}'
        return '{"ops":[{"op":"format"}]}'

    B.brain.chat = fake
    try:
        ops = B._xl_ops_for("الملف محتاج ترتيب في العرض", ["الصنف"], ["البيانات"], [])
    finally:
        B.brain.chat = real
    assert [o["op"] for o in ops] == ["format"], ops
    assert len(calls) == 2, calls
    assert "Never return an empty list" in calls[1], calls[1]
    return "empty answer -> one stricter ask -> an op"


def t_no_op_offers_the_buttons():
    """When nothing maps, he gets the buttons, never «جرب صيغة أبسط»."""
    src = _pick_book("noop.xlsx")
    real = B._xl_ops_for
    B._xl_ops_for = lambda *a, **k: []
    try:
        upd, ctx, msg = _xl_update("", src)
        asyncio.run(B.do_xl_edit(upd, ctx, "كلام ملوش لازمة"))
    finally:
        B._xl_ops_for = real
    text = msg.joined()
    assert "جرب صيغة أبسط" not in text, text
    assert "مش لاقي" in text, text
    assert msg.kb is not None, "no buttons: a dead end"
    labels = [b.text for row in msg.kb.inline_keyboard for b in row]
    assert any("نسّق" in x for x in labels), labels
    return "no op -> the buttons, not a rephrase"


def t_skip_line_names_only_what_he_asked():
    """A skip line names what the sentence mentioned and nothing else."""
    assert SC.skipped_ops([{"op": "format"}], "نسّق الشيت") == [], "noise after one op"
    got = SC.skipped_ops([{"op": "summary"}], "نسّق الشيت واعمل رسم بياني")
    assert got == ["تنسيق الشيت", "رسم بياني"], got
    assert SC.skipped_ops([{"op": "summary"}]) == [], "a skip with no sentence"
    assert SC.skipped_ops([{"op": "sort"}], "رتب حسب السعر") == [], "sort ran, nothing to skip"
    return "skip line only names what he asked for"


def main():
    global TMP, FIX
    ap = argparse.ArgumentParser()
    ap.add_argument("--online", action="store_true", help="also run the three link lanes")
    args = ap.parse_args()
    global ONLINE
    ONLINE = args.online
    # The deep diagnosis (the api paths and the body paste) is the one part of a
    # failing link that leaves the box, so the suite runs with it off; its own check
    # turns it on and stubs the network.
    B.DEEP_DIAG["on"] = False
    # The proxy lane dials the open internet. Every check that runs the cascade gets a
    # lane that answers nothing, so the offline suite stays offline; the proxy checks
    # below call the real one through _PL_READ with a fake pool and fake exits.
    PL.read = lambda *a, **k: ("", None)
    TMP = os.path.join(B.WORK, "tests")
    shutil.rmtree(TMP, ignore_errors=True)
    os.makedirs(TMP, exist_ok=True)
    FIX = {"xlsx": fixture_xlsx(os.path.join(TMP, "stock.xlsx")),
           "png": fixture_image(os.path.join(TMP, "invoice.png")),
           "mp4": fixture_mp4(os.path.join(TMP, "clip.mp4"))}

    check("boot: cold start builds and registers", t_boot_registers)
    check("image: carries every module", t_the_image_carries_every_module)
    check("backup: makes and restores", t_backup_roundtrip)
    check("polling: a Conflict keeps the bot alive", t_a_conflict_keeps_the_bot_alive)
    check("polling: restarts instead of leaving him deaf", t_polling_restarts_instead_of_leaving_him_deaf)
    check("polling: an error handler is registered", t_the_app_has_an_error_handler)
    check("privacy: the reader never gets the query", t_the_reader_never_gets_the_query)
    check("privacy: the reader lane can be switched off", t_the_reader_can_be_switched_off)
    check("proxy: only public exits are kept", t_a_proxy_must_be_a_public_address)
    check("restore: a backup that would not fit is refused", t_a_restore_that_would_not_fit_is_refused)
    check("restore: declining leaves no archive", t_a_declined_restore_leaves_nothing_behind)
    check("restore: a broken zip is deleted", t_a_broken_zip_is_not_kept)
    check("download: a leftover partial is never the file", t_a_leftover_partial_is_never_the_download)
    check("net: an unverifiable address is refused", t_an_address_that_cannot_be_verified_is_refused)
    check("polling: a real run_polling survives a Conflict", t_run_polling_starts_and_survives_a_conflict)
    check("link: each failure has its own code", t_failure_codes)
    check("link: the details block keeps no secret", t_failure_redaction)
    check("backup: silent unless it fails", t_backup_silent)
    check("download: parts by default when ranges are offered",
          t_download_uses_parts_when_the_site_allows_it)
    check("download: a killed child ends in one line", t_a_killed_download_ends_in_one_line)
    check("download: an unreadable file is never a download",
          t_an_unreadable_file_is_never_a_download)
    check("download: silent yt-dlp cut, long merge kept",
          t_a_silent_ytdlp_run_is_cut_but_a_merge_is_not)
    check("download: a stall is cut, told once, retry offered",
          t_a_stalled_download_is_cut_and_told)
    check("download: a slow download is never cut", t_a_slow_download_is_never_cut)
    check("download: silent fallback to one stream", t_download_falls_back_without_a_word)
    check("files: a local Bot API server serves the file",
          t_a_file_with_a_local_api_comes_from_the_local_server)
    check("download: probe and plan", t_dlseg_decisions)
    check("download: parts land byte for byte", t_dlseg_parts)
    check("download: resume only its own partial", t_dlseg_resume)
    check("jobs: quality button binding", t_job_quality_binding)
    check("jobs: capped + queued", t_jobs_capped_and_queued)
    check("jobs: cancel isolation", t_job_cancel_isolated)
    check("jobs: cancel stops the copy", t_cancel_stops_the_copy)
    check("jobs: download history", t_download_history)
    check("jobs: old folders swept by age", t_old_job_dirs_swept)
    check("ops: log + stats", t_ops_log)
    check("storage: route stated", t_storage_route)
    check("storage: backup roundtrip", t_backup_roundtrip)
    check("storage: backup refuses traversal", t_backup_refuses_traversal)
    check("tools: sheet ops", t_sheet_ops)
    check("tools: media ops", t_media_ops)
    check("tools: image ops", t_image_ops)
    check("tools: pdf ops", t_pdf_ops)
    check("tools: calc + archive + table", t_misc_tools)
    check("tools: tts", t_net_tts)
    check("tools: translate", t_net_translate)
    check("tools: ai text", t_net_ai)
    check("tools: ai image", t_net_image)
    check("menu suite (selftest)", t_selftest)
    check("sheets: create + list", t_wb_create)
    check("sheets: save + reopen", t_wb_save_and_open)
    check("sheets: apply edit ops", t_xl_apply)
    check("sheets: export csv", t_xl_to_csv)
    check("sheets: stats", t_sheet_stats)
    check("stock: summary", t_stock_shortage)
    check("offers: compare", t_compare)
    check("offers: price watch", t_watch)
    check("settings: persistence", t_settings_persist)
    check("settings: youtube panel", t_youtube_panel)
    check("settings: one store for the files", t_settings_single_home)
    check("media: one home for ffmpeg recipes", t_ffargs_single_home)
    check("storage: one home for paths and backup", t_storage_single_home)
    check("ui: one home for the keyboards", t_keyboards_single_home)
    check("sheets: one home for the reading helpers", t_sheets_calc_home)
    check("brain: quota falls through to the next tier", t_brain_falls_through_a_spent_quota)
    check("brain: every tier spent -> limit", t_brain_all_spent_says_limit)
    check("brain: gemini shape + key header", t_brain_gemini_shape_and_key_header)
    check("brain: key stored 0600 and used", t_brain_key_is_stored_privately_and_used)
    check("brain: ai_ask asks the chain", t_ai_ask_goes_through_the_chain)
    check("brain: sheet ops come from the chain", t_xl_ops_come_from_the_chain_as_cell_edits)
    check("brain: key paste detects the provider", t_brain_key_paste_detects_the_provider)
    check("brain: gemini answers the bot", t_gemini_is_tier_one_and_answers_the_bot)
    check("brain: gemini first, keyless last", t_the_chain_starts_at_gemini_and_always_ends_somewhere)
    check("brain: gemini spent -> next tier", t_gemini_spent_falls_to_the_next_tier)
    check("brain: AQ. key shape is gemini", t_aq_key_shape_is_a_gemini_key)
    check("brain: AQ. key answers end to end", t_aq_key_pasted_answers_the_bot_end_to_end)
    check("brain: refused key reports its status", t_a_refused_key_reports_its_status)
    check("sheets: sort keeps each row's format", t_xl_sort_keeps_each_rows_own_formatting)
    check("sheets: filter keeps formulas + format", t_xl_filter_keeps_formulas_and_format)
    check("sheets: cell edit keeps the style", t_xl_set_cell_keeps_the_cell_style)
    check("sheets: arabic headers + digits", t_xl_arabic_headers_and_digits)
    check("sheets: cell edit from arabic", t_xl_cell_edit_parsed_from_arabic)
    check("sheets: edit only the named sheet", t_xl_edit_only_the_named_sheet)
    check("sheets: stats cover every sheet and row", t_sheet_stats_cover_every_sheet_and_every_row)
    check("sheets: dump reads the named sheet", t_sheet_dump_reads_the_sheet_he_names)
    check("sheets: one sentence -> several ops", t_one_sentence_carries_several_ops)
    check("sheets: each op reports, the rest run", t_apply_reports_each_op_and_keeps_the_rest)
    check("sheets: ticked ops run in one pass", t_picker_runs_every_ticked_op_in_one_pass)
    check("sheets: every button runs its own op", t_every_sheet_button_runs_its_own_op)
    check("sheets: every tick runs its own op", t_every_tick_runs_its_own_op)
    check("sheets: a partial upload asks for a resend", t_a_partial_upload_asks_for_a_resend)
    check("sheets: a partial workbook asks for a resend", t_a_partial_workbook_asks_for_a_resend)
    check("sheets: a stray match goes to the model", t_a_stray_parse_match_goes_to_the_model)
    check("sheets: an unread sentence is asked twice", t_an_unread_sentence_is_asked_twice_then_answered)
    check("sheets: no op offers the buttons", t_no_op_offers_the_buttons)
    check("sheets: the skip line names only his asks", t_skip_line_names_only_what_he_asked)
    check("sheets: picker keeps a live set", t_picker_keeps_a_live_set)
    check("links: json-ld stream found", t_jsonld_route)
    check("ocr: arabic + english", t_ocr)
    check("pdf: build + merge", t_pdf_roundtrip)
    check("qr: generate", t_qr)
    check("media: mp4 -> mp3", t_media_mp3)
    check("media: thumbnail", t_media_thumb)
    check("media: 9:16", t_media_aspect)
    check("media: gif", t_media_gif)
    check("guard: refuse internal addresses", t_ssrf_refuse)
    check("guard: public sites still allowed", t_ssrf_allow_normal)
    check("guard: link message", t_ssrf_handle_link)
    check("guard: download lane", t_ssrf_download_lane)
    check("guard: redirect hop", t_ssrf_redirect_hop)
    check("guard: response size cap", t_ssrf_size_cap)
    check("guard: normal page fetch", t_ssrf_normal_page)
    check("files: one list of what he keeps", t_files_index)
    check("files: rename + delete", t_files_rename_delete)
    check("files: delete a sheet", t_files_sheet_delete)
    check("files: menu + paging", t_files_menu)
    check("files: find by name", t_files_search)
    check("jobs: survive a restart", t_jobs_survive_restart)
    check("engine: pinned, no self-update", t_engine_pinned)
    check("engine: boot leaves it alone", t_engine_boot_untouched)
    check("engine: update job tests first", t_engine_update_job)
    check("sites: registry files valid", t_registry_sites_valid)
    check("sites: bad file skipped", t_registry_bad_file_is_skipped)
    check("sites: lanes + flags honoured", t_registry_lanes_and_args)
    check("sites: new site through registry", t_registry_new_site_online)
    check("deen: section fully removed", t_deen_removed)
    check("sites: samples match the registry", t_samples_in_registry)
    check("sites: samples still resolve", t_samples_resolve_online)
    check("page: a gzip body is still read", t_compressed_page_is_still_read)
    check("page: a playlist named .mp4 beats the thumb", t_playlist_named_mp4_beats_the_thumbnail)
    check("sites: xhamster leans on the page lane", t_xhamster_prefers_the_page_lane)
    check("sites: a site file can ask for a desktop page", t_site_can_ask_for_a_desktop_page)
    check("page: a shell goes to the log", t_page_shell_is_logged)
    check("page: a shell tries other domains and the phone page", t_page_shell_tries_other_domains_and_the_phone_page)
    check("page: a shell names every domain it tried", t_page_shell_names_every_domain_it_tried)
    check("page: a token page still gives a stream url", t_token_page_gives_a_stream_url)
    check("page: the lane reads token urls", t_page_lane_reads_token_urls)
    check("matrix: 38 methods, best stream first", t_matrix_shape_and_ranking)
    check("matrix: stops at the first win", t_matrix_stops_at_the_first_win)
    check("matrix: the budget ends the pass", t_matrix_budget_stops_the_pass)
    check("matrix: the winner is kept per host", t_matrix_winner_is_stored_per_host)
    check("playlist: a pasted master is read directly", t_pasted_playlist_is_read_directly)
    check("playlist: only a real m3u8 link counts", t_a_link_that_only_looks_like_a_playlist_falls_through)
    check("reader: a blocked page is read through the reader", t_a_blocked_page_is_read_through_the_reader)
    check("reader: a page that never arrives is not trusted", t_a_reader_that_gives_no_page_is_not_trusted)
    check("reader: only a real page counts", t_reader_body_must_look_like_a_page)
    check("playlist: a stream link says how long it lives", t_a_stream_link_says_how_long_it_lives)
    check("reader: never handed an inside address", t_reader_never_gets_an_inside_address)
    check("reader: one readable line per attempt", t_reader_attempt_is_one_readable_line)
    check("reader: the deploy probe answers the question", t_the_deploy_probe_answers_the_reader_question)
    check("reader: a fresh render follows an empty body", t_the_reader_asks_for_a_fresh_render_after_an_empty_body)
    check("reader: the phone page is the third try", t_the_reader_tries_the_phone_page_last)
    check("reader: an escaped page still gives its routes", t_an_escaped_page_still_gives_its_routes)
    check("reader: the probe skips without a link", t_the_probe_says_so_when_there_is_no_link)
    check("reader: the script selector is the fourth try", t_the_script_selector_is_the_fourth_reader)
    check("page: the direct line carries the markers", t_the_page_line_says_what_the_body_had)
    check("api: the site's own paths are asked", t_the_api_probes_are_listed_per_site)
    check("api: an answer that carries a stream is used", t_an_api_that_hands_back_a_stream_is_a_download)
    check("paste: the body goes up, bounded", t_the_body_paste_is_bounded_and_gives_a_url)
    check("engine: the boot logs what runs", t_boot_logs_the_real_engine)
    check("cascade: a yt-dlp crash falls through", t_extractor_crash_falls_through)
    check("gallery: one slot, cap during the download", t_gallery_takes_a_slot_and_stops_at_the_cap)
    check("jobs: a full disk stops a job early", t_job_refuses_when_the_disk_is_full)
    check("download: plain fallback when the tool fails", t_plain_fallback_when_the_tool_fails)
    check("cascade: a crash opens the held lanes", t_crashed_ytdlp_opens_the_held_lanes)
    check("failures: a crash is named F-14", t_extractor_crash_is_named)
    check("failures: an age gate is its own code", t_the_age_gate_has_its_own_code)
    check("failures: a gated page ends as F-15", t_a_gated_page_fails_as_F_15_end_to_end)
    check("proxy: a gated exit is never a win", t_a_gated_exit_is_never_a_win)
    check("proxy: the winning exit is remembered", t_the_winning_exit_is_remembered)
    check("proxy: the remembered exit goes first", t_the_remembered_exit_is_dialled_first)
    check("proxy: a dead winner is dropped", t_a_dead_winner_is_dropped)
    check("proxy: a good exit is kept", t_the_good_exit_is_kept_for_next_time)
    check("proxy: a redirect is checked", t_a_proxy_redirect_is_checked)
    check("card: a master gives the qualities", t_a_master_gives_the_quality_card)
    check("memory: boot loads no feature-only module", t_boot_does_not_load_what_only_one_feature_needs)
    check("memory: a full plan is one line, not a dead bot", t_a_full_plan_is_one_line_not_a_dead_bot)
    check("memory: a job that crosses the line stops", t_a_job_that_crosses_the_line_mid_download_stops)
    check("memory: the proxy pool is capped", t_the_proxy_pool_is_capped)
    check("memory: the ceiling is read, not guessed", t_the_memory_ceiling_is_read_not_guessed)
    check("boot: a loop exists before polling", t_a_loop_exists_before_polling)
    check("upload: a failure retries and names its cause", t_an_upload_failure_names_its_cause)
    check("progress: read, not invented", t_progress_is_read_not_invented)
    check("progress: bytes on disk when the size is hidden", t_progress_falls_back_to_the_bytes_on_disk)
    check("progress: throttled, muted, honest", t_progress_edits_are_throttled_and_never_break_the_job)
    check("card: the picked height is the file", t_the_picked_height_is_the_file)
    check("card: av1 is labelled, h264 first", t_av1_is_labelled_and_never_the_default)
    check("proxy: no exit at all is F-16", t_no_exit_at_all_is_its_own_code)
    check("failures: a player-only page is F-17",
          t_a_player_only_page_is_its_own_code)
    check("failures: one short line, detail kept", t_every_failure_is_one_short_line)
    check("failures: the chat gets one line", t_link_failed_sends_one_line_and_keeps_the_detail)
    check("engine: the version comes from the index", t_engine_version_comes_from_the_index)
    check("engine: daily, and only in a quiet moment", t_engine_update_is_daily_and_waits_for_a_quiet_moment)
    check("engine: a regression rolls back", t_engine_a_regression_rolls_back_and_a_green_one_stays)
    check("engine: a failed update is a no-op", t_engine_a_failed_update_is_a_noop)
    check("engine: boot repairs a half-install", t_engine_boot_repairs_an_interrupted_update)
    check("engine: a redeploy keeps the kept engine", t_engine_a_redeploy_puts_the_kept_engine_back)
    check("engine: wired into boot", t_engine_wiring)
    check("cookies: gallery-dl reads the session file", t_gallery_reads_the_same_cookies_file)
    check("cookies: the steps work on Android", t_the_cookie_steps_work_on_android)
    check("cookies: a stale session says so", t_an_expired_session_is_its_own_line)
    check("http: a body through the one exit", t_a_body_goes_out_through_the_one_exit)
    check("api: the player api answers a post", t_the_player_api_answers_a_post)
    check("api: a refused player api is named", t_a_dead_player_api_is_not_a_dead_end)
    check("upload: only a big file goes up", t_the_link_route_only_for_big_files)
    check("upload: the second host is the fallback", t_the_second_host_is_the_fallback)
    check("upload: the body is built right", t_the_upload_body_is_built_right)
    check("upload: a big result gets a link", t_a_big_result_sends_a_link_not_a_failure)
    check("upload: parts in order, disk clean", t_the_parts_go_out_in_order_and_are_cleaned_up)
    check("upload: a part over the cap is cut again", t_a_part_over_the_cap_is_cut_again)
    check("upload: the download lane takes the link", t_the_download_lane_takes_the_link_and_the_parts)
    check("ceiling: 80 MB takes the link when cloud", t_the_same_file_takes_the_link_without_the_local_server)
    check("ceiling: 80 MB goes native when local", t_a_big_file_goes_native_when_the_local_server_is_on)
    check("buttons: acked before the work", t_a_button_is_acked_before_any_work)
    check("local api: off until asked", t_the_local_api_is_off_until_asked)
    check("local api: a termux path is mapped", t_a_termux_path_is_mapped_for_the_bot)
    check("proxy: the pool is parsed clean", t_the_pool_is_parsed_clean)
    check("proxy: the page lane takes the exit", t_the_page_lane_takes_the_proxy_exit)
    check("failures: the block names every lane", t_failure_block_names_every_lane)
    check("sites: one real download", t_real_download_online)
    check("cache: one entry per link", t_cache_keyed_by_url)
    check("cache: ttl, cap, clear", t_cache_ttl_and_cap)
    check("cache: shown and clearable", t_cache_visible_and_clearable)
    check("resources: numbers in stats", t_res_usage_numbers)
    check("resources: warn once", t_res_warns_once)
    check("resources: message + next step", t_res_message_has_next_step)
    check("helpers: one parser, one escaper", t_helpers_single_and_same)
    check("media: file named after the video", t_display_name)
    check("ops: one home for the log", t_ops_single_home)
    check("playlist: cap + bounded probe", t_playlist_cap_offline)
    check("playlist: real set resolves", t_playlist_resolve)
    check("http: one way out", t_http_layer_single)
    check("lane: yt-dlp", t_lane_ytdlp)
    check("lane: page", t_lane_page)
    check("lane: gallery-dl", t_lane_gallery)

    # leave the machine as we found it: test workbook, settings file, fixtures
    try:
        for w in (B.wb_all(UID) or []):
            if "تجربة" in str(w.get("name") or ""):
                B.wb_delete(UID, w.get("slug") or w.get("name"))
    except Exception:  # noqa: BLE001
        pass
    try:
        os.remove(os.path.join(B.ST_DIR, "%d.json" % UID))
    except OSError:
        pass
    shutil.rmtree(TMP, ignore_errors=True)

    width = max(len(r[0]) for r in ROWS) + 2
    print("\n%s | %-4s | %-6s | %s" % ("check".ljust(width), "res", "time", "detail"))
    print("-" * (width + 60))
    for name, res, dur, detail in ROWS:
        print("%s | %-4s | %-6s | %s" % (name.ljust(width), res, dur, detail))
    try:
        w, u, b = write_tools_md(os.path.join(HERE, "TOOLS.md"))
        print("TOOLS.md: %d working, %d untested, %d broken" % (w, u, b))
    except Exception as e:  # noqa: BLE001
        print("TOOLS.md not written: %s" % e)

    bad = [r for r in ROWS if r[1] == "FAIL"]
    skip = [r for r in ROWS if r[1] == "SKIP"]
    print("\n%d checks: %d pass, %d fail, %d skip%s"
          % (len(ROWS), len(ROWS) - len(bad) - len(skip), len(bad), len(skip),
             "" if ONLINE else "  (run with --online for the three link lanes)"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
