"""The keyboards: what the buttons say and what they send back.

Moved out of bot.py without changes. These build markup only; the screens that
read live state (the files index, the job list, the settings file) keep their
own keyboards next to that state.
"""
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from fmt import ar as _ar, human as _human

def _btn(label, data):
    return InlineKeyboardButton(label, callback_data=data)


# Every level: one-line text + its own buttons. No feature appears twice.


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


def kb_playlist(jid, n):
    return InlineKeyboardMarkup([
        [_btn("🎬 نزّل الفيديو", "pl:%s:v" % jid), _btn("🎵 صوت MP3", "pl:%s:a" % jid)],
        [_btn("🎞️ العدد: %s (دوس تغيّره)" % _ar(n), "pl:%s:n" % jid)],
        [_btn("✖️ إلغاء", "job:x:%s" % jid)],
    ])


def kb_job(jid):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("✖️ إلغاء التنزيل", callback_data="job:x:" + jid)]])


def kb_job_retry(jid):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🔁 حاول تاني", callback_data="job:again:" + jid)]])


def kb_scan():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📄 PDF واحد", callback_data="scan:pdf"),
         InlineKeyboardButton("🔤 النص", callback_data="scan:txt")],
        [InlineKeyboardButton("🗑️ ابدأ من جديد", callback_data="scan:clear")],
    ])


def kb_main():
    return InlineKeyboardMarkup([
        [_btn("🏪 شغل المخزن", "menu:makhzan"), _btn("🔍 قارن منتج", "deals:compare")],
        [_btn("🤖 ذكاء اصطناعي", "menu:ai"), _btn("🖼️ الملفات", "menu:files")],
        [_btn("ℹ️ المساعدة", "menu:help")],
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


def kb_gen():
    return InlineKeyboardMarkup([
        [_btn("واقعي", "img:style:realistic"), _btn("كرتون", "img:style:cartoon"),
         _btn("أنمي", "img:style:anime")],
        [_btn("٣د", "img:style:3d"), _btn("بوستر إعلاني", "img:style:poster")],
        [_btn("🔁 جرّب تاني", "img:again"), _btn("✂️ اقص اللوجو", "img:crop")],
        [_btn("مقاس ١٠٢٤", "img:size:1024"), _btn("مقاس ٧٦٨", "img:size:768")],
        [_btn("⬅️ رجوع", "menu:main")],
    ])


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


def kb_xlsx():
    return InlineKeyboardMarkup([
        [_btn("✍️ عدّل الشيت", "xl:ask")],
        [_btn("🎛️ داش بورد", "xl:dash"), _btn("📊 رسم بياني", "xl:chart")],
        [_btn("🎨 نسّق الشيت", "xl:fmt"), _btn("🧮 جدول ملخص", "xl:sum")],
        [_btn("📊 اسأل الشيت", "ai:sheet"), _btn("🏪 المخزن", "mz:stock")],
        [_btn("↩️ رجوع", "menu:makhzan")],
    ])


def kb_rev():
    return InlineKeyboardMarkup([
        [_btn("🔁 جرّب تاني", "rev:again"), _btn("📋 البرومبت لوحده", "rev:copy")],
        [_btn("🖼️ صورة تانية", "rev:new"), _btn("⬅️ رجوع", "menu:files")],
    ])


def kb_vid():
    return InlineKeyboardMarkup([
        [_btn("🎬 اعمل الفيديو", "vid:go")],
        [_btn("✍️ اكتب كابشن", "vid:cap"), _btn("🎵 ضيف صوت", "vid:audio")],
        [_btn("🗑️ ابدأ من جديد", "vid:clear"), _btn("⬅️ رجوع", "menu:files")],
    ])


def kb_ai_menu():
    return kb_menu_ai()


def kb_ai_again(kind):
    return InlineKeyboardMarkup([
        [_btn("🔄 جرّب تاني", "ai:retry:" + kind),
         _btn("🤖 أدوات الذكاء", "menu:ai")],
    ])


# The operations that need no parameters, so one tap can run them straight away.
XL_PICKS = (("format", "🎨 تنسيق"),
            ("dashboard", "📊 داشبورد"),
            ("chart", "📈 رسم بياني"),
            ("summary", "🧾 ملخص"),
            ("drop_empty", "🧹 نظّف الفاضي"),
            ("reverse", "🔄 اعكس الترتيب"))


def kb_xl_pick(chosen):
    """A live multi-select: tap to tick, tap again to untick, then one تم runs them all."""
    chosen = list(chosen or ())
    rows, row = [], []
    for kind, label in XL_PICKS:
        mark = "✅ " if kind in chosen else "▫️ "
        row.append(_btn(mark + label, "xl:pick:" + kind))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([_btn("✅ تم", "xl:go")])
    rows.append([_btn("↩️ رجوع", "xl:menu")])
    return InlineKeyboardMarkup(rows)


def kb_sheets():
    return InlineKeyboardMarkup([
        [_btn("🛒 الناقص", "mz:buy"), _btn("✏️ حدّث كمية", "mz:set")],
        [_btn("📥 نزّل الشيت", "mz:file"), _btn("📄 حوّله نص", "xl:csv")],
        [_btn("📄 حوّله مستند", "xl:pdf")],
        [_btn("🧰 اختار عمليات ودوس تم", "xl:pick")],
        [_btn("🆕 شيت جديد", "mz:new"), _btn("🗑️ امسح الشيت", "mz:delask")],
        [_btn("↩️ رجوع", "menu:makhzan")],
    ])


def kb_wb_del(slug):
    return InlineKeyboardMarkup([
        [_btn("✅ أيوه امسحه", "wb:del:" + slug), _btn("❌ لا", "wb:cancel")],
    ])


def kb_fm_search(rows):
    buttons = [[_btn("%s · %s" % (r["name"][:24], _human(r["size"])), "fm:i:" + r["key"])]
               for r in rows]
    buttons.append([_btn("🔎 دوّر تاني", "fm:find"), _btn("↩️ ملفاتي", "fm:home")])
    return InlineKeyboardMarkup(buttons)


def kb_fm_item(row):
    return InlineKeyboardMarkup([
        [_btn("📤 ابعتهولي", "fm:s:" + row["key"]), _btn("✏️ غيّر الاسم", "fm:r:" + row["key"])],
        [_btn("🗑️ امسح", "fm:d:" + row["key"])],
        [_btn("↩️ ملفاتي", "fm:home")],
    ])


def kb_set_data():
    return InlineKeyboardMarkup([
        [_btn("امسح المتابعات", "set:ask:watch"), _btn("امسح رسايل الجروبات", "set:ask:groups")],
        [_btn("امسح الشيتات", "set:ask:sheets"), _btn("🔄 إعادة ضبط", "set:ask:reset")],
        [_btn("🧹 امسح كاش اللينكات", "set:ask:memo")],
        [_btn("📦 نسخة احتياطية", "set:backup"), _btn("📥 استرجاع نسخة", "set:restore")],
        [_btn("🔑 دخول المواقع", "set:ck")],
        [_btn("↩️ رجوع", "set:main")],
    ])


def kb_set_ask(what):
    return InlineKeyboardMarkup([
        [_btn("نعم، امسح", "set:yes:%s" % what), _btn("لأ، سيبها", "set:data")],
    ])


def kb_ck():
    return InlineKeyboardMarkup([
        [_btn("🔗 لينك التحميل", "set:ck:link"), _btn("✅ اختبر", "set:ck:test")],
        [_btn("🗑️ امسح الجلسة", "set:ck:del"), _btn("↩️ رجوع", "set:data")],
    ])


def kb_mz():
    return InlineKeyboardMarkup([
        [_btn("🛒 الناقص", "mz:buy"), _btn("✏️ حدّث كمية", "mz:set")],
        [_btn("📥 نزّل الشيت", "mz:file"), _btn("🗑️ امسح الشيت", "mz:delask")],
        [_btn("↩️ رجوع", "menu:makhzan")],
    ])


def kb_digest(kind="offer", page=0, pages=1):
    rows = []
    nav = []
    if page > 0:
        nav.append(_btn("⬅️ صفحة %s" % _ar(page), "deals:pg:%s:%d" % (kind, page - 1)))
    if page + 1 < pages:
        nav.append(_btn("صفحة %s ➡️" % _ar(page + 2), "deals:pg:%s:%d" % (kind, page + 1)))
    if nav:
        rows.append(nav)
    rows.append([_btn("↩️ رجوع", "menu:main")])
    return InlineKeyboardMarkup(rows)


# --------------------------------------------------------------------------
# compare the same product across sources
# --------------------------------------------------------------------------


def kb_prices():
    return InlineKeyboardMarkup([
        [_btn("🔍 قارن منتج", "deals:compare"), _btn("👀 متابعاتي", "deals:watch")],
        [_btn("↩️ رجوع", "menu:main")],
    ])
