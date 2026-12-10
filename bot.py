#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Mohamed tools bot: video/audio toolkit + Arabic text-to-speech.

Runs as a long-polling Telegram bot so it needs no inbound webhook.
A tiny HTTP server on $PORT exists only for the Render health check / uptime pinger.
"""
import asyncio
import glob
import html as html_lib
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

try:
    from PIL import Image
except Exception:  # noqa: BLE001
    Image = None
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import site_registry as SITES      # one small file per site, in sites/
from imgkit import _pil, img_compress, make_collage  # noqa: E402
import failures  # noqa: E402
import dlseg  # noqa: E402
import brain  # noqa: E402
import pdfkit  # noqa: E402
from pdfkit import FONT_URL, _ensure_font, _shape_ar, xl_to_pdf  # noqa: E402
import deals  # noqa: E402
from deals import (  # noqa: E402
    AR_MARKS, AR_TATWEEL, DEAL_CODE, DEAL_URL, DEAL_WORDS, _AMZ_TAG_RX, _BOILER_RXS,
    _BULLET_RX, _COMPARE_FILLER, _DISC_RX, _EMOJI_RX, _HASH_RX, _META_RX, _OLD_RX,
    _PRICE_BSER_RX, _PRICE_UNIT_RX, _asin, _clean_body, _clean_url, _deal_dir, _norm_ar,
    _plural, _price_of, _split_post, _title_of, _tokens, _url_key, classify_group_text,
    compare_text, deal_items,
)

from fmt import (ar as _ar, human as _human, num as _num, fmt_num as _fmt_num,
                 rate as _fmt, esc as _esc, cut as _cut)   # one home each
from ydl import (PL_PROBE_MAX, IMPERSONATE_HINTS, _impersonate_ok,  # noqa: E402
                     _ydl_cmd)
from sheets_calc import (_col_letter, xl_apply, XL_NUM_FMT,  # noqa: E402
                         _add_chart, _conditional, _dashboard, _default_sheet,
                         _format_sheet, _formula_for, _set, _shift_formula,
                         _summary_block, _text_cols)
from sheets_calc import (xl_preview, xl_sheets, xl_to_csv, xl_parse_ar,  # noqa: E402
                         sheet_stats, norm_ar, split_instruction, skipped_ops,
                         mentioned_ops, OP_AR)
from sheets_calc import (_REF_RE, _cell_num, _find_col, _numeric_cols,  # noqa: E402
                          _normalize_ops)
from keyboards import (  # noqa: E402
    _btn, kb_video, kb_link, kb_audio, kb_aspect, kb_speed, kb_rotate, kb_gif,
    kb_trim_quick, kb_tts_voice, kb_after_tts, kb_playlist, kb_job, kb_job_retry,
    kb_scan, kb_main, kb_menu_makhzan, kb_menu_makhzan2, kb_menu_ai, kb_menu_ai2,
    kb_menu_files, kb_menu_video, kb_menu_video2, kb_menu_audio, kb_menu_photos,
    kb_menu_docs, kb_menu_tools, kb_menu_help, kb_formats_video, kb_formats_audio,
    kb_tts_rates, kb_photo, kb_pdf, kb_gen, kb_frames, kb_slide, kb_archive, kb_xlsx,
    kb_rev, kb_vid, kb_ai_menu, kb_ai_again, kb_sheets, kb_wb_del, kb_fm_search,
    kb_fm_item, kb_set_data, kb_set_ask, kb_ck, kb_mz, kb_digest, kb_prices,
    kb_xl_pick, XL_PICKS)
from net import (UA, URL_MAX_BYTES, URL_MAX_REDIRECTS, DL_MAX_BYTES, PRIVATE_NETS,
                BAD_HOSTS, BLOCK_MSG, url_problem, open_url, HttpResponse, http_fetch,
                http_json as _http_json)
import pagelane  # noqa: E402
import pageproxy  # noqa: E402
import proxylane  # noqa: E402
import apiprobe  # noqa: E402
import paste  # noqa: E402
from pagelane import (page_routes, _get_text, _media_candidates, _media_ok,  # noqa: E402
                      _find_media, _bbc_media, MEDIA_PATS, MEDIA_SKIP, IFRAME_RE,
                      PLAYER_HINT, MEDIA_ANY, MEDIA_SCORE, MEDIA_EXT, PAGE_BUDGET, BBC_API)

# --------------------------------------------------------------------------
# boot diagnostics: printed before any third-party import can fail
# --------------------------------------------------------------------------
def _boot_report():
    import os as _os
    import shutil as _shutil
    import sys as _sys

    def w(p):
        try:
            if not _os.path.isdir(p):
                return "missing"
            t = _os.path.join(p, ".boottest")
            with open(t, "w") as fh:
                fh.write("x")
            _os.remove(t)
            return "writable"
        except Exception as e:  # noqa: BLE001
            return "NOT WRITABLE (%s)" % type(e).__name__

    tok = _os.environ.get("TELEGRAM_BOT_TOKEN", "")
    lines = [
        "=== BOOT ===",
        "python %s" % _sys.version.split()[0],
        "executable %s" % _sys.executable,
        "cwd %s" % _os.getcwd(),
        "uid %s" % getattr(_os, "getuid", lambda: "?")(),
        "/tmp %s" % w("/tmp"),
        "/data %s" % w("/data"),
        "/data/app %s" % w("/data/app"),
        "ffmpeg %s" % (_shutil.which("ffmpeg") or "not on PATH"),
        "ffprobe %s" % (_shutil.which("ffprobe") or "not on PATH"),
        "TELEGRAM_BOT_TOKEN %s (len %d)" % ("present" if tok else "MISSING", len(tok)),
        "PORT %s" % _os.environ.get("PORT", "(unset)"),
        "MODE %s" % _os.environ.get("MODE", "(unset)"),
        "=== END BOOT ===",
    ]
    for line in lines:
        print(line, flush=True)


try:
    _boot_report()
except Exception as _e:  # noqa: BLE001
    print("boot report failed: %r" % (_e,), flush=True)

from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup,
                      InputMediaPhoto, Update)
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

try:
    import telegram as _tg

    print("python-telegram-bot %s" % _tg.__version__, flush=True)
    # Only the version line is wanted here. Importing edge-tts costs 23 MB of the
    # plan's memory at boot and the voice feature imports it when it is used.
    from importlib.metadata import version as _libver

    try:
        print("edge-tts %s" % _libver("edge-tts"), flush=True)
    except Exception:  # noqa: BLE001
        print("edge-tts version unknown", flush=True)
except Exception as _e:  # noqa: BLE001
    print("library import problem: %r" % (_e,), flush=True)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
# httpx logs the full request URL, which contains the bot token. Keep it quiet.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("bot")

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
PORT = int(os.environ.get("PORT", "10000"))


def _pick_work_dir():
    """Hosts like FadeHost run a read-only filesystem except /data; never die over this."""
    for cand in (os.environ.get("WORK_DIR"), "/data/botwork", "/tmp/botwork"):
        if not cand:
            continue
        try:
            os.makedirs(cand, exist_ok=True)
            probe = os.path.join(cand, ".write-test")
            with open(probe, "w") as fh:
                fh.write("ok")
            os.remove(probe)
            return cand
        except Exception:  # noqa: BLE001
            continue
    import tempfile

    return tempfile.mkdtemp(prefix="botwork-")


WORK = _pick_work_dir()
pdfkit.WORK = WORK
brain.configure(WORK, http_fetch)
MAX_IN = 20 * 1024 * 1024          # Bot API getFile limit

# A local Bot API server in --local mode takes files up to 2000 MB, so the link and
# the splitter are only for what is still too big for it. Unset, this is Telegram's
# own 50 MB send limit, exactly as before.
LOCAL_API_ENV = "LOCAL_BOT_API"
LOCAL_API_PATH_ENV = "LOCAL_BOT_API_PATH_MAP"
LOCAL_API_MODE_ENV = "LOCAL_BOT_API_LOCAL_MODE"
LOCAL_MAX_ENV = "LOCAL_MAX_UPLOAD_MB"


def upload_ceiling():
    """The largest file the bot hands to Telegram itself, in bytes."""
    raw = (os.environ.get(LOCAL_MAX_ENV) or "").strip()
    if raw:
        try:
            mb = int(float(raw))
        except ValueError:
            mb = 0
        if mb > 0:
            return mb * 1024 * 1024
    if (os.environ.get(LOCAL_API_ENV) or "").strip():
        return 1900 * 1024 * 1024
    return 49 * 1024 * 1024


MAX_OUT = upload_ceiling()

# A playlist or a channel is read only as far as the cap, so a channel with a
# thousand videos costs the same as one with ten. PL_PROBE_MAX bounds what the
# probe extracts; the count the Settings button cycles is in settings_store.
JOB_TIMEOUT = int(os.environ.get("JOB_TIMEOUT", "600"))
VIDEO_MAX_SEC = 300                # refuse long re-encodes on a low-CPU box

VOICES = {"f": "ar-EG-SalmaNeural", "m": "ar-EG-ShakirNeural"}
JOB_SLOTS = max(1, int(os.environ.get("JOB_SLOTS", "2") or 2))
JOB_LOCK = asyncio.Semaphore(JOB_SLOTS)
DL_JOBS = {}          # download id -> that download's own state, so two never mix
DL_QUEUE = []         # download ids waiting for a slot, first come first served


def _resolve_bin(name, env_key):
    """System binary if present, otherwise the static build that static-ffmpeg ships."""
    p = os.environ.get(env_key)
    if p and os.path.exists(p):
        return p
    p = shutil.which(name)
    if p:
        return p
    try:
        import static_ffmpeg

        static_ffmpeg.add_paths()
    except Exception:  # noqa: BLE001
        pass
    return shutil.which(name) or name


FFMPEG = _resolve_bin("ffmpeg", "FFMPEG_BIN")
FFPROBE = _resolve_bin("ffprobe", "FFPROBE_BIN")


# --------------------------------------------------------------------------
# process helpers
# --------------------------------------------------------------------------
async def _run(cmd, timeout=JOB_TIMEOUT):
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise TimeoutError("job took too long")
    if proc.returncode != 0:
        raise RuntimeError(err.decode("utf-8", "ignore")[-700:])
    return out


async def ff(*args, timeout=JOB_TIMEOUT):
    return await _run(
        [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-threads", "1", *args],
        timeout=timeout,
    )


async def probe(path):
    """What ffprobe says about a file. A file it cannot read comes back empty, never as a raise."""
    info = {"duration": 0.0, "width": 0, "height": 0, "vcodec": "", "acodec": "", "size": 0}
    try:
        out = await _run(
            [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
            timeout=90,
        )
        data = json.loads(out.decode("utf-8", "ignore") or "{}")
    except Exception as e:  # noqa: BLE001  a truncated file is a fact, not a crash
        log.warning("probe could not read %s :: %s", os.path.basename(path), str(e)[:160])
        return info
    try:
        info["duration"] = float(data.get("format", {}).get("duration") or 0)
        info["size"] = int(data.get("format", {}).get("size") or 0)
    except Exception:
        pass
    for st in data.get("streams", []):
        if st.get("codec_type") == "video" and not info["vcodec"]:
            info["vcodec"] = st.get("codec_name", "")
            info["width"] = int(st.get("width") or 0)
            info["height"] = int(st.get("height") or 0)
        elif st.get("codec_type") == "audio" and not info["acodec"]:
            info["acodec"] = st.get("codec_name", "")
    return info


def hms(sec):
    sec = max(0, int(round(sec)))
    return f"{sec // 60}:{sec % 60:02d}"


def mb(n):
    return f"{n / (1024 * 1024):.1f} ميجا"


def display_name(title, path, fallback="ملف"):
    """The name Telegram shows for a downloaded file: the video's own title, made safe.

    The file on disk keeps its short stamp name, so nothing on the host changes;
    only what he sees in Telegram does. Idea from his yt-dlp module.
    """
    ext = os.path.splitext(path)[1].lower() or ".mp4"
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", str(title or ""))
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        return fallback + ext
    return (name[:80].strip(" .") or fallback) + ext


# --------------------------------------------------------------------------
# ffmpeg recipes
# --------------------------------------------------------------------------


def kb_quals(quals, jid=None):
    """One screen, at most eight buttons: the real qualities plus smallest and MP3.

    With a download id the choice is bound to *that* link, so a second link can
    never change what an older menu downloads.
    """
    rows, row = [], []
    for q in quals[:8]:
        label = q["t"] + (" · " + mb(q["size"]) if q.get("size") else "")
        data = ("lnk:%s:%s" % (jid, q["k"])) if jid else ("lnk:" + q["k"])
        row.append(InlineKeyboardButton(label, callback_data=data))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


CMDS_TEXT = (
    "*الأوامر اللي تكتبها بنفسك:*\n"
    "• قارن سامسونج 65 — يقارن نفس المنتج بين المصادر ويقولك الأرخص\n"
    "• بلغني لما سامسونج 65 ينزل تحت 25000 — متابعة سعر\n"
    "• متابعاتي — قايمة المتابعات\n"
    "• شيل متابعة سامسونج — تشيل متابعة\n"
    "• الإعدادات — تشغّل وتقفل كل حاجة بنفسك\n"
    "• الشيتاتي — كل شيتاتك المحفوظة\n"
    "• افتح شيت الاسم — تختار الشيت المفتوح\n"
    "• شيت جديد الاسم — شيت جديد فاضي\n"
    "• امسح شيت الاسم — تشيل شيت\n"
    "• المخزن — حالة الشيت المفتوح\n"
    "• الناقص — اللي محتاج تشتريه\n"
    "• رز = 5 — تظبط كمية صنف\n"
    "• /menu — القايمة من الأول\n"
)


HELP_TEXT = (
    "أهلاً يا محمد 👋\n\n"
    "ابعتلي أي فيديو أو ملف صوت، وأنا أعمل عليه اللي تحبه. أو اكتب أي كلام عربي "
    "وأحوّله لصوت تسمعه.\n\n"
    "*اللي البوت بيعمله:*\n"
    "• تحويل بين MP4 و MP3 و WAV و OGG\n"
    "• استخراج الصوت من الفيديو (وحتى كرسالة صوتية)\n"
    "• ضغط الفيديو عشان حجمه يصغر\n"
    "• قص من ثانية لثانية\n"
    "• تغيير المقاس: 9:16 للشورتس والريلز، 1:1، 16:9، 4:5\n"
    "• تسريع (1.5x / 2x) وتبطيء (0.5x)\n"
    "• صورة (ثامبنيل) من أي ثانية في الفيديو\n"
    "• تحويل مقطع لـ GIF\n"
    "• دمج ملف صوت على فيديو\n"
    "• شيل الصوت من الفيديو\n"
    "• تدوير الفيديو 90 / 180 / 270\n"
    "• معلومات الملف: المدة والحجم والدقة\n"
    "• كلام عربي ← ملف صوتي (سلمى أو شاكر)\n"
    "• ابعت لينك (يوتيوب/إنستجرام/بينترست/إكس/ساوند كلاود/تيك توك) وأنزّل الفيديو أو الصوت\n"
    "• وأي صفحة فيديو عادية (زي بي بي سي عربي) بجرّب أطلّع منها الفيديو\n"
    "• صوّر ورقة (فاتورة/إيصال/مستند) وأنا أعدّلها وأعملها PDF أو أطلع النص منها\n"
    "• PDF ← صور، ودمج أكتر من PDF في ملف واحد\n"
    "• ضغط الصور، وكولاج من كذا صورة\n"
    "• تغيير صيغة أي صوت أو فيديو (MP4/MKV/WEBM/AVI/MOV/MP3/WAV/OGG/M4A/FLAC/AAC)\n"
    "• QR كود لأي لينك أو نص\n"
    "• ترجمة عربي ↔ إنجليزي\n"
    "• الكتابة على الصورة (اسم أو لوجو)\n"
    "• معلومات أي ملف بالتفصيل\n"
    "• النص ← صوت بسرعات مختلفة\n"
    "• اعمل صورة من وصف بالكلام (واقعي / كرتون / أنمي / ٣د / بوستر)\n"
    "• شغل المخزن: عدّل شيت، داش بورد، رسوم، تنسيق، جدول ملخص، اسأل الشيت، "
    "ومخزن محفوظ يحسبلك الناقص\n"
    "• مقارنة نفس المنتج بين المصادر، وتنبيه لما السعر ينزل\n\n"
    "اكتب /menu في أي وقت تفتح القائمة من الأول.\n\n"
    "*حدود لازم تعرفها:*\n"
    "• أقصى ملف تبعتلياه 20 ميجا (ده حد تيليجرام نفسه، مش البوت).\n"
    "• أقصى حاجة أبعتهالك 50 ميجا.\n"
    "• الفيديو الطويل بياخد وقت: البوت شغال على سيرفر مجاني ضعيف، "
    "الدقيقة فيديو تقريباً بتاخد دقيقة أو أكتر.\n"
    "• ابعت الفيديو كـ *ملف* مش كصورة، عشان ميتضغطش.\n"
)


async def _retry_net(make, tries=3, pause=2.0):
    """Run a Telegram call, retrying a network hiccup instead of failing the job.

    On mobile data behind a VPN a single TimedOut is normal and the next attempt
    usually lands. Anything that is not a network error is raised at once, so a
    real refusal is never retried.
    """
    last = None
    for i in range(tries):
        try:
            return await make()
        except Exception as e:  # noqa: BLE001
            last = e
            if type(e).__name__ not in _NET_ERRORS:
                raise
            log.warning("telegram call failed (%s), try %d of %d: %s",
                        type(e).__name__, i + 1, tries, str(e)[:200])
            if i + 1 < tries:
                await asyncio.sleep(pause * (i + 1))
    raise last


async def ack(q, *args, **kwargs):
    """Answer a button press, and never let a late or repeated answer stop the work.

    Telegram rejects an answer that arrives more than about 15 seconds after the
    tap ("query is too old"), and it rejects a second answer on the same press.
    Neither is the user's fault and neither may stop the button from doing its job,
    so both are logged and swallowed.
    """
    try:
        return await q.answer(*args, **kwargs)
    except Exception as e:  # noqa: BLE001
        log.info("callback answer skipped (%s): %s", type(e).__name__, str(e)[:120])
        return None


async def edit_status(msg, text, markup=None):
    async def go():
        if markup is None:
            await msg.edit_text(text)
        else:
            await msg.edit_text(text, reply_markup=markup)

    try:
        await _retry_net(go, tries=2, pause=1.5)
    except Exception:  # noqa: BLE001
        pass


async def send_parts(update, path, caption, as_voice=False, markup=None, take_lock=True):
    """A file neither host would take: cut it into parts under the cap and send them
    in order, named, then say plainly that the last one has gone.

    Returns (sent_all, reason). A part that will not go is named, never dropped.
    take_lock is False when the caller already holds a job slot (the download lane).
    """
    msg = update.effective_message
    workdir = os.path.join(WORK, "parts_%d" % int(time.time()))
    if take_lock:
        async with JOB_LOCK:
            got = await asyncio.to_thread(upbox.split, path, FFMPEG, FFPROBE, MAX_OUT, workdir)
    else:
        got = await asyncio.to_thread(upbox.split, path, FFMPEG, FFPROBE, MAX_OUT, workdir)
    if not got.get("ok"):
        return False, got.get("reason") or ""
    parts = got.get("parts") or []
    total = len(parts)
    failed = []
    try:
        for i, part in enumerate(parts, 1):
            name = upbox.part_name(path, i, total, part)
            cap = (caption + "\n" if caption else "") + upbox.part_label(i, total)

            async def opener():
                with open(part, "rb") as fh:
                    return await (msg.reply_voice(voice=fh, caption=cap) if as_voice else
                                  msg.reply_document(document=fh, filename=name, caption=cap))

            try:
                await _retry_net(opener, tries=3, pause=3.0)
            except Exception as e:  # noqa: BLE001
                log.warning("part %d of %d did not go: %s", i, total, str(e)[:200])
                failed.append(i)
    finally:
        await asyncio.to_thread(upbox.cleanup, parts)
    if failed:
        for i in failed:
            await msg.reply_text(upbox.failed_part_message(i, total, others_ok=len(failed) < total))
        return False, ""
    await msg.reply_text(upbox.parts_message(total), reply_markup=markup)
    return True, ""


async def send_result(update, path, caption, as_voice=False, thumb=None):
    msg = update.effective_message
    size = os.path.getsize(path)
    if size > upbox.LINK_AT:
        # he chose the link over splitting: the file goes up, the chat gets the link
        got = await asyncio.to_thread(upbox.upload, path)
        if got.get("ok"):
            await msg.reply_text(upbox.link_message(path, got), parse_mode=None)
            return
        if size > MAX_OUT:
            # both hosts refused: parts under the cap, so a file that is fine still
            # arrives instead of ending in a failure line
            sent, why = await send_parts(update, path, caption, as_voice=as_voice)
            if sent:
                return
            reasons = " · ".join(x for x in (got.get("reason") or "", why or "") if x)
            await msg.reply_text(upbox.too_big_message(path, reasons))
            return
        # under the chat limit after all: the normal send below is still the best answer
    try:
        if as_voice:
            with open(path, "rb") as f:
                await msg.reply_voice(voice=f, caption=caption)
        else:
            with open(path, "rb") as f:
                await msg.reply_document(
                    document=f, filename=os.path.basename(path), caption=caption
                )
    except Exception as e:
        log.exception("send failed")
        await msg.reply_text("حصلت مشكلة وأنا ببعت الملف. جرّب تاني.")


async def tts(text, voice, out, tries=3, rate_pct=0):
    """Edge TTS with retries; the endpoint intermittently closes the socket."""
    import edge_tts

    rate = "%+d%%" % int(rate_pct)
    last = "unknown error"
    for i in range(tries):
        try:
            await edge_tts.Communicate(text, voice, rate=rate).save(out)
            if os.path.exists(out) and os.path.getsize(out) > 1000:
                return
            last = "audio came back empty"
        except Exception as e:  # noqa: BLE001
            last = str(e)[:200]
        await asyncio.sleep(2 + 2 * i)
    if voice == VOICES["m"]:
        try:
            await edge_tts.Communicate(text, "ar-SA-HamedNeural", rate=rate).save(out)
            if os.path.exists(out) and os.path.getsize(out) > 1000:
                return
        except Exception as e:  # noqa: BLE001
            last = str(e)[:200]
    raise RuntimeError(last)


# --------------------------------------------------------------------------
# link downloading
# --------------------------------------------------------------------------
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)
TIKTOK_RE = re.compile(r"https?://(?:www\.|m\.|vt\.|vm\.)?tiktok\.com/", re.I)
# A big file on a slow phone link needs far longer than a few minutes: 494 MB at
# 300 KiB/s is about 28 minutes. The stall watchdog is what stops a dead transfer
# now, so these are only the outer bound and must not cut a download that is moving.
YDL_TIMEOUT = int(os.environ.get("YDL_TIMEOUT", "1800"))
YDL_MAX_BYTES = int(os.environ.get("YDL_MAX_BYTES", str(300 * 1024 * 1024)))
DL_TIMEOUT = int(os.environ.get("DL_TIMEOUT", "1800"))
SITE_NAMES = (
    ("tiktok", "تيك توك"),
    ("youtube", "يوتيوب"),
    ("youtu.be", "يوتيوب"),
    ("facebook", "فيسبوك"),
    ("fb.watch", "فيسبوك"),
    ("instagram", "إنستجرام"),
    ("twitter", "تويتر"),
    ("x.com", "تويتر"),
    ("pinterest", "بينترست"),
    ("soundcloud", "ساوند كلاود"),
    ("reddit", "ريديت"),
    ("threads", "ثريدز"),
    ("snapchat", "سناب شات"),
)
# the sites that answer a plain link from a server, measured one by one
LINK_OK = ("يوتيوب، إنستجرام، بينترست، إكس (تويتر)، ساوند كلاود، تيك توك، "
           "وصفحات الفيديو العادية زي بي بي سي عربي")


def site_name(url):
    """The Arabic name for a link's site: sites/<id>.json first, then the old table."""
    try:
        known = SITES.name_for(url)
        if known:
            return known
    except Exception as e:  # noqa: BLE001
        log.warning("site registry lookup failed: %s", str(e)[:120])
    host = ""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""
    for key, name in SITE_NAMES:
        if key in host:
            return name
    return host or ""


_ydl_ver_cache = {"ver": None}


# --------------------------------------------------------------------------
# site logins: one cookies.txt that yt-dlp uses for reddit / facebook
# --------------------------------------------------------------------------
CK_FILE = os.path.join(WORK, "cookies.txt")
CK_MAX = 2 * 1024 * 1024
CK_SITES = {"reddit": ("reddit.com", "ريديت"), "facebook": ("facebook.com", "فيسبوك"),
            "youtube": ("youtube.com", "يوتيوب")}
CK_TEST = {"reddit": "https://www.reddit.com/r/videos/comments/6rrwyj/that_small_heart_attack/",
           "facebook": "https://www.facebook.com/radiokicksfm/videos/3676516585958356/",
           "youtube": "https://www.youtube.com/watch?v=jNQXAC9IVRw"}
LASTLINK = os.path.join(WORK, "lastlink.json")
_SEC = {}
_SEC_LOCK = threading.Lock()
SEC_TTL = 20 * 60


def ck_path():
    return os.environ.get("COOKIES_FILE") or CK_FILE


def _ck_lines(text):
    """Netscape cookies.txt or a browser json export -> list of tab lines."""
    text = (text or "").strip()
    if not text:
        return []
    if text[:1] in ("{", "["):
        try:
            data = json.loads(text)
        except Exception:  # noqa: BLE001
            return []
        items = data if isinstance(data, list) else (data.get("cookies") or [])
        out = []
        for c in items:
            if not isinstance(c, dict) or not c.get("name") or not c.get("domain"):
                continue
            dom = str(c["domain"])
            try:
                exp = int(float(c.get("expirationDate") or c.get("expires") or 0))
            except (TypeError, ValueError):
                exp = 0
            out.append("\t".join([dom, "TRUE" if dom.startswith(".") else "FALSE",
                                  str(c.get("path") or "/"),
                                  "TRUE" if c.get("secure") else "FALSE",
                                  str(exp), str(c["name"]), str(c.get("value") or "")]))
        return out
    out = []
    for line in text.splitlines():
        line = line.rstrip("\r\n")
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            parts = line.split()
        if len(parts) >= 7:
            out.append("\t".join(parts[:7]))
    return out


def ck_install(text):
    """Merge cookie lines into the single file yt-dlp reads."""
    lines = _ck_lines(text)
    if not lines:
        return {"ok": False, "reason": "مفيش كوكيز مفهومة في النص ده.", "added": 0}
    existing = {}
    path = ck_path()
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    parts = line.rstrip("\n").split("\t")
                    if len(parts) >= 7:
                        existing[(parts[0], parts[2], parts[5])] = "\t".join(parts)
        except OSError as e:
            log.warning("cookie read failed: %s", e)
    added = 0
    for line in lines:
        parts = line.split("\t")
        key = (parts[0], parts[2], parts[5])
        if key not in existing:
            added += 1
        existing[key] = line
    try:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("# Netscape HTTP Cookie File\n")
            fh.write("# written by the bot for yt-dlp - keep private\n\n")
            for line in existing.values():
                fh.write(line + "\n")
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except OSError as e:
        log.warning("cookie save failed: %s", e)
        return {"ok": False, "reason": "مش قادر أحفظ الملف على السيرفر.", "added": 0}
    return {"ok": True, "added": added, "total": len(existing), "status": ck_status()}


def ck_status():
    path = ck_path()
    st = {"exists": False, "size": 0, "when": 0, "sites": {}, "total": 0}
    if not os.path.isfile(path):
        return st
    try:
        st["size"] = os.path.getsize(path)
        st["when"] = os.path.getmtime(path)
        doms = set()
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("#") or "\t" not in line:
                    continue
                doms.add(line.split("\t")[0].lstrip(".").lower())
                st["total"] += 1
        for key, (dom, _n) in CK_SITES.items():
            st["sites"][key] = any(dom in d for d in doms)
        st["exists"] = st["total"] > 0
    except OSError as e:
        log.warning("cookie status failed: %s", e)
    return st


def ck_delete():
    try:
        if os.path.isfile(ck_path()):
            os.remove(ck_path())
        return True
    except OSError as e:
        log.warning("cookie delete failed: %s", e)
        return False


def _sec_new(uid):
    tok = os.urandom(16).hex()
    with _SEC_LOCK:
        now = time.time()
        for k, v in list(_SEC.items()):
            if v[1] < now:
                _SEC.pop(k, None)
        _SEC[tok] = (int(uid), now + SEC_TTL)
    return tok


def _sec_check(tok):
    with _SEC_LOCK:
        item = _SEC.get(tok)
        if not item or item[1] < time.time():
            return None
        return item[0]


def _sec_take(tok):
    with _SEC_LOCK:
        item = _SEC.get(tok)
        if not item:
            return None
        if item[1] < time.time():
            _SEC.pop(tok, None)
            return None
        return item[0]


def public_base():
    return (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL")
            or os.environ.get("APP_URL") or "").rstrip("/")


APP_URL_FILE = os.path.join(WORK, "app_url.txt")


def app_base():
    """The bot's own https address: from the host env, or the one he typed once."""
    base = public_base()
    if base:
        return base
    try:
        with open(APP_URL_FILE, encoding="utf-8") as fh:
            return fh.read().strip().rstrip("/")
    except OSError:
        return ""


def set_app_base(url):
    url = (url or "").strip().rstrip("/")
    if not url:
        return ""
    if not url.startswith("http"):
        url = "https://" + url
    if not re.match(r"^https?://[\w.-]+(:\d+)?(/.*)?$", url):
        return ""
    try:
        tmp = APP_URL_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(url)
        os.replace(tmp, APP_URL_FILE)
    except OSError as e:
        log.warning("app url save failed: %s", e)
        return ""
    return url


def _last_link(uid):
    try:
        with open(LASTLINK, encoding="utf-8") as fh:
            return (json.load(fh) or {}).get(str(uid)) or {}
    except Exception:  # noqa: BLE001
        return {}


def _last_link_set(uid, site_key, url):
    data = _last_link(uid)
    data[site_key] = url
    all_data = {}
    try:
        with open(LASTLINK, encoding="utf-8") as fh:
            all_data = json.load(fh) or {}
    except Exception:  # noqa: BLE001
        all_data = {}
    all_data[str(uid)] = data
    try:
        tmp = LASTLINK + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(all_data, fh, ensure_ascii=False)
        os.replace(tmp, LASTLINK)
    except OSError:
        pass


def ck_site_key(url):
    host = _host_of(url)
    if "youtu.be" in host or "youtube.com" in host:
        return "youtube"
    for key, (dom, _n) in CK_SITES.items():
        if dom in host:
            return key
    return ""


CK_PAGE = """<!doctype html><html dir="rtl" lang="ar"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>دخول المواقع</title>
<style>
body{font-family:system-ui,-apple-system,"Segoe UI",Roboto;background:#101418;color:#e8eef4;margin:0;padding:18px}
h2{font-size:20px;margin:4px 0 6px}
p{color:#a8b4c0;font-size:14px;line-height:1.7}
textarea{width:100%%;box-sizing:border-box;height:200px;background:#0b0f13;color:#e8eef4;
border:1px solid #2a3441;border-radius:10px;padding:12px;font-size:13px;direction:ltr;text-align:left}
button{width:100%%;margin-top:14px;padding:16px;font-size:18px;font-weight:700;border:0;
border-radius:12px;background:#2ecc71;color:#06210f}
small{color:#7c8794;display:block;margin-top:14px;line-height:1.7}
.ok{background:#12341f;border:1px solid #2ecc71;border-radius:12px;padding:16px;font-size:16px}
.bad{background:#341212;border:1px solid #e74c3c;border-radius:12px;padding:16px;font-size:16px}
</style></head><body>%s</body></html>"""


def ck_page_form(tok):
    body = ('<h2>🔑 دخول المواقع</h2>'
            '<p>الصق محتوى ملف <b>cookies.txt</b> هنا، وبعدين دوس حفظ. '
            'الملف بيوصل للسيرفر مباشرة ومش بيظهر في الشات.</p>'
            '<form method="post" action="/secret/%s">'
            '<textarea name="cookies" autocomplete="off" spellcheck="false" '
            'placeholder=".reddit.com&#9;TRUE&#9;/&#9;TRUE&#9;1790000000&#9;reddit_session&#9;..." required></textarea>'
            '<button type="submit">حفظ</button></form>'
            '<small>اللينك ده بيشتغل مرة واحدة وبينتهي بعد ٢٠ دقيقة. '
            'لو قفلته، ارجع للبوت واطلب لينك جديد.</small>' % tok)
    return CK_PAGE % body


def ck_page_done(res):
    if res.get("ok"):
        st = res.get("status") or {}
        bits = []
        for key, (_dom, name) in CK_SITES.items():
            bits.append("%s %s" % (name, "✅" if (st.get("sites") or {}).get(key) else "❌"))
        body = ('<div class="ok">تم الحفظ ✅<br><br>%s<br><br>'
                'ارجع للبوت ودوس «✅ اختبر».</div>' % " · ".join(bits))
    else:
        body = '<div class="bad">ماحصلش حفظ: %s</div>' % (res.get("reason") or "حاول تاني")
    return CK_PAGE % body


def ydl_reason(raw, state="error", site=""):
    """One Arabic sentence a person can act on. The code table lives in failures.py."""
    return failures.explain(raw, state)[1]


def _first_error(raw):
    for line in (raw or "").splitlines():
        if line.startswith("ERROR:") or "Error:" in line:
            return line.strip()[:200]
    tail = (raw or "").strip().splitlines()
    return tail[-1][:200] if tail else ""


def tiktok_resolve(url):
    """TikTok blocks datacenter IPs directly; a public resolver hands back the CDN link."""
    api = "https://tikwm.com/api/?hd=1&url=" + urllib.parse.quote(url, safe="")
    payload = _http_json(api, timeout=25)
    if not isinstance(payload, dict) or payload.get("code") != 0:
        msg = str(payload.get("msg") or payload.get("code")) if isinstance(payload, dict) else "bad payload"
        log.warning("tikwm refused %s :: %s", url, msg[:200])
        return None, "الموقع مش راضي يديني الفيديو ده (ممكن يكون خاص أو محذوف)."
    data = payload.get("data") or {}
    direct = data.get("hdplay") or data.get("play") or data.get("wmplay")
    if not direct:
        return None, "مالقيتش لينك تحميل للفيديو ده."
    info = {
        "title": (data.get("title") or "").strip()[:120],
        "dur": float(data.get("duration") or 0),
        "size": int(data.get("hd_size") or data.get("size") or 0),
        "direct": direct,
        "site": "تيك توك",
    }
    log.info("tiktok resolved id=%s dur=%s size=%s", data.get("id"), info["dur"], info["size"])
    return info, None


def _download_to(url, path, state, stop=None):
    with open_url(url, timeout=60) as resp, open(path, "wb") as fh:
        total = int(resp.headers.get("Content-Length") or 0)
        state["total"] = total
        while True:
            if stop is not None and stop():
                raise dlseg.Stopped("cancelled")
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            fh.write(chunk)
            state["got"] += len(chunk)
            if state["got"] > DL_MAX_BYTES:
                raise ValueError("file is bigger than the download ceiling")
    return state["got"]


PROGRESS_EVERY = float(os.environ.get("PROGRESS_SECONDS", "4"))

# A transfer that stops producing bytes is dead, not slow: this is measured on
# bytes received, so a download that keeps moving is never cut by it.
STALL_SECONDS = float(os.environ.get("STALL_SECONDS", "60") or 60)


class Stalled(Exception):
    """No new bytes for STALL_SECONDS. The partial is dropped and he is told."""


def stall_line(seconds=None):
    """One line, one next step: it stalled, and the retry button is under it."""
    return ("التنزيل وقف — مفيش بايت جديد نزل في آخر %s ثانية، فقفلته بدل ما يفضل معلّق. "
            "دوس «🔁 حاول تاني»." % _ar(int(STALL_SECONDS if seconds is None else seconds)))


class Cut(Exception):
    """The download was stopped before it finished: a kill, a timeout or a broken file."""

    def __init__(self, percent=None, why="cut"):
        super().__init__(why)
        self.percent = percent


def _last_pct(raw):
    """The last percentage yt-dlp printed, for the line he reads. None if it never said."""
    best = None
    for line in (raw or "").splitlines():
        hit = _DL_LINE.search(line)
        if hit:
            try:
                best = float(hit.group(1))
            except (TypeError, ValueError):
                continue
    return best


def cut_line(percent=None):
    """One line for a download that stopped short. The partial is gone; retry is the way on."""
    if percent:
        return ("التنزيل وقف عند %s٪ قبل ما يخلص، والملف الناقص اتمسح. دوس «🔁 حاول تاني»."
                % _ar(int(percent)))
    return "التنزيل وقف قبل ما يخلص، والملف الناقص اتمسح. دوس «🔁 حاول تاني»."


class _Live:
    """One status message, edited at most once every PROGRESS_EVERY seconds.

    A progress line must never cost the job: the first failed or rate-limited edit
    mutes the object for the rest of the job and the last text stays on screen.
    """

    def __init__(self, status, every=None):
        self.status = status
        self.every = PROGRESS_EVERY if every is None else every
        self.at = 0.0
        self.muted = False
        self.last = ""

    async def say(self, text, force=False):
        if self.muted or not text or text == self.last:
            return
        now = time.time()
        if not force and now - self.at < self.every:
            return
        self.at = now
        self.last = text
        try:
            await self.status.edit_text(text)
        except Exception as e:  # noqa: BLE001
            name = type(e).__name__
            if name == "BadRequest" and "not modified" in str(e).lower():
                return
            self.muted = True
            log.info("progress edits muted (%s): %s", name, str(e)[:120])


_DL_UNITS = {"B": 1, "KiB": 1024, "MiB": 1024 ** 2, "GiB": 1024 ** 3, "TiB": 1024 ** 4,
             "KB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3, "TB": 1000 ** 4}
_DL_LINE = re.compile(
    r"\[download\]\s+([\d.]+)%\s+of\s+~?\s*([\d.]+)\s*([KMGT]?i?B)"
    r"(?:\s+at\s+([\d.]+)\s*([KMGT]?i?B)/s)?(?:\s+ETA\s+([\d:]+))?")
_PROCESS_MARKS = ("[Merger]", "[FixupM3u8]", "[ExtractAudio]", "[VideoRemuxer]",
                  "[VideoConvertor]", "[Metadata]")


def _eta_secs(text):
    if not text:
        return 0
    parts = [int(p) for p in str(text).split(":") if p.isdigit()]
    if not parts:
        return 0
    secs = 0
    for part in parts:
        secs = secs * 60 + part
    return secs


def _prog_line(pct, got, total, speed=0.0, eta=0, label="بنزّل"):
    """The download line. A percentage only when there is a real total to divide by."""
    bits = []
    if total and pct is not None:
        bits.append("%s٪" % _ar(int(pct)))
        bits.append("%s من %s" % (_ar(mb(got)), _ar(mb(total))))
    elif got:
        bits.append(_ar(mb(got)))
    if speed:
        bits.append("%s/ث" % _ar(mb(speed)))
    if eta:
        bits.append("فاضل %s" % _ar(hms(eta)))
    return ("%s... " % label) + " · ".join(bits) + " ⏳"


async def _watch_progress(state, status, label="بنزّل", stall_after=None):
    """Bytes on disk, when the downloader cannot say how far along it is.

    With stall_after set, a transfer that stops producing bytes is marked in the
    state so the download itself can be halted. The test is bytes received, never
    the total time: a slow download that keeps moving is left alone.
    """
    live = _Live(status)
    last_got, last_at = 0, time.time()
    last_change = time.time()
    while True:
        await asyncio.sleep(max(1.0, PROGRESS_EVERY))
        got, total = int(state.get("got") or 0), int(state.get("total") or 0)
        now = time.time()
        if got != last_got:
            last_change = now
        speed = (got - last_got) / max(0.5, now - last_at)
        last_got, last_at = got, now
        pct = (100.0 * got / total) if total else None
        eta = int((total - got) / speed) if (total and speed > 1) else 0
        await live.say(_prog_line(pct, got, total, speed, eta, label))
        if stall_after and not state.get("stalled") and now - last_change >= stall_after:
            state["stalled"] = now
            log.warning("download stalled: no new bytes for %ds at %s",
                        int(stall_after), mb(got))


async def _disk_progress(outdir, prefix, live):
    """When the downloader will not say how far along it is, read the bytes on disk.

    Silent whenever a real percentage has already reached the message, so the two
    never fight over it; speed is floored at zero because a merge restarts the count.
    """
    last_got, last_at = 0, time.time()
    while True:
        await asyncio.sleep(max(1.0, PROGRESS_EVERY))
        got = 0
        try:
            names = os.listdir(outdir)
        except OSError:
            return
        for name in names:
            if name.startswith(prefix):
                try:
                    got += os.path.getsize(os.path.join(outdir, name))
                except OSError:
                    pass
        now = time.time()
        speed = max(0.0, (got - last_got) / max(0.5, now - last_at))
        last_got, last_at = got, now
        if "٪" in (live.last or ""):
            continue
        if got:
            await live.say(_prog_line(None, got, 0, speed))


async def _upload_ticker(status, label="بنرفع على تيليجرام"):
    """Telegram reports no bytes on the wire, so show elapsed time: honest, not a bar."""
    live = _Live(status)
    started = time.time()
    await live.say("%s... ⏱ %s" % (label, _ar(hms(0))), force=True)
    while True:
        await asyncio.sleep(max(2.0, PROGRESS_EVERY))
        await live.say("%s... ⏱ %s" % (label, _ar(hms(time.time() - started))))


# --------------------------------------------------------------------------
# his own download history: what he asked for, how it went, and where it landed
# --------------------------------------------------------------------------
DL_HISTORY_KEEP = 200


def _plain_url(u):
    """The link without its query or fragment, so no token or secret lands in a file."""
    try:
        p = urllib.parse.urlsplit(u or "")
    except Exception:  # noqa: BLE001
        return ""
    if not p.netloc:
        return (u or "")[:200]
    return ("%s://%s%s" % (p.scheme or "https", p.netloc, p.path))[:200]


def _history_path(uid):
    return os.path.join(WORK, str(uid), "history.jsonl")


def dl_history_add(uid, link, state, path="", size=0, note=""):
    """One line per attempt, in his own folder. Never raises: a diary cannot fail a download."""
    if not uid:
        return
    link = link or {}
    row = {"t": int(time.time()), "state": str(state)[:12],
           "title": (link.get("title") or "")[:90], "url": _plain_url(link.get("url")),
           "site": (link.get("site") or "")[:20],
           "file": os.path.basename(path or "")[:60], "size": int(size or 0),
           "note": str(note or "")[:60]}
    target = _history_path(uid)
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        if os.path.getsize(target) > 96 * 1024:
            with open(target, encoding="utf-8") as fh:
                keep = fh.readlines()[-DL_HISTORY_KEEP:]
            with open(target, "w", encoding="utf-8") as fh:
                fh.writelines(keep)
    except Exception as e:  # noqa: BLE001
        log.warning("history write failed: %s", str(e)[:120])


def dl_history_read(uid, limit=5):
    """The last few attempts, newest last."""
    out = []
    try:
        with open(_history_path(uid), encoding="utf-8") as fh:
            for line in fh.readlines()[-max(1, int(limit)):]:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return out


def _usable_media(info):
    """True only for a file ffprobe could actually read: any stream, or a real duration."""
    if not isinstance(info, dict):
        return False
    return bool(info.get("vcodec") or info.get("acodec") or float(info.get("duration") or 0) > 0)


def _drop_pieces(outdir, prefix):
    """A killed child leaves parts and notes behind: delete every piece of this attempt."""
    gone = 0
    try:
        names = os.listdir(outdir)
    except OSError:
        return 0
    for name in names:
        if name.startswith(prefix):
            try:
                os.remove(os.path.join(outdir, name))
                gone += 1
            except OSError:
                pass
    return gone


def _drop_partial(path):
    """A cancelled download leaves nothing behind: no half file, no resume note."""
    try:
        os.remove(path)
    except OSError:
        pass
    try:
        dlseg.clear_journal(path)
    except Exception:  # noqa: BLE001
        pass


async def download_direct(url, path, status, stop=None, label="بنزّل"):
    """Stream a resolved media URL to disk, updating the message as it goes.

    With SEG_CONNS above 1 and a server that advertises byte ranges, the file is
    fetched in parts. Anything unexpected - a part that fails, a 200 where a 206
    was promised, a short file - deletes the partial and falls back to one
    stream, so a part download can never leave him a half file.
    """
    why = url_problem(url)
    if why:
        raise ValueError(why)
    if os.path.exists(path):
        # A fresh attempt starts from an empty file. A leftover partial must never be
        # handed back as if it were the finished download.
        try:
            os.remove(path)
        except OSError:
            pass
    state = {"got": 0, "total": 0}

    def halt():
        """Stop for the reason the caller asked, or because nothing is arriving."""
        if stop is not None and stop():
            return True
        return bool(state.get("stalled"))

    watcher = asyncio.create_task(_watch_progress(state, status, label,
                                                  stall_after=STALL_SECONDS))
    try:
        target = await asyncio.to_thread(dlseg.probe, url)
        plan = dlseg.plan(target)
        if plan.mode == "parts":
            log.info("direct download in %d parts (%s): %s", plan.conns, plan.reason, url[:90])
            state["total"] = target.size
            ok = await asyncio.wait_for(
                asyncio.to_thread(dlseg.download_parts, url, path, target, plan.conns,
                                  state, stop=halt),
                timeout=DL_TIMEOUT)
            if stop is not None and stop():
                _drop_partial(path)
                raise dlseg.Stopped("cancelled")
            if state.get("stalled"):
                # never fall back on a stall: one stream would sit just as dead
                _drop_partial(path)
                raise Stalled("no bytes for %ds" % int(STALL_SECONDS))
            if not ok:
                log.warning("part download failed, one stream instead: %s", url[:90])
                try:
                    os.remove(path)
                except OSError:
                    pass
                state["got"] = 0
                state["total"] = 0
        if not os.path.exists(path) or os.path.getsize(path) == 0:
            dlseg.write_journal(path, url, target)
            try:
                await asyncio.wait_for(
                    asyncio.to_thread(_download_to, url, path, state, halt),
                    timeout=DL_TIMEOUT)
            except dlseg.Stopped:
                _drop_partial(path)
                if state.get("stalled"):
                    raise Stalled("no bytes for %ds" % int(STALL_SECONDS))
                raise
            dlseg.clear_journal(path)
    except asyncio.TimeoutError:
        raise TimeoutError("download took too long")
    finally:
        watcher.cancel()
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        raise RuntimeError("empty file")
    return path


def _offer_text(title, site, dur, size, ask="تنزّل إيه؟", note=""):
    bits = [("🔗 " + title) if title else "🔗 اللينك جاهز"]
    if site:
        bits.append("من: " + site)
    if dur:
        bits.append("المدة: " + hms(dur))
    if size:
        bits.append("الحجم التقريبي: " + mb(size))
    if note:
        bits.append(note)
    bits.append("")
    bits.append(ask)
    return "\n".join(bits)


def _slim_formats(info):
    """Only what a quality menu needs, so the remembered link stays small."""
    out = []
    for f in (info or {}).get("formats") or []:
        if not isinstance(f, dict):
            continue
        has_v = (f.get("vcodec") or "none") != "none"
        has_a = (f.get("acodec") or "none") != "none"
        if not has_v and not has_a:
            continue
        out.append({"h": int(f.get("height") or 0), "v": has_v, "a": has_a,
                    "tbr": float(f.get("tbr") or f.get("vbr") or f.get("abr") or 0),
                    "size": int(f.get("filesize") or f.get("filesize_approx") or 0)})
    return out[:60]


def _add_master_qualities(rec, media):
    """A master playlist hands yt-dlp one format, so the picker is read off the master.

    Without this a page-lane resolve has no quality list at all: the card sees one
    "quality" and downloads without asking, which is what he hit. The variant URLs
    are kept in the link so the height he picks is the file he gets.
    """
    if ".m3u8" not in str(media or ""):
        return rec
    heights = {f.get("h") for f in ((rec or {}).get("fmts") or []) if f.get("h")}
    if len(heights) >= 2:
        return rec          # the tool already gave a real choice: keep it
    try:
        variants = pagelane.master_variants(media)
    except Exception as e:  # noqa: BLE001
        log.info("master variants failed for %s :: %s", str(media)[:70], str(e)[:110])
        return rec
    dur = float((rec or {}).get("dur") or 0)
    # the master's own address says the codec even when the playlist does not
    low = str(media).lower()
    guess = "av1" if "av1" in low else ("h264" if "h264" in low else "")
    fmts, hls, codecs = [], {}, set()
    for v in variants:
        if not v.get("h") or not v.get("url"):
            continue
        kbps = float(v.get("tbr") or 0) / 1000.0        # bits/s to what yt-dlp calls tbr
        size = int(kbps * dur * 125) if (dur and kbps) else 0
        codec = v.get("codec") or guess
        fmts.append({"h": int(v["h"]), "v": True, "a": True, "tbr": kbps,
                     "size": size, "codec": codec})
        hls.setdefault(str(int(v["h"])), v["url"])
        if codec:
            codecs.add(codec)
    if len(fmts) < 2:
        return rec
    rec["fmts"] = fmts
    rec["hls"] = hls
    rec["codec"] = guess or (sorted(codecs)[0] if len(codecs) == 1 else "")
    log.info("master qualities for %s: %d variants, %s", str(media)[:70], len(fmts),
             rec["codec"] or "mixed")
    return rec


def _quality_menu(link):
    """The real qualities we can offer, biggest first, with a rough size each."""
    dur = float(link.get("dur") or 0)
    best, audio = {}, 0
    for f in link.get("fmts") or []:
        size = f["size"] or int(f["tbr"] * dur * 125)
        if f["v"]:
            h = f["h"]
            if not h:
                continue
            if h not in best or size > best[h][0]:
                best[h] = (size, f["a"])
        elif size > audio:
            audio = size
    codec = " (AV1)" if (link.get("codec") or "") == "av1" else ""
    quals = []
    for h in sorted(best, reverse=True)[:5]:
        size, has_audio = best[h]
        if not has_audio and audio:
            size += audio
        quals.append({"k": "q%d" % h, "t": "%dp%s" % (h, codec), "size": size})
    if len(best) > 1:
        low = min(best)
        size, has_audio = best[low]
        quals.append({"k": "qw", "t": "أصغر حجم", "size": size + (0 if has_audio else audio)})
    quals.append({"k": "a", "t": "صوت MP3", "size": 0})
    return quals


# specific routes first: what a page says about itself in plain words
# generic route: anything that looks like a media file, absolute or relative, quoted or escaped


def page_media(url):
    """Last resort after yt-dlp: read the page (and one level of iframes) and find the video."""
    got = page_routes(url)
    if not got["routes"]:
        return None
    return {"media": got["routes"][0][1], "title": got["title"], "dur": got["dur"]}


# --------------------------------------------------------------------------
# link cascade: try everything, remember per host what worked, never hang
# --------------------------------------------------------------------------
LINK_MEMO = os.path.join(WORK, "link_memo.json")
MEMO_TTL = int(os.environ.get("LINK_MEMO_TTL", str(6 * 3600)))   # seconds a resolved link stays
MEMO_MAX = 200                                                   # entries kept
MEMO_MAX_BYTES = 256 * 1024                                      # hard cap on the file
CASCADE_BUDGET = 28
# The deep diagnosis that only runs once every route has failed: the site's own api
# paths, and the body itself on a short-lived paste. Behind one switch so the suite
# can prove the block without touching the network.
DEEP_DIAG = {"on": True}
RESOLVE_HARD = 30          # the whole resolve can never run longer than this
RETRY_BUDGET = 12          # the one extra attempt before we answer
TRIED_AR = {"ytdlp": "الأداة", "bbc": "واجهة بي بي سي", "pattern": "وسوم الصفحة",
            "iframe": "الإطار", "generic": "البحث في الصفحة", "direct": "تحميل مباشر",
            "jsonld": "بيانات الصفحة المنظمة"}


MEMO_DROP = ("utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
             "fbclid", "gclid", "igshid", "si", "ref", "ref_src", "feature", "t")


def _memo_key(url):
    """One entry per link, not per site: two videos on one host are not the same video.

    The query stays in the key (it is what names the item on most sites) minus the
    tracking parameters, so the same link shared with utm junk still hits the cache.
    """
    try:
        parts = urllib.parse.urlsplit(url)
        kept = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=False)
                if k.lower() not in MEMO_DROP]
        query = urllib.parse.urlencode(sorted(kept))
        return "%s://%s%s%s" % (parts.scheme.lower(), parts.netloc.lower(),
                                parts.path.rstrip("/") or "/",
                                ("?" + query) if query else "")
    except Exception:  # noqa: BLE001
        return (url or "")[:300]


def _memo_read():
    """Fresh, unexpired entries only. An expired or host-only row is dropped on read."""
    try:
        with open(LINK_MEMO, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(data, dict):
        return {}
    now = time.time()
    out = {}
    for key, rec in data.items():
        if not isinstance(rec, dict) or "://" not in key:
            continue                      # rows from the old host-keyed cache
        if now - float(rec.get("t") or 0) > MEMO_TTL:
            continue
        out[key] = rec
    return out


def _memo_write(url, rec):
    key = _memo_key(url)
    if not key:
        return
    try:
        data = _memo_read()
        rec = dict(rec)
        rec["t"] = time.time()
        data[key] = rec
        if len(data) > MEMO_MAX:                       # newest win
            keep = sorted(data.items(), key=lambda kv: -float(kv[1].get("t") or 0))
            data = dict(keep[:MEMO_MAX])
        blob = json.dumps(data, ensure_ascii=False)
        while len(blob.encode("utf-8")) > MEMO_MAX_BYTES and data:
            oldest = min(data.items(), key=lambda kv: float(kv[1].get("t") or 0))[0]
            data.pop(oldest, None)
            blob = json.dumps(data, ensure_ascii=False)
        tmp = LINK_MEMO + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(blob)
        os.replace(tmp, LINK_MEMO)
    except Exception as e:  # noqa: BLE001
        log.warning("link memo write failed: %s", e)


def memo_stats():
    data = _memo_read()
    try:
        size = os.path.getsize(LINK_MEMO)
    except OSError:
        size = 0
    return {"count": len(data), "bytes": size}


def memo_clear():
    n = len(_memo_read())
    try:
        os.remove(LINK_MEMO)
    except OSError:
        pass
    return n


def _plain_ok(media):
    """A plain browser fetch works for a file; a playlist needs yt-dlp or ffmpeg."""
    return not media.lower().split("?")[0].endswith(".m3u8")


GALLERY_MAX = 10
GALLERY_TOTAL_BYTES = int(os.environ.get("GALLERY_TOTAL_MB", "60") or 60) * 1024 * 1024
MIN_FREE_BYTES = int(os.environ.get("MIN_FREE_MB", "150") or 150) * 1024 * 1024
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")
VID_EXT = (".mp4", ".webm", ".mov", ".m4v", ".mkv", ".ts")


def _is_playlist_url(url):
    """A link that points at an HLS playlist, not at a page."""
    try:
        path = urllib.parse.urlsplit(url).path.lower()
    except Exception:  # noqa: BLE001
        return False
    return path.endswith((".m3u8", ".m3u"))


def _playlist_ok(url, timeout=10):
    """Only take a pasted master as a master when the file really is one."""
    try:
        text = _get_text(url, timeout=timeout, limit=65536)
    except Exception as e:  # noqa: BLE001
        log.info("playlist check failed %s :: %s", url[:80], str(e)[:120])
        return False
    return bool(text) and text.lstrip().startswith("#EXTM3U")


def _playlist_expiry(url):
    """The epoch a stream path carries, or 0 when it carries none."""
    try:
        path = urllib.parse.urlsplit(url).path
    except Exception:  # noqa: BLE001
        return 0
    for part in re.split(r"[/,=]", path):
        if part.isdigit() and len(part) == 10:
            n = int(part)
            if 1600000000 <= n <= 4102444800:      # 2020..2100, not a random number
                return n
    return 0


def _left_ar(sec):
    """A length of time in his words."""
    mins = max(0, int(sec // 60))
    h, m = divmod(mins, 60)
    def word(n, one, two, few, many):
        if n == 1:
            return one
        if n == 2:
            return two
        return _ar(n) + (" " + few if 3 <= n <= 10 else " " + many)

    bits = []
    if h:
        bits.append(word(h, "ساعة", "ساعتين", "ساعات", "ساعة"))
    if m or not h:
        bits.append(word(m, "دقيقة", "دقيقتين", "دقايق", "دقيقة"))
    return " و".join(bits)


def _expiry_note(url):
    """One line saying how long a stream link stays good, or '' when it carries no expiry."""
    n = _playlist_expiry(url)
    if not n:
        return ""
    left = n - time.time()
    if left <= 60:
        return "⚠️ وقت اللينك ده خلص، فمش هينفع. هات اللينك تاني وأنا أنزّله."
    return "⏳ اللينك ده شغال كمان %s." % _left_ar(left)


def _reader_safe(url):
    """A reader may fetch a public page; it must never be handed an inside address.

    A host that does not resolve from here is exactly the case a reader is for, so
    this looks at the shape only: no name lookup, and no size or title test that a
    shell could slip past.
    """
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").strip(".").lower()
    except Exception:  # noqa: BLE001
        return False
    if (parts.scheme or "").lower() not in ("http", "https") or not host:
        return False
    if host in BAD_HOSTS or host.endswith(".local") or host.endswith(".internal"):
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return True                     # a name: the reader can reach it even when we cannot
    return not any(addr in net for net in PRIVATE_NETS if net.version == addr.version)


def _reader_line(a):
    """What one reader attempt did, in one short line for the failure block."""
    if not a.get("ok"):
        return ("مش موصل: " + (a.get("error") or "مفيش رد"))[:110]
    kb = max(1, int(a.get("bytes") or 0) // 1024)
    st = _ar(a.get("status") or 0)
    if not a.get("validated"):
        return "وصل %s · %s كيلو · مش صفحة" % (st, _ar(kb))
    n = int(a.get("routes") or 0)
    if not n:
        # which markers were in it, so a body that lost the player config says so
        return "وصل %s · %s كيلو · مفيش مسارات (initials=%s · sources=%s · script=%s)" % (
            st, _ar(kb), "أيوه" if a.get("initials") else "لا",
            _ar(a.get("sources") or 0), _ar(a.get("script") or 0))
    return "وصل %s · %s كيلو · %s مسار" % (st, _ar(kb), _ar(n))


def _proxy_line(a):
    """What one proxy attempt did, in one short line for the failure block."""
    a = a or {}
    if a.get("summary"):
        if not a.get("tried"):
            return "%s: مفيش لستة بروكسي" % failures.NO_EXIT
        return "%s: جرّبت %s عنوان ووصل %s" % (
            failures.NO_EXIT, _ar(a.get("tried") or 0), _ar(a.get("answered") or 0))
    if not a.get("ok"):
        return ("مش موصل: " + (a.get("error") or "مفيش رد"))[:110]
    kb = max(1, int(a.get("bytes") or 0) // 1024)
    st = _ar(a.get("status") or 0)
    if a.get("gate"):
        # the exit itself is in a region the site gates: a miss, and it says so
        return "وصل %s · %s كيلو · %s" % (st, _ar(kb), failures.AGE_GATE)
    n = int(a.get("routes") or 0)
    if not n:
        return "وصل %s · %s كيلو · مفيش مسارات" % (st, _ar(kb))
    return "وصل %s · %s كيلو · %s مسار" % (st, _ar(kb), _ar(n))


def _page_line(got):
    """What the direct fetch of the page looked like: the three markers that matter."""
    got = got or {}
    kb = max(1, int(got.get("size") or 0) // 1024)
    return "وصل %s كيلو · initials=%s · sources=%s · script=%s" % (
        _ar(kb), "أيوه" if got.get("initials") else "لا",
        _ar(got.get("sources") or 0), _ar(got.get("script") or 0))


def _api_line(f):
    """One api probe's answer, in one short line for the failure block."""
    f = f or {}
    if f.get("error"):
        return ("مش موصل: " + str(f["error"]))[:110]
    kind = {"json": "JSON", "html": "صفحة", "text": "نص"}.get(f.get("kind") or "", "فاضي")
    line = "%s · %s كيلو · %s" % (_ar(f.get("status") or 0),
                                  _ar(int(int(f.get("bytes") or 0) // 1024)), kind)
    if f.get("hint"):
        line += " · فيه لينك"
    return line


def _is_image(u):
    return u.lower().split("?")[0].endswith(IMG_EXT)


def _is_video(u):
    return u.lower().split("?")[0].endswith(VID_EXT) or ".m3u8" in u.lower()


async def gallery_resolve(url, timeout=45):
    """gallery-dl prints the file URLs for image and gallery sites; yt-dlp does not do those."""
    t0 = time.time()
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "gallery_dl", "-g", "--range", "1-%d" % GALLERY_MAX,
            *_ydl_cookies(), url,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env=_ydl_env(), limit=4 * 1024 * 1024)
    except Exception as e:  # noqa: BLE001
        log.info("gallery-dl could not start: %s", str(e)[:150])
        return [], 0.0
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        log.info("gallery-dl timed out on %s", url[:80])
        return [], time.time() - t0
    urls = []
    for line in (out or b"").decode("utf-8", "replace").splitlines():
        hit = re.search(r"https?://\S+", line)
        if not hit:
            continue
        u = hit.group(0).rstrip("\"',)")
        if u in urls or u.rstrip("/") == url.rstrip("/"):
            continue
        if not _is_image(u) and not _is_video(u):
            continue
        urls.append(u)
    return urls[:GALLERY_MAX], time.time() - t0


async def _probe_generic(url):
    """yt-dlp's generic extractor: a different path from the site extractor that just failed."""
    try:
        rc, out, killed = await run_ydl(
            ["-J", "--skip-download", "--force-generic-extractor", url], YDL_PROBE_TIMEOUT)
    except Exception as e:  # noqa: BLE001
        log.info("generic probe failed %s :: %s", url[:70], str(e)[:120])
        return None
    if killed:
        return None
    for line in reversed((out or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except Exception:  # noqa: BLE001
                continue
    return None


async def retry_pass(url, site, diag=None):
    """The one extra attempt before we tell him it did not work: other tools, other paths."""
    deadline = time.time() + RETRY_BUDGET
    diag = diag if diag is not None else {}

    async def generic():
        info = await _probe_generic(url)
        if not info:
            return None
        return ({"url": url, "title": info.get("title") or "",
                 "dur": float(info.get("duration") or 0), "site": site,
                 "size": int(info.get("filesize") or info.get("filesize_approx") or 0),
                 "fmts": _slim_formats(info)}, "generic")

    async def wide():
        page = await asyncio.to_thread(_get_text, url, 15)
        if not page:
            return None
        for u in _media_candidates(page, url)[:6]:
            if time.time() > deadline:
                return None
            if _plain_ok(u) and _media_ok(u):
                return ({"url": u, "direct": u, "title": "", "dur": 0, "site": site,
                         "fmts": []}, "wide")
        return None

    tasks = [asyncio.create_task(generic()), asyncio.create_task(wide())]
    try:
        while tasks:
            left = deadline - time.time()
            if left <= 0:
                break
            done, _pending = await asyncio.wait(tasks, timeout=left,
                                                return_when=asyncio.FIRST_COMPLETED)
            if not done:
                break
            for t in done:
                tasks.remove(t)
                try:
                    got = t.result()
                except Exception:  # noqa: BLE001
                    got = None
                if got:
                    for p in tasks:
                        p.cancel()
                    return got
    finally:
        for t in tasks:
            t.cancel()
    # last: gallery-dl with a longer window than the main cascade gives it
    try:
        urls, _secs = await gallery_resolve(url, timeout=10)
    except Exception:  # noqa: BLE001
        urls = []
    images = [u for u in urls if _is_image(u)]
    videos = [u for u in urls if not _is_image(u)]
    if images and not videos:
        return ({"url": images[0], "title": "", "dur": 0, "site": site, "fmts": [],
                 "gallery": images}, "gallery")
    if urls:
        u = (videos or urls)[0]
        if _plain_ok(u) and _media_ok(u):
            return ({"url": u, "direct": u, "title": "", "dur": 0, "site": site,
                     "fmts": []}, "gallery")
    return None, ""


_FAIL_BLOCKS = {}          # user id -> the plain-text block of his last failure
_BUILD = {"id": None}


def build_id():
    """Which code is running: the host's commit, the git one, or the file's own time."""
    if _BUILD["id"] is None:
        v = (os.environ.get("GIT_COMMIT") or os.environ.get("SOURCE_VERSION") or "").strip()
        if not v:
            try:
                v = subprocess.run(
                    ["git", "rev-parse", "--short", "HEAD"],
                    cwd=os.path.dirname(os.path.abspath(__file__)),
                    capture_output=True, text=True, timeout=5).stdout.strip()
            except Exception:  # noqa: BLE001
                v = ""
        if not v:
            try:
                v = "build " + time.strftime("%Y-%m-%d %H:%M",
                                             time.localtime(os.path.getmtime(os.path.abspath(__file__))))
            except Exception:  # noqa: BLE001
                v = "غير معروف"
        _BUILD["id"] = v
    return _BUILD["id"]


SEG_TEST_URLS = (
    "https://ash-speed.hetzner.com/20MB.bin",
    "http://ipv4.download.thinkbroadband.com/20MB.zip",
)


def _seg_measure(url, conns, work):
    """Time one download of the same file with this many connections."""
    target = dlseg.probe(url)
    if not target.size or not target.ranges_ok:
        return None
    path = os.path.join(work, "segtest_%d.bin" % conns)
    t0 = time.time()
    ok = dlseg.download_parts(url, path, target, conns, {"got": 0, "total": target.size})
    spent = time.time() - t0
    try:
        got = os.path.getsize(path)
    except OSError:
        got = 0
    try:
        os.remove(path)
    except OSError:
        pass
    if not ok or got != target.size:
        return None
    return spent, target.size


async def cmd_brain(update, ctx):
    """Which model answers now, or store the key he pastes: /brain gsk_..."""
    msg = update.effective_message
    arg = "".join(getattr(ctx, "args", None) or []).strip().strip("«»\"'")
    if arg:
        name = brain.provider_for_key(arg)
        if not name:
            await msg.reply_text(
                "اللي وصلني مش شكله مفتاح. ابعت المفتاح لوحده في رسالة، من غير أي "
                "كلام معاه، ويكون كامل من غير مسافات.")
            return
        try:
            brain.save_key(name, arg)
        except Exception as e:  # noqa: BLE001
            log.warning("brain key save failed: %s", e)
            await msg.reply_text("مش عارف أحفظ المفتاح. جرّب تبعته تاني.")
            return
        try:
            await msg.delete()  # keep the key out of the chat history
        except Exception:  # noqa: BLE001
            pass
        await msg.reply_text(
            "تمام، حفظت مفتاح %s ومسحت رسالتك. من دلوقتي الردود بتيجي منه، "
            "ولو خلص مسموحه بيغطي مكانه موديل تاني.\n"
            "جرّب تسألني أي حاجة أو ابعت شيت وأنا أعدّله." % name)
        return
    lines = []
    ready = []
    for row in brain.status():
        mark = "✅" if row["ready"] else "▫️"
        if row["ready"]:
            ready.append(row["name"])
        lines.append("%s %s — %s\n   %s" % (mark, row["name"], row["model"], row["note"]))
    if ready:
        head = "🧠 اللي بيرد دلوقتي: %s" % ready[0]
        if len(ready) > 1:
            head += "\nوبعده لو خلص: " + "، ".join(ready[1:])
    else:
        head = "🧠 مفيش مفتاح لسه — برد بالموديل المجاني القديم"
    tail = ("\n\nعايز ردود أذكى؟ اعمل مفتاح مجاني من aistudio.google.com "
            "(من غير فيزا) وابعته لي في رسالة لوحده كده:\n"
            "/brain AIza...\nوهمسح رسالتك على طول.")
    await msg.reply_text(head + "\n\n" + "\n".join(lines) + tail)


async def cmd_segspeed(update, ctx):
    """Owner only: measure one against three connections on this host, and say nothing to anyone else."""
    owner = _owner_uid()
    uid = update.effective_user.id if update.effective_user else 0
    if not owner or uid != owner:
        return
    msg = await update.message.reply_text("بجرب السرعة على السيرفر... ⏱")
    work = os.path.join(WORK, "tmp")
    os.makedirs(work, exist_ok=True)
    lines = []
    for url in SEG_TEST_URLS:
        try:
            one = await asyncio.to_thread(_seg_measure, url, 1, work)
            three = await asyncio.to_thread(_seg_measure, url, 3, work)
        except Exception as e:  # noqa: BLE001
            lines.append("فشل: %s" % str(e)[:80])
            continue
        if not one or not three:
            lines.append("السيرفر ده مش بيدعم التقسيم: %s" % _host_of(url))
            continue
        gain = one[0] / three[0] if three[0] else 0
        line = ("%s · %.1f ميجا" % (_host_of(url), one[1] / (1024 * 1024))
                + "\nواحد: %.1f ث · تلاتة: %.1f ث · الفرق %.2f×" % (one[0], three[0], gain))
        lines.append(line)
        try:
            ops_log("segspeed", True, three[0], "%s 1=%.2fs 3=%.2fs x%.2f"
                    % (_host_of(url), one[0], three[0], gain))
        except Exception:  # noqa: BLE001
            pass
        break
    text = "\n".join(lines) or "مفيش سيرفر مناسب للتجربة دلوقتي."
    await edit_status(msg, "⏱ قياس التحميل\n" + text)


def kb_fail():
    """The one button every failure carries: the details, as text he can forward."""
    return InlineKeyboardMarkup([[InlineKeyboardButton("📋 انسخ التفاصيل", callback_data="fd:1")]])


async def on_fail_details(update, ctx):
    """Hand back the last failure's block as plain text, never as an image."""
    q = update.callback_query
    await ack(q)
    uid = update.effective_user.id if update.effective_user else 0
    block = _FAIL_BLOCKS.get(uid) or ""
    if not block:
        await q.message.reply_text("مفيش تفاصيل محفوظة. جرّب اللينك تاني وأنا هطلعها.", parse_mode=None)
        return
    await q.message.reply_text(block, parse_mode=None)


async def link_failed(update, status, url, raw, lanes=None):
    """A failed download: one short line with one next step, and the block behind the button."""
    host = _host_of(url)
    code = failures.classify(raw if isinstance(raw, str) else "", "error", lanes)
    saved = False
    if code == "F-08":
        try:                            # he has a session saved: it went stale, that is the ask
            saved = bool(ck_status().get("exists"))
        except Exception:  # noqa: BLE001
            saved = False
    text = failures.sentence(code, session_expired=saved)
    uid = update.effective_user.id
    try:
        block = failures.detail_block(
            code, raw, host, build_id(), "yt-dlp " + (ydl_version() or ""), lanes=lanes)
        if ck_site_key(url):            # a site he can log into: the hint lives in the block
            block += "\nالجلسة: «⚙️ الإعدادات» ← «🔑 دخول المواقع» لو عنده جلسة محفوظة."
        _FAIL_BLOCKS[uid] = block
        # the lane-by-lane breakdown is for the log and the button, never his chat
        log.warning("failure %s on %s\n%s", code, host, block)
    except Exception as e:  # noqa: BLE001
        log.warning("failure block failed: %s", str(e)[:120])
    await edit_status(status, "❌ %s · %s" % (code, text), markup=kb_fail())


def _fail_line(url):
    """The one line he sees when every route failed. Always ends with a next step."""
    line = ("مش عارف أنزّل اللينك ده من السيرفر 🙏\n"
            "نزّله من تليفونك وابعتهولي الملف وأنا أظبطه وأبعتهولك.")
    if ck_site_key(url):
        line += "\nولو عندك جلسة محفوظة: «⚙️ الإعدادات» ← «🔑 دخول المواقع»."
    return line


async def _progress(status, t0):
    """Keep the status line moving so he can see it is working, not hung."""
    steps = ("بفتح اللينك... 🔗", "بجرّب طريقة تانية... 🔄", "لسه بحاول... ⏳")
    i = 0
    try:
        while True:
            await asyncio.sleep(5)
            el = int(time.time() - t0)
            i = min(i + 1, len(steps) - 1)
            await edit_status(status, "%s (%s ث)" % (steps[i], _ar(el)))
    except asyncio.CancelledError:
        raise


async def resolve_media(url, site, status=None, diag=None):
    """The unattended cascade. Returns (link_dict, how, tried, raw_output).

    diag, when given, is filled with one short line per lane saying what that lane
    saw. It travels into the failure block so a report from his phone tells us
    which lane was reached and what stopped it, instead of only the loudest tool.
    """
    why = url_problem(url)
    if why:
        raise ValueError(why)
    host = _host_of(url)
    tried = []
    raw = ""
    diag = diag if diag is not None else {}

    def say(name, text):
        diag[name] = str(text or "").strip()[:140]
    if _READER_PROBE.get("line"):
        say("reader:probe", _READER_PROBE["line"])
    deadline = time.time() + CASCADE_BUDGET
    memo = _memo_read().get(_memo_key(url)) or {}

    async def probe(target):
        nonlocal raw
        if time.time() > deadline:
            return None
        try:
            info, state, out = await asyncio.wait_for(ydl_probe(target), YDL_PROBE_TIMEOUT + 15)
        except Exception as e:  # noqa: BLE001
            log.info("probe gave up on %s :: %s", target[:80], str(e)[:120])
            say("yt-dlp", "الأداة وقعت: " + str(e)[:100])
            return None
        raw = out or raw
        if state != "ok":
            tail = [ln.strip() for ln in str(out or "").splitlines() if ln.strip()]
            say("yt-dlp", "الأداة رجعت: " + (tail[-1] if tail else "مفيش نتيجة")[:110])
        return info if state == "ok" else None

    def pack(info, media, direct=False, title="", dur=0):
        rec = {"url": media, "title": title or (info or {}).get("title") or "",
               "dur": float((info or {}).get("duration") or dur or 0), "site": site,
               "fmts": _slim_formats(info)}
        if direct:
            rec["direct"] = media
        else:
            rec["size"] = int((info or {}).get("filesize")
                              or (info or {}).get("filesize_approx") or 0)
        entries = [e for e in (info or {}).get("entries") or [] if isinstance(e, dict)]
        if entries:
            rec["playlist"] = {
                "title": (info or {}).get("title") or "",
                "count": int((info or {}).get("playlist_count") or len(entries)),
                "items": [{"url": e.get("webpage_url") or e.get("url") or "",
                           "title": e.get("title") or "",
                           "dur": float(e.get("duration") or 0)} for e in entries[:PL_PROBE_MAX]],
            }
        return rec

    # 0) the way that worked last time for this host, straight away
    if memo.get("how") and memo.get("media"):
        media = memo["media"]
        kept = {"title": memo.get("title") or "", "dur": memo.get("dur") or 0}
        t0 = time.time()
        info = await probe(media)
        tried.append(("محفوظ", time.time() - t0))
        if info:
            log.info("link via remembered %s for %s", memo["how"], host)
            return pack(info, media, **kept), memo["how"], tried, raw
        if memo["how"].endswith("+direct") and _plain_ok(media) and _media_ok(media, min_bytes=50000):
            return pack(None, media, True, **kept), memo["how"], tried, raw
        log.info("remembered way failed for %s, full cascade", host)

    # 0) a supplied playlist: read the file itself, no page, no cookies, no referer
    if _is_playlist_url(url):
        if await asyncio.to_thread(_playlist_ok, url):
            info = await probe(url)
            if info:
                log.info("playlist taken directly for %s", host)
                return pack(info, url), "playlist", tried, raw
            say("الصفحة", "اللينك بلاي ليست، بس مش قادر أقرا الفيديوهات منه")
        else:
            say("الصفحة", "اللينك شكله بلاي ليست بس مش راضي ينزل")

    # 1) three lanes at once. The first one that produces usable media wins and the others are
    #    cancelled on the spot — a lane that has not answered yet is not worth waiting for.
    async def lane_ydl():
        info = await probe(url)
        if not info:
            return None
        _memo_write(url, {"how": "ytdlp", "media": url, "title": info.get("title") or "",
                          "dur": float(info.get("duration") or 0)})
        return pack(info, url), "ytdlp"

    async def lane_page():
        ua = ""
        try:
            ua = SITES.ua_for(url)          # a site file may ask for a desktop agent
        except Exception:  # noqa: BLE001
            ua = ""
        hdrs = {"User-Agent": ua} if ua else None
        kept = {}                       # the largest reader body, for the paste fallback
        try:
            got = await asyncio.to_thread(page_routes, url,
                                          min(deadline, time.time() + PAGE_BUDGET), hdrs)
        except Exception as e:  # noqa: BLE001
            log.info("page routes failed %s :: %s", url[:80], str(e)[:150])
            say("الصفحة", "ما قدرتش أفتح الصفحة: " + str(e)[:90])
            return None
        if not got["routes"]:
            say("مباشر", _page_line(got))   # what the site itself handed this host
            if got.get("player"):
                # it answered, and only its own player holds the video
                say("اللاعب", "%s (%s) ومفيش لينك جاهز" % (failures.PLAYER_ONLY,
                                                           got["player"]))
            head300 = (got.get("head") or "")[:300]
            try:                            # what a shell looks like: the log, never his message
                ops_log("page:shell", False, 0.0, "%s :: %r" % (host, head300[:90]))
            except Exception:  # noqa: BLE001
                pass
            log.warning("page shell %s (%d bytes, title %r) :: %r", host,
                        int(got.get("size") or 0), (got.get("title") or "")[:40], head300)
            # The site refuses this host: the fetch above came back with a page that has
            # no media in it. A reader service fetches the same page from its own IP. Only
            # the page moves; the media it yields is fetched from the CDN by us. It runs
            # here, before the other domains, so it always gets its few seconds.
            if _reader_safe(url):
                def _take(body):
                    res = page_routes(url, min(deadline, time.time() + 2), hdrs, body)
                    return res if (res or {}).get("routes") else None

                # Two ways past a page this host is refused, side by side so neither
                # waits for the other: a reader service, and a free proxy whose exit
                # the site serves whole. The first one that yields media wins.
                rreport, preport = [], []
                rkeep, pkeep = {}, {}
                t1 = time.time()
                lanes_read = {
                    "reader": asyncio.ensure_future(asyncio.to_thread(
                        pageproxy.read, url, _take,
                        min(9.0, max(2.0, deadline - time.time())), rreport, rkeep)),
                    "proxy": asyncio.ensure_future(asyncio.to_thread(
                        proxylane.read, url, _take,
                        min(20.0, max(4.0, deadline - time.time() - 3)), preport, pkeep)),
                }
                pname, pwin, again = "", "", None
                pending = set(lanes_read.values())
                while pending:
                    done, pending = await asyncio.wait(
                        pending, timeout=max(1.0, deadline - time.time()),
                        return_when=asyncio.FIRST_COMPLETED)
                    if not done:
                        break
                    for task in done:
                        which = "proxy" if task is lanes_read["proxy"] else "reader"
                        try:
                            name, value = task.result()
                        except Exception as e:  # noqa: BLE001
                            name, value = "", None
                            log.info("%s lane failed %s :: %s", which, host, str(e)[:120])
                        if value and value.get("routes"):
                            pname, again, pwin = name, value, which
                            break
                    if again:
                        break
                for task in pending:        # the other way stops asking now
                    task.cancel()
                kept.update(rkeep)
                kept.update(pkeep)
                for a in preport:
                    if a.get("summary"):
                        say("proxy:sum", _proxy_line(a))
                    elif a.get("ok"):
                        say("proxy:" + str(a.get("proxy")), _proxy_line(a))
                for a in rreport:           # every attempt, win or lose, in the block
                    say("reader:" + str(a.get("proxy")), _reader_line(a))
                if not again:
                    tail = [r for r in preport if r.get("head")]
                    try:                    # what the body actually started with: log only
                        ops_log("page:no-exit", False, time.time() - t1,
                                "%s :: %s" % (host, str((tail[-1].get("head")
                                                         if tail else "") or "")[:200]))
                    except Exception:  # noqa: BLE001
                        pass
                if again and again.get("routes"):
                    again["routes"] = [("proxy:" + r, m) for r, m in again["routes"]]
                    got = again
                    log.info("page through %s:%s for %s -> %d bytes, %d route(s), %.1fs",
                             pwin, pname, host, int(again.get("size") or 0),
                             len(again["routes"]), time.time() - t1)
                    try:
                        ops_log("page:proxy", True, time.time() - t1,
                                "%s via %s:%s" % (host, pwin, pname))
                    except Exception:  # noqa: BLE001
                        pass
            # the same page often still comes whole from the site's own other domains
            try:
                alts = SITES.alt_urls(url)
            except Exception:  # noqa: BLE001
                alts = []
            log.info("page shell %s: %d other domain(s) then the phone page", host, len(alts))
            alt_until = min(deadline, time.time() + 8)   # the domains share one window
            for alt in alts:
                if time.time() > alt_until - 1:
                    break
                t1 = time.time()
                try:
                    again = await asyncio.to_thread(page_routes, alt,
                                                   min(alt_until, time.time() + 4), hdrs)
                except Exception as e:  # noqa: BLE001
                    log.info("page alt %s failed :: %s", _host_of(alt), str(e)[:90])
                    continue
                log.info("page alt %s -> %d bytes, %d route(s), %.1fs", _host_of(alt),
                         int(again.get("size") or 0), len(again.get("routes") or []),
                         time.time() - t1)
                if again.get("routes"):
                    log.info("page shell on %s, full page on %s", host, _host_of(alt))
                    got = again
                    break
        if not got["routes"]:
            # last resort on the same host: the phone version of the page is a smaller
            # document that the site renders whole, instead of the desktop app shell
            try:
                mob = SITES.fallback_ua(url)
            except Exception:  # noqa: BLE001
                mob = ""
            if mob and time.time() < deadline - 2:
                t1 = time.time()
                try:
                    again = await asyncio.to_thread(page_routes, url,
                                                   min(deadline, time.time() + 5),
                                                   {"User-Agent": mob})
                    log.info("page phone agent %s -> %d bytes, %d route(s), %.1fs", host,
                             int(again.get("size") or 0), len(again.get("routes") or []),
                             time.time() - t1)
                    if again.get("routes"):
                        log.info("page shell on %s with the desktop agent, full page with the phone one", host)
                        got = again
                except Exception as e:  # noqa: BLE001
                    log.info("page phone agent failed %s :: %s", host, str(e)[:90])
        if not got["routes"]:
            # Every route failed. Before the sentence he sees, two things go in the block:
            # the api paths the site's own player could call, and, when the page carried a
            # player config that lost its sources, the body itself on a one-hour paste.
            # Either a file comes out of this, or the real bytes do.
            if DEEP_DIAG["on"]:
                found = []
                try:
                    for tpl, facts in await asyncio.to_thread(apiprobe.run, url, 2.5, 3.0):
                        say("api:" + str(facts.get("path") or tpl), _api_line(facts))
                        if facts.get("media"):
                            found.append(facts["media"])
                except Exception as e:  # noqa: BLE001
                    log.info("api probe failed %s :: %s", host, str(e)[:110])
                for media in found[:2]:
                    # an api that hands back a stream is a download, not a note
                    if time.time() > deadline - 1:
                        break
                    info = await probe(media)
                    if info:
                        _memo_write(url, {"how": "api", "media": media,
                                          "title": info.get("title") or "",
                                          "dur": float(info.get("duration") or 0)})
                        log.info("api lane won for %s: %s", host, media[:80])
                        return pack(info, media), "api"
                    if _plain_ok(media) and _media_ok(media, min_bytes=50000):
                        _memo_write(url, {"how": "api+direct", "media": media,
                                          "title": "", "dur": 0})
                        log.info("api lane gave a plain stream for %s: %s", host, media[:80])
                        return pack(None, media, True), "api+direct"
                body = str((kept or {}).get("body") or "")
                if not any(m in body for m in ("window.initials", '"sources"')):
                    body = str((got or {}).get("page") or "")
                left = deadline - time.time()
                if body and left > 3 and any(m in body for m in ("window.initials",
                                                                 '"sources"')):
                    try:
                        link = await asyncio.to_thread(paste.upload, body, min(9.0, left - 1))
                    except Exception as e:  # noqa: BLE001
                        link = ""
                        log.info("paste failed %s :: %s", host, str(e)[:110])
                    if link:
                        say("نسخة الصفحة", link)
            head = (got.get("title") or "").strip()[:60]
            if got.get("gate"):
                # the site wants age verification and a login for this server's region,
                # so it sends no player config at all. Nothing here is ours to fix, and
                # the block must not send him looking for a bug that does not exist.
                say("الصفحة", "%s: الموقع بيطلب تأكيد السن والدخول ومفيش بيانات تشغيل · %s كيلو"
                    % (failures.AGE_GATE, _ar(max(1, int(got.get("size") or 0) // 1024))))
            else:
                say("الصفحة", "الصفحة نزلت %s كيلو%s ومفيش فيها لينك فيديو"
                    % (_ar(max(1, int(got.get("size") or 0) // 1024)),
                       (" — «%s»" % head) if head else " من غير عنوان"))
            return None
        refused = ""
        for route, media in got["routes"]:
            if time.time() > deadline:
                return None
            info = await probe(media)
            rec = pack(info, media, title=got["title"], dur=got["dur"]) if info else None
            if ".m3u8" in str(media):
                # A master is not a file. Even with the tool dead, the master says what
                # qualities it carries, so he gets the picker instead of one silent pick.
                rec = rec or pack(None, media, title=got["title"], dur=got["dur"])
                _add_master_qualities(rec, media)
            if rec:
                _memo_write(url, {"how": route, "media": media, "title": got["title"],
                                  "dur": got["dur"]})
                return rec, route
            if _plain_ok(media) and _media_ok(media, min_bytes=50000):
                _memo_write(url, {"how": route + "+direct", "media": media,
                                  "title": got["title"], "dur": got["dur"]})
                return (pack(None, media, True, title=got["title"], dur=got["dur"]),
                        route + "+direct")
            refused = "لينك في الصفحة اترفض (%s)" % _host_of(media)
        say("الصفحة", refused or "الصفحة نزلت ومالقيتش لينك شغال")
        return None

    async def lane_gallery():
        window = max(3.0, min(10.0, deadline - time.time()))
        gal, _secs = await gallery_resolve(url, timeout=window)
        if not gal:
            say("gallery-dl", "مفيش صور ولا فيديو في الصفحة")
            return None
        images = [u for u in gal if _is_image(u)]
        videos = [u for u in gal if not _is_image(u)
                  and not u.lower().split("?")[0].endswith(".m3u8")]
        if images and not videos:
            return ({"url": images[0], "title": "", "dur": 0, "site": site,
                     "fmts": [], "gallery": images}, "gallery")
        media = (videos or gal)[0]
        info = await probe(media)
        if info:
            return pack(info, media), "gallery"
        if _plain_ok(media) and _media_ok(media, min_bytes=50000):
            return pack(None, media, True), "gallery+direct"
        return None

    try:
        wanted = SITES.lanes_for(url)
    except Exception as e:  # noqa: BLE001
        log.warning("site registry lanes failed: %s", str(e)[:120])
        wanted = None
    lanes = {}
    if not wanted or "ytdlp" in wanted:
        lanes[asyncio.create_task(lane_ydl())] = "yt-dlp"
    if not wanted or "page" in wanted:
        lanes[asyncio.create_task(lane_page())] = "الصفحة"
    if not wanted or "gallery" in wanted:
        lanes[asyncio.create_task(lane_gallery())] = "gallery-dl"
    if not lanes:                      # a site file that lists nothing usable: do not stall
        lanes[asyncio.create_task(lane_ydl())] = "yt-dlp"
    started = {t: time.time() for t in lanes}
    held = [n for n in ("الصفحة", "gallery-dl") if n not in lanes.values()]

    def start_held():
        """The site file said these lanes cannot help. A crashed yt-dlp says otherwise."""
        while held and time.time() < deadline - 1.5:
            name = held.pop(0)
            t = asyncio.create_task(lane_page() if name == "الصفحة" else lane_gallery())
            lanes[t] = name
            started[t] = time.time()
            log.info("lane %s added after yt-dlp gave nothing for %s", name, host)
    try:
        while lanes:
            left = deadline - time.time()
            if left <= 0:
                break
            done, _pending = await asyncio.wait(list(lanes), timeout=left,
                                                return_when=asyncio.FIRST_COMPLETED)
            if not done:
                break
            for t in done:
                name = lanes.pop(t)
                tried.append((name, time.time() - started[t]))
                try:
                    got = t.result()
                except asyncio.CancelledError:
                    continue
                except Exception as e:  # noqa: BLE001
                    log.info("lane %s failed on %s :: %s", name, url[:70], str(e)[:120])
                    if name == "yt-dlp":
                        start_held()
                    continue
                if got:
                    for other in lanes:
                        other.cancel()
                    link, how = got
                    log.info("lane %s won for %s in %.2fs (cancelled %d other lane(s))",
                             how, host, time.time() - started[t], len(lanes))
                    return link, how, tried, raw
                if name == "yt-dlp":
                    start_held()
    finally:
        for t in lanes:
            t.cancel()
    if not diag:
        say("yt-dlp", "مفيش مسار رجّع حاجة")
    return None, "", tried, raw


class _Quiet:
    """A status object that swallows progress updates."""

    async def edit_text(self, *a, **k):
        return None


async def send_gallery(update, ctx, link, status):
    """Image posts: download the files ourselves and send them as one album."""
    msg = update.callback_query.message if update.callback_query else update.effective_message
    urls = (link.get("gallery") or [])[:GALLERY_MAX]
    title = (link.get("title") or "").strip()[:80]
    why = free_space_problem()
    if why:
        await edit_status(status, why)
        return
    await edit_status(status, "بنزّل %s ملف... ⏳" % _ar(len(urls)))
    stamp = int(time.time())
    outdir = os.path.join(WORK, str(update.effective_user.id),
                          "gal_%d_%s" % (stamp, os.urandom(2).hex()))
    os.makedirs(outdir, exist_ok=True)
    paths, total = [], 0
    async with JOB_LOCK:                  # a gallery is a download too: it takes a slot
        for i, u in enumerate(urls):
            if total > GALLERY_TOTAL_BYTES:
                log.info("gallery stopped at the size cap after %d file(s)", len(paths))
                break
            ext = os.path.splitext(u.split("?")[0])[1].lower() or ".jpg"
            path = os.path.join(outdir, "g_%s_%d%s" % (stamp, i, ext))
            try:
                await download_direct(u, path, status,
                                      label="بنزّل %s من %s" % (_ar(i + 1), _ar(len(urls))))
                size = os.path.getsize(path)
                if size > 0:
                    paths.append(path)
                    total += size
            except Exception as e:  # noqa: BLE001
                log.info("gallery item failed %s :: %s", u[:90], str(e)[:120])
    if not paths:
        await edit_status(status, "لقيت اللينكات بس التنزيل فشل. جرّب تاني.")
        return
    handles = []
    try:
        if len(paths) == 1:
            with open(paths[0], "rb") as fh:
                await msg.reply_photo(fh, caption=("🖼️ " + title) if title else "🖼️")
        else:
            media = []
            for p in paths[:10]:
                fh = open(p, "rb")
                handles.append(fh)
                media.append(InputMediaPhoto(fh))
            await msg.reply_media_group(media)
    except Exception as e:  # noqa: BLE001
        log.warning("gallery upload failed: %s", str(e)[:200])
        await edit_status(status, "نزّلت %s ملف بس الرفع على تيليجرام فشل." % _ar(len(paths)))
        return
    finally:
        for fh in handles:
            try:
                fh.close()
            except Exception:  # noqa: BLE001
                pass
    await edit_status(status, "خلص ✅ %s ملف" % _ar(len(paths)))


async def handle_link(update, ctx, url):
    msg = update.effective_message
    why = url_problem(url)
    if why:
        log.warning("blocked link from %s: %s", getattr(update.effective_user, "id", "?"), url[:120])
        await msg.reply_text(why)
        return
    why = ram_problem()
    if why:
        # A resolve holds the proxy sweep and a download on top of it. At this level
        # of memory the job would die halfway, so he gets the line before it starts.
        await msg.reply_text(why)
        return
    site = site_name(url)
    status = await msg.reply_text("بفتح اللينك... 🔗")
    how = "tiktok"

    if _is_youtube(url) and not await asyncio.to_thread(_yt_on, update.effective_user.id):
        await edit_status(status, "يوتيوب مقفول في الإعدادات ⚙️\n"
                                  "افتحه من «▶️ يوتيوب» وارفع جلسة، وبعدها اللينكات هتشتغل.")
        return

    if TIKTOK_RE.search(url):
        try:
            info, err = await asyncio.wait_for(asyncio.to_thread(tiktok_resolve, url), timeout=40)
        except Exception as e:  # noqa: BLE001
            log.warning("tiktok resolver failed for %s :: %s", url, str(e)[:300])
            info, err = None, "مش قادر أوصل لتيك توك دلوقتي. جرّب تاني بعد شوية."
        if not info:
            await link_failed(update, status, url, err or "")
            return
        info = {"url": url, "direct": info["direct"], "title": info["title"],
                "dur": info["dur"], "site": info["site"], "size": info.get("size") or 0,
                "fmts": []}
    else:
        t0 = time.time()
        diag = {}
        tick = asyncio.create_task(_progress(status, t0))
        try:
            info, how, tried, raw = await asyncio.wait_for(
                resolve_media(url, site, status, diag), RESOLVE_HARD)
        except asyncio.TimeoutError:
            log.warning("link resolve hit the %ss ceiling on %s", RESOLVE_HARD, url)
            info, how, tried, raw = None, "", [], "timeout"
        finally:
            tick.cancel()
        if not info:
            log.warning("link cascade failed %s :: tried=%s :: %s", url,
                        ",".join(n for n, _ in tried), (raw or "")[-400:])
            try:
                info, how = await asyncio.wait_for(retry_pass(url, site, diag),
                                                   RETRY_BUDGET + 5)
            except asyncio.TimeoutError:
                info, how = None, ""
            if info:
                log.info("link rescued on the extra attempt: %s", url)
        if not info:
            key = ck_site_key(url)
            if key:
                try:
                    await asyncio.to_thread(_last_link_set, update.effective_user.id, key, url)
                except Exception:  # noqa: BLE001
                    pass
            await link_failed(update, status, url, raw, lanes=diag)
            return

    ctx.user_data["link"] = info
    jid = job_new(update.effective_user.id, info)
    if info.get("playlist"):
        log.info("link playlist site=%s how=%s count=%s", site, how,
                 info["playlist"].get("count"))
        await playlist_card(update, ctx, info, status, jid)
        return
    if info.get("gallery"):
        log.info("link gallery site=%s how=%s files=%d", site, how, len(info["gallery"]))
        await send_gallery(update, ctx, info, status)
        return
    title = (info.get("title") or "").strip()[:120]
    dur = float(info.get("dur") or 0)
    log.info("link ok site=%s how=%s dur=%.1f size=%s title=%s", site, how, dur,
             info.get("size") or 0, title)

    quals = _quality_menu(info)
    note = _expiry_note(info.get("url") or "")     # a stream link says when it dies
    if note:
        info["note"] = note
    heights = [q for q in quals if q["k"].startswith("q") and q["k"] != "qw"]
    if len(heights) <= 1:
        # no real choice: skip the question and just download it
        fmts = info.get("fmts") or []
        audio_only = bool(fmts) and not any(f.get("v") for f in fmts)
        want = "a" if (not heights and audio_only) else "v"
        log.info("link single quality site=%s how=%s -> downloading as %s", site, how, want)
        await do_link_download(update, ctx, want, jid=jid)
        return

    text = _offer_text(title, site, dur, info.get("size") or 0, ask="اختار الجودة:",
                       note=note)
    kb = kb_quals(quals, jid)
    try:
        await status.edit_text(text, reply_markup=kb)
    except Exception:  # noqa: BLE001
        await msg.reply_text(text, reply_markup=kb)


async def playlist_card(update, ctx, info, status, jid):
    """Say what this is, how many he gets, and let him change the count."""
    uid = update.effective_user.id
    pl = (info or {}).get("playlist") or {}
    items = pl.get("items") or []
    count = pl.get("count") or len(items)
    n = min(pl_max(uid), len(items)) or 0
    text = ("🎞️ دي قائمة تشغيل: «%s»\n"
            "فيها %s مقطع. هجيب أحدث %s، واحد ورا التاني، وكل ملف لوحده.\n"
            "لو مقطع أكبر من حد تيليجرام هضغطه، ولو الضغط مش نافع هبعت صوته."
            % (cut(pl.get("title") or "بدون اسم", 60), _ar(count), _ar(n)))
    kb = kb_playlist(jid, n)
    try:
        await status.edit_text(text, reply_markup=kb)
    except Exception:  # noqa: BLE001
        await status.reply_text(text, reply_markup=kb)


async def do_playlist(update, ctx, want, jid=None):
    """One job, N files: the same grab-and-send path as a single link, one item at a time."""
    msg = update.callback_query.message if update.callback_query else update.effective_message
    job = job_get(jid)
    base = (job or {}).get("link") or ctx.user_data.get("link") or {}
    items = (base.get("playlist") or {}).get("items") or []
    uid = update.effective_user.id
    if not items:
        await msg.reply_text("مش لاقي مقاطع في القائمة دي. ابعت اللينك تاني وأنا أحاول.")
        return
    n = min(pl_max(uid), len(items))
    if job is None:
        jid = job_new(uid, base, want)
        job = DL_JOBS[jid]
    job["want"] = want
    job["cancelled"] = False
    job["state"] = "queued"
    outdir = os.path.join(WORK, str(uid), jid)
    os.makedirs(outdir, exist_ok=True)
    job_mark(uid, jid, base)
    status = await msg.reply_text("بنزّل قائمة التشغيل... 🎞️", reply_markup=kb_job(jid))
    job["status"] = status
    job["task"] = asyncio.current_task()
    got_slot = False
    sent = 0
    try:
        got_slot = await job_slot(jid, status)
        if not got_slot:
            await _job_card_done(status, jid, "اتلغى ✖️ — ابعت اللينك تاني وقت ما تحب.")
            return
        job["state"] = "running"
        for i, item in enumerate(items[:n], 1):
            if job.get("cancelled"):
                break
            title = item.get("title") or ""
            await edit_status(status, "🎞️ %s من %s\n«%s»\nبنزّل... ⏳"
                              % (_ar(i), _ar(n), cut(title or "مقطع", 50)),
                              markup=kb_job(jid))
            job["link"] = {"url": item["url"], "title": title,
                           "dur": item.get("dur") or 0,
                           "site": base.get("site") or "", "fmts": []}
            try:
                await _download_and_send(update, ctx, job, status, outdir,
                                         int(time.time() * 1000) + i)
                sent += 1
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("playlist item %s/%s failed: %s", i, n, str(e)[:200])
                await msg.reply_text("المقطع «%s» ما نزلش. كمّلت اللي بعده."
                                     % cut(title or "مقطع", 40))
        if job.get("cancelled"):
            await _job_card_done(status, jid, "اتلغى ✖️ — ابعت اللينك تاني وقت ما تحب.")
        else:
            await edit_status(status, "خلصت 🎞️ نزّلت %s من %s." % (_ar(sent), _ar(n)))
    finally:
        job["link"] = base
        if got_slot:
            JOB_LOCK.release()
        if job.get("state") != "cancelled":
            job["state"] = "done"
        ops_log("download:playlist", ok=job.get("state") == "done",
                secs=time.time() - job.get("created", time.time()),
                note=(base.get("playlist") or {}).get("title", "")[:60])
        job["task"] = None
        job_unmark(uid, jid)


PLAIN_SKIP_EXT = (".m3u8", ".mpd")


async def _plain_fallback(url, outdir, stamp, status, stop=None):
    """The tool failed on a URL that is just a file: fetch it ourselves before giving up."""
    low = (url or "").lower().split("?")[0]
    if not url or low.endswith(PLAIN_SKIP_EXT):
        return None
    path = os.path.join(outdir, "lnk_%s_fallback.mp4" % stamp)
    try:
        await download_direct(url, path, status, stop)
    except (dlseg.Stopped, Stalled, Cut):
        raise
    except Exception as e:  # noqa: BLE001
        log.info("plain fallback failed %s :: %s", url[:80], str(e)[:120])
        return None
    try:
        if os.path.getsize(path) <= 50000:
            _drop_partial(path)
            return None
    except OSError:
        return None
    if not _usable_media(await probe(path)):
        # an error page saved under a .mp4 name is not a download
        log.warning("plain fallback gave back something that is not media: %s", url[:90])
        _drop_partial(path)
        return None
    return path


async def _grab(link, want, outdir, stamp, status, stop=None):
    """Produce one file: the video, or its mp3. Returns (path, arabic_error)."""
    site = link.get("site") or ""
    direct = link.get("direct")
    q = want[1:] if want.startswith("q") else ""
    target = link["url"]
    hls = link.get("hls") or {}
    if hls:
        if q.isdigit() and hls.get(q):
            target = hls[q]                 # the height he chose, not whatever is biggest
        elif q == "w":
            target = hls[sorted(hls, key=lambda k: int(k))[0]]
    path = None
    if direct:
        path = os.path.join(outdir, "lnk_%s.mp4" % stamp)
        try:
            await download_direct(direct, path, status, stop)
        except (dlseg.Stopped, Stalled, Cut):
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("direct download failed %s :: %s", link.get("url"), str(e)[:300])
            return None, "التنزيل قطع. جرّب تاني."
    else:
        outtmpl = os.path.join(outdir, "lnk_%s.%%(ext)s" % stamp)
        state = {"pct": -10.0, "at": 0.0, "ram": False, "ram_at": 0.0,
                 "beat": time.time(), "post": False, "stalled": False}

        def _stop_child():
            """Stop the child for the reasons that are the bot's own, not the site's.

            Read at most once a second: this box has a quarter of a vCPU and yt-dlp
            prints a line far more often than that. The stall test is on yt-dlp going
            silent, and it is switched off while a merge or a remux runs, because that
            phase prints nothing for a long time and is perfectly healthy.
            """
            now = time.time()
            if now - state["ram_at"] < 1.0:
                return False
            state["ram_at"] = now
            if _rss_mb() > RAM_LIMIT_MB * RAM_GUARD:
                state["ram"] = True
                return True
            if stop is not None and stop():
                return True
            if not state["post"] and now - state["beat"] >= STALL_SECONDS:
                state["stalled"] = True
                return True
            return False

        live = _Live(status)

        async def on_line(line):
            state["beat"] = time.time()
            hit = _DL_LINE.search(line)
            if hit:
                state["post"] = False
                pct = float(hit.group(1))
                total = float(hit.group(2)) * _DL_UNITS.get(hit.group(3), 1)
                speed = float(hit.group(4) or 0) * _DL_UNITS.get(hit.group(5) or "B", 1)
                await live.say(_prog_line(pct, total * pct / 100.0, total, speed,
                                          _eta_secs(hit.group(6))))
                return
            if line.strip().startswith(_PROCESS_MARKS):
                # merging, remuxing, pulling the audio out: no total to divide by
                state["post"] = True
                await live.say("بجهّز الملف... ⏳", force=True)

        common = (_ydl_site_args(target)
                  + ["--newline", "--max-filesize", str(YDL_MAX_BYTES), "-o", outtmpl])
        if want == "a":
            args = ["-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", "5"] + common + [target]
        else:
            # a variant playlist carries one stream, so no height filter is needed
            fmt = "b" if target != link["url"] else _ydl_format(target, want, q)
            args = (["-f", fmt,
                     "--merge-output-format", "mp4", "--remux-video", "mp4"] + common + [target])
        disk = asyncio.create_task(_disk_progress(outdir, "lnk_%s." % stamp, live))
        try:
            rc, out, killed = await run_ydl_smart(args, YDL_TIMEOUT, on_line, url=target,
                                                  should_stop=_stop_child)
        finally:
            disk.cancel()
        made = []
        for name in sorted(os.listdir(outdir)):
            if name.startswith("lnk_%s." % stamp):
                p = os.path.join(outdir, name)
                if name.endswith((".part", ".ytdl")) or not os.path.isfile(p):
                    continue
                if os.path.getsize(p) > 0:
                    made.append(p)
        if killed:
            # A killed child leaves a piece that looks like a video and is not one.
            # Never probe it and never send it: the pieces go and he gets one line.
            gone = _drop_pieces(outdir, "lnk_%s." % stamp)
            log.warning("download killed rc=%s ram=%s stalled=%s, dropped %s pieces :: %s",
                        rc, state["ram"], state["stalled"], gone, (out or "")[-300:])
            if stop is not None and stop():
                raise dlseg.Stopped("cancelled")
            if state["ram"]:
                return None, ram_line()
            if state["stalled"]:
                raise Stalled("no output for %ds" % int(STALL_SECONDS))
            raise Cut(_last_pct(out), "killed rc=%s" % rc)
        if not made:
            log.warning("download failed rc=%s killed=%s :: %s", rc, killed, (out or "")[-500:])
            if state["ram"]:
                # It was killed for memory, not for the site: retrying would only
                # fill the plan again, so he gets the line that has a next step in it.
                return None, ram_line()
            path = await _plain_fallback(link["url"], outdir, stamp, status, stop)
            if not path:
                return None, ydl_reason(out, "timeout" if killed else "error", site)
        else:
            path = made[0]

    if want == "a" and not path.lower().endswith(".mp3"):
        mp3 = os.path.splitext(path)[0] + ".mp3"
        try:
            await ff(*args_audio(path, mp3), timeout=300)
            if os.path.exists(mp3) and os.path.getsize(mp3) > 0:
                path = mp3
        except Exception as e:  # noqa: BLE001
            log.warning("audio conversion failed: %s", e)
    return path, None


# --------------------------------------------------------------------------
# downloads: one state object per download, a capped number running at once,
# the rest queued with their place on screen, and a cancel that only cancels
# the download it belongs to
# --------------------------------------------------------------------------
def job_new(uid, link, want="v"):
    """A download keeps its own link, its own folder and its own card from here on."""
    jid = uuid.uuid4().hex[:6]
    now = time.time()
    DL_JOBS[jid] = {"id": jid, "uid": uid, "link": link, "want": want,
                    "created": now, "state": "new", "task": None, "status": None,
                    "cancelled": False}
    for old, job in list(DL_JOBS.items()):        # never grow without a bound
        if now - job.get("created", now) > 3 * 3600 and old not in DL_QUEUE:
            DL_JOBS.pop(old, None)
            shutil.rmtree(os.path.join(WORK, str(job.get("uid")), old), ignore_errors=True)
    return jid


def job_get(jid):
    return DL_JOBS.get((jid or "").strip())


def _job_state_path(uid, jid):
    return os.path.join(WORK, str(uid), jid, "state.json")


def job_mark(uid, jid, link):
    """Write a small note next to the download so a restart cannot lose it silently."""
    try:
        os.makedirs(os.path.dirname(_job_state_path(uid, jid)), exist_ok=True)
        with open(_job_state_path(uid, jid), "w", encoding="utf-8") as fh:
            json.dump({"jid": jid, "url": (link or {}).get("url", ""),
                       "title": (link or {}).get("title", ""),
                       "started": time.time()}, fh, ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        log.warning("job_mark failed: %s", str(e)[:120])


def job_unmark(uid, jid):
    try:
        os.remove(_job_state_path(uid, jid))
    except OSError:
        pass


def job_stale(uid, min_age=120):
    """Downloads that were running when the bot stopped. Nothing will ever finish them."""
    root = os.path.join(WORK, str(uid))
    out = []
    try:
        names = os.listdir(root)
    except OSError:
        return out
    for name in names:
        path = os.path.join(root, name, "state.json")
        try:
            with open(path, encoding="utf-8") as fh:
                st = json.load(fh) or {}
        except Exception:  # noqa: BLE001
            continue
        if time.time() - float(st.get("started") or 0) < min_age:
            continue          # started moments ago, probably still running
        out.append((path, st))
    return out


def _all_uids():
    try:
        return [n for n in os.listdir(WORK) if n.isdigit()]
    except OSError:
        return []


# A download id is uuid4().hex[:6], so a job folder is six hex characters under a
# numeric user folder. Anything else in there is not ours to delete.
JOB_DIR_RX = re.compile(r"^[0-9a-f]{6}$")
JOB_KEEP_HOURS = int(os.environ.get("JOB_KEEP_HOURS", "6") or 6)


def sweep_old_jobs(keep_hours=None, now=None):
    """Delete job folders nothing will ever finish, and say how much came back.

    A redeploy empties DL_JOBS, so the cleanup that runs when a new job starts can
    never reach the folders the old process left behind: they sit on the disk until
    it fills. This sweeps them by age instead. It only touches six-hex folders under
    numeric user folders, never the archive and never his saved files, and it skips
    anything a job in this process still owns.
    """
    keep = JOB_KEEP_HOURS if keep_hours is None else max(1, int(keep_hours))
    cutoff = (time.time() if now is None else now) - keep * 3600
    live = {(str(j.get("uid")), str(j.get("id"))) for j in DL_JOBS.values()}
    removed = freed = 0
    for uid in _all_uids():
        root = os.path.join(WORK, uid)
        try:
            names = os.listdir(root)
        except OSError:
            continue
        for name in names:
            if not JOB_DIR_RX.match(name) or (uid, name) in live:
                continue
            path = os.path.join(root, name)
            try:
                if not os.path.isdir(path) or os.path.getmtime(path) >= cutoff:
                    continue
                size = storage._dir_size(path)
                shutil.rmtree(path, ignore_errors=True)
                if os.path.exists(path):
                    continue
                removed += 1
                freed += size
            except OSError as e:
                log.warning("job sweep skipped %s: %s", path, str(e)[:100])
    if removed:
        ops_log("jobs:sweep", True, 0.0, "%d dirs, %s" % (removed, mb(freed)))
        log.info("swept %d old job dir(s), %s freed", removed, mb(freed))
    return removed, freed


async def sweep_stale_downloads(app):
    """After a restart, tell him the download died instead of leaving him waiting."""
    for uid in _all_uids():
        for path, st in job_stale(uid):
            title = (st.get("title") or st.get("url") or "لينك")[:60]
            try:
                await app.bot.send_message(
                    chat_id=int(uid),
                    text="⚠️ التنزيل «%s» اللي كان شغال وقف مع إعادة تشغيل البوت.\n"
                         "ابعت اللينك تاني وأنا أكمّله، أو افتح «🗂️ ملفاتي» تشوف اللي اتحفظ."
                         % title)
            except Exception as e:  # noqa: BLE001
                log.warning("stale job notice failed: %s", str(e)[:120])
            finally:
                try:
                    os.remove(path)
                except OSError:
                    pass


def ram_line():
    """One short line when the plan's memory is full, with the next step in it."""
    return ("ذاكرة السيرفر اتملت (%s من %s ميجا).\n"
            "استنى دقيقة وجرّب تاني، أو ابعت فيديو أقصر وأنا أكمّله."
            % (_ar(int(_rss_mb())), _ar(RAM_LIMIT_MB)))


def ram_problem():
    """None when there is room to start a job, or the line he should read instead."""
    try:
        now_mb = _rss_mb()
    except Exception:  # noqa: BLE001
        return None
    if now_mb > RAM_LIMIT_MB * RAM_GUARD:
        log.warning("job refused: memory at %.0f MB of %d", now_mb, RAM_LIMIT_MB)
        return ram_line()
    return None


_NET_ERRORS = ("TimedOut", "NetworkError", "ConnectTimeout", "ReadTimeout",
               "WriteTimeout", "PoolTimeout", "ProxyError", "RetryAfter", "BadGateway")


def _upload_note(err):
    """What kind of upload failure this was, in one Arabic line with a next step."""
    name = type(err).__name__ if err is not None else ""
    text = str(err or "")[:160]
    low = text.lower()
    if name in _NET_ERRORS or "timed out" in low or "timeout" in low:
        return ("النت قطع أو بطيء والملف اتحمّل عندي. جرّب تبعته تاني بعد شوية، "
                "ولو عندك VPN اقفله وجرّب.")
    if name == "BadRequest":
        return "تيليجرام رفض الملف ده (%s). جرّب جودة أقل أو صوت MP3." % (text or name)
    if name in ("FileNotFoundError", "OSError"):
        return "الملف مش موجود على السيرفر. ابعت اللينك تاني وأنا أنزّله من جديد."
    return "حصل خطأ مش متوقع (%s). جرّب تاني، ولو اتكرر ابعتلي النص اللي في التيرمنال." % (name or "?")


def free_space_problem():
    """None when there is room for a job, or the line he should read instead."""
    try:
        info = storage_info()
    except Exception:  # noqa: BLE001
        return None
    free = int(info.get("free") or 0)
    if free and free < MIN_FREE_BYTES:
        return ("المساحة على السيرفر قربت تخلص (فاضل %s).\n"
                "امسح كام ملف من «🗂️ ملفاتي» أو من الأرشيف، وبعدها ابعت اللينك تاني."
                % _human(free))
    return None


async def job_slot(jid, status):
    """Take one of the JOB_SLOTS slots; while waiting, show the user their place."""
    job = DL_JOBS.get(jid) or {}
    if job.get("cancelled"):
        return False
    if not JOB_LOCK.locked():
        await JOB_LOCK.acquire()
        return not job.get("cancelled")
    if jid not in DL_QUEUE:
        DL_QUEUE.append(jid)
    try:
        while True:
            if job.get("cancelled"):
                return False
            pos = DL_QUEUE.index(jid) + 1 if jid in DL_QUEUE else 1
            wait_txt = ("في الطابور... جايلك الدور ⏳" if pos == 1
                        else "في الطابور... مكانك %s ⏳" % _ar(pos))
            await edit_status(status, wait_txt, markup=kb_job(jid))
            if pos == 1 and not JOB_LOCK.locked():
                await JOB_LOCK.acquire()
                return not job.get("cancelled")
            await asyncio.sleep(0.5)
    finally:
        if jid in DL_QUEUE:
            DL_QUEUE.remove(jid)


async def job_cancel(jid):
    """Cancel exactly one download: drop it from the queue, kill its job, keep the rest."""
    job = DL_JOBS.get(jid)
    if not job:
        return False
    job["cancelled"] = True
    if jid in DL_QUEUE:
        DL_QUEUE.remove(jid)
    task = job.get("task")
    if task and not task.done():
        task.cancel()
    return True


async def do_link_download(update, ctx, want, jid=None):
    """One download: its own link, its own folder, its own card, its own cancel."""
    msg = update.callback_query.message if update.callback_query else update.effective_message
    job = job_get(jid)
    link = (job or {}).get("link") or ctx.user_data.get("link")
    if not link:
        await msg.reply_text("ابعتلي اللينك تاني.")
        return
    if job is None:
        jid = job_new(update.effective_user.id, link, want)
        job = DL_JOBS[jid]
    job["want"] = want
    job["cancelled"] = False
    job["state"] = "queued"
    outdir = os.path.join(WORK, str(update.effective_user.id), jid)
    os.makedirs(outdir, exist_ok=True)
    job_mark(update.effective_user.id, jid, link)
    stamp = int(time.time())
    note = (link or {}).get("note") or ""
    status = await msg.reply_text("بجيب اللينك... ⏳ (ممكن ياخد دقيقة أو اتنين)"
                                  + (("\n" + note) if note else ""),
                                  reply_markup=kb_job(jid))
    job["status"] = status
    job["task"] = asyncio.current_task()
    got_slot = False
    try:
        got_slot = await job_slot(jid, status)
        if not got_slot:
            await _job_card_done(status, jid, "اتلغى ✖️ — ابعت اللينك تاني وقت ما تحب.")
            return
        job["state"] = "running"
        await edit_status(status, "بنزّل... ⏳", markup=kb_job(jid))
        await _download_and_send(update, ctx, job, status, outdir, stamp)
    except asyncio.CancelledError:
        job["state"] = "cancelled"
        await _job_card_done(status, jid, "اتلغى ✖️ — ابعت اللينك تاني وقت ما تحب.")
        raise
    finally:
        if got_slot:
            JOB_LOCK.release()
        if job.get("state") != "cancelled":
            job["state"] = "done"
        ops_log("download:%s" % ((job.get("link") or {}).get("site") or "link"),
                ok=job.get("state") == "done", secs=time.time() - job.get("created", time.time()),
                note=(job.get("link") or {}).get("title", "")[:60])
        job["task"] = None
        job_unmark(update.effective_user.id, jid)


async def _download_and_send(update, ctx, job, status, outdir, stamp):
    """Grab, fit under 50 MB, upload. Holds a job slot for its whole run."""
    link = job["link"]
    why = ram_problem()
    if why:
        dl_history_add(job.get("uid"), link, "failed", note="ram")
        await edit_status(status, why)
        return
    msg = update.callback_query.message if update.callback_query else update.effective_message
    want = job["want"]
    dur = float(link.get("dur") or 0)
    title = (link.get("title") or "").strip()
    site = link.get("site") or ""
    stop = lambda: bool(job.get("cancelled"))
    why = free_space_problem()
    if why:
        dl_history_add(job.get("uid"), link, "failed", note="disk")
        await edit_status(status, why)
        return
    try:
        path, err = await _grab(link, want, outdir, stamp, status, stop)
    except dlseg.Stopped:
        dl_history_add(job.get("uid"), link, "cancelled")
        await edit_status(status, "اتلغى ✖️ — مفيش حاجة اتحفظت.")
        return
    except Stalled:
        dl_history_add(job.get("uid"), link, "failed", note="stalled")
        await edit_status(status, stall_line(), markup=kb_job_retry(job.get("id") or ""))
        return
    except Cut as e:
        dl_history_add(job.get("uid"), link, "failed", note="cut")
        await edit_status(status, cut_line(e.percent),
                          markup=kb_job_retry(job.get("id") or ""))
        return
    if not path:
        dl_history_add(job.get("uid"), link, "failed", note=(err or "")[:40])
        await edit_status(status, "التنزيل ما نجحش.\n" + (err or ""))
        return

    info = await probe(path)
    size = os.path.getsize(path)
    if not _usable_media(info):
        # ffprobe could not read it: a truncated piece or an error page is not a video
        log.warning("the download produced nothing readable: %s (%s bytes)", path, size)
        _drop_partial(path)
        dl_history_add(job.get("uid"), link, "failed", note="broken")
        await edit_status(status, cut_line(), markup=kb_job_retry(job.get("id") or ""))
        return
    if want != "a" and not (info.get("width") or info.get("height")):
        log.info("downloaded file has no video stream, sending it as audio")
        want = "a"
    link_reason = ""
    if size > MAX_OUT:
        # the file itself is fine, so it still has to reach him: a link first, with the
        # quality buttons kept on it, because a smaller download is one tap away
        await edit_status(status, "حجمه %s وأكبر من حد تيليجرام — برفعه على لينك... 📤" % mb(size))
        got = await asyncio.to_thread(upbox.upload, path)
        if got.get("ok"):
            await edit_status(status, upbox.link_message(path, got),
                              markup=kb_audio() if want == "a" else kb_video())
            dl_history_add(job.get("uid"), link, "done", path=path, size=size, note="link")
            return
        link_reason = got.get("reason") or ""
        log.warning("no host took the file, the old rescues get their turn: %s",
                    link_reason[:200])

    if want != "a" and size > MAX_OUT:
        if dur and dur > 240:
            await edit_status(
                status,
                "الفيديو نزّل بس حجمه %s وأكبر من حد تيليجرام (50 ميجا)، ومدته %s طويلة "
                "على السيرفر عشان أضغطه.\nبنزّل الصوت بدالها..." % (mb(size), hms(dur)),
            )
            stamp = int(time.time())
            try:
                path, err = await _grab(link, "a", outdir, stamp, status, stop)
            except dlseg.Stopped:
                dl_history_add(job.get("uid"), link, "cancelled")
                await edit_status(status, "اتلغى ✖️ — مفيش حاجة اتحفظت.")
                return
            except Stalled:
                dl_history_add(job.get("uid"), link, "failed", note="stalled")
                await edit_status(status, stall_line(),
                                  markup=kb_job_retry(job.get("id") or ""))
                return
            except Cut as e:
                dl_history_add(job.get("uid"), link, "failed", note="cut")
                await edit_status(status, cut_line(e.percent),
                                  markup=kb_job_retry(job.get("id") or ""))
                return
            if not path:
                await edit_status(status, "التنزيل ما نجحش.\n" + (err or ""))
                return
            want = "a"
            info = await probe(path)
            size = os.path.getsize(path)
        else:
            await edit_status(status, "بنضغط الفيديو عشان يبقى تحت 50 ميجا... 🗜️")
            small = os.path.join(outdir, "lnk_%s_small.mp4" % stamp)
            try:
                await ff(*args_compress(path, small), timeout=480)
            except Exception as e:  # noqa: BLE001
                log.warning("compress failed: %s", e)
                small = None
            if small and os.path.exists(small) and 0 < os.path.getsize(small) <= MAX_OUT:
                path = small
                info = await probe(path)
                size = os.path.getsize(path)

    if size > MAX_OUT:
        # no host took it and the rescues did not fit it either: parts under the cap,
        # in order, each named, with the quality buttons on the closing line
        cap = ("🎵 " + (title or site)) if want == "a" else ("🎬 " + (title or site))
        sent_parts, why_parts = await send_parts(
            update, path, cap, as_voice=False, take_lock=False,
            markup=kb_audio() if want == "a" else kb_video())
        if sent_parts:
            dl_history_add(job.get("uid"), link, "done", path=path, size=size, note="parts")
            await edit_status(status, "خلص ✅")
            return
        await edit_status(
            status,
            upbox.too_big_message(path, " · ".join(x for x in (link_reason, why_parts) if x)),
        )
        dl_history_add(job.get("uid"), link, "failed", path=path, size=size, note="big")
        return

    real_dur = int(info.get("duration") or dur or 0)
    ctx.user_data["media"] = {
        "path": path, "kind": "audio" if want == "a" else "video",
        "dur": real_dur, "w": info.get("width", 0), "h": info.get("height", 0),
    }
    caption = ("🎵 " + (title or site)) if want == "a" else ("🎬 " + (title or site))
    shown = display_name(title or site, path)
    async def send_it():
        with open(path, "rb") as fh:
            if want == "a":
                await msg.reply_audio(audio=fh, title=title[:60] or "audio", filename=shown,
                                      caption=caption, reply_markup=kb_audio())
            else:
                await msg.reply_video(video=fh, caption=caption, filename=shown,
                                      duration=real_dur, width=info.get("width", 0),
                                      height=info.get("height", 0),
                                      supports_streaming=True, reply_markup=kb_video())

    err = None
    ticker = asyncio.create_task(_upload_ticker(status))
    try:
        await _retry_net(send_it, tries=3, pause=3.0)
    except Exception as e:  # noqa: BLE001
        err = e
        # Name the class and Telegram's own words: "upload failed" alone tells
        # nobody whether it was the link, the file or the API.
        log.exception("upload failed (%s): %s", type(e).__name__, str(e)[:300])
    finally:
        ticker.cancel()
    if err is not None:
        await edit_status(status, "نزّلته بس الرفع على تيليجرام فشل.\n" + _upload_note(err))
        dl_history_add(job.get("uid"), link, "failed", path=path, size=size,
                       note=("upload:" + type(err).__name__)[:40])
        return
    dl_history_add(job.get("uid"), link, "done", path=path, size=size)
    await edit_status(status, "خلص ✅")


async def _job_card_done(status, jid, text):
    """Close a download card with a working next step, never a dead end."""
    try:
        await edit_status(status, text, markup=kb_job_retry(jid))
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------
# document scanning (photos -> clean page, PDF, text)
# --------------------------------------------------------------------------
SCAN_MAX_PAGES = 12
OCR_WIDTH = 1600
TESS_URL = "https://github.com/tesseract-ocr/tessdata_fast/raw/main/%s.traineddata"
# tessdata_best ara measured far better than fast on photographed Arabic
TESS_BEST = "https://github.com/tesseract-ocr/tessdata_best/raw/main/%s.traineddata"
TESS_MIN = {"ara": 3000000, "eng": 100000}
AR_HINTS = ("من", "في", "على", "الى", "إلى", "ال", "محمد", "شركة", "التاريخ", "رقم", "اسم", "جنيه")
AR_RE = re.compile(r"[\u0600-\u06FF]")
LATIN_RUN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.,:/%()-]*")


def _scan_dir(uid):
    d = os.path.join(WORK, str(uid), "scan")
    os.makedirs(d, exist_ok=True)
    return d


def _numpy():
    import numpy as np

    return np


def scan_deskew(img, max_angle=8.0, step=0.5):
    """Straighten a photographed page by maximising the row projection variance."""
    np = _numpy()
    small = img.convert("L").copy()
    small.thumbnail((900, 900))
    arr = np.asarray(small, dtype=np.uint8)
    thr = max(60.0, float(arr.mean()) * 0.80)
    bw = (arr < thr).astype(np.uint8)
    scores = {}
    for a in np.arange(-max_angle, max_angle + 1e-9, step):
        rot = np.asarray(Image.fromarray(bw * 255).rotate(float(a), resample=Image.BILINEAR))
        rows = (rot > 127).sum(axis=1).astype(np.float64)
        scores[round(float(a), 3)] = float(rows.var())
    best_a = max(scores, key=scores.get)
    base = scores.get(0.0, 0.0)
    if base and scores[best_a] < base * 1.15:
        best_a = 0.0
    if abs(best_a) < 0.5:
        return img, 0.0
    return img.rotate(best_a, resample=Image.BICUBIC, expand=True, fillcolor="white"), best_a


def _box_mean(np, arr, k):
    p = k // 2
    a = np.pad(arr.astype(np.float32), p, mode="edge")
    c = a.cumsum(0).cumsum(1)
    c = np.pad(c, ((1, 0), (1, 0)))
    h, w = arr.shape
    return (c[k:k + h, k:k + w] - c[0:h, k:k + w] - c[k:k + h, 0:w] + c[0:h, 0:w]) / (k * k)


def scan_enhance(img, bw=True):
    """Contrast, sharpen, then a local threshold so paper texture drops out."""
    from PIL import ImageFilter, ImageOps

    g = ImageOps.autocontrast(img.convert("L"), cutoff=1)
    g = g.filter(ImageFilter.UnsharpMask(radius=2, percent=120, threshold=3))
    if not bw:
        return g.convert("RGB")
    np = _numpy()
    arr = np.asarray(g, dtype=np.uint8)
    k = max(15, (min(arr.shape) // 40) | 1)
    mean = _box_mean(np, arr, k)
    out = np.where(arr.astype(np.float32) < mean - 6, 0, 255).astype(np.uint8)
    return Image.fromarray(out).convert("RGB")


def scan_autocrop(img):
    """A screenshot of a receipt has dark chrome around it; keep the bright page only."""
    if Image is None:
        return img
    try:
        np = _numpy()
        g = img.convert("L")
        w, h = g.size
        sw = 160
        sh = max(1, int(sw * h / w))
        small = g.resize((sw, sh))
        arr = np.asarray(small, dtype=np.float32)
        thr = max(90.0, float(arr.mean()) + 25.0)
        mask = arr > thr
        frac = float(mask.mean())
        if frac < 0.05 or frac > 0.95:
            return img
        rows = np.where(mask.sum(axis=1) > sw * 0.15)[0]
        cols = np.where(mask.sum(axis=0) > sh * 0.15)[0]
        if len(rows) < 2 or len(cols) < 2:
            return img
        sy, sx = h / sh, w / sw
        box = (int(cols[0] * sx), int(rows[0] * sy),
               int((cols[-1] + 1) * sx), int((rows[-1] + 1) * sy))
        bw_, bh_ = box[2] - box[0], box[3] - box[1]
        if bw_ < 50 or bh_ < 50 or bw_ * bh_ < 0.15 * w * h:
            return img
        padx, pady = int(bw_ * 0.02), int(bh_ * 0.02)
        box = (max(0, box[0] - padx), max(0, box[1] - pady),
               min(w, box[2] + padx), min(h, box[3] + pady))
        log.info("scan crop %sx%s -> %sx%s", w, h, box[2] - box[0], box[3] - box[1])
        return img.crop(box)
    except Exception:  # noqa: BLE001
        return img


def scan_page(path, out_path):
    """Photo -> straight, high-contrast page saved to disk."""
    if Image is None:
        raise RuntimeError("Pillow is not installed")
    img = Image.open(path)
    img = img.convert("RGB")
    img = scan_autocrop(img)
    deskewed, angle = scan_deskew(img)
    cleaned = scan_enhance(deskewed, bw=True)
    cleaned.save(out_path, "PNG")
    return out_path, angle, cleaned.size


def scan_make_pdf(pages, out_path):
    if Image is None:
        raise RuntimeError("Pillow is not installed")
    imgs = [Image.open(p).convert("RGB") for p in pages]
    imgs[0].save(out_path, "PDF", resolution=150.0, save_all=True, append_images=imgs[1:])
    return out_path


def _tess_bin():
    for cand in (os.environ.get("TESSERACT_BIN"), shutil.which("tesseract"),
                 "/usr/bin/tesseract", "/usr/local/bin/tesseract"):
        if cand and os.path.exists(cand):
            return cand
    return None


OCR_MISSING_AR = ("قراءة النص من الصور مش شغالة على السيرفر دلوقتي (أداة الـ OCR مش متسطّبة) 🙏\n"
                  "مش مشكلة في صورتك — ابعتلي النص مكتوب وأنا أكمّل عليه.")


def ocr_ready():
    return _tess_bin() is not None


def _system_tessdata():
    """The image ships ara+eng with tesseract; use that before downloading anything."""
    for base in (os.environ.get("TESSDATA_PREFIX"), "/usr/share/tesseract-ocr/5/tessdata",
                 "/usr/share/tesseract-ocr/4.00/tessdata", "/usr/share/tessdata"):
        if base and os.path.exists(os.path.join(base, "ara.traineddata")):
            return base
    return ""


def _ensure_tessdata():
    """Arabic data comes from the image when it is there, else over 443 into /data."""
    have = _system_tessdata()
    if have:
        return have
    base = os.environ.get("TESSDATA_PREFIX") or os.path.join(WORK, "tessdata")
    os.makedirs(base, exist_ok=True)
    import urllib.request

    for lang in ("ara", "eng"):
        dst = os.path.join(base, lang + ".traineddata")
        floor = TESS_MIN.get(lang, 100000)
        if os.path.exists(dst) and os.path.getsize(dst) >= floor:
            continue
        url = (TESS_BEST if lang == "ara" else TESS_URL) % lang
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with http_fetch(req, timeout=60) as resp, open(dst + ".part", "wb") as fh:
                shutil.copyfileobj(resp, fh)
            os.replace(dst + ".part", dst)
            log.info("fetched %s traineddata (%s bytes)", lang, os.path.getsize(dst))
        except Exception as e:  # noqa: BLE001
            log.warning("could not fetch %s traineddata: %s", lang, e)
            if os.path.exists(dst + ".part"):
                os.remove(dst + ".part")
    return base


def _orient(text):
    """Tesseract can return Arabic in visual order; pick whichever reads better."""
    if not AR_RE.search(text):
        return text
    fixed = "\n".join(LATIN_RUN_RE.sub(lambda m: m.group(0)[::-1], line[::-1]) for line in text.splitlines())
    score_now = sum(text.count(w) for w in AR_HINTS)
    score_fix = sum(fixed.count(w) for w in AR_HINTS)
    return fixed if score_fix > score_now else text


def scan_ocr(path, tessdata):
    """One page -> text. Arabic and English in the same pass."""
    import pytesseract

    binary = _tess_bin()
    if not binary:
        log.error("OCR asked for but tesseract is not installed in this image")
        raise RuntimeError("tesseract is not installed on this host")
    pytesseract.pytesseract.tesseract_cmd = binary
    env_prefix = os.environ.get("TESSDATA_PREFIX")
    os.environ["TESSDATA_PREFIX"] = tessdata
    try:
        img = Image.open(path).convert("L")
        if img.width > OCR_WIDTH:
            img = img.resize((OCR_WIDTH, int(img.height * OCR_WIDTH / img.width)), Image.LANCZOS)
        try:
            raw = pytesseract.image_to_string(img, lang="ara+eng", config="--oem 1 --psm 3")
        except Exception:  # noqa: BLE001
            raw = pytesseract.image_to_string(img, lang="eng", config="--oem 1 --psm 3")
    finally:
        if env_prefix is not None:
            os.environ["TESSDATA_PREFIX"] = env_prefix
    return _orient(raw).strip()


async def on_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """A photographed page: straighten it, keep it in the scan pile."""
    msg = update.message
    att = None
    if msg.photo:
        att = msg.photo[-1]
    elif msg.document and (msg.document.mime_type or "").startswith("image/"):
        att = msg.document
    if att is None:
        return
    pile = ctx.user_data.setdefault("scan", [])
    if len(pile) >= SCAN_MAX_PAGES:
        await msg.reply_text("الحد %d صفحة في المرة. اضغط PDF وخلصهم الأول." % SCAN_MAX_PAGES)
        return
    status = await msg.reply_text("بجهّز الصفحة... 🖼️")
    d = _scan_dir(update.effective_user.id)
    stamp = int(time.time() * 1000)
    src = os.path.join(d, "src_%s.jpg" % stamp)
    out = os.path.join(d, "page_%s.png" % stamp)
    try:
        f = await att.get_file()
        await save_api_file(f, src)
    except Exception as e:  # noqa: BLE001
        log.warning("photo download failed: %s", e)
        await edit_status(status, "مش قادر أسحب الصورة. جرّب تبعتها تاني.")
        return
    raws = ctx.user_data.setdefault("photos_raw", [])
    raws.append(src)
    if msg.caption:
        ctx.user_data["vid_caption"] = msg.caption.strip()
    if msg.media_group_id:
        task = ctx.user_data.get("album_task")
        if task:
            task.cancel()
        ctx.user_data["album_task"] = asyncio.create_task(_album_done(ctx, msg))

    try:
        async with JOB_LOCK:
            _, angle, size = await asyncio.to_thread(scan_page, src, out)
    except Exception as e:  # noqa: BLE001
        log.exception("scan prep failed")
        await edit_status(status, "مش قادر أعدّل الصورة دي. جرّب صورة أوضح.")
        return
    pile.append(out)
    log.info("scan page %d added angle=%.1f size=%s", len(pile), angle, size)
    await edit_status(
        status,
        "صفحة %d جاهزة ✅ (عدّلت الميل %.1f درجة)\n"
        "ابعت صفحة تانية لو الملف كذا صفحة، أو اختار:" % (len(pile), abs(angle)),
    )
    await msg.reply_text("تحب تعمل إيه؟", reply_markup=kb_photo())


async def do_scan_pdf(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    pile = ctx.user_data.get("scan") or []
    if not pile:
        await msg.reply_text("ابعتلي صورة الورقة الأول.")
        return
    status = await msg.reply_text("بجمّع الـ PDF... 📄")
    out = os.path.join(_scan_dir(update.effective_user.id), "scan_%d.pdf" % int(time.time()))
    try:
        await asyncio.to_thread(scan_make_pdf, pile, out)
    except Exception as e:  # noqa: BLE001
        log.exception("pdf build failed")
        await edit_status(status, "مش قادر أجمّع الـ PDF. جرّب تاني.")
        return
    size = os.path.getsize(out)
    if size > MAX_OUT:
        await edit_status(status, "الـ PDF طلع %s وأكبر من حد تيليجرام (50 ميجا)." % mb(size))
        return
    await edit_status(status, "برفع الـ PDF... 📤")
    try:
        with open(out, "rb") as fh:
            await msg.reply_document(document=fh, filename="scan.pdf",
                                     caption="📄 %d صفحة" % len(pile))
    except Exception as e:  # noqa: BLE001
        log.exception("pdf upload failed")
        await edit_status(status, "الرفع فشل. جرّب تاني.")
        return
    await edit_status(status, "خلص ✅")


async def do_scan_text(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    pile = ctx.user_data.get("scan") or []
    if not pile:
        await msg.reply_text("ابعتلي صورة الورقة الأول.")
        return
    if not await asyncio.to_thread(ocr_ready):
        await msg.reply_text(OCR_MISSING_AR)
        return
    status = await msg.reply_text("بقرا الكلام من الصور... 🔤 (ممكن ياخد شوية)")
    tessdata = await asyncio.to_thread(_ensure_tessdata)
    parts = []
    async with JOB_LOCK:
        for i, page in enumerate(pile, 1):
            try:
                txt = await asyncio.to_thread(scan_ocr, page, tessdata)
            except Exception as e:  # noqa: BLE001
                log.warning("ocr failed on page %d: %s", i, e)
                txt = ""
            parts.append(txt or "(الصفحة %d مقروءتش)" % i)
            await edit_status(status, "بقرا... صفحة %d من %d 🔤" % (i, len(pile)))
    text = "\n\n".join(parts).strip()
    if not text or text.count("مقروءتش") == len(parts):
        await edit_status(status, "مش قادر أقرا كلام من الصور دي. جرّب صورة أقرب وأوضح.")
        return
    out = os.path.join(_scan_dir(update.effective_user.id), "text_%d.txt" % int(time.time()))
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(text)
    preview = text[:700]
    await edit_status(status, "النص جاهز ✅")
    try:
        with open(out, "rb") as fh:
            await msg.reply_document(document=fh, filename="النص.txt", caption=preview[:900])
    except Exception as e:  # noqa: BLE001
        log.exception("text upload failed")
        await msg.reply_text(preview[:3500])


# --------------------------------------------------------------------------
# menus
# --------------------------------------------------------------------------
MENU_TEXTS = {
    "main": "اختار القسم اللي محتاجه 👇",
    "makhzan": "🏪 شغل المخزن\nكل حاجة الإكسل والمخزن هنا 👇",
    "makhzan2": "🏪 شغل المخزن\nباقي أدوات الشيت 👇",
    "ai": "🤖 ذكاء اصطناعي\nاختار الأداة 👇",
    "ai2": "🤖 ذكاء اصطناعي\nباقي الأدوات 👇",
    "files": "🖼️ الملفات\nابعت الملف أو الصور، وبعدين اختار 👇",
    "video": "🎬 فيديو\nابعت الفيديو الأول، وبعدين اختار 👇",
    "video2": "🎬 فيديو\nباقي أوامر الفيديو 👇",
    "audio": "🎵 صوت\nابعت الملف الصوتي الأول 👇",
    "photos": "🖼️ صور\nابعت الصور الأول، وبعدين اختار 👇",
    "docs": "📄 مستندات\nصور ← مستند، مستند ← صور، ودمج 👇",
    "tools": "🧰 أدوات صغيرة 👇",
    "help": "ℹ️ المساعدة 👇",
}


MENU_KBS = {
    "main": kb_main, "makhzan": kb_menu_makhzan, "makhzan2": kb_menu_makhzan2,
    "ai": kb_menu_ai, "ai2": kb_menu_ai2,
    "files": kb_menu_files, "video": kb_menu_video, "video2": kb_menu_video2,
    "audio": kb_menu_audio, "photos": kb_menu_photos, "docs": kb_menu_docs,
    "tools": kb_menu_tools, "help": kb_menu_help,
}


async def show_menu(update, ctx, which):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    if which in ("ai", "ai2") and not await asyncio.to_thread(
            st_on, update.effective_user.id, "ai"):
        await msg.reply_text("الذكاء الاصطناعي مقفول في الإعدادات ⚙️ — افتح «الإعدادات» وشغّله.",
                             reply_markup=kb_main())
        return
    text = MENU_TEXTS.get(which, MENU_TEXTS["main"])
    kb = MENU_KBS.get(which, kb_main)()
    try:
        await msg.edit_text(text, reply_markup=kb)
    except Exception:  # noqa: BLE001
        try:
            await msg.reply_text(text, reply_markup=kb)
        except Exception as e:  # noqa: BLE001
            log.warning("menu send failed: %s", e)


# --------------------------------------------------------------------------
# extra tools (images, pdf, qr, translation, text-on-image, file info)
# --------------------------------------------------------------------------


def write_on_image(path, out, text, where="bottom"):
    """Put a caption on the image; Arabic is shaped so the letters join properly."""
    Image = _pil()
    from PIL import ImageDraw, ImageFont

    shown = _shape_ar(text)
    img = Image.open(path).convert("RGB")
    font = ImageFont.truetype(_ensure_font(), max(28, int(img.width * 0.055)))
    draw = ImageDraw.Draw(img)
    box = draw.textbbox((0, 0), shown, font=font)
    tw, th = box[2] - box[0], box[3] - box[1]
    pad = max(10, int(font.size * 0.35))
    strip_h = th + pad * 2
    if where == "top":
        draw.rectangle([0, 0, img.width, strip_h], fill=(0, 0, 0))
        y = pad - box[1]
    else:
        draw.rectangle([0, img.height - strip_h, img.width, img.height], fill=(0, 0, 0))
        y = img.height - strip_h + pad - box[1]
    draw.text(((img.width - tw) // 2 - box[0], y), shown, font=font, fill=(255, 255, 255))
    img.save(out, "JPEG", quality=88)
    return out


def make_qr(text, out):
    import qrcode

    qr = qrcode.QRCode(box_size=10, border=2, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    img.save(out)
    return out


def translate_text(text, target="en"):
    """Google's public endpoint first, MyMemory as backup. Both keyless over 443."""
    q = urllib.parse.quote(text)
    try:
        data = _http_json(
            "https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=%s&dt=t&q=%s"
            % (target, q), timeout=20)
        out = "".join(seg[0] for seg in data[0] if seg and seg[0])
        src = data[2] if len(data) > 2 else "?"
        if out.strip():
            return out.strip(), src or "?"
    except Exception as e:  # noqa: BLE001
        log.warning("google translate failed: %s", e)
    pair = "%s|%s" % ("ar" if target == "en" else "en", target)
    data = _http_json("https://api.mymemory.translated.net/get?q=%s&langpair=%s" % (q, pair), timeout=20)
    out = (data.get("responseData") or {}).get("translatedText") or ""
    if not out.strip():
        raise RuntimeError("no translation came back")
    return out.strip(), "?"


def pdf_pages(path):
    import pymupdf

    with pymupdf.open(path) as doc:
        return doc.page_count


def pdf_to_images(path, outdir, dpi=140, max_pages=12):
    import pymupdf

    os.makedirs(outdir, exist_ok=True)
    outs = []
    with pymupdf.open(path) as doc:
        total = doc.page_count
        for i in range(min(total, max_pages)):
            pix = doc.load_page(i).get_pixmap(dpi=dpi)
            p = os.path.join(outdir, "pdfpage_%02d.jpg" % (i + 1))
            pix.save(p)
            outs.append(p)
    return outs, total


def pdf_merge(paths, out):
    import pymupdf

    doc = pymupdf.open()
    try:
        for p in paths:
            with pymupdf.open(p) as src:
                doc.insert_pdf(src)
        doc.save(out, garbage=3, deflate=True)
    finally:
        doc.close()
    return out


def convert_cmd(inp, out, fmt, kind):
    """Format recipes ffmpeg can finish on 0.25 vCPU."""
    fmt = fmt.lower()
    if fmt == "gif":
        return args_gif(inp, out, 0, 6)
    if fmt == "mp3":
        return args_audio(inp, out, "libmp3lame", "192k")
    if fmt == "wav":
        return args_audio(inp, out, "pcm_s16le", "1536k", ["-ar", "44100"])
    if fmt == "ogg":
        return args_audio(inp, out, "libopus", "96k")
    if fmt == "m4a":
        return args_audio(inp, out, "aac", "160k")
    if fmt == "flac":
        return args_audio(inp, out, "flac", "0")
    if fmt == "aac":
        return args_audio(inp, out, "aac", "160k")
    if fmt == "mkv":
        return ["-i", inp, "-c:v", "copy", "-c:a", "copy", "-y", out]
    vcodec = {
        "mp4": ["-vf", "scale='min(1280,iw)':-2", "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "28", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart"],
        "webm": ["-vf", "scale='min(1280,iw)':-2", "-c:v", "libvpx-vp9", "-crf", "36",
                 "-b:v", "0", "-c:a", "libopus", "-b:a", "96k"],
        "avi": ["-vf", "scale='min(1280,iw)':-2", "-c:v", "mpeg4", "-q:v", "5",
                "-c:a", "libmp3lame", "-b:a", "128k"],
        "mov": ["-vf", "scale='min(1280,iw)':-2", "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "28", "-c:a", "aac", "-b:a", "128k"],
    }.get(fmt)
    if not vcodec:
        raise RuntimeError("unsupported format")
    return ["-i", inp, "-threads", "1"] + vcodec + ["-y", out]


async def file_report(path):
    """Everything we can say about a file without guessing."""
    size = os.path.getsize(path)
    name = os.path.basename(path)
    ext = os.path.splitext(name)[1].lower()
    lines = ["📄 " + name, "الحجم: %s (%d بايت)" % (mb(size), size), "الصيغة: " + (ext or "?")]
    if ext == ".pdf":
        try:
            lines.append("عدد الصفحات: %d" % pdf_pages(path))
        except Exception:  # noqa: BLE001
            pass
        return "\n".join(lines)
    if ext in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif") and Image is not None:
        try:
            img = Image.open(path)
            lines.append("المقاس: %d x %d بكسل" % img.size)
            lines.append("الوضع: %s" % img.mode)
        except Exception:  # noqa: BLE001
            pass
        return "\n".join(lines)
    try:
        info = await probe(path)
    except Exception:  # noqa: BLE001
        return "\n".join(lines)
    if info.get("duration"):
        lines.append("المدة: %s (%.1f ثانية)" % (hms(info["duration"]), info["duration"]))
    if info.get("width"):
        lines.append("الدقة: %d x %d" % (info["width"], info["height"]))
    if info.get("vcodec"):
        lines.append("فيديو: %s" % info["vcodec"])
    if info.get("acodec"):
        lines.append("صوت: %s" % info["acodec"])
    if not info.get("vcodec") and not info.get("acodec"):
        lines.append("مش قادر أقرا تفاصيل الملف ده")
    return "\n".join(lines)


async def tts_custom(text, voice, out, rate_pct=0, pitch_hz=0):
    import edge_tts

    rate = "%+d%%" % int(rate_pct)
    pitch = "%+dHz" % int(pitch_hz)
    await edge_tts.Communicate(text, voice, rate=rate, pitch=pitch).save(out)
    if not os.path.exists(out) or os.path.getsize(out) < 1000:
        raise RuntimeError("audio came back empty")


# --------------------------------------------------------------------------
# text to image (pollinations, anonymous tier: sana, 768x768, 1 image / 45 s)
# --------------------------------------------------------------------------
POLL_URL = "https://image.pollinations.ai/prompt/%s?width=%d&height=%d&model=sana&nologo=true"
FLUX_BASE = "https://black-forest-labs-flux-1-schnell.hf.space/gradio_api/call/infer"
IMG_STYLES = {
    "realistic": ("واقعي", "ultra realistic photograph, natural light, sharp detail, "),
    "cartoon": ("كرتون", "clean cartoon illustration, bold outlines, flat colors, "),
    "anime": ("أنمي", "anime style illustration, cel shading, expressive faces, "),
    "3d": ("٣د", "3d render, soft studio lighting, high detail, "),
    "poster": ("بوستر إعلاني", "advertising poster design, bold layout, vibrant colors, "),
}


def gen_image_flux(prompt, out, width=1024, height=1024):
    """FLUX.1-schnell through the public Hugging Face Space. No key, no watermark."""
    import urllib.request

    body = json.dumps({"data": [prompt, 0, True, int(width), int(height), 4]}).encode()
    req = urllib.request.Request(
        FLUX_BASE, data=body,
        headers={"Content-Type": "application/json", "User-Agent": UA},
    )
    with http_fetch(req, timeout=60) as resp:
        event_id = json.loads(resp.read().decode()).get("event_id")
    if not event_id:
        raise RuntimeError("no event id")
    with http_fetch(FLUX_BASE + "/" + event_id, timeout=120) as resp:
        raw = resp.read().decode("utf-8", "replace")
    if "event: error" in raw:
        raise RuntimeError("flux error")
    data = None
    for line in raw.splitlines():
        if line.startswith("data: "):
            data = line[6:].strip()
    if not data:
        raise RuntimeError("no sse data")
    payload = json.loads(data)
    url = None
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        url = payload[0].get("url")
    if not url:
        raise RuntimeError("no image url")
    raw_img = os.path.join(os.path.dirname(out), "flux_%d.webp" % int(time.time()))
    dl = urllib.request.Request(url, headers={"User-Agent": UA})
    with http_fetch(dl, timeout=90) as resp, open(raw_img, "wb") as fh:
        shutil.copyfileobj(resp, fh)
    Image = _pil()
    with Image.open(raw_img) as im:
        im.convert("RGB").save(out, "JPEG", quality=92)
    try:
        os.remove(raw_img)
    except OSError:
        pass
    if not os.path.exists(out) or os.path.getsize(out) < 5000:
        raise RuntimeError("empty image")
    return out


def gen_image_sana(prompt, out, width=1024, height=1024):
    import urllib.error
    import urllib.request

    url = POLL_URL % (urllib.parse.quote(prompt), int(width), int(height))
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with http_fetch(req, timeout=100) as resp, open(out, "wb") as fh:
            shutil.copyfileobj(resp, fh)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:400]
        log.warning("image gen http %s :: %s", e.code, body)
        if e.code in (402, 429) or "FREE_LIMIT" in body:
            raise RuntimeError("limit")
        raise RuntimeError("http %s" % e.code)
    if not os.path.exists(out) or os.path.getsize(out) < 5000:
        raise RuntimeError("empty image")
    return out


def gen_image(prompt, out, style="realistic", width=1024, height=1024):
    """Try FLUX first; fall back to the anonymous pollinations route if it fails."""
    prefix = IMG_STYLES.get(style, ("", ""))[1]
    full = prefix + prompt
    try:
        return gen_image_flux(full, out, width, height)
    except Exception as e:  # noqa: BLE001
        log.warning("flux failed (%s), falling back to pollinations", e)
    return gen_image_sana(full, out, width, height)


def crop_bottom(path, out, frac=0.08):
    Image = _pil()
    img = Image.open(path).convert("RGB")
    w, h = img.size
    img.crop((0, 0, w, int(h * (1 - frac)))).save(out, "JPEG", quality=92)
    return out


async def do_gen_image(update, ctx, prompt=None):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    prompt = prompt or ctx.user_data.get("img_prompt")
    if not prompt:
        ctx.user_data["await"] = "img"
        await msg.reply_text("اكتب وصف الصورة اللي عايزها (مثال: محل بقالة في بورسعيد بالليل).")
        return
    style = ctx.user_data.get("img_style", "realistic")
    size = ctx.user_data.get("img_size", 1024)
    ctx.user_data["img_prompt"] = prompt
    out = os.path.join(_scan_dir(update.effective_user.id), "gen_%d.jpg" % int(time.time()))
    status = await msg.reply_text("برسم... 🎨 (ممكن ياخد ١٠ ثواني)")
    try:
        await asyncio.to_thread(gen_image, prompt, out, style, size, size)
    except Exception as e:  # noqa: BLE001
        if "limit" in str(e):
            await edit_status(status, "الخدمة المجانية بتسمح بصورة كل ٤٥ ثانية. استنى شوية واضغط "
                                      "«جرّب تاني».")
        else:
            await edit_status(status, "مش قادر أعمل الصورة دلوقتي. جرّب تاني بعد شوية.")
        return
    ctx.user_data["img_path"] = out
    await edit_status(status, "الصورة جاهزة ✅ (%s)" % IMG_STYLES.get(style, ("واقعي",))[0])
    with open(out, "rb") as fh:
        await msg.reply_photo(photo=fh, caption="🎨 " + prompt[:150], reply_markup=kb_gen())


# --------------------------------------------------------------------------
# wave 2: frames, slideshow, image translate, table->csv, archive, calculator
# --------------------------------------------------------------------------
ARCHIVE = os.path.join(WORK, "archive")


def _arc_dir(uid):
    d = os.path.join(ARCHIVE, str(uid))
    os.makedirs(d, exist_ok=True)
    return d


def zip_files(paths, out):
    import zipfile

    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for p in paths:
            z.write(p, os.path.basename(p))
    return out


def slideshow_list(images, workdir, secs=3, size=(1280, 720)):
    """Normalise every image to the same canvas, then hand back a concat list."""
    Image = _pil()
    os.makedirs(workdir, exist_ok=True)
    paths = []
    for i, p in enumerate(images):
        im = Image.open(p).convert("RGB")
        im.thumbnail(size, Image.LANCZOS)
        canvas = Image.new("RGB", size, (0, 0, 0))
        canvas.paste(im, ((size[0] - im.width) // 2, (size[1] - im.height) // 2))
        q = os.path.join(workdir, "s_%03d.jpg" % i)
        canvas.save(q, "JPEG", quality=90)
        paths.append(q)
    lst = os.path.join(workdir, "list.txt")
    with open(lst, "w", encoding="utf-8") as fh:
        for p in paths:
            fh.write("file '%s'\nduration %g\n" % (p, secs))
        fh.write("file '%s'\n" % paths[-1])
    return lst


def table_from_image(path, out_csv, lang="eng"):
    """Words -> rows by line, cells split on wide horizontal gaps."""
    import csv

    import pytesseract
    from pytesseract import Output

    binary = _tess_bin()
    if not binary:
        log.error("table OCR asked for but tesseract is not installed in this image")
        raise RuntimeError("tesseract is not installed on this host")
    pytesseract.pytesseract.tesseract_cmd = binary
    Image = _pil()
    img = Image.open(path).convert("L")
    if img.width < 1600:
        img = img.resize((1600, int(img.height * 1600 / img.width)), Image.LANCZOS)
    data = pytesseract.image_to_data(img, lang=lang, config="--psm 6", output_type=Output.DICT)
    rows = {}
    for i in range(len(data["text"])):
        t = (data["text"][i] or "").strip()
        if not t:
            continue
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = -1
        if conf < 30:
            continue
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        rows.setdefault(key, []).append(
            (data["left"][i], data["left"][i] + data["width"][i], t))
    split = []
    for key in sorted(rows):
        words = sorted(rows[key])
        cells, cur = [], [words[0]]
        for prev, word in zip(words, words[1:]):
            if word[0] - prev[1] > 40:
                cells.append((cur[0][0], " ".join(w[2] for w in cur)))
                cur = [word]
            else:
                cur.append(word)
        cells.append((cur[0][0], " ".join(w[2] for w in cur)))
        split.append(cells)
    template = max(split, key=len)
    anchors = [c[0] for c in template]
    lines = []
    for cells in split:
        if len(cells) == len(anchors):
            lines.append([c[1] for c in cells])
            continue
        row = [""] * len(anchors)
        for left, text in cells:
            idx = min(range(len(anchors)), key=lambda i: abs(anchors[i] - left))
            row[idx] = (row[idx] + " " + text).strip()
        lines.append(row)
    with open(out_csv, "w", newline="", encoding="utf-8-sig") as fh:
        csv.writer(fh).writerows(lines)
    return out_csv, len(lines)


def archive_save(path, uid, name=None):
    d = _arc_dir(uid)
    name = name or os.path.basename(path)
    dst = os.path.join(d, name)
    shutil.copy2(path, dst)
    return dst


def archive_list(uid, limit=15):
    d = _arc_dir(uid)
    items = []
    for f in os.listdir(d):
        p = os.path.join(d, f)
        if os.path.isfile(p):
            items.append((os.path.getmtime(p), f))
    return [f for _, f in sorted(items)][-limit:]


CUR_NAMES = {
    "usd": "دولار أمريكي", "egp": "جنيه مصري", "eur": "يورو", "sar": "ريال سعودي",
    "aed": "درهم إماراتي", "gbp": "جنيه إسترليني", "kwd": "دينار كويتي",
    "qar": "ريال قطري", "jod": "دينار أردني", "try": "ليرة تركية",
}
UNIT_GROUPS = {
    "length": {"mm": 0.001, "cm": 0.01, "m": 1.0, "km": 1000.0, "inch": 0.0254,
               "ft": 0.3048, "yard": 0.9144, "mile": 1609.344},
    "weight": {"mg": 1e-6, "g": 0.001, "kg": 1.0, "ton": 1000.0,
               "lb": 0.45359237, "oz": 0.028349523},
    "volume": {"ml": 0.001, "l": 1.0, "cup": 0.24, "gal": 3.785411784},
    "area": {"m2": 1.0, "km2": 1e6, "feddan": 4200.83, "acre": 4046.8564224,
             "hectare": 10000.0},
}
UNIT_AR = {"mm": "مم", "cm": "سم", "m": "متر", "km": "كم", "inch": "بوصة", "ft": "قدم",
           "yard": "ياردة", "mile": "ميل", "mg": "مجم", "g": "جرام", "kg": "كيلو",
           "ton": "طن", "lb": "رطل", "oz": "أونصة", "ml": "مل", "l": "لتر",
           "cup": "كوب", "gal": "جالون", "m2": "متر مربع", "km2": "كم مربع",
           "feddan": "فدان", "acre": "أكر", "hectare": "هكتار"}
_AR2EN = str.maketrans("٠١٢٣٤٥٦٧٨٩٫", "0123456789.")
_RATE_CACHE = {}


def _norm(text):
    return (text or "").translate(_AR2EN).replace("،", " ").strip()


def _rates(base):
    now = time.time()
    hit = _RATE_CACHE.get(base)
    if hit and now - hit[0] < 3600:
        return hit[1]
    data = _http_json("https://open.er-api.com/v6/latest/" + base.upper(), timeout=20)
    rates = data.get("rates") or {}
    if not rates:
        raise RuntimeError("no rates")
    _RATE_CACHE[base] = (now, rates)
    return rates


def _calc_eval(expr):
    """Plain arithmetic only: numbers, + - * / % ** and parentheses. Nothing else runs."""
    import ast
    import operator

    expr = (expr.replace("×", "*").replace("÷", "/").replace("^", "**")
            .replace("٫", ".").replace(",", "").strip())
    ops = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
           ast.Div: operator.truediv, ast.Pow: operator.pow, ast.Mod: operator.mod,
           ast.USub: operator.neg, ast.UAdd: operator.pos}

    def walk(node):
        if isinstance(node, ast.Expression):
            return walk(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            left, right = walk(node.left), walk(node.right)
            if isinstance(node.op, ast.Pow) and (abs(right) > 64 or abs(left) > 1e6):
                raise ValueError("too big")
            return ops[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in ops:
            return ops[type(node.op)](walk(node.operand))
        raise ValueError("not arithmetic")

    return walk(ast.parse(expr, mode="eval"))


def calc_text(raw):
    """Currency, units, temperature, or a word count. Returns (title, body)."""
    text = _norm(raw)
    low = text.lower()

    m = re.search(r"(-?[\d.,]+)\s*([a-z]{3})\s*(?:to|in|→|->|في|ل|الى|إلى)\s*([a-z]{3})", low)
    if m and m.group(2) in CUR_NAMES and m.group(3) in CUR_NAMES:
        amount = _num(m.group(1))
        src, dst = m.group(2), m.group(3)
        if amount is None:
            raise RuntimeError("bad amount")
        if src == dst:
            return "عملات", "%s %s = %s %s" % (_fmt(amount), CUR_NAMES[src], _fmt(amount), CUR_NAMES[dst])
        rates = _rates(src)
        rate = rates.get(dst.upper())
        if not rate:
            raise RuntimeError("no pair")
        return "عملات", "%s %s = %s %s\n(سعر الصرف %s، من er-api)" % (
            _fmt(amount), CUR_NAMES[src], _fmt(amount * rate), CUR_NAMES[dst], _fmt(rate))

    m = re.search(r"(-?[\d.,]+)\s*([a-z0-9]+)\s*(?:to|in|→|->|في|ل)\s*([a-z0-9]+)", low)
    if m:
        amount, u1, u2 = _num(m.group(1)), m.group(2), m.group(3)
        if amount is not None:
            if u1 in ("c", "celsius", "°c", "مئوي") and u2 in ("f", "fahrenheit", "°f", "فهرنهايت"):
                return "حرارة", "%s°C = %s°F" % (_fmt(amount), _fmt(amount * 9 / 5 + 32))
            if u1 in ("f", "fahrenheit", "°f", "فهرنهايت") and u2 in ("c", "celsius", "°c", "مئوي"):
                return "حرارة", "%s°F = %s°C" % (_fmt(amount), _fmt((amount - 32) * 5 / 9))
            for group in UNIT_GROUPS.values():
                if u1 in group and u2 in group:
                    out = amount * group[u1] / group[u2]
                    return "وحدات", "%s %s = %s %s" % (
                        _fmt(amount), UNIT_AR.get(u1, u1), _fmt(out), UNIT_AR.get(u2, u2))

    if re.fullmatch(r"[0-9\s+\-*/().,%^×÷]+", text) and re.search(r"[+\-*/^×÷%]", text) \
            and re.search(r"\d", text):
        try:
            value = _calc_eval(text)
            return "حساب", "%s = %s" % (text.strip(), _fmt(value))
        except Exception:  # noqa: BLE001
            pass

    words = [w for w in re.split(r"\s+", text) if w]
    lines = [ln for ln in text.splitlines() if ln.strip()]
    chars = len(text.replace(" ", "").replace("\n", ""))
    read_min = max(1, round(len(words) / 200))
    body = "كلمات: %d\nحروف: %d\nسطور: %d\nوقت القراءة التقريبي: %d دقيقة" % (
        len(words), chars, len(lines), read_min)
    if not words:
        raise RuntimeError("empty")
    return "عدد كلمات", body


async def do_frames(update, ctx, every=5):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    m = ctx.user_data.get("media") or {}
    if not m or m.get("kind") != "video":
        await msg.reply_text("ابعتلي فيديو الأول، وبعدين اضغط الزرار.")
        return
    status = await msg.reply_text("بطلّع الإطارات... 🎞️")
    d = _scan_dir(update.effective_user.id)
    sub = os.path.join(d, "frames_%d" % int(time.time()))
    os.makedirs(sub, exist_ok=True)
    pat = os.path.join(sub, "f_%03d.jpg")
    try:
        async with JOB_LOCK:
            await ff("-i", m["path"], "-vf", "fps=1/%g" % every,
                     "-frames:v", "12", "-q:v", "3", pat)
    except Exception as e:  # noqa: BLE001
        log.warning("frames failed: %s", e)
        await edit_status(status, "مش قادر أطلّع إطارات من الفيديو ده.")
        return
    files = sorted(glob.glob(os.path.join(sub, "f_*.jpg")))
    if not files:
        await edit_status(status, "الفيديو أقصر من المدة اللي طلبتها، مفيش إطارات.")
        return
    zpath = os.path.join(d, "frames_%d.zip" % int(time.time()))
    try:
        await asyncio.to_thread(zip_files, files, zpath)
    except Exception:  # noqa: BLE001
        zpath = None
    await edit_status(status, "طلّعت %d إطار (إطار كل %g ثانية) ✅" % (len(files), every))
    for p in files[:3]:
        try:
            with open(p, "rb") as fh:
                await msg.reply_photo(photo=fh)
        except Exception:  # noqa: BLE001
            break
    if zpath and os.path.exists(zpath):
        with open(zpath, "rb") as fh:
            await msg.reply_document(document=fh, filename="frames.zip",
                                     caption="كل الإطارات في ملف واحد")


async def do_slideshow(update, ctx, secs=3):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    if not await asyncio.to_thread(st_on, update.effective_user.id, "photo_video"):
        await msg.reply_text("«الفيديو من الصور» مقفول في الإعدادات ⚙️ — افتح «الإعدادات» وشغّله.",
                             reply_markup=kb_main())
        return
    pile = _pile(ctx)
    if len(pile) < 2:
        await msg.reply_text("ابعتلي صورتين على الأقل، وبعدين اضغط الزرار تاني.")
        return
    status = await msg.reply_text("بجمّع الصور في فيديو... 🎬")
    d = _scan_dir(update.effective_user.id)
    work = os.path.join(d, "slide_%d" % int(time.time()))
    out = os.path.join(d, "slideshow_%d.mp4" % int(time.time()))
    try:
        lst = await asyncio.to_thread(slideshow_list, pile[-12:], work, secs)
        async with JOB_LOCK:
            await ff("-f", "concat", "-safe", "0", "-i", lst, "-vf", "setsar=1",
                     "-c:v", "libx264", "-preset", "veryfast", "-crf", "26",
                     "-pix_fmt", "yuv420p", "-r", "25", out)
    except Exception as e:  # noqa: BLE001
        log.warning("slideshow failed: %s", e)
        await edit_status(status, "مش قادر أعمل الفيديو من الصور دي.")
        return
    size = os.path.getsize(out)
    await edit_status(status, "الفيديو جاهز ✅ %d صورة — %s" % (min(len(pile), 12), mb(size)))
    try:
        with open(out, "rb") as fh:
            await msg.reply_video(video=fh, caption="فيديو من صورك 🎬")
    except Exception:  # noqa: BLE001
        with open(out, "rb") as fh:
            await msg.reply_document(document=fh, filename="slideshow.mp4")


async def do_img_translate(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    pile = _pile(ctx)
    if not pile:
        await msg.reply_text("ابعتلي صورة فيها كلام الأول.")
        return
    if not await asyncio.to_thread(ocr_ready):
        await msg.reply_text(OCR_MISSING_AR)
        return
    status = await msg.reply_text("بقرا الكلام من الصورة... 🔤")
    try:
        tess = _ensure_tessdata()
        text = await asyncio.to_thread(scan_ocr, pile[-1], tess)
    except Exception as e:  # noqa: BLE001
        log.warning("img translate ocr failed: %s", e)
        await edit_status(status, "مش قادر أقرا الصورة دي.")
        return
    if not text:
        await edit_status(status, "مفيش كلام واضح في الصورة.")
        return
    arabic = sum(1 for c in text if "\u0600" <= c <= "\u06ff")
    target = "en" if arabic > len(text) * 0.15 else "ar"
    try:
        out, src = await asyncio.to_thread(translate_text, text[:1500], target)
    except Exception as e:  # noqa: BLE001
        log.warning("img translate failed: %s", e)
        await edit_status(status, "قريت النص بس الترجمة مش راضية تشتغل دلوقتي.")
        return
    await edit_status(status, "تم ✅ (من %s)" % src)
    body = "النص اللي قريته:\n%s\n\nالترجمة:\n%s" % (text[:700], out[:1200])
    if arabic > len(text) * 0.15:
        body += "\n\n⚠️ قراءة العربي مش دقيقة ١٠٠٪ (حوالي ٨٢٪)، والأرقام العربية ساعات تتقرا غلط."
    await msg.reply_text(body[:4000])


async def do_table_csv(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    pile = _pile(ctx)
    if not pile:
        await msg.reply_text("ابعتلي صورة الجدول الأول.")
        return
    status = await msg.reply_text("بقرا الجدول... 📊")
    d = _scan_dir(update.effective_user.id)
    out = os.path.join(d, "table_%d.csv" % int(time.time()))
    try:
        path, rows = await asyncio.to_thread(table_from_image, pile[-1], out, "eng")
    except Exception as e:  # noqa: BLE001
        log.warning("table csv failed: %s", e)
        await edit_status(status, "مش قادر أطلع جدول من الصورة دي.")
        return
    if not rows:
        await edit_status(status, "مفيش جدول واضح في الصورة.")
        return
    await edit_status(status, "الجدول جاهز ✅ %d سطر" % rows)
    with open(path, "rb") as fh:
        await msg.reply_document(document=fh, filename="table.csv",
                                 caption="الجدول زي ما قريته. الأعمدة اتقسمت من المسافات، "
                                         "فتأكد من الأرقام قبل ما تستخدمه.")


async def do_archive(update, ctx, act):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    uid = update.effective_user.id
    if act == "archsave":
        cand = None
        m = ctx.user_data.get("media") or {}
        if m.get("path") and os.path.exists(m["path"]):
            cand = m["path"]
        elif _pile(ctx):
            cand = _pile(ctx)[-1]
        if not cand:
            await msg.reply_text("مفيش ملف أحفظه. ابعت ملف أو صورة الأول.")
            return
        try:
            dst = await asyncio.to_thread(archive_save, cand, uid)
        except Exception as e:  # noqa: BLE001
            log.warning("archive save failed: %s", e)
            await msg.reply_text("مش قادر أحفظ الملف في الأرشيف.")
            return
        count = len(await asyncio.to_thread(archive_list, uid, 200))
        await msg.reply_text("اتحفظ في الأرشيف ✅ (%s)\nعندك %d ملف في الأرشيف."
                             % (os.path.basename(dst), count))
        return
    files = await asyncio.to_thread(archive_list, uid, 12)
    if not files:
        await msg.reply_text("الأرشيف فاضي. ابعت ملف واضغط «احفظ آخر ملف».")
        return
    rows = [[_btn(f[:32], "arc:get:" + f)] for f in files]
    rows.append([_btn("⬅️ رجوع", "menu:files")])
    await msg.reply_text("الأرشيف (%d ملف):" % len(files),
                         reply_markup=InlineKeyboardMarkup(rows))


async def do_calc(update, ctx, text):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    try:
        title, body = await asyncio.to_thread(calc_text, text)
    except Exception as e:  # noqa: BLE001
        log.warning("calc failed: %s", e)
        await msg.reply_text(
            "مش فاهم المطلوب. جرب كده:\n"
            "• 100 usd to egp\n• 5 km to mile\n• 30 c to f\n"
            "• أو ابعت أي كلام وأنا أعدّ الكلمات.")
        return
    await msg.reply_text("🧮 *%s*\n%s" % (title, body), parse_mode="Markdown")


# --------------------------------------------------------------------------
# excel: Arabic instructions -> small JSON op list -> openpyxl
# --------------------------------------------------------------------------
XL_TEXT_URL = "https://text.pollinations.ai/openai"
XL_MODEL = "openai"
XL_MAX_ROWS = 4000


def _xl_dir(uid):
    d = os.path.join(WORK, str(uid), "xlsx")
    os.makedirs(d, exist_ok=True)
    return d


def _headers(ws):
    return [str(ws.cell(row=1, column=c).value or "").strip()
            for c in range(1, ws.max_column + 1)]


XL_SYSTEM = (
    "You turn an Egyptian Arabic Excel instruction into a JSON list of operations. "
    "Reply with JSON only, no prose, no code fences: {\"ops\":[...]}. "
    "Allowed ops: "
    "set_cell {cell, value} for one cell (cell like \"B4\"; value is text, a number or a "
    "formula starting with =), add_column {name, formula or value}, "
    "rename_column {old,new}, delete_column {column}, "
    "sort {by, desc}, filter {column, eq|contains|gt|lt, invert} , reverse {}, sum {column}, "
    "avg {column}, count {column}, chart {type: bar|line|pie, values, category}, "
    "dashboard {}, format {table?}, conditional {column, below|above|below_avg}, "
    "summary {key, values, func: sum|count}, macro {}, "
    "drop_empty {}, merge_sheets {}, rename_sheet {new}, to_csv {}. "
    "formula uses header names, e.g. \"الكمية * السعر\". Use the exact header names given. "
    "Any op may also carry \"sheet\": the worksheet name, when the instruction names one. "
    "Prefer set_cell when the instruction names specific cells; keep the edit small and "
    "exact rather than rebuilding the table. "
    "Include only the operations the instruction asks for or clearly implies: do not add "
    "formatting, a chart, a dashboard or a summary that nobody asked for. "
    "When the instruction asks for several things, return them all in one list, in order. "
    "Every op is a flat object with an \"op\" key, like "
    "{\"ops\":[{\"op\":\"delete_column\",\"column\":\"المدينة\"},{\"op\":\"sort\",\"by\":\"السعر\",\"desc\":true}]}."
)


# Asked only when the first answer came back empty: a vague sentence is still his
# instruction, so the model picks the closest op instead of handing him a rephrase.
XL_STRICT = (
    "The instruction is vague or the wording is unusual. Return the single closest "
    "operation from the allowed list that a person would accept, using the exact header "
    "names you were given. Never return an empty list, and never ask for a rewrite."
)


def xl_model_ops(instruction, headers, sample, strict=False):
    user = "Headers: %s\nSample rows: %s\nInstruction: %s" % (
        ", ".join(headers), json.dumps(sample, ensure_ascii=False), instruction)
    system = XL_SYSTEM + (" " + XL_STRICT if strict else "")
    content = brain.chat(system, user, timeout=90).strip()
    if content.startswith("```"):
        content = re.sub(r"^```[a-zA-Z]*", "", content).rstrip("`").strip()
    start, end = content.find("{"), content.rfind("}")
    if start < 0 or end < 0:
        raise RuntimeError("no json")
    parsed = json.loads(content[start:end + 1])
    ops = parsed.get("ops") if isinstance(parsed, dict) else parsed
    if not isinstance(ops, list) or not ops:
        raise RuntimeError("empty ops")
    return _normalize_ops(ops)


def _xl_path(ctx):
    return ctx.user_data.get("xlsx")


def xl_file_whole(path, want=0):
    """Whether the bytes on disk are the whole file the Bot API said it was sending."""
    try:
        have = os.path.getsize(path)
    except OSError:
        return False
    return have > 0 and (not want or have >= int(want))


def xl_zip_whole(path):
    """Whether an xlsx is a complete archive. A cut-short upload opens and then dies."""
    import zipfile

    try:
        with zipfile.ZipFile(path) as z:
            if not z.namelist():
                return False
            return z.testzip() is None
    except Exception:  # noqa: BLE001
        return False


def xl_partial_line(have=0, want=0):
    """One line for a file that did not arrive whole: name it, and ask for a resend."""
    if have and want and have < want:
        return ("الملف مش وصل كامل: وصلني %s كيلو من %s كيلو. ابعته تاني وأنا هستقبله."
                % (_ar(max(1, have // 1024)), _ar(max(1, want // 1024))))
    return "الملف مش وصل كامل. ابعته تاني وأنا هستقبله."


async def on_xlsx(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    doc = msg.document
    size = getattr(doc, "file_size", 0) or 0
    if size > MAX_IN:
        await msg.reply_text("الملف أكبر من 20 ميجا، وتيليجرام مش بيسمحلي أسحبه.")
        return
    name = getattr(doc, "file_name", "book.xlsx")
    ext = os.path.splitext(name)[1].lower() or ".xlsx"
    status = await msg.reply_text("بستلم ملف الإكسل... 📊")
    d = _xl_dir(update.effective_user.id)
    path = os.path.join(d, "in_%d%s" % (int(time.time() * 1000), ext))
    try:
        f = await doc.get_file()
        await save_api_file(f, path)
    except Exception as e:  # noqa: BLE001
        log.warning("xlsx download failed: %s", e)
        await edit_status(status, "مش قادر أسحب الملف. جرّب تبعته تاني.")
        return
    have = os.path.getsize(path) if os.path.exists(path) else 0
    if not await asyncio.to_thread(xl_file_whole, path, size) or \
            not await asyncio.to_thread(xl_zip_whole, path):
        # the local server can hand back a short file; opening it would raise a zip
        # error and he would hear "not understood" for something that never arrived
        log.warning("xlsx arrived partial: %s bytes of %s", have, size)
        await edit_status(status, xl_partial_line(have, size))
        return
    try:
        sheets = await asyncio.to_thread(xl_sheets, path)
        preview = await asyncio.to_thread(xl_preview, path)
    except Exception as e:  # noqa: BLE001
        log.warning("xlsx open failed: %s", e)
        await edit_status(status, "الملف ده مش مقروء كإكسل. لو قديم جداً جرّب تحفظه xlsx من إكسل.")
        return
    base = os.path.splitext(os.path.basename(name))[0].replace("_", " ").strip() or "شيت"
    wb = None
    try:
        wb = await asyncio.to_thread(wb_save, update.effective_user.id, path, base)
    except Exception as e:  # noqa: BLE001
        log.warning("workbook save failed: %s", e)
    if wb:
        ctx.user_data["xlsx"] = wb["path"]
        ctx.user_data["wb"] = wb["slug"]
        path = wb["path"]
    else:
        ctx.user_data["xlsx"] = path
        ctx.user_data["wb"] = None
    waiting_inventory = ctx.user_data.get("await") == "mzset"
    ctx.user_data["await"] = None
    if waiting_inventory and wb:
        summary = await asyncio.to_thread(mz_summary_text, update.effective_user.id)
        await edit_status(status, "حفظت الشيت باسم «%s» وبقى هو المفتوح ✅\n\n%s"
                          % (wb["name"], summary or ""))
        await msg.reply_text("من هنا ورايح: «المخزن» يعرضلك الحالة، و«الناقص» يقولك تشتري إيه. "
                             "وعندك «الشيتاتي» لأي شيت تاني.", reply_markup=kb_sheets())
        return
    info = "، ".join("%s (%d×%d)" % (t, r, c) for t, r, c in sheets[:4])
    if wb:
        total = len(await asyncio.to_thread(wb_all, update.effective_user.id))
        head = "وصل ✅ %s\nحفظته باسم «%s» وبقى هو المفتوح (عندك %s شيت — «الشيتاتي» تشوفهم)." % (
            info, wb["name"], _ar(total))
    else:
        head = "وصل ✅ %s" % info
    await edit_status(status, "%s\n%s" % (head, preview[:1200]))
    await msg.reply_text(
        "اكتب اللي عايز تعدله بالعربي، زي:\n"
        "• ضيف عمود الإجمالي = الكمية * السعر\n"
        "• رتب حسب الإجمالي تنازلي\n"
        "• امسح الصفوف الفاضية\n"
        "• اجمع عمود الإجمالي\n"
        "أو استخدم الأزرار:",
        reply_markup=kb_xlsx())


async def xl_execute(update, ctx, ops, asked="", status=None):
    """One pass on one workbook: apply every op, hand back one file and one summary.

    No parser and no model below this line, so a button press runs exactly the op
    its own callback names, and one bad op cannot take the others down with it.
    """
    msg = update.callback_query.message if update.callback_query else update.effective_message
    path = _xl_path(ctx)
    if not path or not os.path.exists(path):
        await msg.reply_text("ابعتلي ملف الإكسل الأول.")
        return
    if status is None:
        if len(ops) > 1:
            status = await msg.reply_text("بنفّذ %d عمليات مرة واحدة... 📊" % len(ops))
        else:
            status = await msg.reply_text("بطبّق التعديل... 📊")
    d = _xl_dir(update.effective_user.id)
    out = os.path.join(d, "edited_%d.xlsx" % int(time.time()))
    try:
        out, results = await asyncio.to_thread(xl_run_ops, path, ops, out)
    except Exception as e:  # noqa: BLE001
        log.exception("xl apply failed")
        await edit_status(status, "حصلت مشكلة وأنا بعدّل الملف. جرّب تعديل أبسط.")
        return
    slug = ctx.user_data.get("wb")
    if slug:
        try:
            kept = await asyncio.to_thread(wb_touch, update.effective_user.id, slug, out)
            if kept:
                out = kept
        except Exception as e:  # noqa: BLE001
            log.warning("workbook write-back failed: %s", e)
    ctx.user_data["xlsx"] = out
    text = xl_summary(results)
    left = skipped_ops(ops, asked)
    if left:
        text += "\n\nسيبت من غير ما أعملها: " + "، ".join(left) + " (مطلبتهمش)"
    await edit_status(status, text[:1500])
    with open(out, "rb") as fh:
        await msg.reply_document(document=fh, filename="edited.xlsx",
                                 caption="الملف بعد التعديل. لو عايز تعديل تاني ابعته بالعربي.")
    if any(str(o.get("op", "")).lower() == "macro" for o in ops):
        bas = await asyncio.to_thread(xl_macro_file, update.effective_user.id)
        with open(bas, "rb") as fh:
            await msg.reply_document(
                document=fh, filename="NagyTools.bas",
                caption="ماكرو VBA: في إكسل اضغط Alt+F11 ثم File > Import File واختار الملف ده.")


async def do_xl_edit(update, ctx, text):
    """His sentence -> every op it carries -> one pass, one file, one summary."""
    msg = update.callback_query.message if update.callback_query else update.effective_message
    path = _xl_path(ctx)
    if not path or not os.path.exists(path):
        await msg.reply_text("ابعتلي ملف الإكسل الأول.")
        return
    if not await asyncio.to_thread(xl_zip_whole, path):
        log.warning("xl edit on a workbook that is not whole: %s", path)
        await msg.reply_text(xl_partial_line())
        return
    status = await msg.reply_text("بطبّق التعديل... 📊")
    try:
        headers, sample = await asyncio.to_thread(_xl_headers_sample, path)
    except Exception:  # noqa: BLE001
        headers, sample = [], []
    try:
        sheets = await asyncio.to_thread(sheet_names, path)
    except Exception as e:  # noqa: BLE001
        log.warning("sheet names failed: %s", e)
        sheets = []
    try:
        ops = await asyncio.to_thread(_xl_ops_for, text, headers, sheets, sample)
    except Exception as e:  # noqa: BLE001
        log.warning("xl ops failed: %s", e)
        ops = []
    if not ops:
        await edit_status(status, XL_NO_OP)
        await msg.reply_text("دوس على اللي عايزه وأنا أنفذه على طول:",
                             reply_markup=kb_xlsx())
        return
    await xl_execute(update, ctx, ops, asked=text, status=status)


XL_NO_OP = ("مش لاقي في الكلام ده عملية أعملها على الشيت. اختار من الأزرار اللي تحت، "
            "أو اكتب مثلاً: «ضيف عمود الإجمالي = الكمية * السعر».")


def _xl_ops_for(text, headers, sheets, sample):
    """One sentence -> every op it carries. The model fills in only what the parser misses.

    The Arabic parser is exact but narrow; the model is wide but can wander. So the
    parser runs first, and the model is asked only when part of the sentence went
    unread, and only its longer answer is taken.
    """
    ops = []
    try:
        ops = xl_parse_ar(text, headers, sheets)
    except Exception as e:  # noqa: BLE001
        log.warning("xl parse failed: %s", e)
    named = mentioned_ops(ops, text)
    parts = split_instruction(text)
    # ask the model when the parser found nothing, when part of the sentence went
    # unread, or when what it found is not named anywhere in what he said
    if ops and len(named) == len(ops) and len(ops) >= len(parts):
        return ops
    got = []
    for strict in (False, True):
        try:
            got = xl_model_ops(text, headers, sample, strict=strict)
        except Exception as e:  # noqa: BLE001
            log.warning("xl model ops failed (strict=%s): %s", strict, e)
            continue
        if got:
            break
    if not got:
        return ops  # the brain is down: what the parser read still runs
    kinds = {str(o.get("op") or "").lower() for o in ops}
    gkinds = {str(o.get("op") or "").lower() for o in got}
    if not named or len(got) > len(ops) or kinds <= gkinds:
        return got
    return ops


def _xl_headers_sample(path):
    import openpyxl

    wb = openpyxl.load_workbook(path)
    ws = wb.worksheets[0]
    heads = _headers(ws)
    rows = []
    for r in ws.iter_rows(min_row=2, max_row=min(4, ws.max_row), values_only=True):
        rows.append([str(v)[:20] if v is not None else "" for v in r])
    return heads, rows


# One button, one op. The sheet buttons name the op they run instead of handing a
# sentence to the parser, so a press can never be read back as a different operation.
XL_ACTS = {"fmt": ("format",), "dash": ("dashboard",), "chart": ("chart",),
           "sum": ("summary",), "clean": ("drop_empty",), "merge": ("merge_sheets",),
           "macro": ("macro",)}


def _xl_picks(ctx):
    return [k for k in ctx.user_data.get("xl_pick") or ()]


def xl_run_ops(path, ops, out_path):
    """Run every op in one pass on one workbook, and say which ran and which did not."""
    results = []
    out_path, notes = xl_apply(path, ops, out_path, results=results)
    return out_path, results


def xl_summary(results):
    """One block: what ran, what failed, and nothing per step."""
    done = [r for r in results if r.get("ok")]
    bad = [r for r in results if not r.get("ok")]
    lines = ["%d. %s %s" % (i, "✓" if r.get("ok") else "✗", r.get("note") or r.get("op"))
             for i, r in enumerate(results, start=1)]
    head = "تم ✅ (%d من %d)" % (len(done), len(results)) if results else "مفيش حاجة اتعملت"
    tail = ""
    if bad:
        tail = "\n\nاللي مظبطش: " + "، ".join(
            OP_AR.get(r.get("op") or "", r.get("op") or "") for r in bad)
    return head + "\n" + "\n".join(lines) + tail


async def do_xl_pick(update, ctx, kind):
    """Tick or untick one operation on the same screen; nothing runs until تم."""
    msg = update.callback_query.message if update.callback_query else update.effective_message
    picks = _xl_picks(ctx)
    if kind:
        if kind in picks:
            picks.remove(kind)
        else:
            picks.append(kind)
        ctx.user_data["xl_pick"] = picks
    chosen = "، ".join(label for k, label in XL_PICKS if k in picks) or "لسه مفيش"
    text = ("🧰 اختار العمليات اللي عايزها، ولما تخلص دوس «تم» — كلهم هيتعملوا مرة واحدة "
            "على نفس الملف وهيرجعلك ملف واحد.\n\nاللي مختاره: " + chosen)
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(text, reply_markup=kb_xl_pick(picks))
            return
        except Exception as e:  # noqa: BLE001
            log.warning("pick screen edit failed: %s", e)
    await msg.reply_text(text, reply_markup=kb_xl_pick(picks))


async def do_xl_go(update, ctx):
    """تم: run every ticked op in one pass, one file back, one summary."""
    msg = update.callback_query.message if update.callback_query else update.effective_message
    path = _xl_path(ctx)
    if not path or not os.path.exists(path):
        await msg.reply_text("ابعتلي ملف الإكسل الأول.")
        return
    picks = _xl_picks(ctx)
    if not picks:
        await msg.reply_text("اختار عملية واحدة على الأقل الأول، وبعدين دوس «تم».")
        return
    order = [k for k, _label in XL_PICKS if k in picks]
    ops = [{"op": k} for k in order]
    if "chart" in order:
        for op in ops:
            if op["op"] == "chart":
                op["type"] = "bar"
    status = await msg.reply_text("بنفّذ %d عمليات مرة واحدة... 📊" % len(ops))
    d = _xl_dir(update.effective_user.id)
    out = os.path.join(d, "edited_%d.xlsx" % int(time.time()))
    try:
        out, results = await asyncio.to_thread(xl_run_ops, path, ops, out)
    except Exception as e:  # noqa: BLE001
        log.exception("xl multi run failed: %s", e)
        await edit_status(status, "حصلت مشكلة وأنا بعدّل الملف. جرّب تختار عمليات أقل.")
        return
    slug = ctx.user_data.get("wb")
    if slug:
        try:
            kept = await asyncio.to_thread(wb_touch, update.effective_user.id, slug, out)
            if kept:
                out = kept
        except Exception as e:  # noqa: BLE001
            log.warning("workbook write-back failed: %s", e)
    ctx.user_data["xlsx"] = out
    ctx.user_data["xl_pick"] = []
    await edit_status(status, xl_summary(results)[:1500])
    with open(out, "rb") as fh:
        await msg.reply_document(document=fh, filename="edited.xlsx",
                                 caption="الملف بعد %d عمليات. لو عايز غيرهم دوس «اختار عمليات»."
                                         % len(results))


async def do_xl_tool(update, ctx, act):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    path = _xl_path(ctx)
    if not path or not os.path.exists(path):
        await msg.reply_text("ابعتلي ملف الإكسل الأول.")
        return
    if act == "ask":
        ctx.user_data["await"] = "xl"
        await msg.reply_text("اكتب التعديل اللي عايزه بالعربي، وأنا أطبقه وأرجّعلك الملف.")
        return
    if act == "pick":
        await do_xl_pick(update, ctx, "")
        return
    if act == "view":
        try:
            preview = await asyncio.to_thread(xl_preview, path)
        except Exception:  # noqa: BLE001
            await msg.reply_text("مش قادر أقرا الملف.")
            return
        await msg.reply_text(preview[:3500])
        return
    if act == "csv":
        d = _xl_dir(update.effective_user.id)
        out = os.path.join(d, "book_%d.csv" % int(time.time()))
        try:
            await asyncio.to_thread(xl_to_csv, path, out)
        except Exception:  # noqa: BLE001
            await msg.reply_text("مش قادر أحوله CSV.")
            return
        with open(out, "rb") as fh:
            await msg.reply_document(document=fh, filename="book.csv",
                                     caption="الـ CSV بيفتح في إكسل عادي.")
        return
    if act == "pdf":
        d = _xl_dir(update.effective_user.id)
        out = os.path.join(d, "book_%d.pdf" % int(time.time()))
        status = await msg.reply_text("بحوّل الشيت لمستند... 📄")
        try:
            await asyncio.to_thread(xl_to_pdf, path, out)
        except Exception as e:  # noqa: BLE001
            log.warning("xlsx->pdf failed: %s", e)
            await edit_status(status, "مش قادر أطلع المستند من الشيت ده.")
            return
        await edit_status(status, "المستند جاهز ✅")
        with open(out, "rb") as fh:
            await msg.reply_document(document=fh, filename="sheet.pdf",
                                     caption="ده الشيت كملف مستند.")
        return
    if act in XL_ACTS:
        ops = [{"op": k} for k in XL_ACTS[act]]
        if act == "chart":
            ops[0]["type"] = "bar"
        log.info("xl button %s -> %s", act, [o["op"] for o in ops])
        await xl_execute(update, ctx, ops)
        return
    await msg.reply_text("الزرار ده مش متاح.")


# --------------------------------------------------------------------------
# excel extras: charts, dashboard, formatting, conditional, SUMIF, macro file
# --------------------------------------------------------------------------


MACRO_BAS = """Attribute VB_Name = "NagyTools"
' ضعه في Excel: Alt+F11 ثم File > Import File
Option Explicit

Sub NagyFormat()
    Dim ws As Worksheet
    Set ws = ActiveSheet
    With ws.Rows(1)
        .Font.Bold = True
        .Font.Color = RGB(255, 255, 255)
        .Interior.Color = RGB(31, 78, 121)
        .HorizontalAlignment = xlCenter
    End With
    ws.Cells.EntireColumn.AutoFit
    ws.Range("A2").Select
    ActiveWindow.FreezePanes = True
End Sub

Sub NagySumRow()
    Dim ws As Worksheet, lastRow As Long, c As Long
    Set ws = ActiveSheet
    lastRow = ws.Cells(ws.Rows.Count, 1).End(xlUp).Row
    For c = 2 To ws.UsedRange.Columns.Count
        If IsNumeric(ws.Cells(lastRow, c).Value) Then
            ws.Cells(lastRow + 1, c).Formula = "=SUM(" & ws.Cells(2, c).Address & ":" & _
                ws.Cells(lastRow, c).Address & ")"
        End If
    Next c
    ws.Cells(lastRow + 1, 1).Value = "الإجمالي"
    ws.Cells(lastRow + 1, 1).Font.Bold = True
End Sub

Sub NagyChart()
    Dim ws As Worksheet, ch As ChartObject
    Set ws = ActiveSheet
    Set ch = ws.ChartObjects.Add(Left:=400, Top:=20, Width:=420, Height:=260)
    ch.Chart.SetSourceData Source:=ws.UsedRange
    ch.Chart.ChartType = xlColumnClustered
End Sub
"""


def xl_macro_file(uid):
    d = _xl_dir(uid)
    path = os.path.join(d, "NagyTools.bas")
    with open(path, "w", encoding="utf-8-sig") as fh:
        fh.write(MACRO_BAS)
    return path


# --------------------------------------------------------------------------
# reverse prompt: photo in, English image prompt + one Arabic line out
# --------------------------------------------------------------------------
HF_CAPTION = ("gokaygokay-florence-2-sd3-captioner.hf.space", "gradio4")
HF_CAPTION2 = ("prithivmlmods-florence-2-image-caption.hf.space", "gradio5")
REV_SYSTEM = (
    "You turn a plain description of a photo into a single English image-generation prompt "
    "that would recreate it. Cover subject, style, lighting, camera or lens, composition, "
    "colours and quality tags, in one dense paragraph, no lists. "
    "Also write one short Egyptian Arabic sentence saying what the photo shows. "
    "Reply with JSON only, no markdown: {\"prompt\": \"...\", \"ar\": \"...\"}."
)


def _hf_upload(host, prefix, path):
    boundary = "----instinct" + uuid.uuid4().hex
    name = os.path.basename(path) or "image.jpg"
    head = ("--%s\r\nContent-Disposition: form-data; name=\"files\"; filename=\"%s\"\r\n"
            "Content-Type: image/jpeg\r\n\r\n" % (boundary, name)).encode()
    tail = ("\r\n--%s--\r\n" % boundary).encode()
    body = head + open(path, "rb").read() + tail
    req = urllib.request.Request(
        "https://%s%s/upload" % (host, prefix), data=body,
        headers={"Content-Type": "multipart/form-data; boundary=%s" % boundary,
                 "User-Agent": UA})
    with http_fetch(req, timeout=90) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    if isinstance(data, list) and data:
        return data[0]
    raise RuntimeError("upload failed")


def _hf_call(host, prefix, api, payload, timeout=120):
    req = urllib.request.Request(
        "https://%s%s/call/%s" % (host, prefix, api),
        data=json.dumps({"data": payload}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": UA})
    with http_fetch(req, timeout=60) as resp:
        event_id = json.loads(resp.read().decode()).get("event_id")
    if not event_id:
        raise RuntimeError("no event id")
    with http_fetch("https://%s%s/call/%s/%s" % (host, prefix, api, event_id),
                                timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
    if "event: error" in raw:
        raise RuntimeError("space error")
    for line in raw.splitlines():
        if line.startswith("data: ") and line[6:].strip() not in ("null", ""):
            data = json.loads(line[6:].strip())
            if isinstance(data, list) and data:
                return data[0]
    raise RuntimeError("no output")


def vision_caption(path):
    """Florence-2 SD3 captioner first (about 8 s), the slower space second."""
    try:
        host, style = HF_CAPTION
        remote = _hf_upload(host, "", path)
        out = _hf_call(host, "", "run_example",
                       [{"path": remote, "meta": {"_type": "gradio.FileData"}}], timeout=110)
        if isinstance(out, str) and len(out.strip()) > 15:
            return out.strip(), "florence-sd3"
    except Exception as e:  # noqa: BLE001
        log.warning("caption space 1 failed: %s", e)
    host, _style = HF_CAPTION2
    remote = _hf_upload(host, "/gradio_api", path)
    out = _hf_call(host, "/gradio_api", "describe_image",
                   [{"path": remote, "meta": {"_type": "gradio.FileData"}}, "Florence-2-large"],
                   timeout=150)
    if not isinstance(out, str) or len(out.strip()) < 15:
        raise RuntimeError("caption failed")
    return out.strip(), "florence-2-large"


def prompt_from_caption(caption):
    """Caption -> rich prompt + Arabic line. Falls back to a plain prompt at the rate limit."""
    body = json.dumps({"model": XL_MODEL, "seed": 11, "private": True, "messages": [
        {"role": "system", "content": REV_SYSTEM},
        {"role": "user", "content": caption[:1200]}]}).encode()
    req = urllib.request.Request(XL_TEXT_URL, data=body,
                                 headers={"Content-Type": "application/json", "User-Agent": UA})
    try:
        with http_fetch(req, timeout=70) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        content = data["choices"][0]["message"]["content"].strip()
        if content.startswith("```"):
            content = re.sub(r"^```[a-zA-Z]*", "", content).rstrip("`").strip()
        start, end = content.find("{"), content.rfind("}")
        parsed = json.loads(content[start:end + 1])
        prompt = str(parsed.get("prompt") or "").strip()
        arabic = str(parsed.get("ar") or "").strip()
        if len(prompt) > 20:
            if not arabic:
                arabic = translate_text(caption[:400], "ar")[0]
            return prompt, arabic, "model"
    except Exception as e:  # noqa: BLE001
        log.warning("reverse prompt model failed: %s", e)
    prompt = caption.strip().rstrip(".")
    prompt += (", sharp focus, natural lighting, 50mm lens, shallow depth of field, "
               "highly detailed, professional photography, 8k")
    try:
        arabic = translate_text(caption[:300], "ar")[0]
    except Exception:  # noqa: BLE001
        arabic = "دي الصورة اللي بعتها."
    return prompt, arabic, "fallback"


def reverse_prompt(path):
    caption, src = vision_caption(path)
    prompt, arabic, how = prompt_from_caption(caption)
    return {"prompt": prompt, "ar": arabic, "caption": caption, "source": src, "how": how}


async def do_reverse_prompt(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    pile = _pile(ctx)
    if not pile:
        await msg.reply_text("ابعتلي الصورة الأول، وبعدين اضغط الزرار.")
        return
    path = pile[-1]
    ctx.user_data["rev_path"] = path
    status = await msg.reply_text("ببص على الصورة وأكتبلك البرومبت... 🧠 (٨-٢٠ ثانية)")
    try:
        data = await asyncio.to_thread(reverse_prompt, path)
    except Exception as e:  # noqa: BLE001
        log.warning("reverse prompt failed: %s", e)
        await edit_status(status, "الخدمة المجانية مش راضية تشتغل دلوقتي. جرّب تاني بعد شوية.")
        return
    ctx.user_data["rev"] = data
    await edit_status(status, "جاهز ✅")
    body = ("🧠 *البرومبت الإنجليزي*\n"
            "<code>%s</code>\n\n"
            "📝 *الصورة فيها إيه*\n%s\n\n"
            "دوس على البرومبت عشان تنسخه، أو الصقه في شات جي بي تي أو جيمناي واكتب: "
            "«اعمل صورة بالبرومبت ده»." % (_esc(data["prompt"])[:2500], _esc(data["ar"])[:400]))
    try:
        await msg.reply_text(body, parse_mode="HTML", reply_markup=kb_rev())
    except Exception:  # noqa: BLE001
        await msg.reply_text(data["prompt"] + "\n\n" + data["ar"], reply_markup=kb_rev())


# --------------------------------------------------------------------------
# photo slideshow: 9:16 MP4 with Ken Burns, crossfades, caption and audio
# --------------------------------------------------------------------------
VID_W, VID_H, VID_FPS = 1080, 1920, 25
VID_SECS = 2.8
VID_FADE = 0.5
VID_MAX_PHOTOS = 5
# keep the 1080x1920 encode inside a 1 GB host: x264 lookahead buffers cost
# ~250 MB at this frame size and buy nothing for a photo slideshow
X264_LEAN = "rc-lookahead=0:sync-lookahead=0"


def _kb_filter(secs, style, frames):
    up_w, up_h = VID_W * 2, VID_H * 2
    if style == 0:
        z = "min(zoom+0.0012,1.18)"
        x = "iw/2-(iw/zoom/2)"
        y = "ih/2-(ih/zoom/2)"
    elif style == 1:
        z = "1.18"
        x = "(iw-iw/zoom)*on/%d" % frames
        y = "ih/2-(ih/zoom/2)"
    else:
        z = "if(lte(zoom,1.002),1.18,max(1.002,zoom-0.0012))"
        x = "iw/2-(iw/zoom/2)"
        y = "ih/2-(ih/zoom/2)"
    return ("scale=%d:%d:force_original_aspect_ratio=increase,crop=%d:%d,"
            "zoompan=z='%s':x='%s':y='%s':d=%d:s=%dx%d:fps=%d,setsar=1,format=yuv420p"
            % (up_w, up_h, up_w, up_h, z, x, y, frames, VID_W, VID_H, VID_FPS))


async def make_clip(src, out, secs=VID_SECS, style=0):
    frames = max(4, int(secs * VID_FPS))
    vf = _kb_filter(secs, style, frames)
    await _run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", src,
                "-vf", vf, "-frames:v", str(frames), "-c:v", "libx264",
                "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                "-x264-params", X264_LEAN, out],
               timeout=240)
    return out


def caption_png(text, out):
    """Burn-in caption drawn by Pillow, so Arabic shaping is correct."""
    Image = _pil()
    from PIL import ImageDraw, ImageFont

    img = Image.new("RGBA", (VID_W, VID_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = ImageFont.truetype(_ensure_font(), 58)
    shown = _shape_ar(text.strip())
    words = shown.split()
    lines, cur = [], ""
    for w in words:
        probe = (cur + " " + w).strip()
        if draw.textlength(probe, font=font) <= VID_W - 140:
            cur = probe
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    lines = lines[:4]
    if not lines:
        return None
    line_h = 78
    block_h = line_h * len(lines) + 44
    top = VID_H - block_h - 170
    band = Image.new("RGBA", (VID_W, block_h), (0, 0, 0, 150))
    img.alpha_composite(band, (0, top))
    y = top + 22
    for line in lines:
        width = draw.textlength(line, font=font)
        draw.text(((VID_W - width) / 2, y), line, font=font, fill=(255, 255, 255, 255))
        y += line_h
    img.save(out, "PNG")
    return out


async def make_slideshow(clips, out, secs=VID_SECS, fade=VID_FADE,
                         caption_img=None, audio=None):
    n = len(clips)
    total = n * secs - (n - 1) * fade
    args = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y"]
    for c in clips:
        args += ["-i", c]
    cap_idx = None
    if caption_img:
        cap_idx = len(clips)
        args += ["-i", caption_img]
    aud_idx = None
    if audio:
        aud_idx = len(clips) + (1 if caption_img else 0)
        args += ["-i", audio]
    parts = []
    prev = "0:v"
    offset = secs - fade
    for i in range(1, n):
        label = "x%d" % i
        parts.append("[%s][%d:v]xfade=transition=fade:duration=%g:offset=%.3f[%s]"
                     % (prev, i, fade, offset, label))
        prev = label
        offset += secs - fade
    if caption_img:
        parts.append("[%s][%d:v]overlay=0:0:eof_action=repeat[vout]" % (prev, cap_idx))
        prev = "vout"
    if audio:
        parts.append("[%d:a]afade=t=out:st=%.2f:d=1[aout]" % (aud_idx, max(0.0, total - 1)))
    args += ["-filter_complex", ";".join(parts), "-map", "[%s]" % prev]
    if audio:
        args += ["-map", "[aout]", "-c:a", "aac", "-b:a", "128k"]
    args += ["-r", str(VID_FPS), "-pix_fmt", "yuv420p", "-movflags", "+faststart",
             "-x264-params", X264_LEAN, "-t", "%.2f" % total, out]
    await _run(args, timeout=300)
    return out, total


async def do_photo_video(update, ctx, caption=None):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    if not await asyncio.to_thread(st_on, update.effective_user.id, "photo_video"):
        await msg.reply_text("«الفيديو من الصور» مقفول في الإعدادات ⚙️ — افتح «الإعدادات» وشغّله.",
                             reply_markup=kb_main())
        return
    photos = (ctx.user_data.get("photos_raw") or [])[-VID_MAX_PHOTOS:]
    if len(photos) < 2:
        pile = _pile(ctx)
        if len(pile) >= 2:
            photos = pile[-VID_MAX_PHOTOS:]
    if len(photos) < 2:
        await msg.reply_text("ابعتلي صورتين على الأقل الأول، وبعدين اضغط الزرار.")
        return
    cap_text = caption if caption is not None else (ctx.user_data.get("vid_caption") or "")
    audio = None
    m = ctx.user_data.get("media") or {}
    if m.get("kind") == "audio" and m.get("path") and os.path.exists(m["path"]):
        audio = m["path"]
    status = await msg.reply_text("بجمّع الفيديو... 🎬 (دقيقة تقريبًا، سيب الموبايل مفتوح)")
    d = _scan_dir(update.effective_user.id)
    stamp = int(time.time())
    work = os.path.join(d, "vid_%d" % stamp)
    os.makedirs(work, exist_ok=True)
    out = os.path.join(d, "reel_%d.mp4" % stamp)
    try:
        async with JOB_LOCK:
            clips = []
            for i, p in enumerate(photos):
                clip = os.path.join(work, "c%d.mp4" % i)
                await make_clip(p, clip, VID_SECS, i % 3)
                clips.append(clip)
            cap_img = None
            if cap_text.strip():
                try:
                    cap_img = await asyncio.to_thread(
                        caption_png, cap_text, os.path.join(work, "cap.png"))
                except Exception as e:  # noqa: BLE001
                    log.warning("caption render failed: %s", e)
            out, total = await make_slideshow(clips, out, VID_SECS, VID_FADE, cap_img, audio)
    except Exception as e:  # noqa: BLE001
        log.exception("slideshow failed: %s", e)
        await edit_status(status, "مش قادر أعمل الفيديو من الصور دي. جرّب صور أقل أو أوضح.")
        return
    size = os.path.getsize(out)
    await edit_status(status, "الفيديو جاهز ✅ %d صورة — %.1f ثانية — %s"
                      % (len(photos), total, mb(size)))
    try:
        with open(out, "rb") as fh:
            await msg.reply_video(video=fh, caption="فيديو 9:16 من صورك 🎬",
                                  width=VID_W, height=VID_H, duration=int(total),
                                  supports_streaming=True)
    except Exception as e:  # noqa: BLE001
        log.warning("send video failed: %s", e)
        with open(out, "rb") as fh:
            await msg.reply_document(document=fh, filename="reel.mp4",
                                     caption="فيديو 9:16 من صورك 🎬")


async def _album_done(ctx, msg):
    try:
        await asyncio.sleep(1.8)
    except asyncio.CancelledError:
        return
    n = len(ctx.user_data.get("photos_raw") or [])
    try:
        await msg.reply_text("وصلوا %d صورة ✅\nتحب أعملهم فيديو 9:16 للشورتس؟" % n,
                             reply_markup=kb_vid())
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------
# AI helpers on the keyless text model (one request per action; 45 s IP limit)
# --------------------------------------------------------------------------
AI_WAIT = ("⏳ الموديل المجاني مسموحله رسالة واحدة كل 45 ثانية، وإحنا وصلنا للحد.\n"
           "استنى نص دقيقة واضغط «🔄 جرّب تاني».")
AI_ERR = "الخدمة المجانية مش راضية ترد دلوقتي. جرّب تاني بعد دقيقة."
AI_MAX_CHARS = 12000
AI_USER_NAME = "محمد ناجي"


def ai_ask(system, user, timeout=70):
    """One answer from the best free tier that still has quota.

    The chain lives in brain.py: Groq, then Gemini, then OpenRouter, then the
    keyless endpoint, so one spent quota is a step down, not a dead end.
    Raises RuntimeError('limit') only when every tier is spent.
    """
    return brain.chat(system, user, timeout=timeout)


def _ai_err(e):
    return AI_WAIT if str(e) == "limit" else AI_ERR


async def send_long(msg, text, kb=None):
    """Telegram caps a message at 4096; split on line breaks."""
    text = (text or "").strip()
    if not text:
        text = "(رد فاضي)"
    chunks, cur = [], ""
    for line in text.splitlines():
        if len(cur) + len(line) + 1 > 3500:
            chunks.append(cur)
            cur = line
        else:
            cur = (cur + "\n" + line) if cur else line
    if cur:
        chunks.append(cur)
    for i, chunk in enumerate(chunks):
        await msg.reply_text(chunk, reply_markup=kb if i == len(chunks) - 1 else None)


# ---- 1. shorts script -----------------------------------------------------
SCRIPT_SYS = (
    "أنت كاتب محتوى مصري شاطر لليوتيوب شورتس والتيك توك. بتكتب بالمصري العامي البسيط. "
    "لما يوصلك فكرة، اكتب الرد بالشكل ده بالظبط ومفيش أي كلام برّاه:\n"
    "🎯 الهوك (٣ ثواني): جملة واحدة توقف السكرول\n"
    "🎬 السكريبت (٤٠ ثانية): من ٦ لـ٨ جمل قصيرة، كل جملة قبلها التوقيت (0-3، 3-8 ...)\n"
    "📝 الوصف: سطرين للفيديو\n"
    "🏷️ هاشتاجات: ٨ هاشتاجات مناسبة")


async def do_script(update, ctx, idea):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    ctx.user_data["ai_last"] = ("script", idea)
    status = await msg.reply_text("بكتب السكريبت... ✍️")
    try:
        out = await asyncio.to_thread(ai_ask, SCRIPT_SYS, "الفكرة: " + idea)
    except RuntimeError as e:  # noqa: BLE001
        await edit_status(status, _ai_err(e))
        await msg.reply_text("مش مشكلة، الفكرة محفوظة. جرّب تاني:", reply_markup=kb_ai_again("script"))
        return
    await edit_status(status, "السكريبت جاهز ✅")
    await send_long(msg, out, kb_ai_again("script"))


# ---- 2. summarise a document ---------------------------------------------
SUMMARY_SYS = (
    "أنت بتلخص مستندات بالعربي المصري البسيط. لخّص بالشكل ده:\n"
    "📌 الفكرة في سطرين\n"
    "✅ أهم النقاط: من ٥ لـ٧ نقط\n"
    "🔢 أرقام وتواريخ ومبالغ مهمة (لو موجودة)\n"
    "⚠️ أي حاجة ناقصة أو مش واضحة في المستند\n"
    "مهم: متألفش أي معلومة مش في النص. لو النص قليل قول إن المستند قصير.")


def _fitz():
    try:
        import pymupdf as fitz
    except ImportError:  # older pymupdf
        import fitz
    return fitz


def pdf_text(path, limit=AI_MAX_CHARS):
    fitz = _fitz()

    doc = fitz.open(path)
    parts, total = [], 0
    for page in doc:
        t = page.get_text() or ""
        parts.append(t)
        total += len(t)
        if total >= limit:
            break
    doc.close()
    return "\n".join(parts).strip()[:limit]


def pdf_page_pngs(path, outdir, max_pages=4):
    fitz = _fitz()

    os.makedirs(outdir, exist_ok=True)
    doc = fitz.open(path)
    out = []
    for i in range(min(max_pages, doc.page_count)):
        pix = doc[i].get_pixmap(matrix=fitz.Matrix(2, 2))
        p = os.path.join(outdir, "spdf_%d_%d.png" % (int(time.time()), i))
        pix.save(p)
        out.append(p)
    doc.close()
    return out


async def do_summary(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    pile = ctx.user_data.get("scan") or []
    pdfs = ctx.user_data.get("pdfpile") or []
    if not pile and not pdfs:
        await msg.reply_text(
            "ابعتلي الأول المستند: PDF أو صور الورق (صورة صورة)، وبعدين اضغط «📝 لخّص مستند».")
        return
    status = await msg.reply_text("بجمع النص من المستند... 📄")
    text = ""
    if pdfs:
        path = pdfs[-1]
        try:
            text = await asyncio.to_thread(pdf_text, path)
        except Exception as e:  # noqa: BLE001
            log.warning("pdf text failed: %s", e)
            text = ""
        if len(text) < 200:
            try:
                pages = await asyncio.to_thread(pdf_page_pngs, path,
                                                _scan_dir(update.effective_user.id))
                tessdata = await asyncio.to_thread(_ensure_tessdata)
                got = []
                async with JOB_LOCK:
                    for i, p in enumerate(pages, 1):
                        await edit_status(status, "الـ PDF صور، بقراه بالـ OCR... صفحة %d من %d 🔤"
                                          % (i, len(pages)))
                        try:
                            got.append(await asyncio.to_thread(scan_ocr, p, tessdata))
                        except Exception:  # noqa: BLE001
                            got.append("")
                text = "\n".join(got).strip()
            except Exception as e:  # noqa: BLE001
                log.warning("pdf ocr failed: %s", e)
    elif pile:
        tessdata = await asyncio.to_thread(_ensure_tessdata)
        got = []
        async with JOB_LOCK:
            for i, page in enumerate(pile, 1):
                await edit_status(status, "بقرا الصور... صفحة %d من %d 🔤" % (i, len(pile)))
                try:
                    got.append(await asyncio.to_thread(scan_ocr, page, tessdata))
                except Exception:  # noqa: BLE001
                    got.append("")
        text = "\n".join(got).strip()
    if len(text) < 40:
        await edit_status(status, "مش قادر أطلّع كلام من المستند ده. جرّب PDF فيه نص، أو صور أوضح.")
        return
    text = text[:AI_MAX_CHARS]
    await edit_status(status, "بلخص... 🧠")
    try:
        out = await asyncio.to_thread(ai_ask, SUMMARY_SYS,
                                      "النص ده من مستند، لخصه:\n\n" + text)
    except RuntimeError as e:  # noqa: BLE001
        await edit_status(status, _ai_err(e))
        return
    await edit_status(status, "الملخص جاهز ✅")
    await send_long(msg, out)


# ---- 3. official Arabic letters ------------------------------------------
LETTER_SYS = (
    "أنت كاتب خطابات رسمية مصري. بتكتب خطاب رسمي بالفصحى المبسّطة بأسلوب مصري محترم. "
    "الشكل: التاريخ (سيبه [التاريخ] لو مش معروف)، السيد/ الجهة، التحية، الموضوع، "
    "متن من ٢ لـ٤ فقرات قصيرة، طلب واضح، الختام، الاسم والتوقيع. "
    "اسم صاحب الخطاب: " + AI_USER_NAME + ". "
    "قاعدة مهمة: متخترعش أي رقم أو تاريخ أو معلومة مش موجودة في طلبه — سيب مكانها [ ].")


async def do_letter(update, ctx, request_text):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    ctx.user_data["ai_last"] = ("letter", request_text)
    status = await msg.reply_text("بكتب الخطاب... 📄")
    try:
        out = await asyncio.to_thread(ai_ask, LETTER_SYS, "المطلوب: " + request_text)
    except RuntimeError as e:  # noqa: BLE001
        await edit_status(status, _ai_err(e))
        await msg.reply_text("الطلب محفوظ. جرّب تاني:", reply_markup=kb_ai_again("letter"))
        return
    await edit_status(status, "الخطاب جاهز ✅")
    await send_long(msg, out, kb_ai_again("letter"))


# ---- 4. ask the spreadsheet ----------------------------------------------
SHEET_SYS = (
    "أنت محلل بيانات. هيوصلك محتوى شيت إكسل في صفوف، وبعدين قسم «أرقام محسوبة» فيه "
    "المجاميع والمتوسطات وأي حاصل ضرب محسوب، وبعدين سؤال بالعربي. "
    "قاعدة صارمة: استخدم الأرقام المحسوبة زي ما هي حرفيًا. ممنوع تجمع أو تضرب في دماغك — "
    "الآلة هي اللي حسبت. لو الرقم اللي محتاجه مش موجود في «أرقام محسوبة»، قول إنه محتاج حساب "
    "مش متاح بدل ما تخمّن. "
    "جاوب بالعربي المصري في سطرين أو تلاتة، واكتب الرقم اللي استخدمته. "
    "لو الإجابة مش في البيانات قول «البيانات دي مفيهاش الإجابة» واشرح إيه الناقص.")


def sheet_names(path):
    """Every worksheet name, without loading the cells."""
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True)
    try:
        return list(wb.sheetnames)
    finally:
        try:
            wb.close()
        except Exception:  # noqa: BLE001
            pass


def sheet_dump(path, sheet=None, max_rows=250, max_cols=30, budget=5000):
    """Every sheet as text: the one he names in full, the rest as a header and a taste.

    It used to read the first two sheets only, which is why a 102 sheet workbook
    looked empty to the model. The budget keeps the prompt inside the free tier's
    tokens per minute instead of cutting it off mid sentence.
    """
    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=True)
    names = list(wb.sheetnames)
    lines = ["الشيتات (%d): %s" % (len(names), " | ".join(names[:200]))]
    used = len(lines[0])
    left = 0
    for name in names:
        ws = wb[name]
        full = bool(sheet) and name == sheet
        cap = max_rows if full else 8
        got, rows = 0, []
        for row in ws.iter_rows(max_row=cap, max_col=max_cols, values_only=True):
            cells = ["" if c is None else str(c)[:40] for c in row]
            while cells and cells[-1] == "":  # never pad a row with empty columns
                cells.pop()
            rows.append(" | ".join(cells))
            got += 1
        total = ws.max_row if isinstance(ws.max_row, int) else None
        head = "== الشيت: %s%s" % (
            name, (" (%d صف × %d عمود)" % (total, ws.max_column)
                   if total else ""))
        block = [head] + rows
        if not full and total and total > got:
            block.append("... وفي %d صف كمان في الشيت ده" % (total - got))
        size = sum(len(x) + 1 for x in block)
        if used + size > budget and len(lines) > 1:
            left += 1
            continue
        lines.extend(block)
        used += size
    if left:
        lines.append("وفي %d شيت كمان مش مذكورين هنا عشان الكلام يفضل مقروء." % left)
    return "\n".join(lines)


async def do_sheet_question(update, ctx, question):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    path = ctx.user_data.get("xlsx")
    if not path or not os.path.exists(path):
        await msg.reply_text("ابعتلي ملف الإكسل الأول (xlsx)، وبعدين اسألني عنه.")
        return
    ctx.user_data["ai_last"] = ("sheet", question)
    status = await msg.reply_text("بقرا الشيت وبحسب... 📊")
    want = ""
    try:
        names = await asyncio.to_thread(sheet_names, path)
        q = norm_ar(question)
        for n in names:
            if len(n) > 1 and norm_ar(n) in q:
                want = n
                break
    except Exception as e:  # noqa: BLE001
        log.warning("sheet names failed: %s", e)
    try:
        dump = await asyncio.to_thread(sheet_dump, path, want or None)
        stats = await asyncio.to_thread(sheet_stats, path, sheet=want or None)
    except Exception as e:  # noqa: BLE001
        log.warning("sheet dump failed: %s", e)
        await edit_status(status, "مش قادر أقرا الشيت ده. جرّب تحفظه xlsx تاني.")
        return
    if len(dump) > AI_MAX_CHARS // 2:
        dump = dump[:AI_MAX_CHARS // 2] + "\n... (باقي الصفوف مقصوصة)"
    try:
        out = await asyncio.to_thread(
            ai_ask, SHEET_SYS,
            "بيانات الشيت:\n" + dump + "\n\nأرقام محسوبة (استخدمها حرفيًا):\n" + stats
            + "\n\nالسؤال: " + question)
    except RuntimeError as e:  # noqa: BLE001
        await edit_status(status, _ai_err(e))
        await msg.reply_text("السؤال محفوظ. جرّب تاني:", reply_markup=kb_ai_again("sheet"))
        return
    await edit_status(status, "تمام ✅")
    await send_long(msg, out, kb_ai_again("sheet"))


# ---- 5. general Arabic chat ----------------------------------------------
CHAT_SYS = (
    "أنت مساعد مصري ودود، بترد بالمصري العامي البسيط والمختصر. "
    "لو السؤال تقني اشرح ببساطة وبمثال. لو مش متأكد قول مش متأكد، ومتألفش معلومات.")


async def do_chat(update, ctx, text):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    hist = ctx.user_data.setdefault("chat_hist", [])
    hist.append(("user", text))
    lines = []
    for role, val in hist[-8:]:
        lines.append(("أنا: " if role == "user" else "أنت: ") + val)
    status = await msg.reply_text("بفكر... 💬")
    try:
        out = await asyncio.to_thread(ai_ask, CHAT_SYS, "\n".join(lines))
    except RuntimeError as e:  # noqa: BLE001
        hist.pop()
        await edit_status(status, _ai_err(e))
        return
    hist.append(("assistant", out))
    del hist[:-10]
    await edit_status(status, out[:3500] if len(out) > 3500 else out)
    if len(out) > 3500:
        await send_long(msg, out[3500:])


# ---- 6. channel pack: one message ready to film ---------------------------
CHANNEL_SYS = (
    "أنت مدير محتوى لقناة عربية اسمها «ذكاء في جيبك» بتنشر نصايح أدوات الذكاء الاصطناعي "
    "على يوتيوب شورتس وتيك توك وريلز فيسبوك. المتابع مصري بيتفرج على الموبايل. "
    "صاحب القناة بيمشي الفيديو بموبايله وبيكلم قدام الكاميرا، ومش بيقدر يكتب كلام على الفيديو. "
    "لما يوصلك موضوع، رجّع رسالة واحدة بالشكل ده بالظبط، بالعربي المصري ما عدا برومت الصورة:\n"
    "🎬 العنوان: عنوان قصير\n"
    "🎯 الهوك (٣ ثواني): جملة واحدة توقف السكرول\n"
    "🗣️ السكريبت (٤٠ ثانية): من ٨ لـ١٠ جمل قصيرة بالمصري، كل جملة سطر لوحدها، من غير توقيتات\n"
    "🖼️ برومت الصورة (إنجليزي): سطر واحد لبرومت في Flow، عمودي 9:16، من غير أي نص على الصورة\n"
    "📝 الكابشن: سطرين\n"
    "🏷️ هاشتاجات: ١٠ هاشتاجات للشورتس والتيك توك والفيسبوك\n"
    "قواعد: أدوات مجانية بس، تصوير بالموبايل، عمودي، مفيش كلام على الشاشة. "
    "مفيش أي كلام برّه الشكل ده.")


async def do_channel(update, ctx, idea):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    ctx.user_data["ai_last"] = ("channel", idea)
    status = await msg.reply_text("بجهّز باكدج الحلقة... 📢")
    try:
        out = await asyncio.to_thread(ai_ask, CHANNEL_SYS, "الموضوع: " + idea)
    except RuntimeError as e:  # noqa: BLE001
        await edit_status(status, _ai_err(e))
        await msg.reply_text("الموضوع محفوظ. جرّب تاني:", reply_markup=kb_ai_again("channel"))
        return
    await edit_status(status, "جاهز ✅ ابعته لنفسك على واتساب")
    await send_long(msg, out, kb_ai_again("channel"))


# ---- 7. AI text-to-video through a Hugging Face ZeroGPU Space ------------
HF_TOKEN = os.environ.get("HF_TOKEN", "").strip()
HF_T2V_BASE = "https://lightricks-ltx-video-distilled.hf.space"
HF_T2V_FN = "text_to_video"
HF_NEG = "worst quality, inconsistent motion, blurry, jittery, distorted"

PROMPT_SYS = (
    "حوّل الفكرة دي لبرومت إنجليزي واحد قصير (٢٥ كلمة كتير) لفيديو AI. "
    "اكتب وصف للمشهد والحركة والإضاءة والكاميرا، عمودي. "
    "ممنوع أي كلام على الشاشة أو نصوص في الصورة. رجّع البرومت الإنجليزي بس، من غير أي شرح.")


def hf_ready():
    return bool(HF_TOKEN)


def hf_token_ok():
    """Cheap check so a wrong token says so instead of blaming the GPU quota."""
    import urllib.error
    import urllib.request

    req = urllib.request.Request("https://huggingface.co/api/whoami-v2",
                                 headers={"Authorization": "Bearer " + HF_TOKEN,
                                          "User-Agent": UA})
    try:
        with http_fetch(req, timeout=25) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        return bool(data.get("name") or data.get("id"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            return False
        return True
    except Exception:  # noqa: BLE001
        return True


def hf_video(prompt, out, seconds=2.0, height=704, width=512, timeout=420):
    """One ZeroGPU text-to-video call. Returns the local mp4 path."""
    import urllib.error
    import urllib.request

    data = [prompt, HF_NEG, "", "", float(height), float(width), "text-to-video",
            float(seconds), 9.0, 42, True, 1.0, True]
    headers = {"Content-Type": "application/json", "User-Agent": UA}
    if HF_TOKEN:
        headers["Authorization"] = "Bearer " + HF_TOKEN
    req = urllib.request.Request(HF_T2V_BASE + "/gradio_api/call/" + HF_T2V_FN,
                                 data=json.dumps({"data": data}).encode(), headers=headers)
    try:
        with http_fetch(req, timeout=60) as r:
            event_id = json.loads(r.read().decode())["event_id"]
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        log.warning("hf call http %s :: %s", e.code, body)
        if e.code in (401, 403):
            raise RuntimeError("token")
        if e.code == 429:
            raise RuntimeError("quota")
        raise RuntimeError("http %s" % e.code)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("net %s" % e)

    url = None
    try:
        with http_fetch(HF_T2V_BASE + "/gradio_api/call/%s/%s"
                                    % (HF_T2V_FN, event_id), timeout=timeout) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if line.startswith("event:") and "error" in line:
                    raise RuntimeError("quota")
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload in ("", "null"):
                    continue
                try:
                    parsed = json.loads(payload)
                except ValueError:
                    continue
                if isinstance(parsed, list) and parsed and isinstance(parsed[0], dict):
                    vid = parsed[0].get("video")
                    if isinstance(vid, dict) and vid.get("url"):
                        url = vid["url"]
                        break
    except RuntimeError:
        raise
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("stream %s" % e)
    if not url:
        raise RuntimeError("no video")
    try:
        with http_fetch(url, timeout=180) as r:
            blob = r.read()
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("download %s" % e)
    with open(out, "wb") as fh:
        fh.write(blob)
    return out


def frame_is_blank(path):
    """Cheap sanity check: a washed-out or empty clip is not worth sending."""
    Image = _pil()
    from PIL import ImageStat

    tmp = path + ".f.png"
    try:
        subprocess.run([FFMPEG, "-y", "-v", "error", "-ss", "1.0", "-i", path,
                        "-frames:v", "1", tmp], timeout=60, check=False)
        img = Image.open(tmp).convert("L")
        st = ImageStat.Stat(img)
        return st.stddev[0] < 6.0
    except Exception:  # noqa: BLE001
        return False
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


async def do_hf_video(update, ctx, idea):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    if not hf_ready():
        await msg.reply_text(
            "مسار فيديو الـAI محتاج مفتاح Hugging Face (HF_TOKEN) في إعدادات الهوست.\n"
            "لحد ما يتحط، استخدم «🎬 فيديو 9:16» من صورك — شغال من غير أي مفتاح.",
            reply_markup=kb_ai_menu())
        return
    ok = await asyncio.to_thread(hf_token_ok)
    if not ok:
        await msg.reply_text("مفتاح Hugging Face مرفوض. اتأكد إنه Read token صح ومتحطوط صح في الهوست.")
        return
    ctx.user_data["ai_last"] = ("aivid", idea)
    status = await msg.reply_text("بحوّل فكرتك لبرومت إنجليزي... ✍️")
    prompt = ""
    try:
        prompt = await asyncio.to_thread(ai_ask, PROMPT_SYS, idea)
        prompt = prompt.strip().strip('"').splitlines()[0][:400]
    except RuntimeError as e:  # noqa: BLE001
        log.warning("prompt translate failed: %s", e)
        prompt = ""
    if not prompt:
        prompt = ("vertical cinematic shot, natural light, slow camera push in, "
                  "no text, no watermark")
    await edit_status(status, "بولّد الفيديو... 🎬 (من ٢٠ ثانية لـ٣ دقايق حسب الزحمة)")
    d = _scan_dir(update.effective_user.id)
    out = os.path.join(d, "aivid_%d.mp4" % int(time.time()))
    try:
        async with JOB_LOCK:
            await asyncio.to_thread(hf_video, prompt, out)
    except RuntimeError as e:  # noqa: BLE001
        code = str(e)
        if code == "token":
            await edit_status(status, "مفتاح Hugging Face مرفوض. اتأكد إنه Read token صح.")
        elif code == "quota":
            await edit_status(status, "كوتة الـGPU المجانية خلصت دلوقتي. جرّب بعد شوية أو استخدم فيديو الصور.")
        elif code == "no video":
            await edit_status(status, "السيرفر رجّع من غير فيديو. جرّب برومت تاني.")
        else:
            await edit_status(status, "مش قادر أولّد الفيديو دلوقتي. جرّب تاني بعد شوية.")
        await msg.reply_text("البرومت اللي استخدمته:\n`%s`" % prompt[:300], parse_mode="Markdown")
        return
    if frame_is_blank(out):
        await edit_status(status, "الفيديو طلع فاضي (مفيش تفاصيل). جرّب وصف أوضح.")
        await msg.reply_text("البرومت اللي استخدمته:\n`%s`" % prompt[:300], parse_mode="Markdown")
        return
    size = os.path.getsize(out)
    await edit_status(status, "الفيديو جاهز ✅ %s" % mb(size))
    try:
        with open(out, "rb") as fh:
            await msg.reply_video(video=fh, caption="فيديو AI 🎬 (٩:١٦)",
                                  supports_streaming=True)
    except Exception as e:  # noqa: BLE001
        log.warning("hf video send failed: %s", e)
        with open(out, "rb") as fh:
            await msg.reply_document(document=fh, filename="ai.mp4", caption="فيديو AI 🎬")


async def do_ai_retry(update, ctx, kind):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    last = ctx.user_data.get("ai_last") or ("", "")
    if last[0] != kind or not last[1]:
        await msg.reply_text("مفيش حاجة أعيدها. اختار من الأدوات:", reply_markup=kb_ai_menu())
        return
    if kind == "script":
        await do_script(update, ctx, last[1])
    elif kind == "letter":
        await do_letter(update, ctx, last[1])
    elif kind == "sheet":
        await do_sheet_question(update, ctx, last[1])
    elif kind == "channel":
        await do_channel(update, ctx, last[1])
    elif kind == "aivid":
        await do_hf_video(update, ctx, last[1])
    else:
        await msg.reply_text("اختار من الأدوات:", reply_markup=kb_ai_menu())


# --------------------------------------------------------------------------
# group deals watcher: read offer messages from his groups, digest on demand
# --------------------------------------------------------------------------
DEAL_DIR = os.path.join(WORK, "groups")
deals.DEAL_DIR = DEAL_DIR
DEAL_MAX_PER_GROUP = 300
DEAL_KEEP_DAYS = 3
DEAL_MAX_GROUPS = 40
DEAL_MAX_TOTAL_MB = 5


def _deal_state_path():
    return os.path.join(_deal_dir(), "state.json")


def deal_state():
    try:
        with open(_deal_state_path(), encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return {}


def deal_save_state(st):
    try:
        tmp = _deal_state_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(st, fh, ensure_ascii=False)
        os.replace(tmp, _deal_state_path())
    except Exception as e:  # noqa: BLE001
        log.warning("deal state save failed: %s", e)


def _deal_file(chat_id):
    safe = re.sub(r"[^0-9\-]", "", str(chat_id)) or "x"
    return os.path.join(_deal_dir(), safe + ".jsonl")


def _deal_trim(path, keep_days=DEAL_KEEP_DAYS, keep_n=DEAL_MAX_PER_GROUP):
    """Drop old lines and cap the file, so the disk cannot fill up."""
    cutoff = time.time() - keep_days * 86400
    rows = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if float(row.get("t") or 0) >= cutoff:
                    rows.append(row)
    except FileNotFoundError:
        return 0
    rows = rows[-keep_n:]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, path)
    return len(rows)


def group_store(chat_id, title, text, sender=""):
    """Append one group message if it is an offer or a religious post."""
    text = (text or "").strip()
    if len(text) < 8 or len(text) > 2000:
        return False
    kind = classify_group_text(text)
    if kind is None:
        return False
    d = _deal_dir()
    path = _deal_file(chat_id)
    row = {"t": time.time(), "chat": str(chat_id), "title": (title or str(chat_id))[:80],
           "from": (sender or "")[:60], "kind": kind, "text": text}
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001
        log.warning("group store failed: %s", e)
        return False
    _deal_trim(path)
    # global guard: oldest files go first when the folder gets big
    try:
        files = [(os.path.getmtime(f), f) for f in glob.glob(os.path.join(d, "*.jsonl"))]
        total = sum(os.path.getsize(f) for _, f in files)
        if len(files) > DEAL_MAX_GROUPS or total > DEAL_MAX_TOTAL_MB * 1024 * 1024:
            files.sort()
            while files and (len(files) > DEAL_MAX_GROUPS
                             or total > DEAL_MAX_TOTAL_MB * 1024 * 1024):
                _, old = files.pop(0)
                total -= os.path.getsize(old)
                os.remove(old)
    except Exception as e:  # noqa: BLE001
        log.warning("deal prune failed: %s", e)
    return True


# --------------------------------------------------------------------------
# شغل المخزن: saved inventory sheet + sheet -> document
# --------------------------------------------------------------------------
MZ_DIR = os.path.join(WORK, "makhzan")
MZ_NAME_RX = re.compile(r"(اسم|صنف|منتج|item|product|name|بيان)", re.I)
MZ_QTY_RX = re.compile(r"(كمية|كميه|رصيد|qty|quantity|stock|عدد|متاح)", re.I)
MZ_MIN_RX = re.compile(r"(حد|اقل|أقل|min|minimum|reorder|مطلوب)", re.I)


def _mz_dir(uid):
    d = os.path.join(MZ_DIR, str(uid))
    os.makedirs(d, exist_ok=True)
    return d


WB_DIRNAME = "sheets"


def _wb_root(uid):
    d = os.path.join(_mz_dir(uid), WB_DIRNAME)
    os.makedirs(d, exist_ok=True)
    return d


def _wb_slug(name):
    import hashlib

    clean = re.sub(r"\s+", " ", (name or "").strip()).casefold()
    return "s-" + hashlib.md5(clean.encode("utf-8")).hexdigest()[:10]


def _wb_meta_path(d):
    return os.path.join(d, "meta.json")


def _wb_migrate(uid, root):
    """The old single-file inventory becomes a workbook called «المخزن»."""
    legacy = os.path.join(_mz_dir(uid), "inventory.xlsx")
    try:
        if os.path.exists(legacy) and not os.listdir(root):
            d = os.path.join(root, _wb_slug("المخزن"))
            os.makedirs(d, exist_ok=True)
            shutil.move(legacy, os.path.join(d, "book.xlsx"))
            with open(_wb_meta_path(d), "w", encoding="utf-8") as fh:
                json.dump({"name": "المخزن", "created": time.time(),
                           "touched": time.time()}, fh, ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        log.warning("workbook migration failed: %s", e)


def wb_all(uid):
    root = _wb_root(uid)
    _wb_migrate(uid, root)
    out = []
    try:
        names = os.listdir(root)
    except OSError:
        names = []
    for slug in names:
        d = os.path.join(root, slug)
        path = os.path.join(d, "book.xlsx")
        if not os.path.isdir(d) or not os.path.exists(path):
            continue
        try:
            with open(_wb_meta_path(d), encoding="utf-8") as fh:
                meta = json.load(fh) or {}
        except Exception:  # noqa: BLE001
            meta = {}
        out.append({"slug": slug, "name": meta.get("name") or slug, "path": path,
                    "touched": float(meta.get("touched") or os.path.getmtime(path)),
                    "created": float(meta.get("created") or os.path.getmtime(path))})
    out.sort(key=lambda w: -w["touched"])
    return out


def _wb_active_slug(uid):
    try:
        with open(os.path.join(_mz_dir(uid), "active.json"), encoding="utf-8") as fh:
            return (json.load(fh) or {}).get("slug")
    except Exception:  # noqa: BLE001
        return None


def _wb_set_active(uid, slug):
    try:
        with open(os.path.join(_mz_dir(uid), "active.json"), "w", encoding="utf-8") as fh:
            json.dump({"slug": slug}, fh, ensure_ascii=False)
    except Exception as e:  # noqa: BLE001
        log.warning("active save failed: %s", e)


def wb_active(uid):
    sheets = wb_all(uid)
    if not sheets:
        return None
    slug = _wb_active_slug(uid)
    for w in sheets:
        if w["slug"] == slug:
            return w
    _wb_set_active(uid, sheets[0]["slug"])
    return sheets[0]


def _wb_write_meta(d, name, created):
    with open(_wb_meta_path(d), "w", encoding="utf-8") as fh:
        json.dump({"name": name, "created": created, "touched": time.time()},
                  fh, ensure_ascii=False)


def wb_save(uid, src, name):
    """Copy an uploaded file into its own folder and make it the open sheet."""
    root = _wb_root(uid)
    name = re.sub(r"\s+", " ", (name or "").strip())[:60] or "شيت"
    slug = _wb_slug(name)
    d = os.path.join(root, slug)
    os.makedirs(d, exist_ok=True)
    dst = os.path.join(d, "book.xlsx")
    shutil.copyfile(src, dst)
    created = time.time()
    try:
        with open(_wb_meta_path(d), encoding="utf-8") as fh:
            created = float((json.load(fh) or {}).get("created") or created)
    except Exception:  # noqa: BLE001
        pass
    _wb_write_meta(d, name, created)
    _wb_set_active(uid, slug)
    return {"slug": slug, "name": name, "path": dst, "touched": time.time(),
            "created": created}


def wb_touch(uid, slug, src=None):
    """Keep an edited copy inside the workbook's own folder."""
    d = os.path.join(_wb_root(uid), slug)
    if not os.path.isdir(d):
        return None
    dst = os.path.join(d, "book.xlsx")
    if src and os.path.abspath(src) != os.path.abspath(dst):
        shutil.copyfile(src, dst)
    try:
        with open(_wb_meta_path(d), encoding="utf-8") as fh:
            meta = json.load(fh) or {}
    except Exception:  # noqa: BLE001
        meta = {"name": slug, "created": time.time()}
    _wb_write_meta(d, meta.get("name") or slug, float(meta.get("created") or time.time()))
    return dst


def wb_create(uid, name):
    from openpyxl import Workbook

    root = _wb_root(uid)
    name = re.sub(r"\s+", " ", (name or "").strip())[:60] or "شيت جديد"
    slug = _wb_slug(name)
    d = os.path.join(root, slug)
    os.makedirs(d, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["اسم الصنف", "الكمية", "الحد الأدنى"])
    path = os.path.join(d, "book.xlsx")
    wb.save(path)
    _wb_write_meta(d, name, time.time())
    _wb_set_active(uid, slug)
    return {"slug": slug, "name": name, "path": path, "touched": time.time(),
            "created": time.time()}


def wb_delete(uid, slug):
    d = os.path.join(_wb_root(uid), slug)
    if not os.path.isdir(d):
        return False
    shutil.rmtree(d, ignore_errors=True)
    if _wb_active_slug(uid) == slug:
        rest = wb_all(uid)
        if rest:
            _wb_set_active(uid, rest[0]["slug"])
    return True


def wb_find(uid, name):
    want = _name_key(name)
    if not want:
        return None
    sheets = wb_all(uid)
    for w in sheets:
        if _name_key(w["name"]) == want:
            return w
    cands = [w for w in sheets
             if want in _name_key(w["name"]) or _name_key(w["name"]) in want]
    return cands[0] if len(cands) == 1 else None


def wb_rows(path):
    try:
        from openpyxl import load_workbook

        wb = load_workbook(path, read_only=True, data_only=True)
        ws = wb[wb.sheetnames[0]]
        n = max(0, int(ws.max_row or 1) - 1)
        wb.close()
        return n
    except Exception:  # noqa: BLE001
        return 0


def wb_list_text(uid):
    sheets = wb_all(uid)
    if not sheets:
        return ("مفيش شيتات محفوظة.\nابعت ملف إكسل وأنا أحفظه باسمه، "
                "أو اكتب «شيت جديد مخزن المحل».")
    act = wb_active(uid)
    lines = ["📚 شيتاتك (%s):" % _ar(len(sheets)), ""]
    for n, w in enumerate(sheets, 1):
        star = "★" if act and w["slug"] == act["slug"] else " "
        when = time.strftime("%d/%m %H:%M", time.localtime(w["touched"]))
        lines.append("%s %s. %s — %s صف — آخر تعديل %s"
                     % (star, _ar(n), w["name"], _ar(wb_rows(w["path"])), when))
    lines.append("")
    lines.append("★ = الشيت المفتوح دلوقتي.")
    lines.append("تفتح واحد: «افتح شيت الاسم» · جديد: «شيت جديد الاسم» · تشيله: «امسح شيت الاسم».")
    lines.append(mz_storage_note())
    return "\n".join(lines)


async def do_wb_list(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    text = await asyncio.to_thread(wb_list_text, update.effective_user.id)
    act = await asyncio.to_thread(wb_active, update.effective_user.id)
    if act:
        ctx.user_data["xlsx"] = act["path"]
        ctx.user_data["wb"] = act["slug"]
    await msg.reply_text(text, reply_markup=kb_sheets())


async def do_wb_open(update, ctx, name):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    uid = update.effective_user.id
    w = await asyncio.to_thread(wb_find, uid, name)
    if not w:
        await msg.reply_text("مفيش شيت بالاسم ده. اكتب «الشيتاتي» تشوف الأسماء.",
                             reply_markup=kb_sheets())
        return
    await asyncio.to_thread(_wb_set_active, uid, w["slug"])
    ctx.user_data["xlsx"] = w["path"]
    ctx.user_data["wb"] = w["slug"]
    await msg.reply_text("بقى المفتوح: «%s» — %s صف.\nكل تعديل أو سؤال أو حساب نقص هيبقى على الشيت ده."
                         % (w["name"], _ar(await asyncio.to_thread(wb_rows, w["path"]))),
                         reply_markup=kb_sheets())


async def do_wb_new(update, ctx, name=None):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    if not name:
        ctx.user_data["await"] = "wbname"
        await msg.reply_text("اكتب اسم الشيت الجديد، زي: «شيت جديد مخزن المحل»")
        return
    uid = update.effective_user.id
    if await asyncio.to_thread(wb_find, uid, name):
        await msg.reply_text("فيه شيت بالاسم ده بالفعل. اختار اسم تاني.",
                             reply_markup=kb_sheets())
        return
    w = await asyncio.to_thread(wb_create, uid, name)
    ctx.user_data["xlsx"] = w["path"]
    ctx.user_data["wb"] = w["slug"]
    await msg.reply_text("عملت شيت جديد «%s» وبقى هو المفتوح.\n"
                         "جواه صف عناوين: اسم الصنف | الكمية | الحد الأدنى — املا الأصناف أو ابعت ملفك."
                         % w["name"], reply_markup=kb_sheets())


async def do_wb_del_ask(update, ctx, name=None):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    uid = update.effective_user.id
    w = await asyncio.to_thread(wb_find, uid, name) if name else await asyncio.to_thread(wb_active, uid)
    if not w:
        await msg.reply_text("مفيش شيت بالاسم ده. اكتب «الشيتاتي» تشوف الأسماء.",
                             reply_markup=kb_sheets())
        return
    await msg.reply_text("متأكد تمسح «%s»؟ اللي جواه هيروح." % w["name"],
                         reply_markup=kb_wb_del(w["slug"]))


async def do_wb_del(update, ctx, slug):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    uid = update.effective_user.id
    name = slug
    for w in await asyncio.to_thread(wb_all, uid):
        if w["slug"] == slug:
            name = w["name"]
    ok = await asyncio.to_thread(wb_delete, uid, slug)
    if ctx.user_data.get("wb") == slug:
        ctx.user_data["wb"] = None
        ctx.user_data["xlsx"] = None
    if not ok:
        await msg.reply_text("الشيت ده مش موجود أصلاً.", reply_markup=kb_sheets())
        return
    await msg.reply_text("مسحت «%s».\n\n%s" % (name, await asyncio.to_thread(wb_list_text, uid)),
                         reply_markup=kb_sheets())


# --------------------------------------------------------------------------
# settings: one small json per user, safe when the file is missing or broken
# --------------------------------------------------------------------------
APP_VERSION = "1.8"
# --------------------------------------------------------------------------
# storage: what survives a redeploy, and a backup he owns in his own chat
# --------------------------------------------------------------------------


def storage_line():
    s = storage_info()
    where = "قرص دائم (/data)" if s["durable"] else "مساحة مؤقتة (%s)" % s["path"]
    tail = "بيفضل بعد الريستارت والريدبلوي" if s["durable"] else "ممكن يتمسح مع أي ريستارت"
    return "💾 التخزين: %s — %s" % (where, tail)


# --------------------------------------------------------------------------
# resources: memory and the /data budget, so a free host never dies on him quietly
# --------------------------------------------------------------------------
RES_STATE = os.path.join(WORK, "res_state.json")
CGROUP_V2_MAX = "/sys/fs/cgroup/memory.max"
CGROUP_V1_MAX = "/sys/fs/cgroup/memory/memory.limit_in_bytes"
MEMINFO = "/proc/meminfo"
RAM_FALLBACK_MB = 512               # only when nothing at all can be read


def _read_head(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read(4096)
    except OSError:
        return ""


def _mem_ceiling_mb():
    """The real ceiling this process lives under, in MB, and where the number came from.

    A hosted container reports the plan's limit in cgroup; /proc/meminfo reports the
    machine, which on a shared host can be much bigger than the plan. Guessing a
    constant is what made the bot warn "260 of 256" on a plan that has 1 GB, and a
    guessed ceiling that is too low makes the guard refuse jobs that would fit.
    """
    for path in (CGROUP_V2_MAX, CGROUP_V1_MAX):
        raw = _read_head(path).strip().splitlines()[0:1]
        if not raw or raw[0] == "max":
            continue
        try:
            mb = int(raw[0]) / (1024.0 * 1024.0)
        except ValueError:
            continue
        if mb >= 1024 * 1024:      # cgroup v1 spells "no limit" as a huge number
            continue
        if mb >= 16:               # anything smaller is a broken or unrelated limit
            return int(mb), os.path.basename(path)
    for line in _read_head(MEMINFO).splitlines():
        if line.startswith("MemTotal:"):
            try:
                return int(int(line.split()[1]) / 1024.0), "MemTotal"
            except (IndexError, ValueError):
                break
    return RAM_FALLBACK_MB, "fallback"


_ceiling_mb, _ceiling_from = _mem_ceiling_mb()
_env_ram = os.environ.get("RAM_LIMIT_MB", "").strip()
RAM_LIMIT_MB = int(_env_ram) if _env_ram else _ceiling_mb
RAM_LIMIT_FROM = "RAM_LIMIT_MB" if _env_ram else _ceiling_from
print("memory ceiling: %d MB (%s)" % (RAM_LIMIT_MB, RAM_LIMIT_FROM), flush=True)
if _env_ram and int(_env_ram) * 2 < _ceiling_mb:
    print("WARNING: RAM_LIMIT_MB=%s is far below the %d MB ceiling this box reports; "
          "the memory guard will refuse jobs that would fit" % (_env_ram, _ceiling_mb),
          flush=True)
DISK_LIMIT_MB = int(os.environ.get("DISK_LIMIT_MB", "3000"))
RAM_WARN = 0.80                     # warn at 80% of the plan's memory
RAM_GUARD = float(os.environ.get("RAM_GUARD_PCT", "0.85"))  # refuse a job above this
DISK_WARN = 0.85                    # warn at 85% of the /data budget
RES_EVERY = int(os.environ.get("RES_CHECK_SECONDS", "300"))
_work_mb_cache = {"t": 0.0, "mb": 0.0}


def _rss_mb():
    """This process's memory right now, in MB."""
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except Exception:  # noqa: BLE001
        pass
    try:
        import resource

        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    except Exception:  # noqa: BLE001
        return 0.0


def _tree_mb(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total / (1024.0 * 1024.0)


def work_mb(max_age=120):
    """How much the bot's own folder holds. Cached: walking it on every screen is wasteful."""
    now = time.time()
    if now - _work_mb_cache["t"] < max_age:
        return _work_mb_cache["mb"]
    mb = _tree_mb(WORK)
    _work_mb_cache.update({"t": now, "mb": mb})
    return mb


def res_usage():
    """The numbers the stats screen and the warnings both read."""
    ram = _rss_mb()
    used = work_mb()
    info = storage_info()
    return {"ram_mb": ram, "ram_pct": ram / max(1.0, RAM_LIMIT_MB),
            "work_mb": used, "disk_pct": used / max(1.0, DISK_LIMIT_MB),
            "free_mb": info["free"] / (1024.0 * 1024.0),
            "ram_limit": RAM_LIMIT_MB, "disk_limit": DISK_LIMIT_MB}


def res_state_load():
    try:
        with open(RES_STATE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def res_state_save(state):
    try:
        tmp = RES_STATE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
        os.replace(tmp, RES_STATE)
    except Exception as e:  # noqa: BLE001
        log.warning("resource state save failed: %s", e)


def res_warnings(usage=None, state=None):
    """Which warnings are due now, and the state to save.

    One warning per crossing: the flag is set when it fires and only cleared after
    usage falls well below the line again, so a busy hour cannot turn into spam.
    """
    u = usage or res_usage()
    st = dict(state if state is not None else res_state_load())
    out = []
    if u["ram_pct"] >= RAM_WARN and not st.get("ram_warned"):
        st["ram_warned"] = True
        out.append(("ram",
                    "⚠️ ذاكرة السيرفر قربت تخلص: %s من %s.\n"
                    "لو فيه تنزيل شغال سيبه يخلص، وابعد عن الفيديوهات الطويلة شوية — "
                    "الباقة المجانية ٢٥٦ ميجا بس."
                    % (_ar(round(u["ram_mb"])), _ar(u["ram_limit"]))))
    elif u["ram_pct"] < RAM_WARN - 0.1:
        st["ram_warned"] = False
    if u["disk_pct"] >= DISK_WARN and not st.get("disk_warned"):
        st["disk_warned"] = True
        out.append(("disk",
                    "⚠️ مساحة البوت قربت تخلص: %s من %s.\n"
                    "افتح 🗂️ ملفاتي وامسح التنزيلات والأرشيف اللي مش محتاجه، "
                    "أو اعمل نسخة احتياطية من ⚙️ الإعدادات وبعدها امسح."
                    % (_human(u["work_mb"] * 1024 * 1024),
                       _human(u["disk_limit"] * 1024 * 1024))))
    elif u["disk_pct"] < DISK_WARN - 0.1:
        st["disk_warned"] = False
    return out, st


async def res_check(app, usage=None):
    """One look at memory and disk; message him only when a line is crossed."""
    out, state = res_warnings(usage)
    if not out:
        res_state_save(state)
        return []
    res_state_save(state)
    uid = _owner_uid()
    for key, text in out:
        ops_log("resource:%s" % key, False, 0, "warned")
        if not uid:
            continue
        try:
            await app.bot.send_message(chat_id=uid, text=text,
                                       reply_markup=kb_fm_home(uid))
        except Exception as e:  # noqa: BLE001
            log.warning("resource warning failed: %s", str(e)[:120])
    return [k for k, _t in out]


async def res_loop(app):
    await asyncio.sleep(45)
    while True:
        try:
            await asyncio.to_thread(sweep_old_jobs)
        except Exception as e:  # noqa: BLE001
            log.warning("old job sweep: %s", e)
        try:
            await res_check(app)
        except Exception as e:  # noqa: BLE001
            log.warning("resource check: %s", e)
        await asyncio.sleep(RES_EVERY)


BACKUP_EVERY = 24 * 3600
BACKUP_KEEP = 2                     # the newest two zips in WORK, older ones go
BACKUP_DIR = "backups"


def _backup_folder():
    """Where a backup is kept. In WORK, so a durable host keeps it across restarts."""
    path = os.path.join(WORK, BACKUP_DIR)
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        return ""
    return path


def _backup_prune(folder, keep=BACKUP_KEEP):
    """Keep the newest `keep` zips and delete the rest. Touches nothing else."""
    try:
        names = sorted(n for n in os.listdir(folder)
                       if n.startswith(BACKUP_PREFIX) and n.endswith(".zip"))
    except OSError:
        return 0
    gone = 0
    for name in (names[:-keep] if keep > 0 else names):
        try:
            os.remove(os.path.join(folder, name))
            gone += 1
        except OSError:
            pass
    return gone


async def backup_once(app):
    """One backup, kept on disk. He is told only when it fails.

    The daily document that used to land in his chat is gone: every restart sent
    another one, and he asked not to hear about a backup that worked.
    """
    owner = _owner_uid()
    path = ""
    try:
        folder = _backup_folder()
        if not folder:
            raise OSError("no folder for the backup")
        path = os.path.join(folder, "%s%s.zip" % (BACKUP_PREFIX, time.strftime("%Y%m%d-%H%M")))
        path, n = await asyncio.to_thread(backup_make, path)
        size = os.path.getsize(path) if os.path.exists(path) else 0
        if size <= 0:
            raise OSError("the backup came out empty")
        _backup_prune(folder)
        ops_log("backup", True, 0, "%d files, %s" % (n, mb(size)))
        log.info("daily backup kept: %d files, %s", n, mb(size))
        return path
    except Exception as e:  # noqa: BLE001
        log.warning("daily backup failed: %s", str(e)[:200])
        try:
            if path and os.path.exists(path) and os.path.getsize(path) == 0:
                os.remove(path)
        except OSError:
            pass
        if owner:
            try:
                await app.bot.send_message(
                    chat_id=owner,
                    text=("⚠️ النسخة الاحتياطية اليومية ما اتعملتش.\n"
                          "بياناتك زي ما هي ومحصلش أي مسح — بس مفيش نسخة جديدة النهاردة.\n"
                          "لو عايز نسخة حالًا: ⚙️ الإعدادات ← «📦 نسخة احتياطية»."),
                    reply_markup=kb_fm_home(owner))
                ops_log("backup", False, 0, "told him")
            except Exception as e2:  # noqa: BLE001
                log.warning("backup notice failed: %s", str(e2)[:120])
        return ""


async def backup_loop(app):
    """One backup a day on a temporary disk. Silence on success, one line on failure."""
    await asyncio.sleep(90)          # let the bot settle after a redeploy
    while True:
        try:
            await backup_once(app)
        except Exception as e:  # noqa: BLE001
            log.warning("backup cycle: %s", str(e)[:200])
        await asyncio.sleep(BACKUP_EVERY)


# --------------------------------------------------------------------------
# operations log and stats: what the bot did, when, and how it went
# --------------------------------------------------------------------------
import oplog

oplog.OPS_FILE = os.path.join(WORK, "ops.jsonl")
from oplog import ops_log, ops_read, ops_stats  # noqa: E402


def ops_text(days=7):
    per, rows = ops_stats(days)
    engine = ("🧩 محرك التنزيل: %s (المثبت من requirements.txt — مش بيتحدّث لوحده)"
              % _ar(ydl_version() or "مش معروف"))
    cache = memo_stats()
    engine += "\n🧠 كاش اللينكات: %s لينك · %s" % (_ar(cache["count"]), _human(cache["bytes"]))
    res = res_usage()
    engine += ("\n💾 الذاكرة: %s من %s · مساحة البوت: %s من %s (فاضي %s)"
               % (_ar(round(res["ram_mb"])), _human(res["ram_limit"] * 1024 * 1024),
                  _human(res["work_mb"] * 1024 * 1024),
                  _human(res["disk_limit"] * 1024 * 1024),
                  _human(res["free_mb"] * 1024 * 1024)))
    lines = ["📊 إحصائيات آخر %s يوم" % _ar(days), ""]
    if not per:
        lines.append("مفيش عمليات مسجلة لسه. أي تنزيل أو تعديل بيسجل نفسه هنا.")
        lines += ["", engine]
        return "\n".join(lines)
    total = sum(v["ok"] + v["fail"] for v in per.values())
    fails = sum(v["fail"] for v in per.values())
    lines.append("إجمالي العمليات: %s — نجحت %s، فشلت %s"
                 % (_ar(total), _ar(total - fails), _ar(fails)))
    lines.append("")
    for k in sorted(per, key=lambda x: -(per[x]["ok"] + per[x]["fail"]))[:10]:
        v = per[k]
        avg = v["secs"] / max(1, v["ok"] + v["fail"])
        lines.append("• %s: %s نجحت / %s فشلت · متوسط %s ث"
                     % (k, _ar(v["ok"]), _ar(v["fail"]), _ar(round(avg, 1))))
    if rows:
        lines += ["", "آخر العمليات:"]
        for r in rows[-5:]:
            when = _ar(time.strftime("%H:%M", time.localtime(r.get("t", 0))))
            lines.append("  %s · %s · %s%s" % (
                when, r.get("k"), "✅" if r.get("ok") else "❌",
                (" · " + str(r.get("n"))[:40]) if r.get("n") else ""))
    lines += ["", engine]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# his files: find what he sent before, see what it costs, rename or delete safely
# --------------------------------------------------------------------------
FM_KINDS = (("sheet", "الشيتات"), ("archive", "الأرشيف"),
            ("dl", "تنزيلات"), ("scan", "صور ومستندات"))
FM_KIND_LABEL = dict(FM_KINDS)
FM_PER_PAGE = 6


def _fm_key(path):
    import hashlib

    return hashlib.sha1(os.path.abspath(path).encode("utf-8")).hexdigest()[:10]


def fm_index(uid, limit=200):
    """Everything the bot keeps for him, newest first, one row per file."""
    rows = []

    def add(kind, path, name=None, extra=""):
        try:
            if not os.path.isfile(path):
                return
            st = os.stat(path)
        except OSError:
            return
        rows.append({"kind": kind, "path": os.path.abspath(path),
                     "name": name or os.path.basename(path),
                     "size": st.st_size, "mtime": st.st_mtime,
                     "key": _fm_key(path), "extra": extra})

    try:
        for w in wb_all(uid):
            add("sheet", w["path"], w["name"], "%s صف" % _ar(wb_rows(w["path"]) or 0))
    except Exception:  # noqa: BLE001
        pass
    try:
        for name in archive_list(uid, 50):
            add("archive", os.path.join(_arc_dir(uid), name), name)
    except Exception:  # noqa: BLE001
        pass
    root = os.path.join(WORK, str(uid))
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            if f.endswith((".part", ".json", ".jsonl", ".ytdl")):
                continue
            p = os.path.join(dirpath, f)
            add("scan" if os.sep + "scan" + os.sep in p else "dl", p)
    rows.sort(key=lambda r: -r["mtime"])
    return rows[:limit]


def fm_find(uid, key):
    for row in fm_index(uid):
        if row["key"] == key:
            return row
    return None


def _fm_safe_name(new, old_path):
    """A name he typed, made safe: no paths, keeps the extension, sane length."""
    raw = str(new).replace("\\", "/")
    name = os.path.basename(raw.split("/")[-1]).strip()
    name = re.sub(r"[\x00-\x1f]", "", name).strip(" .")
    if not name:
        return ""
    old_ext = os.path.splitext(old_path)[1]
    if old_ext and not os.path.splitext(name)[1]:
        name += old_ext
    return name[:60]


def fm_rename(uid, key, new_name):
    """Rename a file he owns. A sheet keeps its folder and changes its label."""
    row = fm_find(uid, key)
    if not row:
        return False, "الملف ده مش موجود خلاص. افتح «🗂️ ملفاتي» تاني."
    clean = _fm_safe_name(new_name, row["path"])
    if not clean:
        return False, "الاسم ده مش صالح. اكتب اسم عادي من غير / أو رموز غريبة."
    if row["kind"] == "sheet":
        folder = os.path.dirname(row["path"])
        try:
            meta_path = os.path.join(folder, "meta.json")
            with open(meta_path, encoding="utf-8") as fh:
                meta = json.load(fh) or {}
            meta["name"] = os.path.splitext(clean)[0]
            with open(meta_path, "w", encoding="utf-8") as fh:
                json.dump(meta, fh, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            log.warning("sheet rename failed: %s", str(e)[:150])
            return False, "مش قادر أغيّر اسم الشيت. جرّب تاني."
        ops_log("files:rename", True, 0, "sheet")
        return True, "الشيت بقى اسمه «%s» ✅" % meta.get("name", clean)
    target = os.path.join(os.path.dirname(row["path"]), clean)
    if os.path.exists(target) and os.path.abspath(target) != row["path"]:
        return False, "في ملف تاني بنفس الاسم. اختار اسم مختلف."
    try:
        os.rename(row["path"], target)
    except OSError as e:  # noqa: BLE001
        log.warning("rename failed: %s", str(e)[:150])
        return False, "مش قادر أغيّر الاسم. جرّب تاني."
    ops_log("files:rename", True, 0, clean[:40])
    return True, "بقى اسمه «%s» ✅" % clean


def fm_delete(uid, key):
    """Delete one file he owns. A sheet goes through the sheet store, so its folder goes too."""
    row = fm_find(uid, key)
    if not row:
        return False, "الملف ده مش موجود خلاص."
    try:
        if row["kind"] == "sheet":
            wb_delete(uid, os.path.basename(os.path.dirname(row["path"])))
        else:
            os.remove(row["path"])
    except Exception as e:  # noqa: BLE001
        log.warning("delete failed: %s", str(e)[:150])
        return False, "مش قادر أمسح الملف. جرّب تاني."
    ops_log("files:delete", True, 0, row["name"][:40])
    return True, "اتمسح: %s 🗑️" % row["name"]


def fm_home_text(uid):
    rows = fm_index(uid)
    total = sum(r["size"] for r in rows)
    lines = ["🗂️ ملفاتي", "",
             "المحفوظ عندي: %s ملف · %s" % (_ar(len(rows)), _human(total))]
    for kind, label in FM_KINDS:
        mine = [r for r in rows if r["kind"] == kind]
        if mine:
            lines.append("• %s: %s ملف · %s" % (label, _ar(len(mine)),
                                                _human(sum(r["size"] for r in mine))))
    hist = dl_history_read(uid, 5)
    if hist:
        lines.append("")
        lines.append("آخر التنزيلات:")
        for row in reversed(hist):
            mark = {"done": "✅", "failed": "⚠️", "cancelled": "✖️"}.get(row.get("state"), "•")
            what = row.get("title") or row.get("site") or row.get("url") or "لينك"
            lines.append("%s %s · %s" % (
                mark, _cut(what, 42),
                _ar(time.strftime("%d/%m %H:%M", time.localtime(row.get("t") or 0)))))
    info = storage_info()
    if info.get("free"):
        lines.append("")
        lines.append("فاضي على القرص: %s" % _human(info["free"]))
    running = [j for j in DL_JOBS.values()
               if j.get("uid") == uid and j.get("state") in ("queued", "running")]
    if running:
        lines.append("")
        lines.append("⏳ شغال دلوقتي: %s تنزيل — افتحهم عشان تلغي اللي مش عايزه."
                     % _ar(len(running)))
    sheets = [r for r in rows if r["kind"] == "sheet"]
    if sheets:
        lines.append("")
        lines.append("آخر شيت اشتغلت عليه: %s (%s)"
                     % (sheets[0]["name"],
                        _ar(time.strftime("%d/%m %H:%M",
                                          time.localtime(sheets[0]["mtime"])))))
    if not rows:
        lines.append("")
        lines.append("لسه مفيش ملفات محفوظة. ابعت شيت أو ملف وأنا أحفظه هنا.")
    return "\n".join(lines)


def kb_fm_home(uid):
    rows = fm_index(uid)
    buttons, row = [], []
    for kind, label in FM_KINDS:
        n = len([r for r in rows if r["kind"] == kind])
        if not n:
            continue
        row.append(_btn("%s (%s)" % (label, _ar(n)), "fm:k:%s:0" % kind))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    running = [j for j in DL_JOBS.values()
               if j.get("uid") == uid and j.get("state") in ("queued", "running")]
    if running:
        buttons.append([_btn("⏳ الشغل الشغال", "fm:jobs")])
    if rows:
        buttons.append([_btn("🔎 دوّر باسم الملف", "fm:find")])
    buttons.append([_btn("↩️ رجوع", "menu:files")])
    return InlineKeyboardMarkup(buttons)


def kb_fm_kind(uid, kind, page=0):
    rows = [r for r in fm_index(uid) if r["kind"] == kind]
    pages = max(1, (len(rows) + FM_PER_PAGE - 1) // FM_PER_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = rows[page * FM_PER_PAGE:(page + 1) * FM_PER_PAGE]
    seen = {}
    for r in rows:
        seen[r["name"]] = seen.get(r["name"], 0) + 1
    buttons = []
    for r in chunk:
        label = r["name"][:24]
        if seen.get(r["name"], 0) > 1:      # two files with the same name: show which is which
            label = "%s · %s" % (r["name"][:18],
                                 _ar(time.strftime("%d/%m %H:%M", time.localtime(r["mtime"]))))
        buttons.append([_btn("%s · %s" % (label, _human(r["size"])), "fm:i:" + r["key"])])
    nav = []
    if page > 0:
        nav.append(_btn("⬅️", "fm:k:%s:%d" % (kind, page - 1)))
    if page + 1 < pages:
        nav.append(_btn("➡️", "fm:k:%s:%d" % (kind, page + 1)))
    if nav:
        buttons.append(nav)
    buttons.append([_btn("↩️ ملفاتي", "fm:home")])
    return InlineKeyboardMarkup(buttons), rows, page, pages


def _fm_norm(text):
    """Fold the letters he types loosely: أ إ آ ا, ى ي, ة ه, and case."""
    t = str(text or "").strip().casefold()
    for a, b in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ى", "ي"), ("ة", "ه"), ("_", " ")):
        t = t.replace(a, b)
    return " ".join(t.split())


def fm_search(uid, query, limit=10):
    """Find a file he sent before by part of its name."""
    q = _fm_norm(query)
    if not q:
        return []
    return [r for r in fm_index(uid) if q in _fm_norm(r["name"])][:limit]


def fm_item_text(row):
    kind = FM_KIND_LABEL.get(row["kind"], row["kind"])
    when = _ar(time.strftime("%d/%m/%Y %H:%M", time.localtime(row["mtime"])))
    lines = ["📄 %s" % row["name"], "",
             "النوع: %s" % kind,
             "الحجم: %s" % _human(row["size"]),
             "آخر تعديل: %s" % when]
    if row.get("extra"):
        lines.append(row["extra"])
    return "\n".join(lines)


async def on_fm(update, ctx, data):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    uid = update.effective_user.id
    parts = data.split(":")
    act = parts[1] if len(parts) > 1 else "home"

    if act == "home":
        await edit_status(msg, fm_home_text(uid), markup=kb_fm_home(uid))
        return

    if act == "jobs":
        running = [j for j in DL_JOBS.values()
                   if j.get("uid") == uid and j.get("state") in ("queued", "running")]
        if not running:
            await edit_status(msg, "مفيش شغل شغال دلوقتي ✅", markup=kb_fm_home(uid))
            return
        lines = ["⏳ الشغل الشغال:", ""]
        for j in running:
            link = j.get("link") or {}
            lines.append("• %s — %s" % ((link.get("title") or "تنزيل")[:40], j.get("state")))
        kb = InlineKeyboardMarkup(
            [[_btn("✖️ إلغاء تنزيل", "job:x:" + j["id"])] for j in running]
            + [[_btn("↩️ ملفاتي", "fm:home")]])
        await edit_status(msg, "\n".join(lines), markup=kb)
        return

    if act == "find":
        ctx.user_data["await"] = "fm_find"
        await msg.reply_text(
            "اكتب جزء من اسم الملف وأنا أدوّر عليه (مثال: فاتورة، أو فيديو، أو ٣).")
        return

    if act == "k":
        kind = parts[2] if len(parts) > 2 else "dl"
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        kb, rows, page, pages = kb_fm_kind(uid, kind, page)
        if not rows:
            await edit_status(msg, "مفيش ملفات في القسم ده.", markup=kb_fm_home(uid))
            return
        head = "%s — %s ملف · صفحة %s من %s" % (
            FM_KIND_LABEL.get(kind, kind), _ar(len(rows)), _ar(page + 1), _ar(pages))
        await edit_status(msg, head, markup=kb)
        return

    if act == "i":
        row = fm_find(uid, parts[2] if len(parts) > 2 else "")
        if not row:
            await edit_status(msg, "الملف ده مش موجود خلاص.", markup=kb_fm_home(uid))
            return
        await edit_status(msg, fm_item_text(row), markup=kb_fm_item(row))
        return

    if act == "s":
        row = fm_find(uid, parts[2] if len(parts) > 2 else "")
        if not row:
            await edit_status(msg, "الملف ده مش موجود خلاص.", markup=kb_fm_home(uid))
            return
        if row["size"] > MAX_OUT:
            await msg.reply_text(
                "الملف ده %s وأكبر من حد تيليجرام (50 ميجا) فمش هينفع أبعته.\n"
                "ينفع تمسحه من هنا لو مش محتاجه." % _human(row["size"]))
            return
        try:
            with open(row["path"], "rb") as fh:
                await msg.reply_document(
                    document=fh, filename=os.path.basename(row["path"]),
                    caption="📄 %s · %s" % (row["name"], _human(row["size"])))
        except Exception as e:  # noqa: BLE001
            log.warning("send stored file failed: %s", str(e)[:150])
            await msg.reply_text("مش قادر أبعته دلوقتي. جرّب تاني.")
        return

    if act == "r":
        row = fm_find(uid, parts[2] if len(parts) > 2 else "")
        if not row:
            await edit_status(msg, "الملف ده مش موجود خلاص.", markup=kb_fm_home(uid))
            return
        ctx.user_data["await"] = "fm_rename"
        ctx.user_data["fm_key"] = row["key"]
        await msg.reply_text("اكتب الاسم الجديد لـ «%s» (من غير الامتداد)." % row["name"])
        return

    if act == "d":
        row = fm_find(uid, parts[2] if len(parts) > 2 else "")
        if not row:
            await edit_status(msg, "الملف ده مش موجود خلاص.", markup=kb_fm_home(uid))
            return
        await edit_status(
            msg,
            "متأكد تمسح «%s»؟ (%s)\nمش هينفع أرجّعه بعد كده."
            % (row["name"], _human(row["size"])),
            markup=InlineKeyboardMarkup([
                [_btn("✅ أيوه امسحه", "fm:dy:" + row["key"]), _btn("❌ لا", "fm:i:" + row["key"])],
            ]))
        return

    if act == "dy":
        ok, note = await asyncio.to_thread(fm_delete, uid, parts[2] if len(parts) > 2 else "")
        await edit_status(msg, note, markup=kb_fm_home(uid))
        return

    await edit_status(msg, fm_home_text(uid), markup=kb_fm_home(uid))


PL_CHOICES = (3, 5, 10, 20)


def st_reset(uid):
    d = dict(ST_DEFAULTS)
    st_save(uid, d)
    try:
        s = deal_state()
        s["twice"] = False
        deal_save_state(s)
    except Exception:  # noqa: BLE001
        pass
    return d


def _owner_uid():
    try:
        o = deal_state().get("owner")
        return int(o) if o else None
    except Exception:  # noqa: BLE001
        return None


def _page_size(uid=None):
    uid = uid or _owner_uid()
    return st_page(uid) if uid else 8


def _built_at():
    try:
        return time.strftime("%d/%m %H:%M", time.localtime(os.path.getmtime(os.path.abspath(__file__))))
    except Exception:  # noqa: BLE001
        return "؟"


import settings_store

settings_store.ST_DIR = os.path.join(WORK, "settings")
import storage

storage.WORK = WORK
import ydl

ydl.WORK = WORK

import engineauto  # noqa: E402  the daily engine update, with a rollback

import upbox  # noqa: E402  a link instead of a failure when the file is too big

if MAX_OUT > 49 * 1024 * 1024:
    # the ceiling moved, so the link threshold moves with it: a file the chat can
    # take is sent natively, and only what is above the new ceiling gets a link
    upbox.LINK_AT = max(45 * 1024 * 1024, MAX_OUT - 50 * 1024 * 1024)
    # and a bigger file is worth splitting: the parts cap follows the same ceiling
    dlseg.SEG_MAX_BYTES = MAX_OUT

import probe_matrix  # noqa: E402  the one-pass probe behind /matrix

probe_matrix.WORK = WORK
ydl.owner_uid = _owner_uid
from ydl import (YDL_PROBE_TIMEOUT, YDL_FORMAT_VIDEO, _ydl_env, _deno_path,  # noqa: E402
                 _yt_js_on, _yt_on, ydl_version, _ydl_cookies, _drain, run_ydl,
                 run_ydl_smart, ydl_probe, _host_of, _is_youtube, _ydl_site_args,
                 _ydl_format)
from storage import (BACKUP_PREFIX, BACKUP_SKIP_DIRS, BACKUP_SKIP_NAMES,  # noqa: E402
                     BACKUP_SKIP_EXT, BACKUP_ONE_MAX, _dir_size, storage_info,
                     _backup_keep, backup_make, backup_restore)
from ffargs import (ASPECTS, args_mp4, args_audio, args_aspect, args_frame,  # noqa: E402
                     args_gif, args_merge, args_mute, args_rotate, args_speed,
                     args_trim, args_voice, args_compress)
from settings_store import (ST_DIR, ST_PAGES, ST_DEFAULTS, ST_LABELS, ST_KEYS,  # noqa: E402
                            PL_CHOICES, _st_path, st_load, st_save, st_on, st_toggle,
                            st_page, st_cycle_page, pl_max, st_cycle_pl)


def st_build_text(uid):
    d = st_load(uid)
    lines = ["⚙️ الإعدادات", "",
             "دوس على أي بند تشغّله أو تقفله، والتغيير بيسري على طول.", ""]
    for key, label in ST_LABELS:
        on = bool(d.get(key))
        lines.append("%s %s — %s" % ("✅" if on else "❌", label, "شغال" if on else "مقفول"))
    lines.append("📄 منشورات في الصفحة — %s" % _ar(d.get("page") or 8))
    lines += ["", "ℹ️ النسخة %s — آخر تحديث %s" % (APP_VERSION, _built_at()),
              "📚 الشيتات: %s" % _ar(len(wb_all(uid))),
              "💾 المساحة المستخدمة: %s" % _human(_dir_size(WORK))]
    info = storage_info()
    lines.append(storage_line())
    if info["free"]:
        lines.append("📊 فاضي على القرص: %s" % _human(info["free"]))
    lines.append("📦 نسخة احتياطية: من «🗑️ إدارة البيانات»")
    return "\n".join(lines)


def kb_set(uid):
    d = st_load(uid)

    def m(k):
        return "✅" if d.get(k) else "❌"

    return InlineKeyboardMarkup([
        [_btn("%s تنبيه السعر" % m("watch"), "set:t:watch"),
         _btn("%s الرد على الجروبات" % m("group_reply"), "set:t:group_reply")],
        [_btn("%s الفيديو من الصور" % m("photo_video"), "set:t:photo_video"),
         _btn("%s الذكاء الاصطناعي" % m("ai"), "set:t:ai")],
        [_btn("📄 الصفحات: %s" % _ar(d.get("page") or 8), "set:page"),
         _btn("▶️ يوتيوب", "yt:home")],
        [_btn("🎞️ قائمة التشغيل: %s" % _ar(d.get("plmax") or 5), "set:pl")],
        [_btn("🗑️ إدارة البيانات", "set:data"), _btn("📦 نسخة احتياطية", "set:backup")],
        [_btn("📊 إحصائيات وسجل", "set:stats")],
        [_btn("↩️ رجوع", "menu:main")],
    ])


def _groups_rows():
    rows, size = 0, 0
    for path in glob.glob(os.path.join(_deal_dir(), "*.jsonl")):
        size += os.path.getsize(path)
        try:
            with open(path, encoding="utf-8") as fh:
                rows += sum(1 for _ in fh)
        except OSError:
            pass
    return rows, size


def st_data_text(uid):
    rows, size = _groups_rows()
    watch = len(_watch_load().get("items") or [])
    return ("🗑️ إدارة البيانات\n\n"
            "• المتابعات: %s\n• رسايل الجروبات المتخزنة: %s (%s)\n• الشيتات: %s\n\n"
            "كل حاجة هنا بتتمسح بعد تأكيد، ومفيش رجعة."
            % (_ar(watch), _ar(rows), _human(size), _ar(len(wb_all(uid)))))


async def _show_settings(update, ctx, note=None):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    uid = update.effective_user.id
    text = await asyncio.to_thread(st_build_text, uid)
    if note:
        text = note + "\n\n" + text
    kb = await asyncio.to_thread(kb_set, uid)
    try:
        if update.callback_query:
            await msg.edit_text(text, reply_markup=kb)
        else:
            await msg.reply_text(text, reply_markup=kb)
    except Exception:  # noqa: BLE001
        try:
            await msg.reply_text(text, reply_markup=kb)
        except Exception as e:  # noqa: BLE001
            log.warning("settings send failed: %s", e)


async def _show_data(update, ctx, note=None):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    uid = update.effective_user.id
    text = await asyncio.to_thread(st_data_text, uid)
    if note:
        text = note + "\n\n" + text
    try:
        await msg.edit_text(text, reply_markup=kb_set_data())
    except Exception:  # noqa: BLE001
        await msg.reply_text(text, reply_markup=kb_set_data())


CLEAR_ASKS = {
    "watch": "تمسح كل المتابعات؟ مش هتوصلك تنبيهات سعر تاني لحد ما تضيف غيرها.",
    "groups": "تمسح كل رسايل الجروبات المتخزنة؟ العروض القديمة هتختفي من القوايم.",
    "sheets": "تمسح كل الشيتات المحفوظة؟ خد نسخة الأول بـ«نزّل الشيت» لو محتاجها.",
    "reset": "ترجع الإعدادات زي الأول؟ كل حاجة هتبقى على الافتراضي.",
    "memo": "تمسح كاش اللينكات؟ مش هيخسر حاجة، بس أول لينك بعدها هياخد وقت أطول شوية.",
}


def ck_text(uid):
    st = ck_status()
    if st["exists"]:
        state = "✅ محفوظة — %s كوكيز (%s) — آخر تحديث %s" % (
            _ar(st["total"]), _human(st["size"]),
            time.strftime("%d/%m %H:%M", time.localtime(st["when"])))
    else:
        state = "❌ مفيش جلسة محفوظة"
    marks = " · ".join("%s: %s" % (name, "✅" if st["sites"].get(key) else "❌")
                       for key, (_dom, name) in CK_SITES.items())
    return "\n".join([
        "🔑 دخول المواقع", "",
        "يوتيوب وريديت وفيسبوك بيسألوا السيرفر مين بيحمّل. لو دخّلت جلسة حسابك مرة واحدة، "
        "التنزيل منهم هيشتغل من هنا عادي، والملف بيفضل بعد الريستارت والريدبلوي.", "",
        state,
        marks, "",
        "الخطوات (من التليفون):",
        "١. نزّل Firefox على التليفون وضيف إضافة «cookies.txt» — اللي عاملة Lennon Hill. "
        "(إضافة الكمبيوتر القديمة مش بتنفع على أندرويد.)",
        "٢. سجّل دخول على المواقع اللي محتاجها في نفس المتصفح.",
        "٣. من الإضافة اختار Export، هتلاقي ملف cookies.txt في التنزيلات.",
        "٤. دوس «🔗 لينك التحميل» تحت والصق المحتوى، أو ابعت الملف هنا كملف.",
        "بعدها دوس «✅ اختبر».",
    ])


async def ck_screen(update, ctx, note=None):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    uid = update.effective_user.id
    text = await asyncio.to_thread(ck_text, uid)
    if note:
        text = note + "\n\n" + text
    try:
        if update.callback_query:
            await msg.edit_text(text, reply_markup=kb_ck())
        else:
            await msg.reply_text(text, reply_markup=kb_ck())
    except Exception:  # noqa: BLE001
        await msg.reply_text(text, reply_markup=kb_ck())


async def ck_selftest(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    uid = update.effective_user.id
    st = await asyncio.to_thread(ck_status)
    if not st["exists"]:
        await msg.reply_text("مفيش جلسة محفوظة لسه. دوس «🔗 لينك التحميل» الأول، "
                             "أو ابعت ملف cookies.txt هنا.", reply_markup=kb_ck())
        return
    names = " و".join(n for _d, n in CK_SITES.values())
    status = await msg.reply_text("بختبر الجلسة على %s... ⏳ (ممكن تاخد نص دقيقة)" % names)
    last = await asyncio.to_thread(_last_link, uid)
    out = []
    for key in CK_SITES:
        url = last.get(key) or CK_TEST[key]
        name = CK_SITES[key][1]
        t0 = time.time()
        info, state, raw = await ydl_probe(url)
        if state != "ok":
            out.append("%s: ❌ %s" % (name, ydl_reason(raw, state, name)))
            continue
        base = os.path.join(WORK, str(uid), "cktest_%s_%d" % (key, int(time.time())))
        os.makedirs(os.path.dirname(base), exist_ok=True)
        rc, txt, killed = await run_ydl(
            ["--no-progress", "-f", _ydl_format(url, "v"),
             "--max-filesize", str(20 * 1024 * 1024),
             "-o", base + ".%(ext)s", url], 150)
        made = []
        for fname in os.listdir(os.path.dirname(base)):
            if fname.startswith(os.path.basename(base)) and not fname.endswith((".part", ".ytdl")):
                fp = os.path.join(os.path.dirname(base), fname)
                if os.path.getsize(fp) > 0:
                    made.append(fp)
        if made:
            out.append("%s: ✅ نزّل %s في %.1f ثانية" % (
                name, _human(os.path.getsize(made[0])), time.time() - t0))
            for fp in made:
                try:
                    os.remove(fp)
                except OSError:
                    pass
        else:
            out.append("%s: ❌ %s" % (name, ydl_reason(txt, "timeout" if killed else "error", name)))
    await edit_status(status, "اختبار الجلسة:\n\n" + "\n".join(out))


async def on_cookie_file(update, ctx):
    msg = update.message
    doc = msg.document
    if (getattr(doc, "file_size", 0) or 0) > CK_MAX:
        await msg.reply_text("الملف كبير. الحد ٢ ميجا.")
        return
    status = await msg.reply_text("بستلم ملف الكوكيز... 🔑")
    path = os.path.join(WORK, "incoming_cookies.txt")
    try:
        f = await doc.get_file()
        await save_api_file(f, path)
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read(CK_MAX)
    except Exception as e:  # noqa: BLE001
        log.warning("cookie file failed: %s", e)
        await edit_status(status, "مش قادر أسحب الملف. جرّب تبعته تاني.")
        return
    res = await asyncio.to_thread(ck_install, text)
    try:
        os.remove(path)
    except OSError:
        pass
    ctx.user_data["await"] = None
    if res.get("ok"):
        st = res["status"]
        bits = " · ".join("%s %s" % (n, "✅" if (st.get("sites") or {}).get(k) else "❌")
                          for k, (_d, n) in CK_SITES.items())
        await edit_status(status, "حفظت الجلسة ✅ (%s كوكيز)\n%s\n\nدوس «✅ اختبر» من الإعدادات." % (
            _ar(res.get("total") or 0), bits))
    else:
        await edit_status(status, "مقدرتش أقرا الملف: %s" % res.get("reason"))


def yt_text(uid):
    st = ck_status()
    have = bool(st["sites"].get("youtube"))
    on = st_on(uid, "youtube")
    deno = _deno_path()
    js_on = bool(deno) and st_on(uid, "ytjs")
    if deno:
        js_line = "🧩 محرّك JS على السيرفر: %s" % ("شغال" if js_on else "مقفول")
    else:
        js_line = ("🧩 محرّك JS: مش متاح على السيرفر. اتقاس: بيجيب كل الصيغ (لحد 2160p) "
                   "بس مش بيعدّي تأكيد «مش بوت»، فمش مستاهل وزنه.")
    lines = [
        "▶️ يوتيوب", "",
        "يوتيوب بيسأل السيرفر «تأكد إنك مش بوت». عشان ينزّل من هنا لازم جلسة حسابك "
        "(ملف كوكيز من متصفحك)، وبعدها كل حاجة بترجع طبيعي.", "",
        "▶️ يوتيوب: %s" % ("شغال" if on else "مقفول — اللينكات هتترفض من الأول"),
        "🔑 الجلسة: %s" % ("محفوظة ✅" if have else "مش محفوظة ❌"),
        js_line, "",
        "اللي بيحصل دلوقتي لو بعتت لينك يوتيوب:",
    ]
    if not on:
        lines.append("• البوت هيقولك إن يوتيوب مقفول في الإعدادات.")
    elif have:
        lines.append("• بينزّل عادي بجلستك.")
    else:
        lines.append("• بيجرّب، وبعض الفيديوهات بس هي اللي بتشتغل، والباقي بيقولك نزّله من تليفونك.")
    return "\n".join(lines)


def kb_yt(uid):
    on = st_on(uid, "youtube")
    rows = [[_btn("🔑 الجلسة (كوكيز)", "set:ck"), _btn("✅ اختبر يوتيوب", "yt:test")],
            [_btn("%s يوتيوب" % ("⏸️ اقفل" if on else "▶️ شغّل"), "set:t:youtube")]]
    if _deno_path():
        js = st_on(uid, "ytjs")
        rows.append([_btn("%s محرّك JS" % ("⏸️ اقفل" if js else "▶️ شغّل"), "set:t:ytjs")])
    rows.append([_btn("↩️ رجوع", "set:main")])
    return InlineKeyboardMarkup(rows)


async def yt_screen(update, ctx, note=None):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    uid = update.effective_user.id
    text = await asyncio.to_thread(yt_text, uid)
    if note:
        text = note + "\n\n" + text
    kb = await asyncio.to_thread(kb_yt, uid)
    try:
        if update.callback_query:
            await msg.edit_text(text, reply_markup=kb)
            return
    except Exception:  # noqa: BLE001
        pass
    await msg.reply_text(text, reply_markup=kb)


def _yt_hint(raw, state):
    low = (raw or "").lower()
    if "not a bot" in low or "sign in to confirm" in low:
        return "يوتيوب رفض السيرفر وطلب تسجيل دخول — ارفع كوكيز يوتيوب من «🔑 الجلسة»."
    if "requested format is not available" in low:
        return "يوتيوب رجّع صيغ مش قابلة للتنزيل من غير محرّك JS."
    if state == "timeout":
        return "يوتيوب خد وقت طويل ومردّش."
    return "يوتيوب مش راضي يديني الفيديو دلوقتي."


async def yt_test(update, ctx):
    """One tap: prove whether YouTube downloads right now, with real bytes and seconds."""
    msg = update.callback_query.message if update.callback_query else update.effective_message
    uid = update.effective_user.id
    status = await msg.reply_text("بختبر يوتيوب... ⏳ (نص دقيقة بالكتير)")
    url = CK_TEST["youtube"]
    t0 = time.time()
    info, state, raw = await ydl_probe(url)
    if state != "ok":
        await edit_status(status, "اختبار يوتيوب ❌\n" + _yt_hint(raw, state))
        return
    outdir = os.path.join(WORK, str(uid))
    os.makedirs(outdir, exist_ok=True)
    base = os.path.join(outdir, "yttest_%d" % int(time.time()))
    rc, txt, killed = await run_ydl(
        ["--no-progress", "-f", _ydl_format(url, "v", "w"),
         "--max-filesize", str(20 * 1024 * 1024), "-o", base + ".%(ext)s", url], 90)
    made = [os.path.join(outdir, f) for f in os.listdir(outdir)
            if f.startswith(os.path.basename(base)) and not f.endswith((".part", ".ytdl"))]
    made = [f for f in made if os.path.getsize(f) > 0]
    if not made:
        await edit_status(status, "اختبار يوتيوب ❌\n" + _yt_hint(txt, "timeout" if killed else "error"))
        return
    size = os.path.getsize(made[0])
    for f in made:
        try:
            os.remove(f)
        except OSError:
            pass
    await edit_status(status, "اختبار يوتيوب ✅\nنزّلت %s في %.1f ثانية — يوتيوب شغال من هنا."
                      % (_human(size), time.time() - t0))


async def on_setting(update, ctx, data):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    uid = update.effective_user.id
    parts = data.split(":")
    act = parts[1] if len(parts) > 1 else "main"
    if act == "t" and len(parts) > 2 and parts[2] in ST_KEYS:
        d = await asyncio.to_thread(st_toggle, uid, parts[2])
        label = dict(ST_LABELS).get(parts[2], parts[2])
        note = "%s %s" % ("شغّلت" if d.get(parts[2]) else "قفلت", label)
        if parts[2] in ("youtube", "ytjs"):
            await yt_screen(update, ctx, note)
            return
        await _show_settings(update, ctx, note)
        return
    if act == "yt":
        sub = parts[2] if len(parts) > 2 else ""
        if sub == "test":
            await yt_test(update, ctx)
            return
        await yt_screen(update, ctx)
        return
    if act == "pl":
        n = await asyncio.to_thread(st_cycle_pl, uid)
        await _show_settings(update, ctx, "🎞️ قائمة التشغيل: هجيب %s" % _ar(n))
        return
    if act == "page":
        n = await asyncio.to_thread(st_cycle_page, uid)
        await _show_settings(update, ctx, "📄 الصفحة بقت %s عرض." % _ar(n))
        return
    if act == "data":
        await _show_data(update, ctx)
        return
    if act == "stats":
        await msg.reply_text(ops_text(), reply_markup=kb_set(uid))
        return
    if act == "backup":
        await do_backup(update, ctx)
        return
    if act == "restore":
        await msg.reply_text(
            "📥 استرجاع نسخة احتياطية:\n"
            "ابعتلي ملف النسخة اللي نزّلته من «📦 نسخة احتياطية» (اسمه بيبدأ بـ backup-)، "
            "وأنا هسألك تأكيد قبل ما أرجّع أي حاجة.")
        return
    if act in ("restore_yes", "restore_no"):
        path = ctx.user_data.get("restore_zip") or ""
        ctx.user_data["restore_zip"] = None
        try:
            if act == "restore_no" or not path:
                await _show_settings(update, ctx, "مش هرجّع حاجة، وبياناتك زي ما هي.")
                return
            try:
                n = await asyncio.to_thread(backup_restore, path)
            except storage.RestoreTooBig as e:
                log.warning("restore refused, too big: %s", str(e)[:200])
                await msg.reply_text(
                    "النسخة دي أكبر من اللي ينفع أرجّعه على المساحة المتاحة، "
                    "فمش هلمس بياناتك. جرّب نسخة أصغر.")
                return
            except Exception as e:  # noqa: BLE001
                log.warning("restore failed: %s", str(e)[:200])
                await msg.reply_text("الملف ده مش نسخة سليمة، أو فيه مسار غريب. مش هلمس بياناتك.")
                return
            ops_log("restore", True, 0, "%d files" % n)
            await _show_settings(update, ctx, "📥 رجّعت %s ملف من النسخة." % _ar(n))
        finally:
            # his data on disk: it goes on every path, including the one where he says no
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
        return
    if act == "ck":
        sub = parts[2] if len(parts) > 2 else ""
        if sub == "link":
            tok = await asyncio.to_thread(_sec_new, uid)
            base = app_base()
            if base:
                await msg.reply_text(
                    "افتح اللينك ده على تليفونك والصق فيه محتوى ملف الكوكيز:\n%s/secret/%s\n\n"
                    "شغال مرة واحدة وبينتهي بعد ٢٠ دقيقة." % (base, tok))
            else:
                await msg.reply_text(
                    "افتح دومين البوت في المتصفح وحط في آخره:\n/secret/%s\n\n"
                    "(محتاج PUBLIC_URL في إعدادات الهوست عشان أطلعلك اللينك كامل.)\n"
                    "أو ابعت ملف cookies.txt هنا كملف." % tok)
            return
        if sub == "test":
            await ck_selftest(update, ctx)
            return
        if sub == "del":
            ask = InlineKeyboardMarkup([[_btn("نعم، امسح", "set:ck:del2"), _btn("لأ", "set:ck")]])
            try:
                await msg.edit_text("تمسح الجلسة المحفوظة؟ ريديت وفيسبوك هيرجعوا يطلبوا تسجيل دخول.",
                                    reply_markup=ask)
            except Exception:  # noqa: BLE001
                await msg.reply_text("تمسح الجلسة المحفوظة؟", reply_markup=ask)
            return
        if sub == "del2":
            await asyncio.to_thread(ck_delete)
            await ck_screen(update, ctx, "مسحت الجلسة ✅")
            return
        await ck_screen(update, ctx)
        return
    if act == "ask" and len(parts) > 2 and parts[2] in CLEAR_ASKS:
        what = parts[2]
        try:
            await msg.edit_text(CLEAR_ASKS[what], reply_markup=kb_set_ask(what))
        except Exception:  # noqa: BLE001
            await msg.reply_text(CLEAR_ASKS[what], reply_markup=kb_set_ask(what))
        return
    if act == "yes" and len(parts) > 2 and parts[2] in CLEAR_ASKS:
        what = parts[2]
        note = "تم ✅"
        try:
            if what == "watch":
                w = await asyncio.to_thread(_watch_load)
                w["items"] = []
                await asyncio.to_thread(_watch_save, w)
                note = "مسحت كل المتابعات ✅"
            elif what == "groups":
                n = 0
                for path in glob.glob(os.path.join(_deal_dir(), "*.jsonl")):
                    try:
                        os.remove(path)
                        n += 1
                    except OSError:
                        pass
                note = "مسحت رسايل الجروبات ✅ (%s مصدر)" % _ar(n)
            elif what == "sheets":
                n = 0
                for w in await asyncio.to_thread(wb_all, uid):
                    if await asyncio.to_thread(wb_delete, uid, w["slug"]):
                        n += 1
                ctx.user_data["xlsx"] = None
                ctx.user_data["wb"] = None
                note = "مسحت الشيتات ✅ (%s شيت)" % _ar(n)
            elif what == "reset":
                await asyncio.to_thread(st_reset, uid)
                note = "رجعت الإعدادات زي الأول ✅"
            elif what == "memo":
                n = await asyncio.to_thread(memo_clear)
                note = "مسحت كاش اللينكات ✅ (%s لينك)" % _ar(n)
        except Exception as e:  # noqa: BLE001
            log.warning("settings clear failed: %s", e)
            note = "حصلت مشكلة وأنا بمسح. جرّب تاني."
        await _show_settings(update, ctx, note)
        return
    await _show_settings(update, ctx)


def mz_inv_path(uid):
    """The open workbook: inventory maths always applies to that one sheet."""
    w = wb_active(uid)
    if w is None:
        try:
            w = wb_create(uid, "المخزن")
        except Exception as e:  # noqa: BLE001
            log.warning("default workbook failed: %s", e)
            return ""
    return w["path"]


def mz_read(uid):
    """{items: [{row,name,qty,min}], cols, header_row} or None."""
    path = mz_inv_path(uid)
    if not os.path.exists(path):
        return None
    from openpyxl import load_workbook

    wb = load_workbook(path, data_only=True)
    ws = wb[wb.sheetnames[0]]
    hdr_row, cols = None, {}
    for r in range(1, min(ws.max_row, 15) + 1):
        vals = {}
        for c in range(1, min(ws.max_column, 15) + 1):
            v = ws.cell(row=r, column=c).value
            vals[c] = str(v or "")
        names = [c for c, v in vals.items() if v and MZ_NAME_RX.search(v)]
        qtys = [c for c, v in vals.items() if v and MZ_QTY_RX.search(v)]
        if names and qtys:
            hdr_row = r
            cols = {"name": names[0], "qty": qtys[0]}
            mins = [c for c, v in vals.items() if v and MZ_MIN_RX.search(v)]
            if mins:
                cols["min"] = mins[0]
            break
    if not hdr_row:
        return {"error": "header", "path": path}
    items = []
    for r in range(hdr_row + 1, ws.max_row + 1):
        name = ws.cell(row=r, column=cols["name"]).value
        if name is None or not str(name).strip():
            continue
        qty = _num(ws.cell(row=r, column=cols["qty"]).value)
        mn = _num(ws.cell(row=r, column=cols["min"]).value) if cols.get("min") else None
        items.append({"row": r, "name": str(name).strip(), "qty": qty, "min": mn})
    return {"path": path, "header_row": hdr_row, "cols": cols, "items": items}


def mz_storage_note():
    """Say plainly where the sheet lives and whether it survives a restart."""
    if os.path.abspath(MZ_DIR).startswith("/data"):
        return "📁 متخزن على القرص الدائم (/data) — بيفضل بعد الريستارت والريدبلوي."
    return ("📁 متخزن في %s — المجلد ده مؤقت على الهوست، ممكن يتمسح مع ريستارت، "
            "فخد نسخة عندك بـ«نزّل الشيت»." % MZ_DIR)


def mz_summary_text(uid):
    data = mz_read(uid)
    if data is None:
        return ""
    if data.get("error") == "header":
        return ("الملف مفتوح بس مش لاقي فيه عمود اسم الصنف وعمود الكمية.\n"
                "خلّي أول صف فيه: اسم الصنف | الكمية | الحد الأدنى")
    items = data["items"]
    if not items:
        return "الشيت فاضي — مفيش أصناف."
    low = [i for i in items if i["min"] is not None and i["qty"] is not None
           and i["qty"] < i["min"]]
    out = [i for i in items if i["qty"] == 0]
    unknown = [i for i in items if i["qty"] is None]
    w = wb_active(uid)
    title = ("«%s»" % w["name"]) if w else "المخزن"
    lines = ["🏪 %s — %s صنف" % (title, _ar(len(items)))]
    if low:
        lines.append("⚠️ %s صنف تحت الحد" % _ar(len(low)))
    else:
        lines.append("✅ مفيش صنف تحت الحد")
    if out:
        lines.append("❌ %s صنف خلص خالص" % _ar(len(out)))
    if unknown:
        lines.append("❔ %s صنف من غير كمية مسجلة" % _ar(len(unknown)))
    lines.append("")
    for i in items[:8]:
        qty = "مش مسجل" if i["qty"] is None else _fmt_num(i["qty"])
        if i["min"] is not None:
            lines.append("• %s: %s (الحد %s)" % (i["name"][:28], qty, _fmt_num(i["min"])))
        else:
            lines.append("• %s: %s" % (i["name"][:28], qty))
    if len(items) > 8:
        lines.append("... و%s صنف كمان. دوس «الناقص» تشوف اللي محتاج تشتريه." % _ar(len(items) - 8))
    lines.append("")
    lines.append(mz_storage_note())
    return "\n".join(lines)


def mz_shortage_text(uid):
    data = mz_read(uid)
    if data is None:
        return ""
    if data.get("error") == "header":
        return "مش لاقي أعمدة الاسم والكمية في الشيت."
    need, unknown = [], []
    for i in data["items"]:
        if i["min"] is None:
            continue
        if i["qty"] is None:
            unknown.append(i)
            continue
        if i["qty"] < i["min"]:
            need.append((i["min"] - i["qty"], i))
    w = wb_active(uid)
    title = ("«%s»" % w["name"]) if w else "المخزن"
    if not need and not unknown:
        return "✅ %s: مفيش حاجة ناقصة — كل الأصناف فوق الحد الأدنى." % title
    lines = []
    if need:
        need.sort(key=lambda x: -x[0])
        lines.append("🛒 اللي محتاج تشتريه من %s (%s صنف):" % (title, _ar(len(need))))
        lines.append("")
        for gap, i in need[:15]:
            lines.append("• %s — ناقص %s (عندك %s، الحد %s)"
                         % (i["name"][:26], _fmt_num(gap), _fmt_num(i["qty"]),
                            _fmt_num(i["min"])))
    else:
        lines.append("✅ مفيش نقص في الأصناف اللي كميتها مسجلة.")
    if unknown:
        lines.append("")
        lines.append("❔ كميتها مش مسجلة، فمش بحسبها ناقصة: "
                     + "، ".join(i["name"][:22] for i in unknown[:8]))
    return "\n".join(lines)


def _name_key(text):
    """One comparable string per item name, single letters kept."""
    t = _norm_ar(text or "").lower()
    t = (t.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا")
         .replace("ى", "ي").replace("ة", "ه"))
    return re.sub(r"[^\w\u0600-\u06FF]+", "", t)


def mz_find_item(items, name):
    want = _name_key(name)
    if not want:
        return None
    for i in items:
        if _name_key(i["name"]) == want:
            return i
    cands = [i for i in items
             if len(want) >= 3 and (_name_key(i["name"]).startswith(want)
                                    or want in _name_key(i["name"]))]
    if len(cands) == 1:
        return cands[0]
    if len(cands) > 1:
        return None  # ambiguous: ask him to be exact rather than guess
    wt = _tokens(name)
    scored = []
    for i in items:
        tt = _tokens(i["name"])
        if wt and tt and len(wt & tt) / float(len(wt)) >= 0.6:
            scored.append(i)
    return scored[0] if len(scored) == 1 else None


def mz_set_qty(uid, name, qty):
    data = mz_read(uid)
    if data is None:
        return None, ""
    if data.get("error") == "header":
        return None, ""
    hit = mz_find_item(data["items"], name)
    if not hit:
        return None, ""
    from openpyxl import load_workbook

    wb = load_workbook(data["path"])
    ws = wb[wb.sheetnames[0]]
    ws.cell(row=hit["row"], column=data["cols"]["qty"]).value = qty
    wb.save(data["path"])
    return hit["name"], qty


async def do_mz_stock(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    uid = update.effective_user.id
    text = await asyncio.to_thread(mz_summary_text, uid)
    if not text:
        ctx.user_data["await"] = "mzset"
        await msg.reply_text(
            "مفيش شيت مخزن محفوظ لسه.\n"
            "ابعتلي ملف الإكسل بتاع المخزن دلوقتي (أول صف: اسم الصنف | الكمية | الحد الأدنى)، "
            "وأنا أحفظه وأتابعه معاك.", reply_markup=kb_mz())
        return
    await msg.reply_text(text, reply_markup=kb_mz())


async def do_mz_buy(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    uid = update.effective_user.id
    text = await asyncio.to_thread(mz_shortage_text, uid)
    if not text:
        ctx.user_data["await"] = "mzset"
        await msg.reply_text("مفيش شيت مخزن محفوظ. ابعته وأنا أحسبلك الناقص.",
                             reply_markup=kb_mz())
        return
    await msg.reply_text(text, reply_markup=kb_mz())


async def do_mz_set(update, ctx, text=None):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    if text is None:
        ctx.user_data["await"] = "mzqty"
        await msg.reply_text("اكتب الصنف والكمية الجديدة، زي: «رز = 5» أو «زيت 12»")
        return
    raw = (text or "").strip()
    m = re.search(r"(.+?)\s*(?:=|=|:|الى|إلى)?\s*(\d[\d,\.]*)\s*$", raw)
    if not m:
        await msg.reply_text("مش فاهم. اكتب: «رز = 5»")
        return
    name, qty = m.group(1).strip(" =-:"), _num(m.group(2))
    got, val = await asyncio.to_thread(mz_set_qty, update.effective_user.id, name, qty)
    if not got:
        await msg.reply_text("مفيش صنف بالاسم ده في الشيت. اكتب «المخزن» تشوف الأسماء.",
                             reply_markup=kb_mz())
        return
    await msg.reply_text("تم ✅ %s بقى %s" % (got, _fmt_num(val)), reply_markup=kb_mz())


async def do_mz_file(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    uid = update.effective_user.id
    path = mz_inv_path(uid)
    act = await asyncio.to_thread(wb_active, uid)
    if not path or not os.path.exists(path):
        await msg.reply_text("مفيش شيت محفوظ لسه.", reply_markup=kb_mz())
        return
    fname = ((act or {}).get("name") or "شيت") + ".xlsx"
    with open(path, "rb") as fh:
        await msg.reply_document(document=fh, filename=fname,
                                 caption="ده «%s» — نسخة عندك." % fname[:-5],
                                 reply_markup=kb_mz())


async def do_mz_reset(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    path = mz_inv_path(update.effective_user.id)
    try:
        os.remove(path)
    except OSError:
        pass
    ctx.user_data["await"] = "mzset"
    await msg.reply_text("مسحت شيت المخزن. ابعت ملف جديد وقت ما تحب.", reply_markup=kb_mz())


# --------------------------------------------------------------------------
# offer / post digest: numbered, cleaned, paged
# --------------------------------------------------------------------------
DEAL_PAGE = 8


def _price_line(it):
    bits = []
    if it.get("price"):
        bits.append("💰 " + _fmt_num(it["price"]) + " ج")
    if it.get("old") and it.get("old") > (it.get("price") or 0):
        bits.append("بدل " + _fmt_num(it["old"]))
    if it.get("disc"):
        bits.append("خصم %d%%" % it["disc"])
    if it.get("code"):
        bits.append("كود " + it["code"])
    return " · ".join(bits)


def _deal_block(n, it):
    """One offer, two lines: money facts first, then the short title and the source."""
    price, old = it.get("price"), it.get("old") or 0
    title_txt = (it.get("title") or "").strip()
    code = it.get("code") or ""
    money = []
    if price:
        money.append("%s ج" % _fmt_num(price))
    if old and old > (price or 0):
        money.append("بدل %s" % _fmt_num(old))
    if it.get("disc"):
        money.append("خصم %d%%" % it["disc"])
    if code and code not in title_txt:        # never say the code twice
        money.append("كود " + code)
    num = _ar(n) + "."
    src = _esc(_cut((it.get("src") or ""), 20))
    title = _esc(_cut(title_txt, 60 if src else 78))
    url = it.get("url") or ""
    link = '<a href="%s">%s</a>' % (html_lib.escape(url, quote=True), title) if url else title
    if money:
        first = _esc(num + " " + " · ".join(money))
        if title:
            return [first, link + (" · " + src if src else "")]
        return [first, src] if src else [first]
    return [_esc(num + " ") + link + (" · " + src if src else "")]


def deal_page(hours=24, kind="offer", page=0, size=None):
    """One screen of the digest: a short header, then 3-5 offers with a blank line each."""
    items = deal_items(hours, kind)
    if not items:
        return "", 0, 0
    size = max(3, min(5, int(size or 4)))
    total_found = len(items)
    srcs = len({i.get("src") for i in items})
    items = items[:size * 8]
    pages = max(1, (len(items) + size - 1) // size)
    page = max(0, min(int(page or 0), pages - 1))
    chunk = items[page * size:(page + 1) * size]
    head = "🛒 %s عرض · %s مصدر" % (_ar(total_found), _ar(srcs))
    sub = []
    if pages > 1:
        sub.append("صفحة %s من %s" % (_ar(page + 1), _ar(pages)))
    if total_found > len(items):
        sub.append("بوريك أحدث %s" % _ar(len(items)))
    if sub:
        head += "\n" + " · ".join(sub)
    blocks = []
    for n, it in enumerate(chunk, start=page * size + 1):
        blocks.append("\n".join(_deal_block(n, it)))
    return head + "\n\n" + "\n\n".join(blocks), pages, page


def deal_digest(hours=24, kind="offer", size=None):
    """Full text, no paging (used by the twice-daily push and tests)."""
    text, pages, _ = deal_page(hours, kind, 0, size)
    if not text:
        return ""
    if pages > 1:
        more = sum(1 for _ in deal_items(hours, kind)) - max(4, int(size or 8))
        text += "\n\nوفيه %s عرض كمان — افتح البوت ودوس «المزيد»." % _ar(more)
    return text


# --------------------------------------------------------------------------
# price watches
# --------------------------------------------------------------------------
WATCH_FILE = os.path.join(WORK, "watch.json")
WATCH_ADD_RX = re.compile(
    r"(?:بلغني|بلغنى|عرفني|عرفنى|قولي|قولى|نبهني|نبهنى)\s+لما\s+(.+?)\s+"
    r"(?:ينزل|تنزل|يوصل|توصل|يبقي|يبقى|تبقي|تبقى)\s+"
    r"(?:تحت|اقل من|أقل من|اقل|أقل)\s*([\d,\.]+)")


def _watch_load():
    try:
        with open(WATCH_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            return data
    except Exception:  # noqa: BLE001
        pass
    return {"items": []}


def _watch_save(data):
    try:
        tmp = WATCH_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, WATCH_FILE)
    except Exception as e:  # noqa: BLE001
        log.warning("watch save failed: %s", e)


def watch_add(words, price):
    data = _watch_load()
    toks = _tokens(words)
    for it in data["items"]:
        if _tokens(it.get("words") or "") == toks:
            it["price"] = price
            _watch_save(data)
            return it, False
    ent = {"id": "w%d" % int(time.time()), "words": words.strip(),
           "price": price, "last_pid": "", "created": time.time()}
    data["items"].append(ent)
    _watch_save(data)
    return ent, True


def watch_list_text():
    items = _watch_load()["items"]
    if not items:
        return ("مفيش متابعات.\n"
                "اكتب: «بلغني لما سامسونج 65 ينزل تحت 25000»")
    lines = ["👀 متابعاتك (%s):" % _ar(len(items))]
    for n, it in enumerate(items, 1):
        lines.append("%s. %s — تحت %s ج" % (_ar(n), it.get("words"), _fmt_num(it.get("price"))))
    lines.append("")
    lines.append("تشيل واحدة: «شيل متابعة سامسونج»")
    return "\n".join(lines)


def watch_remove(raw):
    data = _watch_load()
    raw = (raw or "").strip()
    if not raw:
        return False
    toks = _tokens(raw)
    keep, removed = [], None
    for it in data["items"]:
        it_toks = _tokens(it.get("words") or "")
        if it.get("id") == raw or (toks and (toks <= it_toks or it_toks <= toks)):
            removed = it
            continue
        keep.append(it)
    if not removed:
        return False
    data["items"] = keep
    _watch_save(data)
    return True


def _item_key(it):
    return _asin(it.get("url") or "") or re.sub(
        r"[^\w\u0600-\u06FF]+", "", (it.get("title") or "").lower())[:40]


def watch_hits():
    """[(watch, item, key)] - cheapest offer at or under his number, once each."""
    out = []
    data = _watch_load()
    if not data["items"]:
        return out
    items = deal_items(24 * 7, "offer", across=False)
    for w in data["items"]:
        wt = _tokens(w.get("words") or "")
        if not wt:
            continue
        seen = set(w.get("last_keys") or [])
        if w.get("last_pid"):
            seen.add(w["last_pid"])
        floor = w.get("alerted_price")
        best = None
        for it in items:
            if not it.get("price"):
                continue
            shared = wt & _tokens(it["title"])
            if not shared or len(shared) / float(len(wt)) < 0.6:
                continue
            if it["price"] > float(w.get("price") or 0):
                continue
            if _item_key(it) in seen:
                continue
            if floor is not None and it["price"] >= float(floor) - 0.001:
                continue  # already told him at this price or lower
            if not best or it["price"] < best[0]["price"]:
                best = (it, _item_key(it))
        if best:
            out.append((w, best[0], best[1]))
    return out


def watch_mark(watch_id, key, price=None):
    data = _watch_load()
    for it in data["items"]:
        if it.get("id") == watch_id:
            keys = [k for k in (it.get("last_keys") or []) if k != key]
            keys.append(key)
            it["last_keys"] = keys[-25:]
            it["last_pid"] = key
            if price is not None:
                it["alerted_price"] = price
    _watch_save(data)


async def watch_check(app):
    """DM him once per new drop, never the same offer twice."""
    bot = getattr(app, "bot", None)
    if bot is None and hasattr(app, "send_message"):
        bot = app  # a Bot works too
    if bot is None:
        return 0
    st = await asyncio.to_thread(deal_state)
    owner = st.get("owner")
    if not owner:
        return 0
    if not await asyncio.to_thread(st_on, int(owner), "watch"):
        return 0
    hits = await asyncio.to_thread(watch_hits)
    sent = 0
    for w, it, key in hits:
        text = ("🔔 %s نزل تحت %s ج\nالسعر دلوقتي: %s ج — من %s"
                % (w.get("words"), _fmt_num(w.get("price")),
                   _fmt_num(it["price"]), (it.get("src") or "")[:30]))
        if it.get("url"):
            text += "\n" + it["url"]
        try:
            await bot.send_message(owner, text)
            await asyncio.to_thread(watch_mark, w.get("id"), key, it.get("price"))
            sent += 1
        except Exception as e:  # noqa: BLE001
            log.warning("watch alert failed: %s", e)
    return sent


async def on_group_msg(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """A message in one of his groups: store offers, never reply."""
    msg = update.message
    chat = update.effective_chat
    if msg is None or chat is None:
        return
    text = (msg.text or msg.caption or "").strip()
    if not text:
        return
    sender = ""
    try:
        sender = (msg.from_user.full_name or "") if msg.from_user else ""
    except Exception:  # noqa: BLE001
        sender = ""
    try:
        await asyncio.to_thread(group_store, chat.id, chat.title, text, sender)
    except Exception as e:  # noqa: BLE001
        log.warning("group capture failed: %s", e)
    owner = await asyncio.to_thread(_owner_uid)
    if not owner or not await asyncio.to_thread(st_on, owner, "group_reply"):
        return
    low = text.casefold()
    if "يا بوت" not in low[:24]:
        return
    try:
        await msg.reply_text("وصلني وحفظته 📥")
    except Exception as e:  # noqa: BLE001
        log.warning("group reply failed: %s", e)
    return


async def show_digest(update, ctx, kind="offer", page=0):
    """One screen of the digest, with the المزيد button when there is more."""
    msg = update.callback_query.message if update.callback_query else update.effective_message
    text, pages, page = await asyncio.to_thread(
        deal_page, 24, kind, page, await asyncio.to_thread(st_page, update.effective_user.id))
    if not text:
        empty = ("مفيش عروض متسجلة في آخر ٢٤ ساعة.\n"
                 "ضيفني في جروبات العروض، وخد بالك إني بقرا الرسايل الجديدة بس.")
        await msg.reply_text(empty, reply_markup=kb_prices())
        return
    kb = kb_digest(kind, page, pages)
    if update.callback_query is not None:
        try:
            await msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
            return
        except Exception as e:  # noqa: BLE001
            log.warning("digest edit failed: %s", e)
    await msg.reply_text(text, reply_markup=kb, parse_mode="HTML")


async def do_compare(update, ctx, query=""):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    q = (query or "").strip()
    if not q or q in ("ده", "دي", "دى", "كده", "هو"):
        rep = getattr(update.message, "reply_to_message", None) if update.message else None
        if rep is not None:
            q = (rep.text or rep.caption or "").strip()
        if not q:
            ctx.user_data["await"] = "cmp"
            await msg.reply_text(
                "ابعتلي اسم المنتج زي «قارن سامسونج 65»، أو اعمل reply على بوست العرض "
                "واكتب «قارن ده».")
            return
    text = await asyncio.to_thread(compare_text, q)
    if not text:
        await msg.reply_text(
            "مفيش عرض متخزن فيه «%s».\n"
            "جرّب كلمة أقل (اسم الماركة بس)، أو استنى لما ينزل عرض بيه." % q[:40],
            reply_markup=kb_prices())
        return
    await msg.reply_text(text, reply_markup=kb_prices())


async def do_watch_add(update, ctx, words, price_raw):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    price = _num(price_raw)
    if not words or not price:
        await msg.reply_text("اكتب: «بلغني لما سامسونج 65 ينزل تحت 25000»")
        return
    ent, is_new = await asyncio.to_thread(watch_add, words.strip(), price)
    verb = "سجلت" if is_new else "حدّثت"
    await msg.reply_text(
        "%s متابعة: «%s» تحت %s ج.\n"
        "هبعتلك أول ما ينزل السعر تحت الرقم ده، مرة واحدة لكل عرض."
        % (verb, ent["words"], _fmt_num(price)), reply_markup=kb_prices())


async def do_watch_list(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    await msg.reply_text(await asyncio.to_thread(watch_list_text), reply_markup=kb_prices())


async def do_watch_remove(update, ctx, raw):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    ok = await asyncio.to_thread(watch_remove, raw)
    if not ok:
        await msg.reply_text("مفيش متابعة بالاسم ده. اكتب «متابعاتي» تشوفهم.",
                             reply_markup=kb_prices())
        return
    await msg.reply_text("شلتها ✅\n\n" + await asyncio.to_thread(watch_list_text),
                         reply_markup=kb_prices())


async def deals_tick(app):
    """One pass over his saved price watches."""
    try:
        await watch_check(app)
    except Exception as e:  # noqa: BLE001
        log.warning("watch check: %s", e)


async def deals_loop(app):
    await asyncio.sleep(90)
    while True:
        try:
            await deals_tick(app)
        except Exception as e:  # noqa: BLE001
            log.warning("deals loop: %s", e)
        await asyncio.sleep(600)


# --------------------------------------------------------------------------
# tool handlers
# --------------------------------------------------------------------------
def _pile(ctx):
    return ctx.user_data.setdefault("scan", [])


def _pdfpile(ctx):
    return ctx.user_data.setdefault("pdfpile", [])


async def on_pdf(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """A PDF he sent: keep it, offer page rendering or merging."""
    msg = update.message
    doc = msg.document
    size = getattr(doc, "file_size", 0) or 0
    if size > MAX_IN:
        await msg.reply_text("الـ PDF أكبر من 20 ميجا، وتيليجرام مش بيسمحلي أسحبه.")
        return
    status = await msg.reply_text("بستلم الـ PDF... 📄")
    d = _scan_dir(update.effective_user.id)
    path = os.path.join(d, "pdf_%d.pdf" % int(time.time() * 1000))
    try:
        f = await doc.get_file()
        await save_api_file(f, path)
    except Exception as e:  # noqa: BLE001
        log.warning("pdf download failed: %s", e)
        await edit_status(status, "مش قادر أسحب الملف. جرّب تبعته تاني.")
        return
    pile = _pdfpile(ctx)
    if len(pile) >= 10:
        pile.pop(0)
    pile.append(path)
    try:
        pages = await asyncio.to_thread(pdf_pages, path)
    except Exception:  # noqa: BLE001
        pages = 0
    await edit_status(status, "وصل ✅ %d صفحة — الحجم %s\nعندك %d ملف في القائمة."
                      % (pages, mb(size), len(pile)))
    await msg.reply_text("اختار:", reply_markup=kb_pdf())


async def do_pdf2img(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    pile = _pdfpile(ctx)
    if not pile:
        await msg.reply_text("ابعتلي ملف PDF الأول.")
        return
    status = await msg.reply_text("بحوّل الصفحات لصور... 🖼️")
    d = _scan_dir(update.effective_user.id)
    try:
        async with JOB_LOCK:
            outs, total = await asyncio.to_thread(pdf_to_images, pile[-1], d)
    except Exception as e:  # noqa: BLE001
        log.exception("pdf2img failed")
        await edit_status(status, "مش قادر أقرا الـ PDF ده.")
        return
    await edit_status(status, "الصور جاهزة ✅ (%d من %d صفحة)" % (len(outs), total))
    for p in outs[:8]:
        try:
            with open(p, "rb") as fh:
                await msg.reply_document(document=fh, filename=os.path.basename(p))
        except Exception as e:  # noqa: BLE001
            log.warning("page send failed: %s", e)
            break
    if total > 8:
        import zipfile

        z = os.path.join(d, "pdf_pages_%d.zip" % int(time.time()))
        with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in outs:
                zf.write(p, os.path.basename(p))
        with open(z, "rb") as fh:
            await msg.reply_document(document=fh, filename="pages.zip",
                                     caption="باقي الصفحات في ملف مضغوط")


async def do_mergepdf(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    pile = _pdfpile(ctx)
    if len(pile) < 2:
        await msg.reply_text("محتاج ملفين PDF على الأقل. ابعت التاني وأنا أدمجهم.")
        return
    status = await msg.reply_text("بدمج الملفات... 📎")
    out = os.path.join(_scan_dir(update.effective_user.id), "merged_%d.pdf" % int(time.time()))
    try:
        async with JOB_LOCK:
            await asyncio.to_thread(pdf_merge, pile, out)
        pages = await asyncio.to_thread(pdf_pages, out)
    except Exception as e:  # noqa: BLE001
        log.exception("merge failed")
        await edit_status(status, "الدمج فشل. جرّب تاني.")
        return
    size = os.path.getsize(out)
    if size > MAX_OUT:
        await edit_status(status, "الملف المدموج %s وأكبر من حد تيليجرام (50 ميجا)." % mb(size))
        return
    with open(out, "rb") as fh:
        await msg.reply_document(document=fh, filename="merged.pdf",
                                 caption="📎 %d ملف — %d صفحة — %s" % (len(pile), pages, mb(size)))
    await edit_status(status, "خلص ✅")


async def do_imgcompress(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    pile = _pile(ctx)
    if not pile:
        await msg.reply_text("ابعتلي صورة الأول.")
        return
    src = pile[-1]
    out = os.path.join(_scan_dir(update.effective_user.id), "small_%d.jpg" % int(time.time()))
    try:
        async with JOB_LOCK:
            await asyncio.to_thread(img_compress, src, out)
    except Exception as e:  # noqa: BLE001
        log.exception("image compress failed")
        await msg.reply_text("مش قادر أضغط الصورة دي.")
        return
    before, after = os.path.getsize(src), os.path.getsize(out)
    with open(out, "rb") as fh:
        await msg.reply_document(document=fh, filename="small.jpg",
                                 caption="🗜️ %s ← %s" % (mb(after), mb(before)))


async def do_collage(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    pile = _pile(ctx)
    if len(pile) < 2:
        await msg.reply_text("ابعت صورتين على الأقل عشان أعمل كولاج.")
        return
    out = os.path.join(_scan_dir(update.effective_user.id), "collage_%d.jpg" % int(time.time()))
    status = await msg.reply_text("بعمل الكولاج... 🖼️")
    try:
        async with JOB_LOCK:
            await asyncio.to_thread(make_collage, pile[:9], out)
    except Exception as e:  # noqa: BLE001
        log.exception("collage failed")
        await edit_status(status, "الكولاج فشل. جرّب صور تانية.")
        return
    await edit_status(status, "جاهز ✅")
    with open(out, "rb") as fh:
        await msg.reply_document(document=fh, filename="collage.jpg",
                                 caption="🖼️ كولاج %d صورة" % min(len(pile), 9))


async def do_fmt_menu(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    m = ctx.user_data.get("media")
    if not m:
        await msg.reply_text("ابعتلي ملف صوت أو فيديو الأول.")
        return
    if m["kind"] == "video":
        await msg.reply_text("تحوّله لإيه؟", reply_markup=kb_formats_video())
    else:
        await msg.reply_text("تحوّله لإيه؟", reply_markup=kb_formats_audio())


async def do_convert(update, ctx, fmt):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    m = ctx.user_data.get("media")
    if not m:
        await msg.reply_text("ابعتلي الملف الأول.")
        return
    out = os.path.join(os.path.dirname(m["path"]), "conv_%d.%s" % (int(time.time()), fmt))
    status = await msg.reply_text("بحوّل لـ %s... ⏳" % fmt.upper())
    try:
        async with JOB_LOCK:
            await ff(*convert_cmd(m["path"], out, fmt, m["kind"]))
    except Exception as e:  # noqa: BLE001
        log.warning("convert failed: %s", e)
        await edit_status(status, "التحويل فشل. الصيغة دي ممكن مش مناسبة للملف ده.")
        return
    if not os.path.exists(out) or os.path.getsize(out) == 0:
        await edit_status(status, "التحويل طلع ملف فاضي. جرّب صيغة تانية.")
        return
    size = os.path.getsize(out)
    if size > MAX_OUT:
        await edit_status(status, "الناتج %s وأكبر من حد تيليجرام (50 ميجا)." % mb(size))
        return
    await edit_status(status, "جاهز ✅")
    with open(out, "rb") as fh:
        await msg.reply_document(document=fh, filename=os.path.basename(out),
                                 caption="🔁 %s — %s" % (fmt.upper(), mb(size)))


async def do_info_any(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    m = ctx.user_data.get("media")
    target = None
    if m and os.path.exists(m["path"]):
        target = m["path"]
    elif _pdfpile(ctx):
        target = _pdfpile(ctx)[-1]
    elif _pile(ctx):
        target = _pile(ctx)[-1]
    if not target:
        await msg.reply_text("ابعتلي أي ملف الأول وأنا أقولك كل حاجة عنه.")
        return
    text = await file_report(target)
    await msg.reply_text(text)


async def do_qr_text(update, ctx, text):
    out = os.path.join(_scan_dir(update.effective_user.id), "qr_%d.png" % int(time.time()))
    try:
        await asyncio.to_thread(make_qr, text, out)
    except Exception as e:  # noqa: BLE001
        log.exception("qr failed")
        await update.message.reply_text("مش قادر أعمل QR للنص ده.")
        return
    with open(out, "rb") as fh:
        await update.message.reply_photo(photo=fh, caption="🔳 " + text[:100])


async def do_tr_text(update, ctx, text):
    status = await update.message.reply_text("بترجم... 🔤")
    try:
        out, src = await asyncio.to_thread(translate_text, text, "en" if AR_RE.search(text) else "ar")
    except Exception as e:  # noqa: BLE001
        log.warning("translate failed: %s", e)
        await edit_status(status, "الترجمة مش شغالة دلوقتي. جرّب تاني.")
        return
    await edit_status(status, "%s\n\n(من %s)" % (out, src))


async def do_write_text(update, ctx, text):
    pile = _pile(ctx)
    if not pile:
        await update.message.reply_text("ابعتلي الصورة الأول.")
        return
    out = os.path.join(_scan_dir(update.effective_user.id), "written_%d.jpg" % int(time.time()))
    try:
        async with JOB_LOCK:
            await asyncio.to_thread(write_on_image, pile[-1], out, text)
    except Exception as e:  # noqa: BLE001
        log.exception("write on image failed")
        await update.message.reply_text("مش قادر أكتب على الصورة دي.")
        return
    with open(out, "rb") as fh:
        await update.message.reply_photo(photo=fh, caption="✏️ " + text[:80])


async def on_tool(update, ctx, data):
    """One dispatcher for the x:* buttons."""
    parts = data.split(":")
    act = parts[1] if len(parts) > 1 else ""
    msg = update.callback_query.message if update.callback_query else update.effective_message
    if act == "scanhint":
        await msg.reply_text("صوّر الورقة وابعتها، وأنا أعدّلها وأعملها PDF.")
        return
    if act == "linkhint":
        await msg.reply_text("ابعت أي لينك في رسالة، وأنا أنزّل الفيديو أو الصوت منه.")
        return
    if act == "pdf2img":
        await do_pdf2img(update, ctx)
        return
    if act == "mergepdf":
        await do_mergepdf(update, ctx)
        return
    if act == "pdfclear":
        ctx.user_data["pdfpile"] = []
        await msg.reply_text("مسحت قايمة الـ PDF. ابعت ملف جديد.")
        return
    if act == "imgcompress":
        await do_imgcompress(update, ctx)
        return
    if act == "collage":
        await do_collage(update, ctx)
        return
    if act == "fmtmenu":
        if parts[2:3] == ["a"]:
            await msg.reply_text("اختار الصيغة اللي تحبها:", reply_markup=kb_formats_audio())
        else:
            await msg.reply_text("اختار الصيغة اللي تحبها:", reply_markup=kb_formats_video())
        return
    if act == "fmt":
        if len(parts) > 2:
            await do_convert(update, ctx, parts[2])
        else:
            await do_fmt_menu(update, ctx)
        return
    if act == "info":
        await do_info_any(update, ctx)
        return
    if act == "qr":
        ctx.user_data["await"] = "qr"
        await msg.reply_text("ابعت اللينك أو النص وأنا أعملك QR كود.")
        return
    if act == "tr":
        ctx.user_data["await"] = "tr"
        await msg.reply_text("ابعت النص العربي وأنا أترجمه إنجليزي (أو العكس).")
        return
    if act == "write":
        if not _pile(ctx):
            await msg.reply_text("ابعتلي الصورة الأول، وبعدين اضغط الزرار تاني.")
            return
        ctx.user_data["await"] = "write"
        await msg.reply_text("اكتب الكلام اللي عايزه يظهر على الصورة.")
        return
    if act == "img":
        await do_gen_image(update, ctx)
        return
    if act == "frames":
        if len(parts) > 2:
            await do_frames(update, ctx, float(parts[2]))
        else:
            await msg.reply_text("كل كام ثانية تحب أطلّع إطار؟", reply_markup=kb_frames())
        return
    if act == "slideshow":
        await msg.reply_text("كل صورة تظهر كام ثانية؟", reply_markup=kb_slide())
        return
    if act == "slide":
        await do_slideshow(update, ctx, float(parts[2]) if len(parts) > 2 else 3)
        return
    if act == "revprompt":
        await do_reverse_prompt(update, ctx)
        return
    if act == "imgtr":
        await do_img_translate(update, ctx)
        return
    if act == "tablecsv":
        await do_table_csv(update, ctx)
        return
    if act == "archive":
        await msg.reply_text("الأرشيف محفوظ في مساحة البوت الدائمة.",
                             reply_markup=kb_archive())
        return
    if act in ("archsave", "archlist"):
        await do_archive(update, ctx, act)
        return
    if act == "xlsx":
        path = _xl_path(ctx)
        if not path:
            await msg.reply_text("ابعتلي ملف إكسل (.xlsx) الأول وأنا أعدّله.")
            return
        await msg.reply_text("اختار:", reply_markup=kb_xlsx())
        return
    if act == "calc":
        ctx.user_data["await"] = "calc"
        await msg.reply_text(
            "ابعت الحساب أو الكلام. أمثلة:\n"
            "• 100 usd to egp\n• 5 km to mile\n• 30 c to f\n"
            "• أو أي نص وأنا أعدّ كلماته.")
        return
    if act == "tts":
        if len(parts) > 2:
            ctx.user_data["tts_rate"] = int(parts[2])
            await msg.reply_text("تمام، السرعة اتظبطت. ابعت الكلام.")
            return
        await msg.reply_text("اختار سرعة الكلام والصوت:", reply_markup=kb_tts_rates())
        return
    await msg.reply_text("الزرار ده مش متاح دلوقتي.")


# --------------------------------------------------------------------------
# handlers
# --------------------------------------------------------------------------
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(MENU_TEXTS["main"], reply_markup=kb_main())
    await update.message.reply_text(HELP_TEXT, parse_mode="Markdown")


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT, parse_mode="Markdown")


async def cmd_menu(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(MENU_TEXTS["main"], reply_markup=kb_main())


async def cmd_voice(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data["voice"] = "m" if ctx.user_data.get("voice", "f") == "f" else "f"
    which = "شاكر (راجل)" if ctx.user_data["voice"] == "m" else "سلمى (بنت)"
    await update.message.reply_text(f"تمام، الصوت بقى {which}. ابعتلي أي كلام عربي.")


async def on_media(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    att = None
    kind = "video"
    if msg.video:
        att, kind = msg.video, "video"
    elif msg.video_note:
        att, kind = msg.video_note, "video"
    elif msg.audio:
        att, kind = msg.audio, "audio"
    elif msg.voice:
        att, kind = msg.voice, "audio"
    elif msg.document:
        att = msg.document
        mime = (att.mime_type or "").lower()
        kind = "video" if mime.startswith("video") else "audio" if mime.startswith("audio") else "video"
    if att is None:
        return

    size = getattr(att, "file_size", 0) or 0
    if size > MAX_IN:
        await msg.reply_text(
            f"الملف ده {mb(size)}، وأنا مش أقدر أسحبه من تيليجرام لأنه أكبر من 20 ميجا.\n\n"
            "حل سريع: افتح الفيديو في أي برنامج قص على الموبايل وطلّع الجزء اللي عايزه "
            "(دقيقة أو دقيقتين)، وبعدين ابعتهولي. أو لو ملف صوت، حوّله MP3 بجودة أقل "
            "عشان يصغر.\n\n"
            "الـ 20 ميجا دي حدود تيليجرام للبوتات، مش حدود البوت بتاعي."
        )
        return

    await ctx.bot.send_chat_action(msg.chat_id, ChatAction.UPLOAD_DOCUMENT)
    status = await msg.reply_text("بستلم الملف... ⏳")
    user_dir = os.path.join(WORK, str(update.effective_user.id))
    os.makedirs(user_dir, exist_ok=True)
    name = getattr(att, "file_name", None) or f"{kind}_{int(time.time())}"
    ext = os.path.splitext(name)[1] or (".mp4" if kind == "video" else ".mp3")
    path = os.path.join(user_dir, f"in_{int(time.time())}{ext}")
    try:
        tg_file = await att.get_file()
        await save_api_file(tg_file, path)
    except Exception as e:
        log.exception("download failed")
        log.warning("download from telegram failed: %s", e)
        await edit_status(status, "مش قادر أسحب الملف من تيليجرام. جرّب تبعته تاني.")
        return

    info = await probe(path)
    ctx.user_data["media"] = {
        "path": path,
        "kind": kind,
        "dur": info["duration"],
        "w": info["width"],
        "h": info["height"],
    }
    ctx.user_data["await"] = None
    dur = hms(info["duration"]) if info["duration"] else "؟"
    await edit_status(status, f"وصل ✅ المدة {dur} — الحجم {mb(size)}\nاختار عايز تعمل إيه:")
    await msg.reply_text("اختار من الأزرار:", reply_markup=kb_video() if kind == "video" else kb_audio())


async def do_info(update, ctx):
    m = ctx.user_data.get("media") or {}
    if not m:
        return
    info = await probe(m["path"])
    lines = [
        "*معلومات الملف*",
        f"• المدة: {hms(info['duration'])}",
        f"• الحجم: {mb(info['size'])}",
    ]
    if info["width"]:
        lines.append(f"• الفيديو: {info['vcodec'] or '؟'} — {info['width']}×{info['height']}")
    if info["acodec"]:
        lines.append(f"• الصوت: {info['acodec']}")
    text = "\n".join(lines)
    await update.effective_message.reply_text(text, parse_mode="Markdown")


async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    # ack first, before a single line of work: Telegram wants it within seconds of
    # the tap, and a late or duplicate answer must not stop the button working
    await ack(q)
    data = q.data or ""
    m = ctx.user_data.get("media")
    msg = q.message

    if data.startswith("help:"):
        if data.split(":")[1] == "cmds":
            await msg.reply_text(CMDS_TEXT, reply_markup=kb_menu_help())
            return
        await msg.reply_text(HELP_TEXT, reply_markup=kb_menu_help())
        return

    if data.startswith("wb:"):
        act = data.split(":")[1]
        if act == "cancel":
            await msg.reply_text("تمام، سيبته.", reply_markup=kb_sheets())
            return
        if act == "del":
            await do_wb_del(update, ctx, data.split(":", 2)[2])
            return
        await msg.reply_text("الزرار ده مش متاح.")
        return

    if data.startswith("mz:"):
        act = data.split(":")[1]
        if act == "list":
            await do_wb_list(update, ctx)
            return
        if act == "new":
            await do_wb_new(update, ctx, None)
            return
        if act == "delask":
            await do_wb_del_ask(update, ctx, None)
            return
        if act == "stock":
            await do_mz_stock(update, ctx)
            return
        if act == "buy":
            await do_mz_buy(update, ctx)
            return
        if act == "set":
            await do_mz_set(update, ctx, None)
            return
        if act == "file":
            await do_mz_file(update, ctx)
            return
        if act in ("reset", "delask"):
            await do_wb_del_ask(update, ctx, None)
            return
        await msg.reply_text("الزرار ده مش متاح.")
        return

    if data.startswith("ttsv:"):
        ctx.user_data["voice"] = data.split(":")[1]
        which = "شاكر (راجل)" if ctx.user_data["voice"] == "m" else "سلمى (بنت)"
        await msg.reply_text(f"تمام، الصوت بقى {which}. ابعتلي الكلام.")
        return

    if data == "menu:settings" or data.startswith("set:"):
        await on_setting(update, ctx, data)
        return

    if data.startswith("menu:"):
        await show_menu(update, ctx, data.split(":")[1])
        return

    if data.startswith("x:"):
        await on_tool(update, ctx, data)
        return

    if data.startswith("deals:"):
        act = data.split(":")[1]
        if act == "pg":
            parts = data.split(":")
            kind = "offer" if len(parts) > 2 and parts[2] == "offer" else "offer"
            page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            await show_digest(update, ctx, kind, page)
            return
        if act == "compare":
            await do_compare(update, ctx, "")
            return
        if act == "watch":
            await do_watch_list(update, ctx)
            return
        await msg.reply_text("الزرار ده مش متاح.")
        return

    if data.startswith("ai:"):
        if not await asyncio.to_thread(st_on, update.effective_user.id, "ai"):
            await msg.reply_text("الذكاء الاصطناعي مقفول في الإعدادات ⚙️ — افتح «الإعدادات» وشغّله.",
                                 reply_markup=kb_main())
            return
        act = data.split(":")[1]
        if act == "script":
            ctx.user_data["await"] = "script"
            await msg.reply_text("اكتبلي فكرة الفيديو في سطر، وأنا أكتب السكريبت والهوك والوصف والهاشتاجات.")
            return
        if act == "sum":
            await do_summary(update, ctx)
            return
        if act == "letter":
            ctx.user_data["await"] = "letter"
            await msg.reply_text(
                "اكتبلي نوع الخطاب والتفاصيل في سطر واحد. مثال:\n"
                "«طلب إجازة ٣ أيام من ١٠ ديسمبر بسبب ظروف عائلية»\n"
                "أو «مذكرة للمدير عن تأخير تسليم تقرير المخزون»")
            return
        if act == "sheet":
            ctx.user_data["await"] = "sheetq"
            await msg.reply_text("اكتب سؤالك عن الشيت. مثال: «إجمالي المبيعات كام؟» أو «مين أكبر عميل؟»")
            return
        if act == "channel":
            ctx.user_data["await"] = "channel"
            await msg.reply_text(
                "اكتبلي موضوع الحلقة في سطر. مثال: «أدوات AI مجانية بتحوّل صورك لفيديو»\n"
                "وأنا أرجّعلك رسالة واحدة فيها: العنوان، الهوك، السكريبت، برومت الصورة، الكابشن، والهاشتاجات.")
            return
        if act == "aivid":
            if not hf_ready():
                await msg.reply_text(
                    "مسار فيديو الـAI محتاج مفتاح Hugging Face (HF_TOKEN) في إعدادات الهوست.\n"
                    "لحد ما يتحط، استخدم «🎬 فيديو 9:16» من صورك — شغال من غير أي مفتاح.")
                return
            ctx.user_data["await"] = "aivid"
            await msg.reply_text(
                "اكتب فكرة الفيديو بالعربي في سطر، وأنا أحوّلها لبرومت إنجليزي وأولّد الفيديو.\n"
                "مثال: «محل بقالة بالليل ولافتة نيون بتنوّر»")
            return
        if act == "chat":
            ctx.user_data["await"] = "chat"
            await msg.reply_text("اتفضل، اسألني أي حاجة 💬")
            return
        if act == "retry":
            parts = data.split(":")
            await do_ai_retry(update, ctx, parts[2] if len(parts) > 2 else "")
            return
        await msg.reply_text("الزرار ده مش متاح.", reply_markup=kb_ai_menu())
        return

    if data.startswith("vid:"):
        what = data.split(":")[1]
        if what == "go":
            await do_photo_video(update, ctx)
            return
        if what == "cap":
            ctx.user_data["await"] = "vidcap"
            await msg.reply_text("اكتب الكابشن اللي عايزه يظهر على الفيديو.")
            return
        if what == "audio":
            ctx.user_data["await"] = "vidaudio"
            await msg.reply_text("ابعت ملف صوت أو أغنية، وأنا أحطها على الفيديو.")
            return
        if what == "clear":
            ctx.user_data["photos_raw"] = []
            ctx.user_data["vid_caption"] = ""
            await msg.reply_text("مسحت الصور. ابعت صور جديدة.")
            return
        await msg.reply_text("الزرار ده مش متاح.")
        return

    if data.startswith("rev:"):
        what = data.split(":")[1]
        if what == "again":
            await do_reverse_prompt(update, ctx)
            return
        if what == "copy":
            rev = ctx.user_data.get("rev") or {}
            if not rev.get("prompt"):
                await msg.reply_text("ابعتلي الصورة الأول.")
                return
            await msg.reply_text("<code>%s</code>" % _esc(rev["prompt"])[:3000],
                                 parse_mode="HTML")
            return
        if what == "new":
            ctx.user_data["await"] = None
            await msg.reply_text("ابعتلي الصورة اللي عايز برومبتها.")
            return
        await msg.reply_text("الزرار ده مش متاح.")
        return

    if data.startswith("xl:"):
        parts = data.split(":")
        if parts[1] == "pick":
            await do_xl_pick(update, ctx, parts[2] if len(parts) > 2 else "")
            return
        if parts[1] == "go":
            await do_xl_go(update, ctx)
            return
        if parts[1] == "menu":
            await do_xl_tool(update, ctx, "pick")
            return
        await do_xl_tool(update, ctx, parts[1])
        return

    if data.startswith("arc:get:"):
        name = data[len("arc:get:"):]
        path = os.path.join(_arc_dir(update.effective_user.id), os.path.basename(name))
        if not os.path.exists(path):
            await msg.reply_text("الملف ده مش موجود في الأرشيف.")
            return
        with open(path, "rb") as fh:
            await msg.reply_document(document=fh, filename=os.path.basename(path))
        return

    if data.startswith("img:"):
        parts = data.split(":")
        if parts[1] == "style" and len(parts) > 2:
            ctx.user_data["img_style"] = parts[2]
            await do_gen_image(update, ctx)
            return
        if parts[1] == "size" and len(parts) > 2:
            ctx.user_data["img_size"] = int(parts[2])
            await do_gen_image(update, ctx)
            return
        if parts[1] == "again":
            await do_gen_image(update, ctx)
            return
        if parts[1] == "crop":
            src_path = ctx.user_data.get("img_path")
            if not src_path or not os.path.exists(src_path):
                await msg.reply_text("ابعتلي الوصف تاني وأنا أعمل صورة جديدة.")
                return
            out = src_path.replace(".jpg", "_crop.jpg")
            try:
                await asyncio.to_thread(crop_bottom, src_path, out)
            except Exception:  # noqa: BLE001
                await msg.reply_text("مش قادر أقص الصورة.")
                return
            ctx.user_data["img_path"] = out
            with open(out, "rb") as fh:
                await msg.reply_photo(photo=fh, caption="✂️ من غير اللوجو", reply_markup=kb_gen())
            return
        await msg.reply_text("الزرار ده مش متاح.")
        return

    if data.startswith("scan:"):
        act = data.split(":")[1]
        if act == "pdf":
            await do_scan_pdf(update, ctx)
        elif act == "txt":
            await do_scan_text(update, ctx)
        else:
            ctx.user_data["scan"] = []
            await msg.reply_text("مسحت الصفحات. ابعت أول صورة.")
        return

    if data.startswith("fm:"):
        await on_fm(update, ctx, data)
        return

    if data.startswith("pl:"):
        parts = data.split(":")
        pj = parts[1] if len(parts) > 1 else ""
        pact = parts[2] if len(parts) > 2 else "v"
        if pact == "n":
            n = await asyncio.to_thread(st_cycle_pl, update.effective_user.id)
            await playlist_card(update, ctx, ctx.user_data.get("link") or {}, msg, pj)
            return
        await do_playlist(update, ctx, "a" if pact == "a" else "v", jid=pj)
        return

    if data.startswith("lnk:"):
        parts = data.split(":")
        if len(parts) >= 3:
            await do_link_download(update, ctx, parts[2], jid=parts[1])
        else:
            await do_link_download(update, ctx, parts[1])
        return

    if data.startswith("job:"):
        parts = data.split(":")
        act = parts[1] if len(parts) > 1 else ""
        jid = parts[2] if len(parts) > 2 else ""
        job = job_get(jid)
        if act == "x":
            if await job_cancel(jid):
                await edit_status(msg, "اتلغى ✖️ — ابعت اللينك تاني وقت ما تحب.",
                                  markup=kb_job_retry(jid))
            else:
                await edit_status(msg, "التنزيل ده خلص خلاص ✅")
            return
        if act == "again" and job:
            await do_link_download(update, ctx, job.get("want") or "v", jid=jid)
            return
        await msg.reply_text("ابعتلي اللينك تاني وأنا أنزّله.")
        return

    if not m:
        await msg.reply_text("ابعتلي الملف الأول وبعدين اختار.")
        return

    if data == "op:info":
        await do_info(update, ctx)
        return
    if data == "op:aspect":
        await msg.reply_text("اختار المقاس:", reply_markup=kb_aspect())
        return
    if data == "op:speed":
        await msg.reply_text("اختار السرعة:", reply_markup=kb_speed())
        return
    if data == "op:rotate":
        await msg.reply_text("اختار زاوية التدوير:", reply_markup=kb_rotate())
        return
    if data == "op:gif":
        await msg.reply_text("الـ GIF هيبقى من أول الفيديو. اختار المدة:", reply_markup=kb_gif())
        return
    if data == "op:trim":
        ctx.user_data["await"] = "trim"
        await msg.reply_text(
            "ابعتلي الوقت بالشكل ده: `من-إلى` مثال: `0:05-0:20`\n"
            "أو اختار من الأزرار:",
            parse_mode="Markdown",
            reply_markup=kb_trim_quick(),
        )
        return
    if data == "op:frame":
        ctx.user_data["await"] = "frame"
        await msg.reply_text("ابعتلي الثانية اللي عايز الصورة عندها (مثال: 3)، أو اكتب 0 لأول لحظة.")
        return
    if data == "op:merge":
        ctx.user_data["await"] = "merge"
        await msg.reply_text("ابعتلي ملف الصوت اللي عايز أدمجه على الفيديو ده.")
        return
    if data.startswith("asp:"):
        ratio = ":".join(data.split(":")[1:])
        await run_op(update, ctx, "aspect", ratio=ratio)
        return
    if data.startswith("spd:"):
        await run_op(update, ctx, "speed", factor=float(data.split(":")[1]))
        return
    if data.startswith("rot:"):
        await run_op(update, ctx, "rotate", deg=int(data.split(":")[1]))
        return
    if data.startswith("gif:"):
        await run_op(update, ctx, "gif", dur=float(data.split(":")[1]))
        return
    if data.startswith("trq:"):
        _, a, b = data.split(":")
        if a == "last":
            start = max(0.0, float(m["dur"]) - float(b))
            dur = float(b)
        else:
            start, dur = float(a), float(b)
        await run_op(update, ctx, "trim", start=start, dur=dur)
        return
    if data.startswith("op:"):
        await run_op(update, ctx, data.split(":", 1)[1])
        return


async def run_op(update, ctx, op, **kw):
    m = ctx.user_data.get("media")
    msg = update.effective_message
    if not m:
        await msg.reply_text("ابعتلي الملف الأول.")
        return
    inp = m["path"]
    kind = m["kind"]
    dur = float(m["dur"] or 0)
    stamp = int(time.time())
    outdir = os.path.dirname(inp)

    heavy = op in {"mp4", "compress", "aspect", "speed", "rotate", "trim", "gif", "merge"}
    if heavy and kind == "video" and dur > VIDEO_MAX_SEC:
        await msg.reply_text(
            f"الفيديو ده {hms(dur)}، وده طويل على السيرفر المجاني (هيفضل يشتغل نص ساعة "
            "وممكن يفصل).\n\n"
            "الأحسن: اقصّه الأول (زرار ✂️ قص) لدقيقة أو دقيقتين، وبعدين اعمل عليه اللي عايزه."
        )
        return

    await ctx.bot.send_chat_action(msg.chat_id, ChatAction.UPLOAD_DOCUMENT)
    status = await msg.reply_text("بشتغل... ⏳ (ممكن ياخد دقيقة)")
    t0 = time.time()

    if op == "mp4":
        out = os.path.join(outdir, f"out_{stamp}.mp4")
        cmd = args_mp4(inp, out)
        as_voice = False
        caption = "اتحوّل لـ MP4 ✅"
    elif op == "mp3":
        out = os.path.join(outdir, f"out_{stamp}.mp3")
        cmd = args_audio(inp, out)
        as_voice, caption = False, "الصوت جاهز MP3 ✅"
    elif op == "wav":
        out = os.path.join(outdir, f"out_{stamp}.wav")
        cmd = args_audio(inp, out, "pcm_s16le", "1536k", ["-ar", "44100"])
        as_voice, caption = False, "اتحوّل لـ WAV ✅"
    elif op == "ogg":
        out = os.path.join(outdir, f"out_{stamp}.ogg")
        cmd = args_audio(inp, out, "libopus", "64k")
        as_voice, caption = False, "اتحوّل لـ OGG ✅"
    elif op == "voice":
        out = os.path.join(outdir, f"out_{stamp}.ogg")
        cmd = args_voice(inp, out)
        as_voice, caption = True, ""
    elif op == "compress":
        out = os.path.join(outdir, f"out_{stamp}.mp4")
        cmd = args_compress(inp, out)
        as_voice, caption = False, "اتضغط ✅"
    elif op == "trim":
        out = os.path.join(outdir, f"out_{stamp}.{'mp4' if kind == 'video' else 'mp3'}")
        cmd = args_trim(inp, out, kw["start"], kw["dur"], kind)
        as_voice, caption = False, f"اتقص ✅ من {hms(kw['start'])} لمدة {hms(kw['dur'])}"
    elif op == "aspect":
        out = os.path.join(outdir, f"out_{stamp}.mp4")
        cmd = args_aspect(inp, out, kw["ratio"])
        as_voice, caption = False, f"المقاس بقى {kw['ratio']} ✅"
    elif op == "speed":
        out = os.path.join(outdir, f"out_{stamp}.{'mp4' if kind == 'video' else 'mp3'}")
        cmd = args_speed(inp, out, kw["factor"])
        as_voice, caption = False, f"السرعة {kw['factor']}x ✅"
    elif op == "frame":
        t = kw.get("t", 1.0)
        out = os.path.join(outdir, f"out_{stamp}.jpg")
        cmd = args_frame(inp, out, t)
        as_voice, caption = False, f"الصورة من الثانية {t} ✅"
    elif op == "gif":
        out = os.path.join(outdir, f"out_{stamp}.gif")
        cmd = args_gif(inp, out, 0, kw.get("dur", 6))
        as_voice, caption = False, "الـ GIF جاهز ✅"
    elif op == "merge":
        out = os.path.join(outdir, f"out_{stamp}.mp4")
        cmd = args_merge(inp, kw["audio"], out)
        as_voice, caption = False, "الصوت اندمج على الفيديو ✅"
    elif op == "mute":
        out = os.path.join(outdir, f"out_{stamp}.mp4")
        cmd = args_mute(inp, out)
        as_voice, caption = False, "اتشال الصوت ✅"
    elif op == "rotate":
        out = os.path.join(outdir, f"out_{stamp}.mp4")
        cmd = args_rotate(inp, out, kw["deg"])
        as_voice, caption = False, f"اتدوّر {kw['deg']}° ✅"
    else:
        await edit_status(status, "الأمر ده مش معروف.")
        return

    async with JOB_LOCK:
        started = time.time()
        try:
            await ff(*cmd)
        except TimeoutError:
            ops_log("op:%s" % op, False, time.time() - t0, "timeout")
            await edit_status(status, "الشغل خد وقت أطول من المسموح والسيرفر وقّفه.\n"
                                      "جرّب مقطع أقصر أو ملف أصغر.")
            return
        except Exception as e:
            log.exception("ffmpeg failed")
            log.warning("ffmpeg refused the file: %s", e)
            ops_log("op:%s" % op, False, time.time() - t0, "ffmpeg")
            await edit_status(status, "الملف ده مش راضي يتقرأ. جرّب صيغة تانية أو ملف أصغر.")
            return
        took = time.time() - started

    if not os.path.exists(out) or os.path.getsize(out) == 0:
        ops_log("op:%s" % op, False, time.time() - t0, "empty output")
        await edit_status(status, "الملف الناتج فاضي — غالباً الصيغة مش مدعومة. جرّب تحوّله MP4 الأول.")
        return
    await edit_status(status, f"خلص في {int(took)} ثانية ✅")
    await send_result(update, out, caption, as_voice=as_voice)
    ops_log("op:%s" % op, True, time.time() - t0)
    if op == "compress":
        await msg.reply_text(f"الأصلي {mb(os.path.getsize(inp))} ← الجديد {mb(os.path.getsize(out))}")


def parse_trim(text, dur):
    t = text.replace("،", "-").replace(" ", "")
    m = re.match(r"^(\d+(?::\d+)?(?:\.\d+)?)[-–](\d+(?::\d+)?(?:\.\d+)?)$", t)
    if not m:
        return None
    def sec(x):
        if ":" in x:
            a, b = x.split(":")
            return int(a) * 60 + float(b)
        return float(x)
    a, b = sec(m.group(1)), sec(m.group(2))
    if b <= a:
        return None
    return a, b - a


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    if not text:
        return
    if update.effective_chat is not None and update.effective_chat.type != "private":
        # groups: capture offers silently, never answer there
        try:
            await on_group_msg(update, ctx)
        except Exception:  # noqa: BLE001
            pass
        return
    try:
        if update.effective_chat is not None and update.effective_chat.type == "private":
            st = await asyncio.to_thread(deal_state)
            if st.get("owner") != update.effective_chat.id:
                st["owner"] = update.effective_chat.id
                await asyncio.to_thread(deal_save_state, st)
    except Exception:  # noqa: BLE001
        pass
    word = text.strip().strip("؟!.").strip()
    low = text.strip()
    if word in ("العروض", "عروض", "قنواتي", "القنوات", "حدّث القنوات", "حدث القنوات"):
        await update.message.reply_text(
            "قسم العروض والقنوات مش موجود في البوت خلاص.\nاكتب /menu تشوف اللي فاضل.")
        return
    if word in ("متابعاتي", "المتابعات", "متابعات"):
        await do_watch_list(update, ctx)
        return
    for pref in ("شيل متابعة", "امسح متابعة", "احذف متابعة", "شيل متابعه"):
        if low.startswith(pref):
            await do_watch_remove(update, ctx, low[len(pref):].strip())
            return
    mw = WATCH_ADD_RX.search(low)
    if mw:
        await do_watch_add(update, ctx, mw.group(1), mw.group(2))
        return
    if low.startswith("بلغني") or low.startswith("بلغنى"):
        await update.message.reply_text(
            "اكتبها بالشكل ده: «بلغني لما سامسونج 65 ينزل تحت 25000»")
        return
    if low.startswith("قارن"):
        await do_compare(update, ctx, low[4:].strip())
        return
    for pref in ("دومين ", "لينك البوت "):
        if low.startswith(pref):
            saved = set_app_base(text[len(pref):])
            if saved:
                await update.effective_message.reply_text("تمام، حفظت لينك البوت: %s" % saved)
            else:
                await update.effective_message.reply_text(
                    "اللينك مش مفهوم. ابعت «دومين https://example.com».")
            return
    if word in ("كوكيز", "الكوكيز", "دخول المواقع", "cookies"):
        await ck_screen(update, ctx)
        return
    if word in ("اختبر الكوكيز", "اختبر الجلسة"):
        await ck_selftest(update, ctx)
        return
    if word in ("الإعدادات", "اعدادات", "إعدادات", "الاعدادات", "settings"):
        await _show_settings(update, ctx)
        return
    if word in ("الشيتاتي", "شيتاتي", "الشيتات", "شيتات"):
        await do_wb_list(update, ctx)
        return
    for pref in ("افتح شيت", "افتح الشيت", "فتح شيت"):
        if low.startswith(pref):
            await do_wb_open(update, ctx, low[len(pref):].strip())
            return
    for pref in ("شيت جديد", "اعمل شيت", "شيت جديد باسم"):
        if low.startswith(pref):
            await do_wb_new(update, ctx, low[len(pref):].strip() or None)
            return
    for pref in ("امسح شيت", "احذف شيت", "شيل شيت", "امسح الشيت"):
        if low.startswith(pref):
            await do_wb_del_ask(update, ctx, low[len(pref):].strip() or None)
            return
    if word in ("المخزن", "مخزوني", "مخزنى", "شغل المخزن"):
        await do_mz_stock(update, ctx)
        return
    if word in ("الناقص", "المطلوب", "اشتري ايه", "اشتري إيه", "هشتري ايه"):
        await do_mz_buy(update, ctx)
        return
    awaiting = ctx.user_data.get("await")
    m = ctx.user_data.get("media")

    if awaiting == "fm_find":
        ctx.user_data["await"] = None
        hits = await asyncio.to_thread(fm_search, update.effective_user.id, text)
        if not hits:
            await update.message.reply_text(
                "مفيش ملف بالاسم ده.\n"
                "جرّب جزء أقصر من الاسم، أو افتح «🗂️ ملفاتي» وتصفح بالتاريخ.",
                reply_markup=kb_fm_home(update.effective_user.id))
            return
        head = ("🔎 لقيت %s ملف:" % _ar(len(hits))) if len(hits) > 1 else "🔎 لقيت ملف واحد:"
        await update.message.reply_text(head, reply_markup=kb_fm_search(hits))
        return

    if awaiting == "fm_rename":
        key = ctx.user_data.get("fm_key") or ""
        ctx.user_data["await"] = None
        ctx.user_data["fm_key"] = None
        ok, note = await asyncio.to_thread(fm_rename, update.effective_user.id, key, text)
        await update.message.reply_text(note, reply_markup=kb_fm_home(update.effective_user.id))
        return

    if awaiting == "trim" and m:
        parsed = parse_trim(text, m["dur"])
        if not parsed:
            await update.message.reply_text("مش فاهم الوقت. اكتبه بالشكل ده: 0:05-0:20")
            return
        ctx.user_data["await"] = None
        await run_op(update, ctx, "trim", start=parsed[0], dur=parsed[1])
        return

    if awaiting == "frame" and m:
        try:
            t = float(text.replace(",", "."))
        except ValueError:
            await update.message.reply_text("اكتب رقم الثانية بس، مثال: 3")
            return
        ctx.user_data["await"] = None
        await run_op(update, ctx, "frame", t=t)
        return

    if awaiting == "merge" and m:
        await update.message.reply_text("لازم تبعتلي ملف صوت. اضغط على 📎 واختار ملف صوتي.")
        return

    if awaiting in ("script", "letter", "sheetq", "channel", "aivid", "chat") and \
            not await asyncio.to_thread(st_on, update.effective_user.id, "ai"):
        ctx.user_data["await"] = None
        await msg.reply_text("الذكاء الاصطناعي مقفول في الإعدادات ⚙️ — افتح «الإعدادات» وشغّله.",
                             reply_markup=kb_main())
        return

    if awaiting == "script":
        ctx.user_data["await"] = None
        await do_script(update, ctx, text)
        return

    if awaiting == "letter":
        ctx.user_data["await"] = None
        await do_letter(update, ctx, text)
        return

    if awaiting == "sheetq":
        ctx.user_data["await"] = None
        await do_sheet_question(update, ctx, text)
        return

    if awaiting == "channel":
        ctx.user_data["await"] = None
        await do_channel(update, ctx, text)
        return

    if awaiting == "aivid":
        ctx.user_data["await"] = None
        await do_hf_video(update, ctx, text)
        return

    if awaiting == "chat":
        ctx.user_data["await"] = None
        await do_chat(update, ctx, text)
        return

    if awaiting == "vidcap":
        ctx.user_data["await"] = None
        ctx.user_data["vid_caption"] = text
        await do_photo_video(update, ctx, caption=text)
        return

    if awaiting == "vidaudio":
        ctx.user_data["await"] = None
        await update.message.reply_text("ابعت الملف الصوتي نفسه (مش نص) وأنا أستخدمه.")
        return

    if awaiting == "xl":
        ctx.user_data["await"] = None
        await do_xl_edit(update, ctx, text)
        return

    if awaiting == "mzqty":
        ctx.user_data["await"] = None
        await do_mz_set(update, ctx, text)
        return

    if awaiting == "wbname":
        ctx.user_data["await"] = None
        await do_wb_new(update, ctx, text)
        return

    if awaiting == "cmp":
        ctx.user_data["await"] = None
        await do_compare(update, ctx, text)
        return

    if awaiting == "calc":
        ctx.user_data["await"] = None
        await do_calc(update, ctx, text)
        return

    if awaiting == "img":
        ctx.user_data["await"] = None
        await do_gen_image(update, ctx, prompt=text)
        return

    if awaiting == "qr":
        ctx.user_data["await"] = None
        await do_qr_text(update, ctx, text)
        return

    if awaiting == "tr":
        ctx.user_data["await"] = None
        await do_tr_text(update, ctx, text)
        return

    if awaiting == "write":
        ctx.user_data["await"] = None
        await do_write_text(update, ctx, text)
        return

    # a link -> download it
    hit = URL_RE.search(text)
    if hit:
        await handle_link(update, ctx, hit.group(0).rstrip(".,،;:)]}>\"'»"))
        return

    # plain text -> text to speech
    if len(text) > 2500:
        await update.message.reply_text("الكلام طويل أوي. قسّمه لجزئين وابعتهم واحد ورا التاني.")
        return
    voice_key = ctx.user_data.get("voice", "f")
    await ctx.bot.send_chat_action(update.effective_chat.id, ChatAction.UPLOAD_VOICE)
    status = await update.message.reply_text("بحوّل الكلام لصوت... 🎙️")
    outdir = os.path.join(WORK, str(update.effective_user.id))
    os.makedirs(outdir, exist_ok=True)
    out = os.path.join(outdir, f"tts_{int(time.time())}.mp3")
    try:
        await tts(text, VOICES[voice_key], out, rate_pct=ctx.user_data.get("tts_rate", 0))
    except Exception as e:
        log.exception("tts failed")
        await edit_status(status, "الصوت مش راضي يتولد دلوقتي. جرّب تاني بعد شوية.")
        return
    if not os.path.exists(out) or os.path.getsize(out) == 0:
        await edit_status(status, "الصوت طلع فاضي. جرّب تاني.")
        return
    await edit_status(status, "الصوت جاهز ✅")
    ctx.user_data["media"] = {"path": out, "kind": "audio", "dur": 0, "w": 0, "h": 0}
    with open(out, "rb") as f:
        await update.message.reply_audio(
            audio=f, title="رسالة صوتية", caption="الصوت جاهز — تقدر تحوّله رسالة صوتية من الزرار تحت",
            reply_markup=kb_after_tts(),
        )


async def on_audio_for_reel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Music or a voice track sent while we wait for the reel's audio."""
    msg = update.message
    att = msg.audio or msg.voice or msg.document
    if att is None:
        return False
    user_dir = _scan_dir(update.effective_user.id)
    os.makedirs(user_dir, exist_ok=True)
    ext = os.path.splitext(getattr(att, "file_name", "") or "")[1] or ".mp3"
    path = os.path.join(user_dir, "reelaudio_%d%s" % (int(time.time()), ext))
    try:
        tg_file = await att.get_file()
        await save_api_file(tg_file, path)
    except Exception as e:  # noqa: BLE001
        log.warning("reel audio download failed: %s", e)
        await msg.reply_text("مش قادر أسحب الملف الصوتي. جرّب تبعته تاني.")
        return True
    ctx.user_data["await"] = None
    ctx.user_data["media"] = {"path": path, "kind": "audio", "dur": 0, "w": 0, "h": 0}
    await msg.reply_text("الصوت اتسجّل 🎵 اضغط الزرار عشان أعمل الفيديو.",
                         reply_markup=kb_vid())
    return True


async def on_audio_for_merge(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Audio sent while we are waiting for a merge track."""
    if ctx.user_data.get("await") != "merge":
        return False
    msg = update.message
    att = msg.audio or msg.voice or msg.document
    if att is None:
        return False
    user_dir = os.path.join(WORK, str(update.effective_user.id))
    os.makedirs(user_dir, exist_ok=True)
    path = os.path.join(user_dir, f"merge_{int(time.time())}.mp3")
    tg_file = await att.get_file()
    await save_api_file(tg_file, path)
    ctx.user_data["await"] = None
    await run_op(update, ctx, "merge", audio=path)
    return True


# --------------------------------------------------------------------------
# health server for Render / pinger
# --------------------------------------------------------------------------
class Health(BaseHTTPRequestHandler):
    """Health check plus one single-use page for pasting a cookie file."""

    def _page(self, html, code=200):
        data = html.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _token(self):
        path = (self.path or "/").split("?")[0]
        if not path.startswith("/secret/"):
            return None
        return path[len("/secret/"):].strip("/")

    def do_GET(self):
        tok = self._token()
        if tok is not None:
            if not _sec_check(tok):
                self._page(CK_PAGE % ('<div class="bad">اللينك ده انتهى أو اتستعمل. '
                                      'ارجع للبوت واطلب لينك جديد.</div>'), 404)
                return
            self._page(ck_page_form(tok))
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_POST(self):
        tok = self._token()
        if tok is None:
            self.send_response(404)
            self.end_headers()
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            n = 0
        if n <= 0 or n > CK_MAX:
            self._page(CK_PAGE % '<div class="bad">الملف فاضي أو أكبر من ٢ ميجا.</div>', 400)
            return
        raw = self.rfile.read(n).decode("utf-8", "replace")
        if not _sec_take(tok):
            self._page(CK_PAGE % '<div class="bad">اللينك ده انتهى أو اتستعمل.</div>', 404)
            return
        try:
            text = (urllib.parse.parse_qs(raw).get("cookies") or [""])[0]
        except Exception:  # noqa: BLE001
            text = ""
        res = ck_install(text)
        log.info("cookie page install: ok=%s added=%s", res.get("ok"), res.get("added"))
        self._page(ck_page_done(res), 200 if res.get("ok") else 400)

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *a):
        pass


def start_health():
    """Optional: a port clash or a blocked bind must never stop the bot."""
    try:
        srv = ThreadingHTTPServer(("0.0.0.0", PORT), Health)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        log.info("health server on :%s", PORT)
    except Exception as e:  # noqa: BLE001
        log.warning("health server could not start on :%s (%s) - continuing", PORT, e)


# --------------------------------------------------------------------------
_READER_PROBE = {"line": "", "at": 0.0}


def _probe_url():
    """A link he really sent: a probe against a page we invented proves nothing."""
    links = []
    try:                        # the last link he sent, for any id on file
        with open(LASTLINK, encoding="utf-8") as fh:
            data = json.load(fh) or {}
        for per_user in (data.values() if isinstance(data, dict) else []):
            if isinstance(per_user, dict):
                links += [v for v in per_user.values()
                          if isinstance(v, str) and v.startswith("http")]
            elif isinstance(per_user, str) and per_user.startswith("http"):
                links.append(per_user)
    except Exception:  # noqa: BLE001
        pass
    try:                        # then his own download history, newest last
        uid = _owner_uid()
        for row in dl_history_read(uid, limit=20) or []:
            u = (row or {}).get("url") if isinstance(row, dict) else ""
            if (isinstance(u, str) and u.startswith("http")
                    and not u.lower().split("?")[0].endswith((".m3u8", ".mp4", ".mp3", ".m4a"))):
                links.append(u)
    except Exception:  # noqa: BLE001
        pass
    for u in links:
        if "xhamster" in u:
            return u
    return links[-1] if links else ""


async def reader_selfcheck():
    """One line in the log on every deploy: can this host reach a reader at all?

    Not just "is the reader up": does it hand this host the page (how many bytes,
    is the token stream in it), does the page scan find media in it, and does the
    master it yields actually answer yt-dlp. The same line rides in every failure
    block, so it reaches a report without him running anything.
    """
    url = await asyncio.to_thread(_probe_url)
    if not url:
        line = "reader=skipped reason=no-link-in-history"
        _READER_PROBE["line"] = line
        _READER_PROBE["at"] = time.time()
        log.warning("reader probe :: %s", line)
        try:
            ops_log("reader:probe", False, 0.0, line)
        except Exception:  # noqa: BLE001
            pass
        return line

    def take(body):
        res = page_routes(url, time.time() + 4, None, body)
        return res if (res or {}).get("routes") else None

    t0 = time.time()
    report, routes = [], []
    try:
        _name, got = await asyncio.to_thread(pageproxy.read, url, take, 25.0, report)
        routes = (got or {}).get("routes") or []
    except Exception as e:  # noqa: BLE001
        log.info("reader probe crashed :: %s", str(e)[:140])
    chain = "no-master"
    if routes:
        try:
            info, state, _out = await asyncio.wait_for(ydl_probe(routes[0][1]), 45)
            chain = "master=ok" if (state == "ok" and info) else "master=" + (state or "fail")
        except Exception as e:  # noqa: BLE001
            chain = "master=err:" + str(e)[:40]
    a = report[0] if report else {}
    line = ("reader=%s reachable=%s status=%s bytes=%d initials=%s validated=%s "
            "routes=%d %s %.1fs host=%s" % (
                a.get("proxy") or "-", "yes" if a.get("ok") else "no",
                a.get("status") or 0, int(a.get("bytes") or 0),
                "yes" if a.get("initials") else "no",
                "yes" if a.get("validated") else "no", len(routes), chain,
                time.time() - t0, _host_of(url)))
    _READER_PROBE["line"] = line
    _READER_PROBE["at"] = time.time()
    log.warning("reader probe :: %s", line)
    try:
        ops_log("reader:probe", bool(routes), time.time() - t0, line[:200])
        if not routes:
            ops_log("reader:none", False, time.time() - t0,
                    "%s :: %s" % (_host_of(url), str(a.get("head") or "")[:200]))
    except Exception:  # noqa: BLE001
        pass
    return line


async def _reader_probe_now():
    """Answer the reader question on every boot, at once: a test can come in seconds."""
    try:
        await reader_selfcheck()
    except Exception as e:  # noqa: BLE001
        log.warning("reader probe failed: %s", e)


async def cmd_reader(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Owner only: what this host can do with a reader, right now."""
    uid = update.effective_user.id if update.effective_user else 0
    owner = await asyncio.to_thread(_owner_uid)
    if not owner or uid != owner:
        return                      # not his command, and not a dead end: it stays silent
    await update.message.reply_text("بختبر القارئ من السيرفر... ⏳")
    try:
        line = await reader_selfcheck()
    except Exception as e:  # noqa: BLE001
        await update.message.reply_text("الاختبار وقع: %s" % str(e)[:200])
        return
    await update.message.reply_text(line[:3500])


async def post_init(app: Application):
    # a phone killed in the middle of an engine update is repaired before polling:
    # pip rewrites files in place, and a half-written package must not meet a link
    try:
        fixed = await asyncio.to_thread(engineauto.boot_check)
        if fixed.get("repaired") or fixed.get("repinned"):
            log.warning("engine settled at boot: %s is back", fixed.get("engine"))
    except Exception as e:  # noqa: BLE001
        log.warning("engine boot repair: %s", str(e)[:150])
    rc, out, _ = await run_ydl(["--version"], 60)
    real = ((out or "").strip().splitlines() or [""])[-1].strip()
    # the engine that is actually installed, in the log on every boot: a pin that did
    # not take, or a host that shipped something else, is visible without a download
    log.warning("engine yt-dlp %s (rc=%s)", real or "unknown", rc)
    try:
        ops_log("engine:version", rc == 0, 0.0, "yt-dlp " + (real or "unknown"))
    except Exception:  # noqa: BLE001
        pass
    try:
        app.bot_data["deal_task"] = asyncio.create_task(deals_loop(app))
    except Exception as e:  # noqa: BLE001
        log.warning("deals loop start failed: %s", e)
    try:
        # no cron on Termux: the loop reads the last attempt from a state file, so a
        # sleeping phone or a restarted bot only delays the check
        app.bot_data["engine_task"] = asyncio.create_task(engineauto.loop(app))
    except Exception as e:  # noqa: BLE001
        log.warning("engine loop start failed: %s", e)
    info = storage_info()
    if info["durable"]:
        log.info("storage: %s is on /data, so it survives redeploys", WORK)
    else:
        log.warning("storage: %s is temporary here, so a daily backup to his chat is on", WORK)
        try:
            app.bot_data["backup_task"] = asyncio.create_task(backup_loop(app))
        except Exception as e:  # noqa: BLE001
            log.warning("backup loop start failed: %s", e)
    try:
        app.bot_data["res_task"] = asyncio.create_task(res_loop(app))
    except Exception as e:  # noqa: BLE001
        log.warning("resource loop start failed: %s", e)
    try:
        app.bot_data["reader_task"] = asyncio.create_task(_reader_probe_now())
    except Exception as e:  # noqa: BLE001
        log.warning("reader probe start failed: %s", e)
    try:
        await sweep_stale_downloads(app)
    except Exception as e:  # noqa: BLE001
        log.warning("stale download sweep failed: %s", e)
    try:
        # folders the previous process left behind: nothing will ever finish them
        await asyncio.to_thread(sweep_old_jobs)
    except Exception as e:  # noqa: BLE001
        log.warning("old job sweep failed: %s", e)
    await app.bot.set_my_commands([
        BotCommand("start", "ابدأ من هنا"),
        BotCommand("help", "كل اللي البوت بيعمله"),
        BotCommand("voice", "غيّر صوت الكلام (بنت/راجل)"),
        BotCommand("menu", "القائمة الرئيسية"),
    ])


async def cmd_matrix(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Owner only: try every way we have on one link and report the winner."""
    uid = update.effective_user.id if update.effective_user else 0
    owner = await asyncio.to_thread(_owner_uid)
    if not owner or uid != owner:
        return                      # not his command, and not a dead end: it stays silent
    arg = " ".join(ctx.args or []).strip()
    if not arg.startswith(("http://", "https://")):
        await update.message.reply_text("ابعت الأمر مع لينك: /matrix https://...")
        return
    await update.message.reply_text("بجرب كل الطرق على اللينك ده... ⏳")
    try:
        res = await asyncio.to_thread(_run_matrix, arg)
    except Exception as e:  # noqa: BLE001
        await update.message.reply_text("المصفوفة وقعت: %s" % str(e)[:200])
        return
    text = probe_matrix.report(res)
    if len(text) > 3500:
        text = text[:3500] + "\n..."
    await update.message.reply_text(text[:4000])


def _run_matrix(url):
    prober = probe_matrix.Prober(url, budget=90.0, attempt_timeout=10.0,
                                 log=lambda line: log.info("matrix %s", line))
    res = prober.run()
    if res.get("winner"):
        probe_matrix.save_winner(res["winner"])
    return res


# --------------------------------------------------------------------------
# polling health: a second poller on the same token must never leave him deaf
# --------------------------------------------------------------------------
CONFLICT_NOTICE_SECS = float(os.environ.get("CONFLICT_NOTICE_MINUTES", "30")) * 60
CONFLICT_QUIET_TRIES = int(os.environ.get("CONFLICT_QUIET_TRIES", "3"))
POLL_RESTART_DELAYS = (5, 15, 30, 60)
_NET = {"conflicts": 0, "fails": 0, "noticed_at": 0.0}


def _is_conflict(exc):
    """Telegram answers a second getUpdates with Conflict, and says so in words too."""
    return type(exc).__name__ == "Conflict" or "terminated by other getUpdates" in str(exc)


async def _conflict_notice(app):
    """One line, in his chat, only when the overlap outlives a couple of minutes."""
    owner = await asyncio.to_thread(_owner_uid)
    if not owner:
        return
    try:
        await app.bot.send_message(
            owner,
            "التيليجرام واقف شوية: فيه نسخة تانية من البوت شغالة في مكان تاني وبتاخد الرسايل "
            "قبلي.\nمش محتاج تعمل حاجة — بجرّب لوحدي كل شوية، وأول ما التانية تقف هرجع أرد عادي.")
        log.info("told him about the Conflict")
    except Exception as e:  # noqa: BLE001
        log.info("conflict notice not sent: %s", str(e)[:120])


def _poll_error(exc, app=None):
    """Every getUpdates failure lands here, via on_error. It must never raise.

    python-telegram-bot retries on its own and backs off (1 s, then 1.5x up to 30 s), so
    a brief overlap with another poller heals itself with no action from him. What it
    cannot do is say anything, so a Conflict that lasts a couple of minutes gets one
    Arabic line, at most once per CONFLICT_NOTICE_SECS.
    """
    name = type(exc).__name__
    if not _is_conflict(exc):
        _NET["fails"] += 1
        log.warning("getUpdates failed (%s): %s; retrying with backoff", name, str(exc)[:200])
        return
    _NET["conflicts"] += 1
    log.warning("getUpdates Conflict #%d: another process is polling this token (%s); "
                "backing off and staying up", _NET["conflicts"], str(exc)[:160])
    if _NET["conflicts"] < CONFLICT_QUIET_TRIES:
        return
    if time.time() - _NET["noticed_at"] < CONFLICT_NOTICE_SECS:
        return
    _NET["noticed_at"] = time.time()
    if app is None:
        return
    try:
        asyncio.create_task(_conflict_notice(app))
    except RuntimeError:
        log.info("no loop to send the conflict notice on")


async def _net_ok(update, ctx):
    """A real update means polling works again, so the count starts over."""
    if _NET["conflicts"] or _NET["fails"]:
        log.info("polling recovered after %d conflict(s), %d other failure(s)",
                 _NET["conflicts"], _NET["fails"])
    _NET["conflicts"], _NET["fails"] = 0, 0


async def on_error(update, ctx):
    """The one place PTB 21.6 reports both handler errors and getUpdates errors.

    run_polling() builds its own error_callback that forwards to the registered error
    handlers with update=None, so this handler is where a Conflict is seen. It must
    never raise: an exception here is another error, and the loop still has to live.
    """
    err = getattr(ctx, "error", None)
    if err is None:
        return
    name = type(err).__name__
    if _is_conflict(err) or update is None:
        # polling itself failed, not a handler: count it, and tell him if it lasts
        _poll_error(err, getattr(ctx, "application", None))
        return
    log.error("handler failed (%s): %s", name, str(err)[:300], exc_info=err)


# --------------------------------------------------------------------------
# a local Bot API server: the phone can then take files up to 2000 MB
# --------------------------------------------------------------------------
def local_api_urls():
    """(base_url, base_file_url) for a local Bot API server, or ("", "") when unset."""
    raw = (os.environ.get(LOCAL_API_ENV) or "").strip()
    if not raw:
        return "", ""
    base = raw.rstrip("/")
    if not base.endswith("/bot"):
        base += "/bot"
    return base, base[: -len("/bot")] + "/file/bot"


def api_path_map():
    """The termux-prefix:proot-prefix pair, or None when unset."""
    raw = (os.environ.get(LOCAL_API_PATH_ENV) or "").strip()
    if ":" not in raw:
        return None
    src, dst = raw.split(":", 1)
    src, dst = src.strip().rstrip("/"), dst.strip().rstrip("/")
    return (src, dst) if src else None


def map_api_path(path):
    """A path the local server handed back, in the filesystem the bot itself sees.

    The server runs in Termux and the bot inside proot, so the same file has two
    names. Unset means the path comes back exactly as it arrived.
    """
    p = str(path or "")
    got = api_path_map()
    if not p or not got:
        return p
    src, dst = got
    if p == src:
        return dst or "/"
    if p.startswith(src + "/"):
        return (dst + p[len(src):]) or "/"
    return p


def _api_file_root():
    """The scheme://host:port of the local Bot API server, or "" when it is unset."""
    base, _file_base = local_api_urls()
    if not base:
        return ""
    return base[: -len("/bot")] if base.endswith("/bot") else base


def api_file_url(tg_file):
    """The download URL for a file, always on the base the client itself uses.

    PTB glues the server's path onto the file base with a plain "/", so a server
    that answers with an absolute path gives "…/file/bot<token>//tmp/x", and a
    file_path that still carries the cloud host would be fetched from the cloud
    even though the client talks to the local server. Both are rebuilt here from
    the local root, keeping the token segment the client already used. "" means
    the caller should fall back to PTB's own download.
    """
    root = _api_file_root()
    if not root:
        return ""
    raw = str(getattr(tg_file, "file_path", None) or "")
    if not raw:
        return ""
    path = urllib.parse.urlsplit(raw).path if "://" in raw else raw
    marker = "/file/bot"
    if marker not in path:
        return ""
    _head, tail = path.split(marker, 1)
    token, _sep, rest = tail.partition("/")
    return "%s/file/bot%s/%s" % (root, token, rest.lstrip("/"))


def url_shape(url):
    """A file URL with the bot token taken out, so a failure can be logged safely."""
    text = str(url or "")
    if "/file/bot" in text:
        head, tail = text.split("/file/bot", 1)
        _token, _sep, rest = tail.partition("/")
        return "%s/file/bot…/%s" % (head, rest or "?")
    return text.split("?")[0][:120]


async def save_api_file(tg_file, dest):
    """Save a file Telegram handed us, wherever the Bot API server keeps it.

    Three ways in, in this order: a path this filesystem can see (a local server
    in --local mode, mapped through the proot prefix), the local server over
    HTTP when LOCAL_BOT_API is set, and PTB's own download otherwise - which is
    byte-for-byte what the cloud path has always done.
    """
    raw = str(getattr(tg_file, "file_path", None) or "")
    plain = urllib.parse.urlsplit(raw).path if "://" in raw else raw
    src = map_api_path(plain)
    if src and os.path.isfile(src):
        await asyncio.to_thread(shutil.copyfile, src, dest)
        return dest
    url = api_file_url(tg_file)
    if url and url != raw:
        # point the file at the base the client itself uses and let PTB fetch it,
        # so the timeouts and retries stay the ones PTB already applies
        log.info("file url rebuilt for the local server: %s", url_shape(url))
        try:
            unfreeze = getattr(tg_file, "_unfreeze", None)
            if callable(unfreeze):
                unfreeze()
                tg_file.file_path = url
                tg_file._freeze()
            else:
                tg_file.file_path = url
        except Exception as e:  # noqa: BLE001
            log.warning("could not point the file at the local server: %s", str(e)[:120])
    return await tg_file.download_to_drive(dest)


def build_app(token=None):
    """Build the Application and register every handler. No network, no polling.

    main() calls this, and the boot check in tests.py calls it with a fake
    token: a handler that a module move forgot to keep raises NameError here,
    at test time, instead of on his first message in production.
    """
    token = token or TOKEN
    if not token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is missing")
    builder = (
        Application.builder()
        .token(token)
        .concurrent_updates(True)
        # PTB defaults are connect 5 s, read 5 s, write 20 s, pool 1 s: fine on a
        # datacentre link, not on a phone behind a VPN. Every one is overridable.
        .connect_timeout(float(os.environ.get("TG_CONNECT_TIMEOUT", "30")))
        .read_timeout(float(os.environ.get("TG_READ_TIMEOUT", "60")))
        .write_timeout(float(os.environ.get("TG_WRITE_TIMEOUT", "300")))
        .media_write_timeout(float(os.environ.get("TG_MEDIA_WRITE_TIMEOUT", "300")))
        .pool_timeout(float(os.environ.get("TG_POOL_TIMEOUT", "10")))
        .post_init(post_init)
    )
    base, file_base = local_api_urls()
    if base:
        # opt-in only: without the variable the cloud path is exactly as it was
        builder = builder.base_url(base).base_file_url(file_base)
        if (os.environ.get(LOCAL_API_MODE_ENV) or "").strip().lower() in ("1", "true", "on", "yes"):
            # local_mode only when the server runs with --local AND shares this
            # filesystem: it makes PTB send a file:// path instead of the bytes,
            # and a server in Termux cannot read a path inside proot
            builder = builder.local_mode(True)
    app = builder.build()

    async def route_media(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        doc = update.message.document if update.message else None
        fname = (getattr(doc, "file_name", "") or "").lower() if doc else ""
        if doc and fname.endswith((".txt", ".json")) and (
                ctx.user_data.get("await") == "cookies" or "cookie" in fname
                or "reddit" in fname or "facebook" in fname):
            await on_cookie_file(update, ctx)
            return
        if ctx.user_data.get("await") == "merge":
            if await on_audio_for_merge(update, ctx):
                return
        if ctx.user_data.get("await") == "vidaudio":
            if await on_audio_for_reel(update, ctx):
                return
        await on_media(update, ctx)

    app.add_error_handler(on_error)
    app.add_handler(TypeHandler(Update, _net_ok), group=-1)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("voice", cmd_voice))
    app.add_handler(CommandHandler("brain", cmd_brain))
    app.add_handler(CommandHandler("segspeed", cmd_segspeed))
    app.add_handler(CallbackQueryHandler(on_fail_details, pattern=r"^fd:"))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("matrix", cmd_matrix))
    app.add_handler(CommandHandler("reader", cmd_reader))
    app.add_handler(MessageHandler(filters.Document.PDF, on_pdf))
    app.add_handler(MessageHandler(
        filters.Document.FileExtension("xlsx") | filters.Document.FileExtension("xlsm"),
        on_xlsx,
    ))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, on_photo))
    app.add_handler(MessageHandler(filters.Document.FileExtension("zip"), on_backup_zip))
    app.add_handler(MessageHandler(
        filters.VIDEO | filters.VIDEO_NOTE | filters.AUDIO | filters.VOICE | filters.Document.ALL,
        route_media,
    ))
    app.add_handler(MessageHandler(
        filters.ChatType.GROUPS & (filters.TEXT | filters.CAPTION), on_group_msg))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    return app


def main():
    mode = os.environ.get("MODE", "polling").strip().lower()
    public_url = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
    if mode == "webhook" and public_url.startswith("https://"):
        app = build_app()
        path = "/tg/" + str(abs(hash(TOKEN)) % 10 ** 12)
        log.info("ffmpeg=%s ffprobe=%s", FFMPEG, FFPROBE)
        log.info("starting webhook mode on %s%s", public_url, path)
        app.run_webhook(
            listen="0.0.0.0",
            port=PORT,
            url_path=path,
            webhook_url=public_url + path,
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=False,
        )
        return
    log.info("python %s | work dir %s", sys.version.split()[0], WORK)
    log.info("ffmpeg=%s ffprobe=%s", FFMPEG, FFPROBE)
    start_health()
    log.info("starting polling")
    _poll_until_stopped()


def _poll_until_stopped():
    """Poll, and if polling dies, poll again: nothing on his phone restarts this process.

    A fresh Application each attempt, because run_polling closes its own loop. A run that
    lasted more than two minutes resets the ladder, so a one-off crash does not make the
    next restart slow. A clean return means a stop signal, and that is respected.
    """
    attempt = 0
    while True:
        app = build_app()
        started = time.time()
        try:
            # run_polling takes no error_callback in 21.6; it forwards polling errors to
            # the registered error handlers itself, which is where on_error picks them up.
            app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)
        except KeyboardInterrupt:
            log.info("stopped by hand, not restarting")
            return
        except Exception as e:  # noqa: BLE001
            log.exception("polling crashed (%s): %s", type(e).__name__, str(e)[:300])
        else:
            log.info("polling returned after %.0f s, not restarting", time.time() - started)
            return
        if time.time() - started > 120:
            attempt = 0
        delay = POLL_RESTART_DELAYS[min(attempt, len(POLL_RESTART_DELAYS) - 1)]
        attempt += 1
        log.warning("polling is down; starting it again in %d s", delay)
        time.sleep(delay)


# --- backup actions (restored: the storage move had swallowed these two handlers) ---
async def do_backup(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    status = await msg.reply_text("بجهّز نسخة احتياطية... 📦")
    try:
        path, n = await asyncio.to_thread(backup_make)
    except Exception as e:  # noqa: BLE001
        log.warning("backup failed: %s", str(e)[:200])
        await edit_status(status, "مش قادر أجهّز النسخة دلوقتي. جرّب تاني بعد شوية.")
        return
    size = os.path.getsize(path) if os.path.exists(path) else 0
    if not size:
        await edit_status(status, "النسخة طلعت فاضية. لو الشيتات لسه موجودة جرّب تاني.")
        return
    if size > MAX_OUT:
        try:
            os.remove(path)
        except OSError:
            pass
        await edit_status(status, "النسخة طلعت %s وأكبر من حد تيليجرام. امسح شيتات قديمة وجرّب تاني."
                          % mb(size))
        return
    cap = ("📦 نسخة احتياطية — %s ملف (%s)\n"
           "جواها: الشيتات، الإعدادات، المتابعات، وذاكرة المواقع. الكوكيز مش جواها عن قصد "
           "(ملف جلسة، ومكانه مش شات).\n"
           "لو البيانات ضاعت: ابعت الملف ده للبوت تاني وهيرجّعلك كل حاجة." % (_ar(n), mb(size)))
    try:
        with open(path, "rb") as fh:
            await msg.reply_document(document=fh, filename=os.path.basename(path), caption=cap)
    except Exception as e:  # noqa: BLE001
        log.warning("backup upload failed: %s", str(e)[:200])
        await edit_status(status, "جهّزت النسخة بس الرفع فشل. جرّب تاني.")
        return
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    ops_log("backup", True, 0, "%d files" % n)
    await edit_status(status, "خلص ✅ النسخة في الشات فوق.")


async def on_backup_zip(update, ctx):
    """A zip he sends back: offer to restore it, never restore behind his back."""
    msg = update.message
    doc = msg.document
    size = getattr(doc, "file_size", 0) or 0
    if size > MAX_IN:
        await msg.reply_text("الملف أكبر من 20 ميجا، وتيليجرام مش بيسمحلي أسحبه.")
        return
    status = await msg.reply_text("بستلم النسخة... 📥")
    d = os.path.join(WORK, "tmp")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "restore_%d.zip" % int(time.time()))
    try:
        f = await doc.get_file()
        await save_api_file(f, path)
    except Exception as e:  # noqa: BLE001
        log.warning("restore download failed: %s", e)
        try:
            os.remove(path)
        except OSError:
            pass
        await edit_status(status, "مش قادر أسحب الملف. جرّب تبعته تاني.")
        return
    try:
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
    except Exception:  # noqa: BLE001
        try:
            os.remove(path)
        except OSError:
            pass
        await edit_status(status, "الملف ده مش zip سليم.")
        return
    ctx.user_data["restore_zip"] = path
    looks = any(n.startswith(("settings/", "makhzan/")) or n.endswith(".json") for n in names)
    await edit_status(
        status,
        "النسخة فيها %s ملف%s.\nهرجّعها فوق البيانات الحالية (كل ملف في النسخة بيستبدل اللي زيُّه). "
        "تحب أكمّل؟" % (_ar(len(names)), "" if looks else " — بس مش شكل نسخة البوت"),
        markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ رجّع البيانات", callback_data="set:restore_yes"),
             InlineKeyboardButton("❌ لا", callback_data="set:restore_no")],
        ]),
    )

def _ensure_event_loop():
    """Give the main thread a current loop before polling starts.

    Python 3.14 removed the implicit loop creation in asyncio.get_event_loop(),
    and python-telegram-bot 21.6 still calls it when it starts polling, so on
    3.14 the bot boots and then dies with "There is no current event loop in
    thread 'MainThread'". A no-op on older Pythons and when a loop is set.
    """
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())


if __name__ == "__main__":
    _ensure_event_loop()
    main()
