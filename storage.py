"""Where the data lives, how big it is, and the backup zip.

Moved out of bot.py without changes. The screens and the daily loop stay in
bot.py; this module owns the paths, the skip rules and the two backup actions.
"""
import os
import shutil
import time
import zipfile

WORK = ""                          # bot sets this at import: the durable data dir

BACKUP_PREFIX = "backup-"
BACKUP_SKIP_DIRS = {".cache", "tests", "deno", "pyli", "node_modules", "__pycache__",
                    "tmp", "backups"}
BACKUP_SKIP_NAMES = {"cookies.txt"}
BACKUP_SKIP_EXT = (".mp4", ".mkv", ".webm", ".mp3", ".m4a", ".wav", ".ogg", ".part",
                   ".jpg", ".jpeg", ".png", ".gif", ".webp", ".traineddata")
BACKUP_ONE_MAX = 20 * 1024 * 1024
RESTORE_MAX_BYTES = 400 * 1024 * 1024      # a 20 MB zip can expand far past the disk
RESTORE_MAX_FILES = 5000


class RestoreTooBig(Exception):
    """A backup that would not fit: refused whole, before anything is written."""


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
    """Put a backup back, refusing anything that would land outside WORK.

    Every file is capped on its own, and the archive as a whole is capped on total
    size and file count: a small zip that expands into a full disk is refused before
    the first byte is written.
    """
    put = 0
    total = 0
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
            total += info.file_size
            if put + 1 > RESTORE_MAX_FILES or total > RESTORE_MAX_BYTES:
                raise RestoreTooBig("restore too big: %d files, %d bytes" % (put + 1, total))
            dest = os.path.join(WORK, *rel.split("/"))
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with z.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
            put += 1
    return put
