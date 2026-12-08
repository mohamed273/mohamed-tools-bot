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
    filters,
)

try:
    import telegram as _tg

    print("python-telegram-bot %s" % _tg.__version__, flush=True)
    import edge_tts as _et

    print("edge-tts %s" % getattr(_et, "__version__", "?"), flush=True)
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
MAX_IN = 20 * 1024 * 1024          # Bot API getFile limit
MAX_OUT = 49 * 1024 * 1024         # Bot API send limit is 50 MB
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
    out = await _run(
        [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path],
        timeout=90,
    )
    data = json.loads(out.decode("utf-8", "ignore") or "{}")
    info = {"duration": 0.0, "width": 0, "height": 0, "vcodec": "", "acodec": "", "size": 0}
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


# --------------------------------------------------------------------------
# ffmpeg recipes
# --------------------------------------------------------------------------
def args_mp4(inp, out):
    # cap the width: a 256 MB host cannot encode 1080p in one thread
    return ["-i", inp, "-vf", "scale='min(1280,iw)':-2",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", out]


def args_audio(inp, out, codec="libmp3lame", bitrate="128k", extra=None):
    a = ["-i", inp, "-vn", "-c:a", codec, "-b:a", bitrate]
    if extra:
        a += extra
    return a + [out]


def args_voice(inp, out):
    return ["-i", inp, "-vn", "-c:a", "libopus", "-b:a", "48k", "-ar", "48000",
            "-ac", "1", out]


def args_compress(inp, out):
    return ["-i", inp,
            "-vf", "scale='min(1280,iw)':-2",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "30",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart", out]


def args_trim(inp, out, start, dur, kind):
    a = ["-ss", str(start), "-i", inp, "-t", str(dur)]
    if kind == "video":
        a += ["-vf", "scale='min(1280,iw)':-2",
              "-c:v", "libx264", "-preset", "veryfast", "-crf", "24",
              "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k"]
    else:
        a += ["-vn", "-c:a", "libmp3lame", "-b:a", "128k"]
    return a + ["-movflags", "+faststart", out]


ASPECTS = {
    "9:16": (720, 1280),
    "1:1": (720, 720),
    "16:9": (1280, 720),
    "4:5": (720, 900),
}


def args_aspect(inp, out, ratio):
    w, h = ASPECTS[ratio]
    vf = (f"scale={w}:{h}:force_original_aspect_ratio=increase,"
          f"crop={w}:{h}")
    return ["-i", inp, "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "26", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", out]


def args_speed(inp, out, factor):
    return ["-i", inp, "-filter_complex",
            f"[0:v]setpts=PTS/{factor}[v];[0:a]atempo={factor}[a]",
            "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "26", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", out]


def args_frame(inp, out, t):
    return ["-ss", str(t), "-i", inp, "-frames:v", "1", "-q:v", "2", out]


def args_gif(inp, out, start, dur, width=480):
    return ["-ss", str(start), "-t", str(dur), "-i", inp,
            "-vf", f"fps=12,scale={width}:-1:flags=lanczos", "-loop", "0", out]


def args_merge(video, audio, out):
    return ["-i", video, "-i", audio, "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", "-shortest",
            "-movflags", "+faststart", out]


def args_mute(inp, out):
    return ["-i", inp, "-c:v", "copy", "-an", out]


def args_rotate(inp, out, deg):
    vf = {90: "transpose=1", 180: "transpose=1,transpose=1", 270: "transpose=2"}[deg]
    return ["-i", inp, "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "26", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", out]


# --------------------------------------------------------------------------
# keyboards
# --------------------------------------------------------------------------
def kb_video():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🎬 MP4", callback_data="op:mp4"),
         InlineKeyboardButton("🔊 MP3", callback_data="op:mp3"),
         InlineKeyboardButton("🎙️ رسالة صوتية", callback_data="op:voice")],
        [InlineKeyboardButton("🗜️ ضغط", callback_data="op:compress"),
         InlineKeyboardButton("✂️ قص", callback_data="op:trim"),
         InlineKeyboardButton("📐 مقاس", callback_data="op:aspect")],
        [InlineKeyboardButton("⏩ سرعة", callback_data="op:speed"),
         InlineKeyboardButton("🖼️ صورة", callback_data="op:frame"),
         InlineKeyboardButton("🎞️ GIF", callback_data="op:gif")],
        [InlineKeyboardButton("🎵 دمج صوت", callback_data="op:merge"),
         InlineKeyboardButton("🔇 بدون صوت", callback_data="op:mute"),
         InlineKeyboardButton("🔄 تدوير", callback_data="op:rotate")],
        [InlineKeyboardButton("ℹ️ معلومات الملف", callback_data="op:info")],
    ])


def kb_link():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🎬 الفيديو", callback_data="lnk:v"),
         InlineKeyboardButton("🎵 صوت MP3", callback_data="lnk:a")],
    ])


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


def kb_audio():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔊 MP3", callback_data="op:mp3"),
         InlineKeyboardButton("💿 WAV", callback_data="op:wav"),
         InlineKeyboardButton("🎧 OGG", callback_data="op:ogg")],
        [InlineKeyboardButton("🎙️ رسالة صوتية", callback_data="op:voice"),
         InlineKeyboardButton("⏩ سرعة", callback_data="op:speed")],
        [InlineKeyboardButton("✂️ قص", callback_data="op:trim"),
         InlineKeyboardButton("ℹ️ معلومات الملف", callback_data="op:info")],
    ])


def kb_aspect():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("9:16 شورتس", callback_data="asp:9:16"),
        InlineKeyboardButton("1:1", callback_data="asp:1:1"),
        InlineKeyboardButton("16:9", callback_data="asp:16:9"),
        InlineKeyboardButton("4:5", callback_data="asp:4:5"),
    ]])


def kb_speed():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("0.5x", callback_data="spd:0.5"),
        InlineKeyboardButton("1.5x", callback_data="spd:1.5"),
        InlineKeyboardButton("2x", callback_data="spd:2"),
    ]])


def kb_rotate():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("90°", callback_data="rot:90"),
        InlineKeyboardButton("180°", callback_data="rot:180"),
        InlineKeyboardButton("270°", callback_data="rot:270"),
    ]])


def kb_gif():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("3 ثواني", callback_data="gif:3"),
        InlineKeyboardButton("6 ثواني", callback_data="gif:6"),
        InlineKeyboardButton("10 ثواني", callback_data="gif:10"),
    ]])


def kb_trim_quick():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("أول 15 ثانية", callback_data="trq:0:15"),
        InlineKeyboardButton("أول 30 ثانية", callback_data="trq:0:30"),
        InlineKeyboardButton("آخر 15 ثانية", callback_data="trq:last:15"),
    ]])


def kb_tts_voice():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("👩 صوت بنت (سلمى)", callback_data="ttsv:f"),
        InlineKeyboardButton("👨 صوت راجل (شاكر)", callback_data="ttsv:m"),
    ]])


def kb_after_tts():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🎙️ ابعتها رسالة صوتية", callback_data="op:voice"),
        InlineKeyboardButton("👨 صوت راجل", callback_data="ttsv:m"),
        InlineKeyboardButton("👩 صوت بنت", callback_data="ttsv:f"),
    ]])


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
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
    "• القرآن — منشورات دينية من جروباتك\n"
    "• آية اليوم / أذكار / مواقيت الصلاة\n"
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


async def edit_status(msg, text, markup=None):
    try:
        if markup is None:
            await msg.edit_text(text)
        else:
            await msg.edit_text(text, reply_markup=markup)
    except Exception:
        pass


async def send_result(update, path, caption, as_voice=False, thumb=None):
    msg = update.effective_message
    size = os.path.getsize(path)
    if size > MAX_OUT:
        await msg.reply_text(
            f"الملف الناتج {mb(size)} وده أكبر من حد تيليجرام (50 ميجا).\n"
            "جرّب الضغط أو قسّم الملف لأجزاء أصغر."
        )
        return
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
YDL_TIMEOUT = int(os.environ.get("YDL_TIMEOUT", "300"))
YDL_PROBE_TIMEOUT = int(os.environ.get("YDL_PROBE_TIMEOUT", "60"))
YDL_MAX_BYTES = int(os.environ.get("YDL_MAX_BYTES", str(300 * 1024 * 1024)))
DL_TIMEOUT = int(os.environ.get("DL_TIMEOUT", "420"))
UA = "Mozilla/5.0 (Linux; Android 13; SM-A536B) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"
YDL_FORMAT_VIDEO = (
    "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720][ext=mp4]/b[height<=720]/bv*+ba/b"
)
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
    host = ""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""
    for key, name in SITE_NAMES:
        if key in host:
            return name
    return host or ""


def _ydl_env():
    """yt-dlp must never write to the read-only root: HOME and cache go to WORK."""
    env = dict(os.environ)
    env["HOME"] = WORK
    env["XDG_CACHE_HOME"] = os.path.join(WORK, ".cache")
    env["PYTHONUNBUFFERED"] = "1"
    if _yt_js_on():
        env["PATH"] = os.path.dirname(_deno_path()) + os.pathsep + env.get("PATH", "")
    # HOME now points at WORK, which hides a per-user install (pip --user, a venv
    # without --system-site-packages): keep the interpreter's own site dirs on the
    # path, so `python -m gallery_dl` and `-m yt_dlp` can still be found.
    keep = [PYLIBS] if _ydl_state.get("how") == "updated" else []
    try:
        import site as _site

        keep.append(_site.getusersitepackages())
    except Exception:  # noqa: BLE001
        pass
    for path in keep:
        if path and os.path.isdir(path) and path not in (env.get("PYTHONPATH") or ""):
            env["PYTHONPATH"] = path + (
                os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return env


DENO_ENV = os.environ.get("DENO_BIN") or ""


def _deno_path():
    """The JS runtime yt-dlp needs for YouTube's full format list, if the image ships one."""
    for cand in (DENO_ENV, "/usr/local/bin/deno", "/usr/bin/deno", os.path.join(WORK, "deno")):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which("deno") or ""


def _yt_js_on(uid=None):
    return bool(_deno_path()) and st_on(uid or _owner_uid() or 0, "ytjs")


def _yt_on(uid=None):
    return st_on(uid or _owner_uid() or 0, "youtube")


def _ydl_cmd():
    return [
        sys.executable, "-m", "yt_dlp",
        "--no-warnings", "--no-playlist", "--no-cache-dir", "--geo-bypass",
        "--socket-timeout", "20", "--retries", "2", "--fragment-retries", "2",
        "--concurrent-fragments", "1",
    ]


# --------------------------------------------------------------------------
# yt-dlp self-update: new sites keep working without anybody touching the code
# --------------------------------------------------------------------------
PYLIBS = os.path.join(os.path.dirname(WORK.rstrip("/")), "pylibs")
YDL_UPDATE = os.environ.get("YTDLP_SELFUPDATE", "1").strip().lower() not in (
    "0", "false", "no", "off")
_ydl_state = {"how": "pinned", "ver": ""}


def _ydl_version(extra_path=""):
    env = _ydl_env()
    if extra_path:
        env["PYTHONPATH"] = extra_path + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    try:
        r = subprocess.run([sys.executable, "-m", "yt_dlp", "--version"],
                           capture_output=True, text=True, timeout=40, env=env)
        lines = (r.stdout or r.stderr or "").strip().splitlines()
        return lines[0][:40] if lines else ""
    except Exception:  # noqa: BLE001
        return ""


def ydl_use_updated():
    """A newer yt-dlp already sitting next to WORK is used from the first download."""
    if not os.path.isdir(PYLIBS):
        return
    ver = _ydl_version(PYLIBS)
    if ver:
        _ydl_state["how"], _ydl_state["ver"] = "updated", ver
        log.info("yt-dlp using %s from %s", ver, PYLIBS)


def ydl_selfupdate():
    """Background: install a newer yt-dlp beside WORK. Never fatal, never delays boot."""
    base = _ydl_version()
    _ydl_state["ver"] = _ydl_state["ver"] or base
    log.info("yt-dlp pinned %s | in use %s (%s)", base, _ydl_state["ver"], _ydl_state["how"])
    if not YDL_UPDATE:
        log.info("yt-dlp self-update off")
        return
    t0 = time.time()
    try:
        os.makedirs(PYLIBS, exist_ok=True)
        env = dict(os.environ)
        env["HOME"] = WORK
        env["PIP_NO_CACHE_DIR"] = "1"
        env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
        r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-U",
                            "--target", PYLIBS, "yt-dlp"],
                           capture_output=True, text=True, timeout=420, env=env)
        if r.returncode != 0:
            log.warning("yt-dlp update failed rc=%s, staying on %s :: %s", r.returncode,
                        _ydl_state["ver"], (r.stderr or r.stdout or "").strip()[-300:])
            return
        new = _ydl_version(PYLIBS)
        if not new:
            log.warning("yt-dlp update did not run, staying on %s", _ydl_state["ver"])
            return
        if new == base:
            log.info("yt-dlp already newest (%s), checked in %.1fs", base, time.time() - t0)
            return
        _ydl_state["how"], _ydl_state["ver"] = "updated", new
        log.info("yt-dlp updated %s -> %s in %.1fs", base, new, time.time() - t0)
    except Exception as e:  # noqa: BLE001
        log.warning("yt-dlp self-update skipped: %s", str(e)[:200])


def _ydl_cookies():
    for cand in (os.environ.get("COOKIES_FILE"), os.path.join(WORK, "cookies.txt")):
        if cand and os.path.isfile(cand):
            return ["--cookies", cand]
    return []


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


async def _drain(proc, deadline):
    """Consume the rest of a pipe in bounded chunks. None means the deadline hit."""
    total = 0
    while True:
        left = deadline - time.time()
        if left <= 0:
            return None
        try:
            chunk = await asyncio.wait_for(proc.stdout.read(65536), timeout=min(left, 30))
        except asyncio.TimeoutError:
            continue
        except ValueError:  # never expected for a bounded read, but never fatal
            continue
        if not chunk:
            return total
        total += len(chunk)


async def run_ydl(args, timeout, on_line=None):
    """Run yt-dlp, stream its output, and never leave a stray process behind."""
    log.info("yt-dlp %s", " ".join(str(a) for a in args)[:300])
    try:
        proc = await asyncio.create_subprocess_exec(
            *_ydl_cmd(), *_ydl_cookies(), *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=_ydl_env(),
            limit=8 * 1024 * 1024,  # -J prints one huge json line
        )
    except FileNotFoundError as e:
        return 127, "yt-dlp could not start: %s" % e, False
    deadline = time.time() + timeout
    lines = []
    killed = False
    try:
        while True:
            left = deadline - time.time()
            if left <= 0:
                killed = True
                proc.kill()
                break
            try:
                raw = await asyncio.wait_for(proc.stdout.readline(), timeout=min(left, 30))
            except asyncio.TimeoutError:
                continue
            except ValueError:
                # A single line longer than the buffer. Stop using readline, but keep
                # consuming the pipe: if we walk away the child fills the OS pipe
                # buffer, blocks on write and never exits, so proc.wait() hangs.
                skipped = await _drain(proc, deadline)
                if skipped is None:
                    killed = True
                    proc.kill()
                else:
                    lines.append("[skipped %d bytes: output line too long]" % skipped)
                break
            if not raw:
                break
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            lines.append(line)
            del lines[:-60]
            if on_line is not None:
                try:
                    await on_line(line)
                except Exception:  # noqa: BLE001
                    pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=max(1.0, min(10.0, deadline - time.time() + 1.0)))
        except asyncio.TimeoutError:  # the child will not exit on its own
            killed = True
            proc.kill()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return proc.returncode, "\n".join(lines), killed


IMPERSONATE_HINTS = ("no video formats", "impersonate", "403", "forbidden",
                     "not a bot", "sign in to confirm", "unable to extract")


def _impersonate_ok():
    """yt-dlp can pose as a real browser only when a curl_cffi it supports is installed."""
    try:
        import curl_cffi  # noqa: F401

        return True
    except Exception:  # noqa: BLE001
        return False


async def run_ydl_smart(args, timeout, on_line=None, url=""):
    """Run yt-dlp; if the site refused the plain client, try once more as Chrome."""
    rc, out, killed = await run_ydl(args, timeout, on_line)
    low = (out or "").lower()
    refused = any(hint in low for hint in IMPERSONATE_HINTS)
    if killed or not refused or "--impersonate" in args or not _impersonate_ok():
        return rc, out, killed
    log.info("site refused the plain client, retrying as a browser: %s", (url or "")[:90])
    return await run_ydl(["--impersonate", "chrome"] + list(args), timeout, on_line)


async def ydl_probe(url):
    """Read the link's metadata. Returns (info, state, raw) with state in ok/timeout/error."""
    rc, out, killed = await run_ydl_smart(
        ["-J", "--skip-download"] + _ydl_site_args(url) + [url], YDL_PROBE_TIMEOUT, url=url)
    if killed:
        return None, "timeout", out
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line), "ok", out
            except Exception:  # noqa: BLE001
                continue
    return None, "error", out


def _host_of(url):
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def _is_youtube(url):
    host = _host_of(url)
    return "youtube.com" in host or "youtu.be" in host


def _ydl_site_args(url):
    """Per-site flags this host needs. YouTube's default client wants a JS runtime we do not ship."""
    if _is_youtube(url):
        if _yt_js_on():
            return ["--extractor-args", "youtube:player_client=default,android"]
        return ["--extractor-args", "youtube:player_client=android"]
    return []


def _ydl_format(url, want, q=""):
    """q is what he picked: a height like 720, "w" for the smallest, or empty."""
    if want == "a":
        return "ba/b"
    if q == "w":
        return "wv*+wa/w/wv*+wa"
    if q.isdigit():
        h = int(q)
        if _is_youtube(url):
            return "b[height<=%d][ext=mp4]/b[height<=%d]/b" % (h, h)
        return ("bv*[height<=%d][ext=mp4]+ba[ext=m4a]/b[height<=%d][ext=mp4]/"
                "b[height<=%d]/bv*+ba/b" % (h, h, h))
    if _is_youtube(url):
        return "b[ext=mp4]/b"
    return YDL_FORMAT_VIDEO


def ydl_reason(raw, state, site=""):
    """One Arabic sentence a person can act on. Never the raw exception text."""
    low = (raw or "").lower()
    where = site or "الموقع"
    if state == "timeout":
        return "الموقع خد وقت طويل ومردّش."
    if "sign in to confirm" in low or "not a bot" in low:
        return ("%s رافض السيرفر ده لأنه بيطلب تسجيل دخول. الحل: نزّل الفيديو على تليفونك "
                "وابعتهولي ملف، وأنا هعمل عليه كل حاجة." % where)
    if "unexpected response" in low or "403" in low or "forbidden" in low or "blocked" in low:
        return ("%s بيحجب السيرفرات المجانية. جرّب لينك تاني، أو نزّله على تليفونك "
                "وابعتهولي الملف." % where)
    if "account authentication is required" in low or "registered users" in low \
            or "use --cookies" in low or "cookies-from-browser" in low \
            or "login required" in low or "authentication" in low:
        return ("%s بيدي المحتوى للمسجلين بس، فمش هينفع من غير تسجيل دخول من السيرفر. "
                "نزّله على تليفونك وابعتهولي الملف وأنا أشتغل عليه عادي." % where)
    if "unable to extract" in low or "cannot parse data" in low:
        return ("%s غيّر صفحته والأداة محتاجة تحديث عشان تقراها. "
                "نزّله على تليفونك وابعتهولي الملف." % where)
    if "unsupported url" in low:
        return ("الموقع ده مش مدعوم للتنزيل المباشر 🙏 نزّله من تليفونك وابعتهولي الملف، "
                "وأنا أقصّه وأضغطه وأحوّله زي أي فيديو.\nاللي شغال باللينك على طول: %s." % LINK_OK)
    if "private" in low or "unavailable" in low or "removed" in low or "not available" in low:
        return "الفيديو مش متاح (خاص، محذوف، أو ممنوع في المنطقة)."
    if "requested format is not available" in low:
        return "مفيش صيغة مناسبة للفيديو ده."
    if "max-filesize" in low or "larger than max" in low:
        return "الملف أكبر من الحد المسموح على السيرفر."
    if "could not start" in low or "no module named" in low:
        return "أداة التنزيل مش متاحة على السيرفر دلوقتي."
    return ("%s مش راضي يديني الفيديو. جرّب لينك تاني، أو نزّله على تليفونك وابعتهولي الملف."
            % where)


def _first_error(raw):
    for line in (raw or "").splitlines():
        if line.startswith("ERROR:") or "Error:" in line:
            return line.strip()[:200]
    tail = (raw or "").strip().splitlines()
    return tail[-1][:200] if tail else ""


def _http_json(url, timeout=25):
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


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


def _download_to(url, path, state):
    with open_url(url, timeout=60) as resp, open(path, "wb") as fh:
        total = int(resp.headers.get("Content-Length") or 0)
        state["total"] = total
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            fh.write(chunk)
            state["got"] += len(chunk)
            if state["got"] > DL_MAX_BYTES:
                raise ValueError("file is bigger than the download ceiling")
    return state["got"]


async def _watch_progress(state, status):
    while True:
        await asyncio.sleep(4)
        try:
            if state.get("total"):
                pct = int(100 * state["got"] / state["total"])
                await edit_status(status, "بنزّل... %d%% ⏳" % pct)
            elif state.get("got"):
                await edit_status(status, "بنزّل... %s 📥" % mb(state["got"]))
        except Exception:  # noqa: BLE001
            pass


async def download_direct(url, path, status):
    """Stream a resolved media URL to disk, updating the message as it goes."""
    why = url_problem(url)
    if why:
        raise ValueError(why)
    state = {"got": 0, "total": 0}
    watcher = asyncio.create_task(_watch_progress(state, status))
    try:
        await asyncio.wait_for(asyncio.to_thread(_download_to, url, path, state), timeout=DL_TIMEOUT)
    except asyncio.TimeoutError:
        raise TimeoutError("download took too long")
    finally:
        watcher.cancel()
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        raise RuntimeError("empty file")
    return path


def _offer_text(title, site, dur, size, ask="تنزّل إيه؟"):
    bits = [("🔗 " + title) if title else "🔗 اللينك جاهز"]
    if site:
        bits.append("من: " + site)
    if dur:
        bits.append("المدة: " + hms(dur))
    if size:
        bits.append("الحجم التقريبي: " + mb(size))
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
    quals = []
    for h in sorted(best, reverse=True)[:5]:
        size, has_audio = best[h]
        if not has_audio and audio:
            size += audio
        quals.append({"k": "q%d" % h, "t": "%dp" % h, "size": size})
    if len(best) > 1:
        low = min(best)
        size, has_audio = best[low]
        quals.append({"k": "qw", "t": "أصغر حجم", "size": size + (0 if has_audio else audio)})
    quals.append({"k": "a", "t": "صوت MP3", "size": 0})
    return quals


BBC_API = ("https://open.live.bbc.co.uk/mediaselector/6/select/version/2.0/"
           "mediaset/pc/vpid/%s/format/json")
# specific routes first: what a page says about itself in plain words
MEDIA_PATS = (
    r'"(?:contentUrl|videoUrl|mediaUrl|playlistUrl)":"(https?://[^"]+?\.(?:mp4|m3u8)[^"]*)"',
    r'<meta[^>]+property="og:video(?::url|:secure_url)?"[^>]+content="([^"]+)"',
    r'<meta[^>]+name="twitter:player:stream"[^>]+content="([^"]+)"',
)
# generic route: anything that looks like a media file, absolute or relative, quoted or escaped
MEDIA_EXT = r"(?:mp4|m3u8|webm|m4v|mov|mp3|m4a)"
MEDIA_ANY = re.compile(r'(https?://[^"\'\\\s<>()]+?\.' + MEDIA_EXT + r'(?:\?[^"\'\\\s<>]*)?'
                       r'|["\'(](/[^"\'\\\s<>()]+?\.' + MEDIA_EXT + r'(?:\?[^"\'\\\s<>]*)?))', re.I)
MEDIA_SKIP = ("thumbnail", "thumb_", "/thumbs/", "sprite", "poster", "preview.mp4",
              "adsystem", "doubleclick", "googlesyndication", "imasdk", "adserver",
              "pixel.", "/1x1", "blank.", "placeholder", "sample.mp4", "dummy.",
              # interface sounds and icons that sites ship as .mp4/.mp3
              "rsrc.php", "/rsrc/", "cdninstagram.com/rsrc", "fbcdn.net/rsrc",
              "thumb.", "/thumb/")
MEDIA_SCORE = (("mp4", 4), ("webm", 3), ("m4v", 3), ("mov", 3), ("m3u8", 2), ("mp3", 1), ("m4a", 1))
IFRAME_RE = re.compile(r'<iframe[^>]+src=["\']([^"\']+)["\']', re.I)
PLAYER_HINT = ("youtube.com/embed/", "youtube-nocookie.com/embed/", "player.vimeo.com/",
               "dailymotion.com/embed/", "facebook.com/plugins/video", "ok.ru/videoembed",
               "player.twitch.tv", "streamable.com/e/", "drive.google.com/file", "/embed/")
PAGE_BUDGET = 35          # seconds the whole fallback may take, worst case


def _bbc_media(vpid):
    """BBC's own media selector: the playlist behind a /watch/ or /av-embeds/ page."""
    try:
        data = _http_json(BBC_API % vpid, timeout=20)
    except Exception as e:  # noqa: BLE001
        log.warning("bbc mediaselector failed: %s", e)
        return ""
    best = None
    for m in data.get("media") or []:
        if (m.get("kind") or "") != "video":
            continue
        for c in m.get("connection") or []:
            href = c.get("href") or ""
            if href.startswith("https://"):
                score = int(m.get("bitrate") or 0)
                if best is None or score > best[0]:
                    best = (score, href)
    return best[1] if best else ""


# --------------------------------------------------------------------------
# URL guard: the bot opens whatever link a user sends, so nothing it fetches may
# reach the host's own network, a cloud metadata endpoint or a non-http scheme,
# and no redirect may smuggle one in afterwards.
# --------------------------------------------------------------------------
URL_MAX_REDIRECTS = 5
URL_MAX_BYTES = 3 * 1024 * 1024         # one html page is never bigger than this
DL_MAX_BYTES = 400 * 1024 * 1024        # hard ceiling for one media stream
PRIVATE_NETS = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16",
    "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
    "255.255.255.255/32", "::/128", "::1/128", "64:ff9b::/96", "100::/64",
    "2001:db8::/32", "fc00::/7", "fe80::/10", "ff00::/8",
))
BAD_HOSTS = ("metadata.google.internal", "metadata.goog", "instance-data", "metadata",
             "kubernetes.default", "kubernetes.default.svc")
BLOCK_MSG = ("اللينك ده بيوصّل لعنوان جوّه السيرفر نفسه، ومش هينفع أفتحه من هنا. "
             "ابعت لينك من موقع عادي وأنا أنزّله، أو نزّل الملف على تليفونك وابعتهولي.")


def _ip_blocked(ip):
    """True for loopback, private, link-local, metadata and any other non-public address."""
    try:
        addr = ipaddress.ip_address(str(ip).strip("[]"))
    except ValueError:
        return True                      # unparsable: treat as unsafe
    mapped = getattr(addr, "ipv4_mapped", None)
    if mapped:
        addr = mapped
    return any(addr in net for net in PRIVATE_NETS if net.version == addr.version)


def url_problem(url):
    """Arabic reason this URL must not be fetched, or "" when it is fine to open."""
    if not url or not isinstance(url, str) or len(url) > 4000:
        return BLOCK_MSG
    try:
        parts = urllib.parse.urlsplit(url.strip())
        scheme = (parts.scheme or "").lower()
        host = (parts.hostname or "").strip().rstrip(".")
        port = parts.port
    except ValueError:
        return BLOCK_MSG
    if scheme not in ("http", "https") or not host:
        return BLOCK_MSG
    low = host.lower()
    if low in BAD_HOSTS or low.endswith((".internal", ".local", ".localhost")):
        return BLOCK_MSG
    try:
        ipaddress.ip_address(low)
    except ValueError:
        pass                             # a name: resolved and checked below
    else:
        return BLOCK_MSG if _ip_blocked(low) else ""
    try:
        infos = socket.getaddrinfo(host, port or (443 if scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return ""        # nothing resolves here, so the fetch fails on its own terms
    except Exception:  # noqa: BLE001
        return ""
    for info in infos:
        if _ip_blocked(info[4][0]):
            return BLOCK_MSG
    return ""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse to follow a redirect inside urlopen: every hop gets checked by hand."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _peer_problem(resp):
    """Check the socket we actually connected to, closing the gap before connecting."""
    try:
        peer = resp.fp.raw._sock.getpeername()[0]
    except Exception:  # noqa: BLE001
        return ""
    return BLOCK_MSG if _ip_blocked(peer) else ""


def open_url(url, timeout=20, headers=None, method=None):
    """Open a user-supplied URL: scheme and address checked, redirects re-checked one by one."""
    hdrs = {"User-Agent": UA, "Accept-Language": "ar,en;q=0.8"}
    hdrs.update(headers or {})
    hops = 0
    while True:
        why = url_problem(url)
        if why:
            raise ValueError(why)
        req = urllib.request.Request(url, headers=hdrs, method=method)
        try:
            resp = _OPENER.open(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location") if e.headers else ""
            if e.code in (301, 302, 303, 307, 308) and loc and hops < URL_MAX_REDIRECTS:
                hops += 1
                url = urllib.parse.urljoin(url, loc)
                continue
            raise
        why = _peer_problem(resp)
        if why:
            resp.close()
            raise ValueError(why)
        return resp


def _get_text(url, referer="", timeout=20, limit=2000000):
    """Fetch a page as text, through the URL guard (scheme, address, every redirect hop)."""
    headers = {"Referer": referer} if referer else {}
    try:
        with open_url(url, timeout=timeout, headers=headers) as resp:
            return resp.read(min(limit, URL_MAX_BYTES)).decode("utf-8", "replace")
    except ValueError:
        raise                           # blocked address: the caller must tell the user
    except Exception as e:  # noqa: BLE001
        log.info("page fetch %s -> %s", url[:90], str(e)[:150])
        return ""


def _media_candidates(page, base):
    """Every media-looking URL in the html, best kind first (mp4 before webm before playlist)."""
    text = page.replace("\\/", "/").replace("\\u0026", "&")
    seen, out = set(), []
    for m in MEDIA_ANY.finditer(text):
        raw = m.group(1) or m.group(0)
        u = html_lib.unescape(raw).strip().strip("\"'")
        if not u:
            continue
        u = urllib.parse.urljoin(base, u)
        if not u.startswith(("http://", "https://")):
            continue
        low = u.lower()
        if any(bad in low for bad in MEDIA_SKIP) or u in seen:
            continue
        seen.add(u)
        score = 0
        path = low.split("?")[0]
        for ext, val in MEDIA_SCORE:
            if path.endswith("." + ext):
                score = val
                break
        out.append((score, u))
    out.sort(key=lambda t: -t[0])
    return [u for _, u in out]


def _media_ok(url, timeout=6, min_bytes=150000):
    """A playlist has no size to check; a file must say it is video/audio and not tiny."""
    if url_problem(url):
        return False                   # a page may not point us at the host's own network
    if url.lower().split("?")[0].endswith((".m3u8", ".mp3", ".m4a")):
        return True
    try:
        with open_url(url, timeout=timeout, method="HEAD") as r:
            ctype = (r.headers.get("Content-Type") or "").lower()
            clen = int(r.headers.get("Content-Length") or 0)
    except urllib.error.HTTPError as e:
        return False if 400 <= e.code < 500 else True   # a 4xx is a dead link, not a maybe
    except Exception:  # noqa: BLE001
        return True          # can't tell: let yt-dlp try it
    if ctype.startswith(("video/", "audio/", "application/vnd.apple.mpegurl",
                         "application/x-mpegurl")):
        return clen == 0 or clen > min_bytes
    return False


def _find_media(page, base, deadline, tries=3):
    """Specific patterns first, then the generic sweep with a light type/size check."""
    for pat in MEDIA_PATS:
        for mm in re.finditer(pat, page):
            u = urllib.parse.urljoin(base, html_lib.unescape(mm.group(1)).replace("\\/", "/"))
            if u.startswith("http"):
                return u
    for u in _media_candidates(page, base)[:max(tries, 1)]:
        if time.time() > deadline:
            return ""
        if _media_ok(u):
            return u
    return ""


def page_routes(url, deadline=None):
    """Read the page once and collect every media URL we can justify, best guess first."""
    deadline = deadline or (time.time() + PAGE_BUDGET)
    page = _get_text(url, timeout=20)
    if not page:
        return {"title": "", "dur": 0, "routes": []}
    title = ""
    m = re.search(r'<meta[^>]+property="og:title"[^>]+content="([^"]+)"', page)
    if m:
        title = html_lib.unescape(m.group(1)).strip()[:120]
    if not title:
        m = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
        if m:
            title = re.sub(r"\s+", " ", html_lib.unescape(m.group(1))).strip()[:120]
    dur = 0
    m = re.search(r'"duration"\s*:\s*"?PT(?:(\d+)M)?(?:(\d+)S)?"?', page)
    if m:
        dur = int(m.group(1) or 0) * 60 + int(m.group(2) or 0)
    if not dur:
        m = re.search(r'"duration"\s*:\s*"?(\d{1,6})(?:\.\d+)?"?', page)
        if m and 3 < int(m.group(1)) < 7200:
            dur = int(m.group(1))
    routes, seen = [], set()

    def add(route, media):
        if media and media not in seen:
            seen.add(media)
            routes.append((route, media))

    m = re.search(r'"versionId":"(p[0-9a-z]{6,})"', page)
    if m:
        add("bbc", _bbc_media(m.group(1)))
    for pat in MEDIA_PATS:
        hit = ""
        for mm in re.finditer(pat, page):
            u = urllib.parse.urljoin(url, html_lib.unescape(mm.group(1)).replace("\\/", "/"))
            if u.startswith("http"):
                hit = u
                break
        if hit:
            add("pattern", hit)
            break
    frames = [urllib.parse.urljoin(url, html_lib.unescape(f)) for f in IFRAME_RE.findall(page)]
    frames = [f for f in frames if f.startswith("http")
              and not any(bad in f.lower() for bad in MEDIA_SKIP)]
    for f in frames[:2]:
        if time.time() > deadline:
            break
        if any(h in f.lower() for h in PLAYER_HINT):
            add("iframe", f)
            break
        try:
            inner = _get_text(f, referer=url, timeout=10)
        except Exception as e:  # noqa: BLE001
            log.info("iframe fetch failed %s :: %s", f[:80], str(e)[:120])
            continue
        if not inner:
            continue
        m = re.search(r'"versionId":"(p[0-9a-z]{6,})"', inner)
        if m:
            add("iframe", _bbc_media(m.group(1)))
        hit = _find_media(inner, f, deadline)
        if hit:
            add("iframe", hit)
    for u in _media_candidates(page, url)[:3]:
        if time.time() > deadline:
            break
        if u.lower().split("?")[0].endswith((".mp3", ".m4a")):
            continue                      # an audio file is not the video he asked for
        if _media_ok(u):
            add("generic", u)
            break
    return {"title": title, "dur": dur, "routes": routes}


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
CASCADE_BUDGET = 28
RESOLVE_HARD = 30          # the whole resolve can never run longer than this
RETRY_BUDGET = 12          # the one extra attempt before we answer
TRIED_AR = {"ytdlp": "الأداة", "bbc": "واجهة بي بي سي", "pattern": "وسوم الصفحة",
            "iframe": "الإطار", "generic": "البحث في الصفحة", "direct": "تحميل مباشر"}


def _memo_read():
    try:
        with open(LINK_MEMO, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _memo_write(host, rec):
    if not host:
        return
    try:
        data = _memo_read()
        data[host] = rec
        if len(data) > 300:
            data = dict(list(data.items())[-300:])
        tmp = LINK_MEMO + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, LINK_MEMO)
    except Exception as e:  # noqa: BLE001
        log.warning("link memo write failed: %s", e)


def _plain_ok(media):
    """A plain browser fetch works for a file; a playlist needs yt-dlp or ffmpeg."""
    return not media.lower().split("?")[0].endswith(".m3u8")


GALLERY_MAX = 10
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")
VID_EXT = (".mp4", ".webm", ".mov", ".m4v", ".mkv", ".ts")


def _is_image(u):
    return u.lower().split("?")[0].endswith(IMG_EXT)


def _is_video(u):
    return u.lower().split("?")[0].endswith(VID_EXT) or ".m3u8" in u.lower()


async def gallery_resolve(url, timeout=45):
    """gallery-dl prints the file URLs for image and gallery sites; yt-dlp does not do those."""
    t0 = time.time()
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "gallery_dl", "-g", "--range", "1-%d" % GALLERY_MAX, url,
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


async def retry_pass(url, site):
    """The one extra attempt before we tell him it did not work: other tools, other paths."""
    deadline = time.time() + RETRY_BUDGET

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


async def resolve_media(url, site, status=None):
    """The unattended cascade. Returns (link_dict, how, tried, raw_output)."""
    why = url_problem(url)
    if why:
        raise ValueError(why)
    host = _host_of(url)
    tried = []
    raw = ""
    deadline = time.time() + CASCADE_BUDGET
    memo = _memo_read().get(host) or {}

    async def probe(target):
        nonlocal raw
        if time.time() > deadline:
            return None
        try:
            info, state, out = await asyncio.wait_for(ydl_probe(target), YDL_PROBE_TIMEOUT + 15)
        except Exception as e:  # noqa: BLE001
            log.info("probe gave up on %s :: %s", target[:80], str(e)[:120])
            return None
        raw = out or raw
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

    # 1) three lanes at once. The first one that produces usable media wins and the others are
    #    cancelled on the spot — a lane that has not answered yet is not worth waiting for.
    async def lane_ydl():
        info = await probe(url)
        if not info:
            return None
        _memo_write(host, {"how": "ytdlp", "media": url, "title": info.get("title") or "",
                           "dur": float(info.get("duration") or 0)})
        return pack(info, url), "ytdlp"

    async def lane_page():
        try:
            got = await asyncio.to_thread(page_routes, url,
                                          min(deadline, time.time() + PAGE_BUDGET))
        except Exception as e:  # noqa: BLE001
            log.info("page routes failed %s :: %s", url[:80], str(e)[:150])
            return None
        for route, media in got["routes"]:
            if time.time() > deadline:
                return None
            info = await probe(media)
            if info:
                _memo_write(host, {"how": route, "media": media, "title": got["title"],
                                   "dur": got["dur"]})
                return pack(info, media, title=got["title"], dur=got["dur"]), route
            if _plain_ok(media) and _media_ok(media, min_bytes=50000):
                _memo_write(host, {"how": route + "+direct", "media": media,
                                   "title": got["title"], "dur": got["dur"]})
                return (pack(None, media, True, title=got["title"], dur=got["dur"]),
                        route + "+direct")
        return None

    async def lane_gallery():
        window = max(3.0, min(10.0, deadline - time.time()))
        gal, _secs = await gallery_resolve(url, timeout=window)
        if not gal:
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

    lanes = {asyncio.create_task(lane_ydl()): "yt-dlp",
             asyncio.create_task(lane_page()): "الصفحة",
             asyncio.create_task(lane_gallery()): "gallery-dl"}
    started = {t: time.time() for t in lanes}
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
                    continue
                if got:
                    for other in lanes:
                        other.cancel()
                    link, how = got
                    log.info("lane %s won for %s in %.2fs (cancelled %d other lane(s))",
                             how, host, time.time() - started[t], len(lanes))
                    return link, how, tried, raw
    finally:
        for t in lanes:
            t.cancel()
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
    await edit_status(status, "بنزّل %s ملف... ⏳" % _ar(len(urls)))
    outdir = os.path.join(WORK, str(update.effective_user.id), "gal")
    os.makedirs(outdir, exist_ok=True)
    stamp = int(time.time())
    quiet = _Quiet()
    paths = []
    for i, u in enumerate(urls):
        ext = os.path.splitext(u.split("?")[0])[1].lower() or ".jpg"
        path = os.path.join(outdir, "g_%s_%d%s" % (stamp, i, ext))
        try:
            await download_direct(u, path, status if i == 0 else quiet)
            if os.path.getsize(path) > 0:
                paths.append(path)
        except Exception as e:  # noqa: BLE001
            log.info("gallery item failed %s :: %s", u[:90], str(e)[:120])
    if not paths:
        await edit_status(status, "لقيت اللينكات بس التنزيل فشل. جرّب تاني.")
        return
    await edit_status(status, "بنرفع على تيليجرام... 📤")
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
            await edit_status(status, "مش قادر أفتح اللينك ده.\n" + (err or ""))
            return
        info = {"url": url, "direct": info["direct"], "title": info["title"],
                "dur": info["dur"], "site": info["site"], "size": info.get("size") or 0,
                "fmts": []}
    else:
        t0 = time.time()
        tick = asyncio.create_task(_progress(status, t0))
        try:
            info, how, tried, raw = await asyncio.wait_for(
                resolve_media(url, site, status), RESOLVE_HARD)
        except asyncio.TimeoutError:
            log.warning("link resolve hit the %ss ceiling on %s", RESOLVE_HARD, url)
            info, how, tried, raw = None, "", [], "timeout"
        finally:
            tick.cancel()
        if not info:
            log.warning("link cascade failed %s :: tried=%s :: %s", url,
                        ",".join(n for n, _ in tried), (raw or "")[-400:])
            try:
                info, how = await asyncio.wait_for(retry_pass(url, site), RETRY_BUDGET + 5)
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
            await edit_status(status, _fail_line(url))
            return

    ctx.user_data["link"] = info
    jid = job_new(update.effective_user.id, info)
    if info.get("gallery"):
        log.info("link gallery site=%s how=%s files=%d", site, how, len(info["gallery"]))
        await send_gallery(update, ctx, info, status)
        return
    title = (info.get("title") or "").strip()[:120]
    dur = float(info.get("dur") or 0)
    log.info("link ok site=%s how=%s dur=%.1f size=%s title=%s", site, how, dur,
             info.get("size") or 0, title)

    quals = _quality_menu(info)
    heights = [q for q in quals if q["k"].startswith("q") and q["k"] != "qw"]
    if len(heights) <= 1:
        # no real choice: skip the question and just download it
        fmts = info.get("fmts") or []
        audio_only = bool(fmts) and not any(f.get("v") for f in fmts)
        want = "a" if (not heights and audio_only) else "v"
        log.info("link single quality site=%s how=%s -> downloading as %s", site, how, want)
        await do_link_download(update, ctx, want, jid=jid)
        return

    text = _offer_text(title, site, dur, info.get("size") or 0, ask="اختار الجودة:")
    kb = kb_quals(quals, jid)
    try:
        await status.edit_text(text, reply_markup=kb)
    except Exception:  # noqa: BLE001
        await msg.reply_text(text, reply_markup=kb)


async def _grab(link, want, outdir, stamp, status):
    """Produce one file: the video, or its mp3. Returns (path, arabic_error)."""
    site = link.get("site") or ""
    direct = link.get("direct")
    q = want[1:] if want.startswith("q") else ""
    path = None
    if direct:
        path = os.path.join(outdir, "lnk_%s.mp4" % stamp)
        try:
            await download_direct(direct, path, status)
        except Exception as e:  # noqa: BLE001
            log.warning("direct download failed %s :: %s", link.get("url"), str(e)[:300])
            return None, "التنزيل قطع. جرّب تاني."
    else:
        outtmpl = os.path.join(outdir, "lnk_%s.%%(ext)s" % stamp)
        state = {"pct": -10.0, "at": 0.0}

        async def on_line(line):
            hit = re.search(r"\[download\]\s+([\d.]+)%", line)
            if not hit:
                return
            pct = float(hit.group(1))
            now = time.time()
            if pct - state["pct"] >= 10 and now - state["at"] > 3:
                state["pct"], state["at"] = pct, now
                await edit_status(status, "بنزّل... %d%% ⏳" % int(pct))

        common = (_ydl_site_args(link["url"])
                  + ["--max-filesize", str(YDL_MAX_BYTES), "-o", outtmpl])
        if want == "a":
            args = ["-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", "5"] + common + [link["url"]]
        else:
            args = (["-f", _ydl_format(link["url"], want, q),
                     "--merge-output-format", "mp4", "--remux-video", "mp4"] + common + [link["url"]])
        rc, out, killed = await run_ydl_smart(args, YDL_TIMEOUT, on_line, url=link["url"])
        made = []
        for name in sorted(os.listdir(outdir)):
            if name.startswith("lnk_%s." % stamp):
                p = os.path.join(outdir, name)
                if name.endswith((".part", ".ytdl")) or not os.path.isfile(p):
                    continue
                if os.path.getsize(p) > 0:
                    made.append(p)
        if not made:
            log.warning("download failed rc=%s killed=%s :: %s", rc, killed, (out or "")[-500:])
            return None, ydl_reason(out, "timeout" if killed else "error", site)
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


def kb_job(jid):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("✖️ إلغاء التنزيل", callback_data="job:x:" + jid)]])


def kb_job_retry(jid):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔁 حاول تاني", callback_data="job:again:" + jid)]])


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
    status = await msg.reply_text("بنزّل... ⏳ (ممكن ياخد دقيقة أو اتنين)",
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
        await edit_status(status, "بنزّل... ⏳ (ممكن ياخد دقيقة أو اتنين)", markup=kb_job(jid))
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
    msg = update.callback_query.message if update.callback_query else update.effective_message
    link = job["link"]
    want = job["want"]
    dur = float(link.get("dur") or 0)
    title = (link.get("title") or "").strip()
    site = link.get("site") or ""
    path, err = await _grab(link, want, outdir, stamp, status)
    if not path:
        await edit_status(status, "التنزيل ما نجحش.\n" + (err or ""))
        return

    info = await probe(path)
    size = os.path.getsize(path)
    if want != "a" and not (info.get("width") or info.get("height")):
        log.info("downloaded file has no video stream, sending it as audio")
        want = "a"
    if want != "a" and size > MAX_OUT:
        if dur and dur > 240:
            await edit_status(
                status,
                "الفيديو نزّل بس حجمه %s وأكبر من حد تيليجرام (50 ميجا)، ومدته %s طويلة "
                "على السيرفر عشان أضغطه.\nبنزّل الصوت بدالها..." % (mb(size), hms(dur)),
            )
            stamp = int(time.time())
            path, err = await _grab(link, "a", outdir, stamp, status)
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
        await edit_status(
            status,
            "نزّلته بس حجمه %s وأكبر من حد تيليجرام (50 ميجا) حتى بعد الضغط.\n"
            "اختار 🎵 صوت MP3 وأنا أبعتهالك." % mb(size),
        )
        return

    await edit_status(status, "بنرفع على تيليجرام... 📤")
    real_dur = int(info.get("duration") or dur or 0)
    ctx.user_data["media"] = {
        "path": path, "kind": "audio" if want == "a" else "video",
        "dur": real_dur, "w": info.get("width", 0), "h": info.get("height", 0),
    }
    caption = ("🎵 " + (title or site)) if want == "a" else ("🎬 " + (title or site))
    try:
        with open(path, "rb") as fh:
            if want == "a":
                await msg.reply_audio(audio=fh, title=title[:60] or "audio",
                                      caption=caption, reply_markup=kb_audio())
            else:
                await msg.reply_video(video=fh, caption=caption, duration=real_dur,
                                      width=info.get("width", 0), height=info.get("height", 0),
                                      supports_streaming=True, reply_markup=kb_video())
    except Exception as e:  # noqa: BLE001
        log.exception("upload failed")
        await edit_status(status, "نزّلته بس الرفع على تيليجرام فشل. جرّب تاني.")
        return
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
            with urllib.request.urlopen(req, timeout=60) as resp, open(dst + ".part", "wb") as fh:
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


def kb_scan():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📄 PDF واحد", callback_data="scan:pdf"),
         InlineKeyboardButton("🔤 النص", callback_data="scan:txt")],
        [InlineKeyboardButton("🗑️ ابدأ من جديد", callback_data="scan:clear")],
    ])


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
        await f.download_to_drive(src)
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
def _btn(label, data):
    return InlineKeyboardButton(label, callback_data=data)


# Every level: one-line text + its own buttons. No feature appears twice.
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
    "deen": "🕌 إسلاميات\nاختار 👇",
    "help": "ℹ️ المساعدة 👇",
}


def kb_main():
    return InlineKeyboardMarkup([
        [_btn("🏪 شغل المخزن", "menu:makhzan"), _btn("🔍 قارن منتج", "deals:compare")],
        [_btn("🤖 ذكاء اصطناعي", "menu:ai"), _btn("🖼️ الملفات", "menu:files")],
        [_btn("🕌 إسلاميات", "menu:deen"), _btn("ℹ️ المساعدة", "menu:help")],
        [_btn("👀 متابعاتي", "deals:watch"), _btn("⚙️ الإعدادات", "menu:settings")],
    ])


def kb_menu_makhzan():
    return InlineKeyboardMarkup([
        [_btn("✍️ عدّل الشيت", "xl:ask"), _btn("📚 الشيتات", "mz:list")],
        [_btn("🎛️ داش بورد", "xl:dash"), _btn("📊 رسم بياني", "xl:chart")],
        [_btn("🧮 جدول ملخص", "xl:sum"), _btn("🏪 المخزن", "mz:stock")],
        [_btn("➕ كمان", "menu:makhzan2")],
        [_btn("↩️ رجوع", "menu:main")],
    ])


def kb_menu_makhzan2():
    return InlineKeyboardMarkup([
        [_btn("📊 اسأل الشيت", "ai:sheet"), _btn("🎨 نسّق الشيت", "xl:fmt")],
        [_btn("🧹 نضّف الصفوف", "xl:clean"), _btn("🗂️ ادمج الشيتات", "xl:merge")],
        [_btn("👀 اعرض الجدول", "xl:view")],
        [_btn("📜 ماكرو", "xl:macro")],
        [_btn("↩️ رجوع", "menu:makhzan")],
    ])


def kb_menu_ai():
    return InlineKeyboardMarkup([
        [_btn("🎬 اكتب سكريبت", "ai:script"), _btn("📝 لخّص مستند", "ai:sum")],
        [_btn("📄 خطاب رسمي", "ai:letter"), _btn("💬 كلمني", "ai:chat")],
        [_btn("🎨 اعمل صورة", "x:img"), _btn("➕ كمان", "menu:ai2")],
        [_btn("↩️ رجوع", "menu:main")],
    ])


def kb_menu_ai2():
    return InlineKeyboardMarkup([
        [_btn("📢 إدارة القناة", "ai:channel"), _btn("🎬 فيديو من نص", "ai:aivid")],
        [_btn("🧠 وصف الصورة", "x:revprompt"), _btn("🔤 ترجمة", "x:tr")],
        [_btn("🖼️ ترجمة صورة", "x:imgtr"), _btn("🔊 نص لصوت", "x:tts")],
        [_btn("↩️ رجوع", "menu:ai")],
    ])


def kb_menu_files():
    return InlineKeyboardMarkup([
        [_btn("🎬 فيديو", "menu:video"), _btn("🎵 صوت", "menu:audio")],
        [_btn("🖼️ صور", "menu:photos"), _btn("📄 مستندات", "menu:docs")],
        [_btn("🗂️ ملفاتي", "fm:home"), _btn("💾 الأرشيف", "x:archive")],
        [_btn("🎬 فيديو من صور", "vid:go")],
        [_btn("🧰 أدوات صغيرة", "menu:tools")],
        [_btn("↩️ رجوع", "menu:main")],
    ])


def kb_menu_video():
    return InlineKeyboardMarkup([
        [_btn("🔁 غيّر الصيغة", "x:fmtmenu:v")],
        [_btn("🗜️ اضغط", "op:compress"), _btn("✂️ اقص", "op:trim")],
        [_btn("📐 غيّر المقاس", "op:aspect"), _btn("⏩ سرّع", "op:speed")],
        [_btn("🎞️ صورة متحركة", "op:gif"), _btn("➕ كمان", "menu:video2")],
        [_btn("↩️ رجوع", "menu:files")],
    ])


def kb_menu_video2():
    return InlineKeyboardMarkup([
        [_btn("🖼️ اطلع صورة", "op:frame"), _btn("🎞️ اطلع إطارات", "x:frames")],
        [_btn("🔄 لف الفيديو", "op:rotate"), _btn("🔇 شيل الصوت", "op:mute")],
        [_btn("🎵 حط موسيقى", "op:merge")],
        [_btn("↩️ رجوع", "menu:video")],
    ])


def kb_menu_audio():
    return InlineKeyboardMarkup([
        [_btn("🔁 غيّر الصيغة", "x:fmtmenu:a")],
        [_btn("🎙️ رسالة صوتية", "op:voice"), _btn("⏩ سرّع", "op:speed")],
        [_btn("↩️ رجوع", "menu:files")],
    ])


def kb_menu_photos():
    return InlineKeyboardMarkup([
        [_btn("📄 اعمله مستند", "scan:pdf"), _btn("🔤 اطلع النص", "scan:txt")],
        [_btn("📊 جدول لنص", "x:tablecsv"), _btn("🗜️ اضغط الصورة", "x:imgcompress")],
        [_btn("🖼️ كولاج", "x:collage"), _btn("✏️ اكتب عليها", "x:write")],
        [_btn("🗑️ ابدأ من جديد", "scan:clear")],
        [_btn("↩️ رجوع", "menu:files")],
    ])


def kb_menu_docs():
    return InlineKeyboardMarkup([
        [_btn("🖼️ صور لمستند", "x:scanhint"), _btn("📄 مستند لصور", "x:pdf2img")],
        [_btn("📎 ادمج مستندين", "x:mergepdf"), _btn("🗑️ ابدأ من جديد", "x:pdfclear")],
        [_btn("↩️ رجوع", "menu:files")],
    ])


def kb_menu_tools():
    return InlineKeyboardMarkup([
        [_btn("🧮 حاسبة", "x:calc"), _btn("🔳 كود", "x:qr")],
        [_btn("🔗 نزّل من لينك", "x:linkhint"), _btn("ℹ️ معلومات الملف", "x:info")],
        [_btn("↩️ رجوع", "menu:files")],
    ])


def kb_menu_deen():
    return InlineKeyboardMarkup([
        [_btn("📖 آية اليوم", "deen:ayah"), _btn("📿 أذكار", "deen:adhkar")],
        [_btn("🕌 مواقيت الصلاة", "deen:prayer")],
        [_btn("📖 قرآن الجروبات", "deals:quran"), _btn("📿 أذكار الجروبات", "deals:adhkar")],
        [_btn("↩️ رجوع", "menu:main")],
    ])


def kb_menu_help():
    return InlineKeyboardMarkup([
        [_btn("📋 كل اللي بيعمله", "help:all"), _btn("⌨️ أوامر مكتوبة", "help:cmds")],
        [_btn("↩️ رجوع", "menu:main")],
    ])


# contextual keyboards (shown after a file arrives, not menu levels)
def kb_formats_video():
    return InlineKeyboardMarkup([
        [_btn("MP4", "x:fmt:mp4"), _btn("MKV", "x:fmt:mkv"), _btn("WEBM", "x:fmt:webm")],
        [_btn("AVI", "x:fmt:avi"), _btn("MOV", "x:fmt:mov"), _btn("GIF", "x:fmt:gif")],
        [_btn("↩️ رجوع", "menu:video")],
    ])


def kb_formats_audio():
    return InlineKeyboardMarkup([
        [_btn("MP3", "x:fmt:mp3"), _btn("WAV", "x:fmt:wav"), _btn("OGG", "x:fmt:ogg")],
        [_btn("M4A", "x:fmt:m4a"), _btn("FLAC", "x:fmt:flac"), _btn("AAC", "x:fmt:aac")],
        [_btn("↩️ رجوع", "menu:audio")],
    ])


def kb_tts_rates():
    return InlineKeyboardMarkup([
        [_btn("🐢 بطيء", "x:tts:-25"), _btn("➡️ عادي", "x:tts:0"), _btn("🐇 سريع", "x:tts:40")],
        [_btn("⚡ سريع جداً", "x:tts:80")],
        [_btn("🎙️ بنت (سلمى)", "ttsv:f"), _btn("🎙️ راجل (شاكر)", "ttsv:m")],
        [_btn("↩️ رجوع", "menu:ai2")],
    ])


def kb_photo():
    return InlineKeyboardMarkup([
        [_btn("📄 اعمله مستند", "scan:pdf"), _btn("🔤 اطلع النص", "scan:txt")],
        [_btn("🗜️ اضغط الصورة", "x:imgcompress"), _btn("🖼️ كولاج", "x:collage")],
        [_btn("✏️ اكتب عليها", "x:write"), _btn("📊 جدول لنص", "x:tablecsv")],
        [_btn("🗑️ ابدأ من جديد", "scan:clear")],
        [_btn("↩️ رجوع", "menu:photos")],
    ])


def kb_pdf():
    return InlineKeyboardMarkup([
        [_btn("📄 مستند لصور", "x:pdf2img"), _btn("📎 ادمج مستندين", "x:mergepdf")],
        [_btn("🗑️ ابدأ من جديد", "x:pdfclear")],
        [_btn("↩️ رجوع", "menu:docs")],
    ])


MENU_KBS = {
    "main": kb_main, "makhzan": kb_menu_makhzan, "makhzan2": kb_menu_makhzan2,
    "ai": kb_menu_ai, "ai2": kb_menu_ai2,
    "files": kb_menu_files, "video": kb_menu_video, "video2": kb_menu_video2,
    "audio": kb_menu_audio, "photos": kb_menu_photos, "docs": kb_menu_docs,
    "tools": kb_menu_tools, "deen": kb_menu_deen, "help": kb_menu_help,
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
FONT_URL = ("https://github.com/google/fonts/raw/main/ofl/notonaskharabic/"
            "NotoNaskhArabic%5Bwght%5D.ttf")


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


def _ensure_font():
    d = os.path.join(WORK, "fonts")
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "arabic.ttf")
    if os.path.exists(p) and os.path.getsize(p) > 50000:
        return p
    import urllib.request

    req = urllib.request.Request(FONT_URL, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as resp, open(p + ".part", "wb") as fh:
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
    with urllib.request.urlopen(req, timeout=60) as resp:
        event_id = json.loads(resp.read().decode()).get("event_id")
    if not event_id:
        raise RuntimeError("no event id")
    with urllib.request.urlopen(FLUX_BASE + "/" + event_id, timeout=120) as resp:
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
    with urllib.request.urlopen(dl, timeout=90) as resp, open(raw_img, "wb") as fh:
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
        with urllib.request.urlopen(req, timeout=100) as resp, open(out, "wb") as fh:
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


def kb_gen():
    return InlineKeyboardMarkup([
        [_btn("واقعي", "img:style:realistic"), _btn("كرتون", "img:style:cartoon"),
         _btn("أنمي", "img:style:anime")],
        [_btn("٣د", "img:style:3d"), _btn("بوستر إعلاني", "img:style:poster")],
        [_btn("🔁 جرّب تاني", "img:again"), _btn("✂️ اقص اللوجو", "img:crop")],
        [_btn("مقاس ١٠٢٤", "img:size:1024"), _btn("مقاس ٧٦٨", "img:size:768")],
        [_btn("⬅️ رجوع", "menu:main")],
    ])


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


def _num(raw):
    try:
        return float(raw.replace(",", ""))
    except ValueError:
        return None


def _fmt(n):
    if n is None:
        return "؟"
    if abs(n) >= 100:
        return "{:,.2f}".format(n).rstrip("0").rstrip(".")
    return ("%.4f" % n).rstrip("0").rstrip(".")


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


def kb_frames():
    return InlineKeyboardMarkup([
        [_btn("كل ٢ ثانية", "x:frames:2"), _btn("كل ٥ ثواني", "x:frames:5")],
        [_btn("كل ١٠ ثواني", "x:frames:10"), _btn("كل ٣٠ ثانية", "x:frames:30")],
        [_btn("⬅️ رجوع", "menu:video")],
    ])


def kb_slide():
    return InlineKeyboardMarkup([
        [_btn("٢ ثانية للصورة", "x:slide:2"), _btn("٣ ثواني", "x:slide:3"),
         _btn("٥ ثواني", "x:slide:5")],
        [_btn("⬅️ رجوع", "menu:files")],
    ])


def kb_archive():
    return InlineKeyboardMarkup([
        [_btn("💾 احفظ آخر ملف", "x:archsave"), _btn("📂 اعرض الأرشيف", "x:archlist")],
        [_btn("⬅️ رجوع", "menu:files")],
    ])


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


def _col_letter(i):
    from openpyxl.utils import get_column_letter

    return get_column_letter(i)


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


def _headers(ws):
    return [str(ws.cell(row=1, column=c).value or "").strip()
            for c in range(1, ws.max_column + 1)]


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


def _num(v):
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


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


def _default_sheet(wb):
    """The data sheet: skip the sheets we generated ourselves."""
    for ws in wb.worksheets:
        if not ws.title.startswith("لوحة") and not ws.title.startswith("ملخص"):
            return ws
    return wb.worksheets[0]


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


XL_SYSTEM = (
    "You turn an Egyptian Arabic Excel instruction into a JSON list of operations. "
    "Reply with JSON only, no prose, no code fences: {\"ops\":[...]}. "
    "Allowed ops: "
    "add_column {name, formula or value}, rename_column {old,new}, delete_column {column}, "
    "sort {by, desc}, filter {column, eq|contains|gt|lt, invert} , reverse {}, sum {column}, "
    "avg {column}, count {column}, chart {type: bar|line|pie, values, category}, "
    "dashboard {}, format {table?}, conditional {column, below|above|below_avg}, "
    "summary {key, values, func: sum|count}, macro {}, "
    "drop_empty {}, merge_sheets {}, rename_sheet {new}, to_csv {}. "
    "formula uses header names, e.g. \"الكمية * السعر\". Use the exact header names given. "
    "Every op is a flat object with an \"op\" key, like "
    "{\"ops\":[{\"op\":\"delete_column\",\"column\":\"المدينة\"},{\"op\":\"sort\",\"by\":\"السعر\",\"desc\":true}]}."
)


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


def xl_model_ops(instruction, headers, sample):
    import urllib.error

    user = "Headers: %s\nSample rows: %s\nInstruction: %s" % (
        ", ".join(headers), json.dumps(sample, ensure_ascii=False), instruction)
    body = json.dumps({"model": XL_MODEL, "seed": 7, "private": True, "messages": [
        {"role": "system", "content": XL_SYSTEM},
        {"role": "user", "content": user}]}).encode()
    req = urllib.request.Request(XL_TEXT_URL, data=body,
                                 headers={"Content-Type": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")[:300]
        log.warning("xl model http %s :: %s", e.code, txt)
        if e.code in (402, 429) or "FREE_LIMIT" in txt:
            raise RuntimeError("limit")
        raise RuntimeError("http %s" % e.code)
    content = ""
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("bad model reply")
    content = content.strip()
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


def kb_xlsx():
    return InlineKeyboardMarkup([
        [_btn("✍️ عدّل الشيت", "xl:ask")],
        [_btn("🎛️ داش بورد", "xl:dash"), _btn("📊 رسم بياني", "xl:chart")],
        [_btn("🎨 نسّق الشيت", "xl:fmt"), _btn("🧮 جدول ملخص", "xl:sum")],
        [_btn("📊 اسأل الشيت", "ai:sheet"), _btn("🏪 المخزن", "mz:stock")],
        [_btn("↩️ رجوع", "menu:makhzan")],
    ])


def _xl_path(ctx):
    return ctx.user_data.get("xlsx")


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
        await f.download_to_drive(path)
    except Exception as e:  # noqa: BLE001
        log.warning("xlsx download failed: %s", e)
        await edit_status(status, "مش قادر أسحب الملف. جرّب تبعته تاني.")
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


async def do_xl_edit(update, ctx, text):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    path = _xl_path(ctx)
    if not path or not os.path.exists(path):
        await msg.reply_text("ابعتلي ملف الإكسل الأول.")
        return
    status = await msg.reply_text("بطبّق التعديل... 📊")
    try:
        headers, sample = await asyncio.to_thread(_xl_headers_sample, path)
    except Exception:  # noqa: BLE001
        headers, sample = [], []
    ops = []
    try:
        ops = xl_parse_ar(text, headers)
    except Exception as e:  # noqa: BLE001
        log.warning("xl parse failed: %s", e)
    if not ops:
        try:
            ops = await asyncio.to_thread(xl_model_ops, text, headers, sample)
            await edit_status(status, "فهمت المطلوب من الكلام، بطبق... 📊")
        except Exception as e:  # noqa: BLE001
            if "limit" in str(e):
                await edit_status(status, "الخدمة المجانية بتسمح بطلب واحد كل ٤٥ ثانية. استنى شوية وابعت التعديل تاني، "
                                          "أو استخدم الأزرار الجاهزة.")
            else:
                await edit_status(status, "مش فاهم التعديل ده. جرب صيغة أبسط، مثال:\n"
                                          "«ضيف عمود الإجمالي = الكمية * السعر» أو «رتب حسب الإجمالي تنازلي».")
            return
    d = _xl_dir(update.effective_user.id)
    out = os.path.join(d, "edited_%d.xlsx" % int(time.time()))
    try:
        out, notes = await asyncio.to_thread(xl_apply, path, ops, out)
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
    summary = "\n".join("• " + n for n in notes) or "مفيش تغيير واضح"
    await edit_status(status, "تم ✅\n" + summary[:900])
    with open(out, "rb") as fh:
        await msg.reply_document(document=fh, filename="edited.xlsx",
                                 caption="الملف بعد التعديل. لو عايز تعديل تاني ابعته بالعربي.")
    if any(str(o.get("op", "")).lower() == "macro" for o in ops):
        bas = await asyncio.to_thread(xl_macro_file, update.effective_user.id)
        with open(bas, "rb") as fh:
            await msg.reply_document(
                document=fh, filename="NagyTools.bas",
                caption="ماكرو VBA: في إكسل اضغط Alt+F11 ثم File > Import File واختار الملف ده.")


def _xl_headers_sample(path):
    import openpyxl

    wb = openpyxl.load_workbook(path)
    ws = wb.worksheets[0]
    heads = _headers(ws)
    rows = []
    for r in ws.iter_rows(min_row=2, max_row=min(4, ws.max_row), values_only=True):
        rows.append([str(v)[:20] if v is not None else "" for v in r])
    return heads, rows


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
    quick = {"clean": "امسح الصفوف الفاضية", "merge": "ادمج الشيتات",
             "dash": "اعمل داش بورد", "chart": "اعمل رسم بياني أعمدة",
             "fmt": "نسق الشيت", "sum": "اعمل جدول ملخص", "macro": "عايز ماكرو"}
    if act in quick:
        await do_xl_edit(update, ctx, quick[act])
        return
    await msg.reply_text("الزرار ده مش متاح.")


# --------------------------------------------------------------------------
# excel extras: charts, dashboard, formatting, conditional, SUMIF, macro file
# --------------------------------------------------------------------------
XL_NUM_FMT = "#,##0.##"


def _numeric_cols(ws, limit=6):
    cols = []
    for c in range(1, ws.max_column + 1):
        vals = [ws.cell(row=r, column=c).value for r in range(2, min(ws.max_row, 60) + 1)]
        nums = [v for v in vals if _num(v) is not None]
        if nums and len(nums) >= max(2, len(vals) // 2):
            cols.append(c)
    return cols[:limit]


def _text_cols(ws, limit=3):
    cols = []
    for c in range(1, ws.max_column + 1):
        vals = [ws.cell(row=r, column=c).value for r in range(2, min(ws.max_row, 60) + 1)]
        vals = [v for v in vals if v not in (None, "")]
        if vals and all(_num(v) is None for v in vals):
            cols.append(c)
    return cols[:limit]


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
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    if isinstance(data, list) and data:
        return data[0]
    raise RuntimeError("upload failed")


def _hf_call(host, prefix, api, payload, timeout=120):
    req = urllib.request.Request(
        "https://%s%s/call/%s" % (host, prefix, api),
        data=json.dumps({"data": payload}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as resp:
        event_id = json.loads(resp.read().decode()).get("event_id")
    if not event_id:
        raise RuntimeError("no event id")
    with urllib.request.urlopen("https://%s%s/call/%s/%s" % (host, prefix, api, event_id),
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
        with urllib.request.urlopen(req, timeout=70) as resp:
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


def kb_rev():
    return InlineKeyboardMarkup([
        [_btn("🔁 جرّب تاني", "rev:again"), _btn("📋 البرومبت لوحده", "rev:copy")],
        [_btn("🖼️ صورة تانية", "rev:new"), _btn("⬅️ رجوع", "menu:files")],
    ])


def _esc(text):
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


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


def kb_vid():
    return InlineKeyboardMarkup([
        [_btn("🎬 اعمل الفيديو", "vid:go")],
        [_btn("✍️ اكتب كابشن", "vid:cap"), _btn("🎵 ضيف صوت", "vid:audio")],
        [_btn("🗑️ ابدأ من جديد", "vid:clear"), _btn("⬅️ رجوع", "menu:files")],
    ])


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
    """One round trip to the free text model. Raises RuntimeError('limit') on the cap."""
    import urllib.error
    import urllib.request

    body = json.dumps({"model": XL_MODEL, "seed": 11, "private": True,
                       "messages": [{"role": "system", "content": system},
                                    {"role": "user", "content": user}]}).encode()
    req = urllib.request.Request(XL_TEXT_URL, data=body,
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        txt = e.read().decode("utf-8", "replace")[:300]
        log.warning("ai http %s :: %s", e.code, txt)
        if e.code in (402, 429) or "FREE_LIMIT" in txt:
            raise RuntimeError("limit")
        raise RuntimeError("http %s" % e.code)
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("net %s" % e)
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("bad reply")
    content = (content or "").strip()
    if not content:
        raise RuntimeError("empty reply")
    return content


def _ai_err(e):
    return AI_WAIT if str(e) == "limit" else AI_ERR


def kb_ai_menu():
    return kb_menu_ai()


def kb_ai_again(kind):
    return InlineKeyboardMarkup([
        [_btn("🔄 جرّب تاني", "ai:retry:" + kind),
         _btn("🤖 أدوات الذكاء", "menu:ai")],
    ])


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


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if abs(f - round(f)) < 1e-9:
        return "{:,}".format(int(round(f)))
    return "{:,.2f}".format(f)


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
                         % (headers[ci], _num(sum(vals)), _num(sum(vals) / len(vals)),
                            _num(min(vals)), _num(max(vals)), len(vals)))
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
                                "، ".join("%s=%s" % (str(p[0])[:18], _num(p[1]))
                                          for p in pairs[:40])))
                lines.append("مجموع حاصل الضرب لكل الصفوف = %s" % _num(tot))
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
                                "، ".join("%s=%s" % (k, _num(v))
                                          for k, v in sorted(groups.items(), key=lambda x: -x[1]))))
    return "\n".join(lines)


def sheet_dump(path, max_rows=250, max_cols=12):
    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=True)
    lines = []
    for ws in wb.worksheets[:2]:
        lines.append("== الشيت: %s (%d صف × %d عمود)" % (ws.title, ws.max_row, ws.max_column))
        for row in ws.iter_rows(min_row=1, max_row=min(max_rows, ws.max_row),
                                max_col=min(max_cols, ws.max_column), values_only=True):
            lines.append(" | ".join("" if c is None else str(c)[:40] for c in row))
    return "\n".join(lines)


async def do_sheet_question(update, ctx, question):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    path = ctx.user_data.get("xlsx")
    if not path or not os.path.exists(path):
        await msg.reply_text("ابعتلي ملف الإكسل الأول (xlsx)، وبعدين اسألني عنه.")
        return
    ctx.user_data["ai_last"] = ("sheet", question)
    status = await msg.reply_text("بقرا الشيت وبحسب... 📊")
    try:
        dump = await asyncio.to_thread(sheet_dump, path)
        stats = await asyncio.to_thread(sheet_stats, path)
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
        with urllib.request.urlopen(req, timeout=25) as r:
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
        with urllib.request.urlopen(req, timeout=60) as r:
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
        with urllib.request.urlopen(HF_T2V_BASE + "/gradio_api/call/%s/%s"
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
        with urllib.request.urlopen(url, timeout=180) as r:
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
DEAL_MAX_PER_GROUP = 300
DEAL_KEEP_DAYS = 3
DEAL_MAX_GROUPS = 40
DEAL_MAX_TOTAL_MB = 5
DEAL_WORDS = re.compile(
    r"خصم|تخفيض|عرض|عروض|كود|كوبون|كوبونات|برومو|خصومات|%|٪|جنيه|ج\.م|"
    r"EGP|coupon|promo|discount|sale|offer|deal", re.I)
DEAL_URL = re.compile(r"https?://[^\s<>\"']+|t\.me/[^\s<>\"']+")
DEAL_CODE = re.compile(
    r"(?:كود|كود الخصم|كوبون|code|coupon|promo)[\s:\-–]*([A-Za-z0-9_\-]{3,24})", re.I)
DEEN_WORDS = re.compile(
    r"قرآن|القرآن|آية|اية|سورة|سوره|ذكر|أذكار|اذكار|حديث|دعاء|سبحان|الحمد لله|"
    r"لا إله إلا الله|اللهم|استغفار|أستغفر|تسبيح|صدقة|صلى الله عليه وسلم|ﷺ|"
    r"تقبل الله|جزاك الله|رمضان|تلاوة|الشيخ", re.I)
DEEN_ONLY = re.compile(r"^\s*(?:https?://|t\.me/)", re.I)


AR_TATWEEL = "\u0640"
AR_MARKS = re.compile(r"[\u0617-\u061A\u064B-\u0652\u0670\u06D6-\u06ED]")


def _norm_ar(t):
    return AR_MARKS.sub("", (t or "").replace(AR_TATWEEL, ""))


def classify_group_text(text):
    """offer / deen / None - plain code, no model."""
    t = _norm_ar(text or "")
    has_price = bool(re.search(
        r"\d+\s*%|٪|جنيه|ج\.م|EGP|\d+\s*ج(?![ا-ي])|خصم|تخفيض|كوبون|كود|coupon|"
        r"promo|discount|code:|\boffer\b|\bdeal\b|سعر|بدلا من|بدل من", t, re.I))
    if has_price:
        return "offer"
    if DEEN_WORDS.search(t) and len(t) > 25:
        return "deen"
    return None


def _deal_dir():
    os.makedirs(DEAL_DIR, exist_ok=True)
    return DEAL_DIR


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


def kb_sheets():
    return InlineKeyboardMarkup([
        [_btn("🛒 الناقص", "mz:buy"), _btn("✏️ حدّث كمية", "mz:set")],
        [_btn("📥 نزّل الشيت", "mz:file"), _btn("📄 حوّله نص", "xl:csv")],
        [_btn("📄 حوّله مستند", "xl:pdf")],
        [_btn("🆕 شيت جديد", "mz:new"), _btn("🗑️ امسح الشيت", "mz:delask")],
        [_btn("↩️ رجوع", "menu:makhzan")],
    ])


def kb_wb_del(slug):
    return InlineKeyboardMarkup([
        [_btn("✅ أيوه امسحه", "wb:del:" + slug), _btn("❌ لا", "wb:cancel")],
    ])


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
BACKUP_PREFIX = "backup-"
BACKUP_SKIP_DIRS = {".cache", "tests", "deno", "pyli", "node_modules", "__pycache__", "tmp"}
BACKUP_SKIP_NAMES = {"cookies.txt"}
BACKUP_SKIP_EXT = (".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".wav", ".ogg", ".part",
                   ".jpg", ".jpeg", ".png", ".gif", ".webp", ".traineddata")
BACKUP_ONE_MAX = 20 * 1024 * 1024


def storage_info():
    """Where the data lives, and whether that place survives a redeploy."""
    path = os.path.abspath(WORK)
    durable = path.startswith("/data")
    free = total = 0
    try:
        usage = shutil.disk_usage(path)
        free, total = usage.free, usage.total
    except Exception:  # noqa: BLE001
        pass
    return {"path": path, "durable": durable, "free": free, "total": total}


def storage_line():
    s = storage_info()
    where = "قرص دائم (/data)" if s["durable"] else "مساحة مؤقتة (%s)" % s["path"]
    tail = "بيفضل بعد الريستارت والريدبلوي" if s["durable"] else "ممكن يتمسح مع أي ريستارت"
    return "💾 التخزين: %s — %s" % (where, tail)


def _backup_keep(rel):
    """What goes into a backup: his data, never a session file or a media file."""
    parts = rel.replace("\\", "/").split("/")
    if any(p in BACKUP_SKIP_DIRS for p in parts):
        return False
    if parts and parts[0].isdigit():          # per-user download folders
        return False
    if os.path.basename(rel) in BACKUP_SKIP_NAMES:
        return False
    return not rel.lower().endswith(BACKUP_SKIP_EXT)


def backup_make(path=None):
    """One zip of everything worth keeping. Cookies stay out on purpose."""
    import tempfile

    path = path or os.path.join(
        tempfile.gettempdir(), "%s%s.zip" % (BACKUP_PREFIX, time.strftime("%Y%m%d-%H%M")))
    n = 0
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, files in os.walk(WORK):
            dirs[:] = [d for d in dirs if d not in BACKUP_SKIP_DIRS]
            for name in sorted(files):
                full = os.path.join(root, name)
                rel = os.path.relpath(full, WORK)
                if not _backup_keep(rel):
                    continue
                try:
                    if os.path.getsize(full) > BACKUP_ONE_MAX:
                        continue
                    z.write(full, rel.replace(os.sep, "/"))
                    n += 1
                except Exception:  # noqa: BLE001
                    continue
    return path, n


def backup_restore(zip_path):
    """Put a backup back, refusing anything that would land outside WORK."""
    put = 0
    with zipfile.ZipFile(zip_path) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            rel = info.filename.replace("\\", "/")
            if rel.startswith("/") or ".." in rel.split("/") or ":" in rel.split("/")[0]:
                raise ValueError("path outside the work dir: %r" % rel[:60])
            if not _backup_keep(rel):
                continue
            if info.file_size > BACKUP_ONE_MAX:
                continue
            dest = os.path.join(WORK, *rel.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with z.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
            put += 1
    return put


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
        await f.download_to_drive(path)
    except Exception as e:  # noqa: BLE001
        log.warning("restore download failed: %s", e)
        await edit_status(status, "مش قادر أسحب الملف. جرّب تبعته تاني.")
        return
    try:
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if not n.endswith("/")]
    except Exception:  # noqa: BLE001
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


BACKUP_EVERY = 24 * 3600


async def backup_loop(app):
    """No durable disk here: keep one backup document a day in his own chat."""
    await asyncio.sleep(90)          # let the bot settle after a redeploy
    while True:
        owner = _owner_uid()
        if owner:
            path = ""
            try:
                path, n = await asyncio.to_thread(backup_make)
                size = os.path.getsize(path) if os.path.exists(path) else 0
                if 0 < size <= MAX_OUT:
                    with open(path, "rb") as fh:
                        await app.bot.send_document(
                            chat_id=owner, document=fh,
                            filename=os.path.basename(path),
                            caption=("📦 نسخة احتياطية يومية — %s ملف (%s).\n"
                                     "التخزين على السيرفر مؤقت، فالنسخة دي هي اللي بترجّع "
                                     "بياناتك لو ضاعت. عايز ترجّعها؟ ابعتهالي تاني."
                                     % (_ar(n), mb(size))))
                    log.info("daily backup sent: %d files, %s", n, mb(size))
                else:
                    log.warning("daily backup skipped: %s bytes", size)
            except Exception as e:  # noqa: BLE001
                log.warning("daily backup failed: %s", str(e)[:200])
            finally:
                if path:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
        await asyncio.sleep(BACKUP_EVERY)


# --------------------------------------------------------------------------
# operations log and stats: what the bot did, when, and how it went
# --------------------------------------------------------------------------
OPS_FILE = os.path.join(WORK, "ops.jsonl")
OPS_KEEP = 2000


def ops_log(kind, ok=True, secs=0.0, note=""):
    """One line per finished job. Never raises: the bot must not fail over its own diary."""
    try:
        rec = {"t": int(time.time()), "k": str(kind)[:40], "ok": bool(ok),
               "s": round(float(secs or 0), 2), "n": str(note or "")[:120]}
        with open(OPS_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if os.path.getsize(OPS_FILE) > 400 * 1024:
            with open(OPS_FILE, encoding="utf-8") as fh:
                keep = fh.readlines()[-OPS_KEEP:]
            with open(OPS_FILE, "w", encoding="utf-8") as fh:
                fh.writelines(keep)
    except Exception:  # noqa: BLE001
        pass


def ops_read(limit=400):
    out = []
    try:
        with open(OPS_FILE, encoding="utf-8") as fh:
            for line in fh.readlines()[-limit:]:
                try:
                    out.append(json.loads(line))
                except Exception:  # noqa: BLE001
                    continue
    except Exception:  # noqa: BLE001
        pass
    return out


def ops_stats(days=7):
    """Counts per kind for the window, plus the raw rows."""
    since = time.time() - days * 86400
    rows = [r for r in ops_read() if r.get("t", 0) >= since]
    per = {}
    for r in rows:
        d = per.setdefault(str(r.get("k") or "?"), {"ok": 0, "fail": 0, "secs": 0.0})
        d["ok" if r.get("ok") else "fail"] += 1
        d["secs"] += float(r.get("s") or 0)
    return per, rows


def ops_text(days=7):
    per, rows = ops_stats(days)
    lines = ["📊 إحصائيات آخر %s يوم" % _ar(days), ""]
    if not per:
        lines.append("مفيش عمليات مسجلة لسه. أي تنزيل أو تعديل بيسجل نفسه هنا.")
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
            when = time.strftime("%H:%M", time.localtime(r.get("t", 0)))
            lines.append("  %s · %s · %s%s" % (
                when, r.get("k"), "✅" if r.get("ok") else "❌",
                (" · " + str(r.get("n"))[:40]) if r.get("n") else ""))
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
            if f.endswith((".part", ".json", ".ytdl")):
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


def kb_fm_search(rows):
    buttons = [[_btn("%s · %s" % (r["name"][:24], _human(r["size"])), "fm:i:" + r["key"])]
               for r in rows]
    buttons.append([_btn("🔎 دوّر تاني", "fm:find"), _btn("↩️ ملفاتي", "fm:home")])
    return InlineKeyboardMarkup(buttons)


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


def kb_fm_item(row):
    return InlineKeyboardMarkup([
        [_btn("📤 ابعتهولي", "fm:s:" + row["key"]), _btn("✏️ غيّر الاسم", "fm:r:" + row["key"])],
        [_btn("🗑️ امسح", "fm:d:" + row["key"])],
        [_btn("↩️ ملفاتي", "fm:home")],
    ])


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


ST_DIR = os.path.join(WORK, "settings")
ST_PAGES = (8, 12, 20)
ST_DEFAULTS = {"watch": True, "group_reply": False, "photo_video": True, "ai": True,
               "page": 8, "youtube": True, "ytjs": False}
ST_LABELS = (("watch", "🔔 تنبيه السعر"),
             ("group_reply", "💬 الرد على الجروبات"), ("photo_video", "🎬 الفيديو من الصور"),
             ("ai", "🤖 الذكاء الاصطناعي"))
ST_KEYS = tuple(ST_DEFAULTS)


def _st_path(uid):
    return os.path.join(ST_DIR, "%d.json" % int(uid))


def st_load(uid):
    """Always returns a full, sane dict: missing file or junk never crashes."""
    d = dict(ST_DEFAULTS)
    p = _st_path(uid)
    try:
        with open(p, encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        return d
    except Exception as e:  # noqa: BLE001
        log.warning("settings unreadable, using defaults: %s", e)
        try:
            os.replace(p, p + ".bad")
        except Exception:  # noqa: BLE001
            pass
        return d
    if not isinstance(raw, dict):
        return d
    for k in ST_DEFAULTS:
        if k not in raw:
            continue
        v = raw[k]
        if k == "page":
            try:
                v = int(v)
            except (TypeError, ValueError):
                continue
            if v not in ST_PAGES:
                continue
        else:
            v = bool(v)
        d[k] = v
    return d


def st_save(uid, d):
    try:
        os.makedirs(ST_DIR, exist_ok=True)
        tmp = _st_path(uid) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False)
        os.replace(tmp, _st_path(uid))
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("settings save failed: %s", e)
        return False


def st_on(uid, key):
    return bool(st_load(uid).get(key, ST_DEFAULTS.get(key)))


def st_toggle(uid, key):
    d = st_load(uid)
    if key not in ST_KEYS:
        return d
    d[key] = not bool(d.get(key))
    st_save(uid, d)
    return d


def st_page(uid):
    try:
        return int(st_load(uid).get("page") or 8)
    except Exception:  # noqa: BLE001
        return 8


def st_cycle_page(uid):
    d = st_load(uid)
    try:
        i = ST_PAGES.index(int(d.get("page") or 8))
    except ValueError:
        i = 0
    d["page"] = ST_PAGES[(i + 1) % len(ST_PAGES)]
    st_save(uid, d)
    return d["page"]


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


def _dir_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def _human(n):
    n = float(n or 0)
    for unit in ("بايت", "كيلو", "ميجا", "جيجا"):
        if n < 1024 or unit == "جيجا":
            out = ("%d %s" % (n, unit)) if unit == "بايت" else ("%.1f %s" % (n, unit))
            return _ar(out)
        n /= 1024.0
    return _ar("%d بايت" % n)


def _built_at():
    try:
        return time.strftime("%d/%m %H:%M", time.localtime(os.path.getmtime(os.path.abspath(__file__))))
    except Exception:  # noqa: BLE001
        return "؟"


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
        [_btn("🗑️ إدارة البيانات", "set:data"), _btn("📦 نسخة احتياطية", "set:backup")],
        [_btn("📊 إحصائيات وسجل", "set:stats")],
        [_btn("↩️ رجوع", "menu:main")],
    ])


def kb_set_data():
    return InlineKeyboardMarkup([
        [_btn("امسح المتابعات", "set:ask:watch"), _btn("امسح رسايل الجروبات", "set:ask:groups")],
        [_btn("امسح الشيتات", "set:ask:sheets"), _btn("🔄 إعادة ضبط", "set:ask:reset")],
        [_btn("📦 نسخة احتياطية", "set:backup"), _btn("📥 استرجاع نسخة", "set:restore")],
        [_btn("🔑 دخول المواقع", "set:ck")],
        [_btn("↩️ رجوع", "set:main")],
    ])


def kb_set_ask(what):
    return InlineKeyboardMarkup([
        [_btn("نعم، امسح", "set:yes:%s" % what), _btn("لأ، سيبها", "set:data")],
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
        "١. نزّل Firefox وضيف إضافة Get cookies.txt LOCALLY.",
        "٢. سجّل دخول على المواقع اللي محتاجها في نفس المتصفح.",
        "٣. من الإضافة اعمل Export، وطلع ملف cookies.txt.",
        "٤. دوس «🔗 لينك التحميل» تحت والصق المحتوى، أو ابعت الملف هنا كملف.",
        "بعدها دوس «✅ اختبر».",
    ])


def kb_ck():
    return InlineKeyboardMarkup([
        [_btn("🔗 لينك التحميل", "set:ck:link"), _btn("✅ اختبر", "set:ck:test")],
        [_btn("🗑️ امسح الجلسة", "set:ck:del"), _btn("↩️ رجوع", "set:data")],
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
        await f.download_to_drive(path)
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
        if act == "restore_no" or not path:
            await _show_settings(update, ctx, "مش هرجّع حاجة، وبياناتك زي ما هي.")
            return
        try:
            n = await asyncio.to_thread(backup_restore, path)
        except Exception as e:  # noqa: BLE001
            log.warning("restore failed: %s", str(e)[:200])
            await msg.reply_text("الملف ده مش نسخة سليمة، أو فيه مسار غريب. مش هلمس بياناتك.")
            return
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        ops_log("restore", True, 0, "%d files" % n)
        await _show_settings(update, ctx, "📥 رجّعت %s ملف من النسخة." % _ar(n))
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


def kb_mz():
    return InlineKeyboardMarkup([
        [_btn("🛒 الناقص", "mz:buy"), _btn("✏️ حدّث كمية", "mz:set")],
        [_btn("📥 نزّل الشيت", "mz:file"), _btn("🗑️ امسح الشيت", "mz:delask")],
        [_btn("↩️ رجوع", "menu:makhzan")],
    ])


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
_AR_DIGITS = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")
_COMPARE_FILLER = {
    "عرض", "عروض", "تخفيض", "تخفيضات", "خصم", "جديد", "جديدة", "الان", "وصل", "وصلت",
    "متوفر", "اتوفر", "كمية", "بسعر", "سعر", "جنيه", "ج", "للبيع", "امازون", "من", "في",
    "على", "مع", "الي", "او", "و", "هو", "هي", "ده", "دي", "كمان", "بس", "فقط", "جميع",
    "كل", "اقوى", "افضل", "اصلي", "جودة", "عالية", "لينك", "رابط", "كود", "كوبون", "code",
}


def _ar(n):
    return str(n).translate(_AR_DIGITS)


def _num(raw):
    if raw is None:
        return None
    try:
        return float(str(raw).replace(",", "").strip())
    except ValueError:
        return None


def _fmt_num(v):
    if v is None:
        return ""
    if abs(v - round(v)) < 0.01:
        return "{:,}".format(int(round(v)))
    return "{:,.2f}".format(v)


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


_DEEN_WORDS = ("الله", "القرآن", "القران", "النبي", "النبي", "صلى", "حديث", "أذكار",
               "اذكار", "سورة", "آية", "اية", "الشيخ", "دعاء", "تسبيح", "الحمد",
               "اللهم", "سبحان", "تلاوة", "المصحف", "استغفار", "المنشاوي", "قرآن")


def _deen_score(text):
    t = _norm_ar(text or "")
    return sum(1 for w in _DEEN_WORDS if w in t)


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
            if kind == "deen":
                if len(title) < 12 or _deen_score(seg) < 2:
                    continue
                item = {"title": _title_of(seg, 110), "src": src, "url": "", "t": row.get("t")}
                key = re.sub(r"\s+", " ", title)[:60]
                if key in seen_title:
                    continue
                seen_title.append(key)
                items.append(item)
                continue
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


def _esc(t):
    return html_lib.escape(str(t or ""), quote=False)


def _cut(text, n):
    """Shorten on a word boundary so a line never ends mid-word."""
    text = (text or "").strip()
    if len(text) <= n:
        return text
    cut = text[:n]
    if " " in cut[int(n * 0.6):]:
        cut = cut[:cut.rfind(" ")]
    return cut.rstrip(" ،-·") + "…"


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
    if kind == "deen":
        head = "🕌 %s منشور · %s مصدر" % (_ar(total_found), _ar(srcs))
    else:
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
        if kind == "deen":
            blocks.append("• %s — %s" % (_esc(_cut(it["title"], 95)),
                                          _esc(_cut(it.get("src") or "", 26))))
        else:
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


def kb_digest(kind="offer", page=0, pages=1):
    rows = []
    nav = []
    if page > 0:
        nav.append(_btn("⬅️ صفحة %s" % _ar(page), "deals:pg:%s:%d" % (kind, page - 1)))
    if page + 1 < pages:
        nav.append(_btn("صفحة %s ➡️" % _ar(page + 2), "deals:pg:%s:%d" % (kind, page + 1)))
    if nav:
        rows.append(nav)
    base = kb_deen()
    rows.extend(base.inline_keyboard)
    return InlineKeyboardMarkup(rows)


# --------------------------------------------------------------------------
# compare the same product across sources
# --------------------------------------------------------------------------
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


def kb_prices():
    return InlineKeyboardMarkup([
        [_btn("🔍 قارن منتج", "deals:compare"), _btn("👀 متابعاتي", "deals:watch")],
        [_btn("↩️ رجوع", "menu:main")],
    ])


async def show_digest(update, ctx, kind="deen", page=0):
    """One screen of the digest, with the المزيد button when there is more."""
    msg = update.callback_query.message if update.callback_query else update.effective_message
    text, pages, page = await asyncio.to_thread(
        deal_page, 24, kind, page, await asyncio.to_thread(st_page, update.effective_user.id))
    if not text:
        empty = ("مفيش منشورات دينية متسجلة في آخر ٢٤ ساعة.\n"
                 "ضيفني في جروبات الأذكار والقرآن، وخد بالك إني بقرا الرسايل الجديدة بس.")
        await msg.reply_text(empty, reply_markup=kb_deen())
        return
    kb = kb_digest(kind, page, pages)
    if update.callback_query is not None:
        try:
            await msg.edit_text(text, reply_markup=kb, parse_mode="HTML")
            return
        except Exception as e:  # noqa: BLE001
            log.warning("digest edit failed: %s", e)
    await msg.reply_text(text, reply_markup=kb, parse_mode="HTML")


async def do_deen_digest(update, ctx, kind="deen"):
    await show_digest(update, ctx, "deen", 0)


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
# islamic bits: verse of the day, adhkar, prayer times for Port Said
# --------------------------------------------------------------------------
PRAYER_LAT, PRAYER_LON = 31.2653, 32.3019
DEEN_CACHE = os.path.join(WORK, "deen_cache.json")
AYAH_REFS = [
    "2:255", "2:286", "3:139", "3:159", "3:200", "4:103", "6:17", "7:96", "9:51",
    "10:62", "11:88", "13:11", "13:28", "14:7", "16:97", "17:80", "18:10", "20:114",
    "21:87", "24:35", "25:74", "29:69", "33:3", "33:41", "39:53", "40:60", "41:30",
    "49:13", "55:13", "57:4", "59:22", "64:11", "65:3", "67:1", "94:5", "94:6",
    "103:3", "112:1",
]
ADHKAR_MORNING = [
    ("آية الكرسي", "اقرأها مرة واحدة في الصباح."),
    ("أَصْبَحْنَا وَأَصْبَحَ الْمُلْكُ لِلَّهِ، وَالْحَمْدُ لِلَّهِ، لَا شَرِيكَ لَهُ.", "مرة واحدة"),
    ("اللَّهُمَّ بِكَ أَصْبَحْنَا، وَبِكَ أَمْسَيْنَا، وَبِكَ نَحْيَا، وَبِكَ نَمُوتُ، وَإِلَيْكَ النُّشُورُ.", "مرة واحدة"),
    ("حَسْبِيَ اللَّهُ لَا إِلَهَ إِلَّا هُوَ عَلَيْهِ تَوَكَّلْتُ وَهُوَ رَبُّ الْعَرْشِ الْعَظِيمِ.", "٧ مرات"),
    ("أَعُوذُ بِكَلِمَاتِ اللَّهِ التَّامَّاتِ مِنْ شَرِّ مَا خَلَقَ.", "٣ مرات"),
    ("سُبْحَانَ اللَّهِ وَبِحَمْدِهِ.", "١٠٠ مرة"),
    ("رَضِيتُ بِاللَّهِ رَبًّا، وَبِالْإِسْلَامِ دِينًا، وَبِمُحَمَّدٍ ﷺ نَبِيًّا.", "٣ مرات"),
]
ADHKAR_EVENING = [
    ("آية الكرسي", "اقرأها مرة واحدة في المساء."),
    ("أَمْسَيْنَا وَأَمْسَى الْمُلْكُ لِلَّهِ، وَالْحَمْدُ لِلَّهِ، لَا شَرِيكَ لَهُ.", "مرة واحدة"),
    ("اللَّهُمَّ بِكَ أَمْسَيْنَا، وَبِكَ أَصْبَحْنَا، وَبِكَ نَحْيَا، وَبِكَ نَمُوتُ، وَإِلَيْكَ الْمَصِيرُ.", "مرة واحدة"),
    ("حَسْبِيَ اللَّهُ لَا إِلَهَ إِلَّا هُوَ عَلَيْهِ تَوَكَّلْتُ وَهُوَ رَبُّ الْعَرْشِ الْعَظِيمِ.", "٧ مرات"),
    ("أَعُوذُ بِكَلِمَاتِ اللَّهِ التَّامَّاتِ مِنْ شَرِّ مَا خَلَقَ.", "٣ مرات"),
    ("سُبْحَانَ اللَّهِ وَبِحَمْدِهِ.", "١٠٠ مرة"),
    ("رَضِيتُ بِاللَّهِ رَبًّا، وَبِالْإِسْلَامِ دِينًا، وَبِمُحَمَّدٍ ﷺ نَبِيًّا.", "٣ مرات"),
]


def _deen_cache_load():
    try:
        with open(DEEN_CACHE, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:  # noqa: BLE001
        return {}


def _deen_cache_save(data):
    try:
        tmp = DEEN_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False)
        os.replace(tmp, DEEN_CACHE)
    except Exception as e:  # noqa: BLE001
        log.warning("deen cache save failed: %s", e)


def _http_json(url, timeout=20):
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def prayer_times_today():
    """Port Said, Egyptian General Authority method (5). Cached per day."""
    import urllib.parse

    day = time.strftime("%Y-%m-%d")
    cache = _deen_cache_load()
    if cache.get("prayer_day") == day and cache.get("prayer"):
        return cache["prayer"]
    q = urllib.parse.urlencode({
        "latitude": PRAYER_LAT, "longitude": PRAYER_LON, "method": 5,
        "timezonestring": "Africa/Cairo",
    })
    data = _http_json("https://api.aladhan.com/v1/timings?" + q, timeout=25)["data"]
    t = data["timings"]
    hij = data.get("date", {}).get("hijri", {})
    out = {
        "day": day,
        "hijri": "%s %s %s" % (hij.get("day", ""), hij.get("month", {}).get("ar", ""),
                               hij.get("year", "")),
        "times": {k: t[k][:5] for k in ("Fajr", "Sunrise", "Dhuhr", "Asr", "Maghrib", "Isha")},
        "method": (data.get("meta") or {}).get("method", {}).get("name", ""),
    }
    cache["prayer_day"] = day
    cache["prayer"] = out
    _deen_cache_save(cache)
    return out


def ayah_today():
    """One verse, stable for the whole day, cached."""
    day = time.strftime("%Y-%m-%d")
    cache = _deen_cache_load()
    if cache.get("ayah_day") == day and cache.get("ayah"):
        return cache["ayah"]
    idx = int(time.strftime("%j")) % len(AYAH_REFS)
    ref = AYAH_REFS[idx]
    data = _http_json("https://api.alquran.cloud/v1/ayah/" + ref, timeout=25)["data"]
    out = {"ref": ref, "surah": data["surah"]["name"], "n": data["numberInSurah"],
           "text": data["text"], "day": day}
    cache["ayah_day"] = day
    cache["ayah"] = out
    _deen_cache_save(cache)
    return out


def kb_deen():
    return InlineKeyboardMarkup([
        [_btn("📖 قرآن الجروبات", "deals:quran"), _btn("📿 أذكار الجروبات", "deals:adhkar")],
        [_btn("↩️ رجوع", "menu:deen")],
    ])


async def do_ayah(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    try:
        a = await asyncio.to_thread(ayah_today)
    except Exception as e:  # noqa: BLE001
        log.warning("ayah failed: %s", e)
        await msg.reply_text("مش قادر أجيب الآية دلوقتي. جرّب تاني بعد شوية.",
                             reply_markup=kb_deen())
        return
    await send_long(msg, "📖 %s — آية %s\n\n%s" % (a["surah"], a["n"], a["text"]),
                    kb_deen())


async def do_adhkar(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    hour = time.localtime().tm_hour
    morning = 4 <= hour < 16
    items = ADHKAR_MORNING if morning else ADHKAR_EVENING
    head = "📿 أذكار الصباح" if morning else "📿 أذكار المساء"
    lines = [head, ""]
    for text, count in items:
        lines.append("• " + text + "  (" + count + ")")
    await send_long(msg, "\n".join(lines), kb_deen())


async def do_prayer(update, ctx):
    msg = update.callback_query.message if update.callback_query else update.effective_message
    try:
        p = await asyncio.to_thread(prayer_times_today)
    except Exception as e:  # noqa: BLE001
        log.warning("prayer failed: %s", e)
        await msg.reply_text("مش قادر أجيب المواقيت دلوقتي. جرّب تاني بعد شوية.",
                             reply_markup=kb_deen())
        return
    t = p["times"]
    body = (
        "🕌 مواقيت الصلاة في بورسعيد — %s\n%s هـ\n\n"
        "الفجر: %s\nالشروق: %s\nالظهر: %s\nالعصر: %s\nالمغرب: %s\nالعشاء: %s\n\n"
        "الطريقة: الهيئة المصرية العامة للمساحة."
        % (p["day"], p.get("hijri") or "", t["Fajr"], t["Sunrise"], t["Dhuhr"],
           t["Asr"], t["Maghrib"], t["Isha"])
    )
    await send_long(msg, body, kb_deen())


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
        await f.download_to_drive(path)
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
        await tg_file.download_to_drive(path)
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
    await q.answer()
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

    if data.startswith("deen:"):
        act = data.split(":")[1]
        if act == "ayah":
            await do_ayah(update, ctx)
            return
        if act == "adhkar":
            await do_adhkar(update, ctx)
            return
        if act == "prayer":
            await do_prayer(update, ctx)
            return
        await msg.reply_text("الزرار ده مش متاح.", reply_markup=kb_deen())
        return

    if data.startswith("deals:"):
        act = data.split(":")[1]
        if act == "pg":
            parts = data.split(":")
            kind = parts[2] if len(parts) > 2 and parts[2] in ("offer", "deen") else "offer"
            page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
            await show_digest(update, ctx, kind, page)
            return
        if act == "compare":
            await do_compare(update, ctx, "")
            return
        if act == "watch":
            await do_watch_list(update, ctx)
            return
        if act == "quran":
            await do_deen_digest(update, ctx, "deen")
            return
        if act == "adhkar":
            await do_deen_digest(update, ctx, "deen")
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
        await do_xl_tool(update, ctx, data.split(":")[1])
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
    if word in ("القرآن", "القران", "قرآن الجروبات"):
        await do_deen_digest(update, ctx, "deen")
        return
    if word in ("الأذكار", "الاذكار", "أذكار الجروبات"):
        await do_deen_digest(update, ctx, "deen")
        return
    if word in ("آية اليوم", "اية اليوم", "آيه اليوم"):
        await do_ayah(update, ctx)
        return
    if word in ("أذكار", "اذكار"):
        await do_adhkar(update, ctx)
        return
    if word in ("مواقيت الصلاة", "الصلاة", "مواعيد الصلاة"):
        await do_prayer(update, ctx)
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
        await tg_file.download_to_drive(path)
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
    await tg_file.download_to_drive(path)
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
async def post_init(app: Application):
    rc, out, _ = await run_ydl(["--version"], 60)
    log.info("yt-dlp version rc=%s :: %s", rc, (out or "").strip().splitlines()[-1:] or "")
    try:
        app.bot_data["deal_task"] = asyncio.create_task(deals_loop(app))
    except Exception as e:  # noqa: BLE001
        log.warning("deals loop start failed: %s", e)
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
        await sweep_stale_downloads(app)
    except Exception as e:  # noqa: BLE001
        log.warning("stale download sweep failed: %s", e)
    await app.bot.set_my_commands([
        BotCommand("start", "ابدأ من هنا"),
        BotCommand("help", "كل اللي البوت بيعمله"),
        BotCommand("voice", "غيّر صوت الكلام (بنت/راجل)"),
        BotCommand("menu", "القائمة الرئيسية"),
    ])


def main():
    if not TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is missing")
    mode = os.environ.get("MODE", "polling").strip().lower()
    try:
        ydl_use_updated()
    except Exception as e:  # noqa: BLE001
        log.warning("yt-dlp pick skipped: %s", e)
    threading.Thread(target=ydl_selfupdate, daemon=True).start()
    public_url = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
    app = (
        Application.builder()
        .token(TOKEN)
        .concurrent_updates(True)
        .post_init(post_init)
        .build()
    )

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

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("voice", cmd_voice))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(CommandHandler("menu", cmd_menu))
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
    if mode == "webhook" and public_url.startswith("https://"):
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
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    main()
