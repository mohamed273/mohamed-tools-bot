"""Where the data lives, how big it is, and the backup zip.

Moved out of bot.py without changes. The screens and the daily loop stay in
bot.py; this module owns the paths, the skip rules and the two backup actions.
"""
import os
import shutil
import zipfile

WORK = ""                          # bot sets this at import: the durable data dir

BACKUP_PREFIX = "backup-"
BACKUP_SKIP_DIRS = {".cache", "tests", "deno", "pyli", "node_modules", "__pycache__", "tmp"}
BACKUP_SKIP_NAMES = {"cookies.txt"}
BACKUP_SKIP_EXT = (".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".wav", ".ogg", ".part",
                   ".jpg", ".jpeg", ".png", ".gif", ".webp", ".traineddata")
BACKUP_ONE_MAX = 20 * 1024 * 1024


def _dir_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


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
