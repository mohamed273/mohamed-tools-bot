"""Keep the download engine current on his phone, without cron and without a broken day.

yt-dlp goes stale every few weeks and a stale engine is the first thing that breaks a
link. This module owns the one update path the bot runs by itself:

- the newest version comes from the PyPI JSON API, never `pip index versions` (that
  needs a newer pip than the phone has, and it asks the index instead of reading it);
- the install happens only while no download is running: the job lock is taken first,
  so a job either finishes before the swap or starts after it;
- the new engine has to prove itself on the sample set in sites.py, measured against
  the baseline the previous engine recorded. A sample that worked before and does not
  work now is a regression, and a regression is rolled back;
- anything that goes wrong is a no-op: the old pin is put back, and if the phone was
  killed mid-install the next boot repairs it before polling starts;
- there is no cron on Termux. The loop reads the last attempt out of a state file, so a
  sleeping phone or a restarted bot only delays the check, it never loses it;
- he hears about it only when the engine actually moved, or when it was rolled back.

Nothing here invents a version: no answer from PyPI, no files for this Python, or a
version that is not newer all mean "do nothing".
"""
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import time

log = logging.getLogger("bot")

PYPI_URL = "https://pypi.org/pypi/yt-dlp/json"
PKG = "yt-dlp"

CHECK_EVERY = 6 * 3600          # how often the loop looks at the clock
TRY_EVERY = 24 * 3600           # at most one real attempt a day
LOCK_WAIT = 900                 # seconds to wait for the downloads to finish

# True while pip is rewriting the venv: a download that starts now would import a
# half-written package, so the job path waits for it to clear.
INSTALLING = False


def state_path():
    from ydl import WORK
    return os.path.join(WORK, "engine_auto.json")


def load_state(path=None):
    try:
        with open(path or state_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def save_state(state, path=None):
    """Write the state file whole, or not at all: a half-written file must never be read."""
    target = path or state_path()
    try:
        os.makedirs(os.path.dirname(target), exist_ok=True)
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False)
        os.replace(tmp, target)
    except Exception as e:  # noqa: BLE001
        log.warning("engine state write failed: %s", str(e)[:120])


def _tup(text):
    parts = re.findall(r"\d+", str(text or ""))
    return tuple(int(p) for p in parts[:3]) or (0,)


def py_allows(spec, ver=None):
    """Does this requires_python string allow this interpreter? Empty means yes.

    Only the operators PyPI actually uses for this package are honoured; anything
    else is read as "no opinion", which lets the install itself be the judge.
    """
    ver = tuple(ver or sys.version_info[:3])
    spec = str(spec or "").strip()
    if not spec:
        return True
    for part in spec.split(","):
        part = part.strip()
        m = re.match(r"^(>=|<=|==|>|<|~=)\s*([0-9][0-9.]*)$", part)
        if not m:
            continue
        op, want = m.group(1), _tup(m.group(2))
        have = ver[:len(want)]
        if op == ">=" and not have >= want:
            return False
        if op == "<=" and not have <= want:
            return False
        if op == ">" and not have > want:
            return False
        if op == "<" and not have < want:
            return False
        if op == "==" and not have == want:
            return False
        if op == "~=" and not (have >= want and ver[0] == want[0]):
            return False
    return True


def newest_from_pypi(payload, ver=None):
    """(version, why) for the newest release this interpreter can actually install.

    why is always filled: it is what the log says when the answer is "nothing".
    """
    try:
        info = payload.get("info") or {}
        newest = str(info.get("version") or "").strip()
        if not newest:
            return "", "PyPI did not name a version"
        files = ((payload.get("releases") or {}).get(newest)) or []
        wheels = [f for f in files if str(f.get("packagetype") or "") == "bdist_wheel"]
        if not wheels:
            return "", "the newest release has no wheel"
        for f in wheels:
            if py_allows(f.get("requires_python"), ver):
                return newest, "ok"
        return "", "the newest release needs Python %s" % (
            wheels[0].get("requires_python") or "newer")
    except Exception as e:  # noqa: BLE001
        return "", "PyPI answer unreadable: %s" % str(e)[:80]


def fetch_newest(timeout=20):
    """The newest installable version, straight from the index. Never installs."""
    import net
    try:
        payload = net.http_json(PYPI_URL, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        return "", "PyPI unreachable: %s" % str(e)[:100]
    return newest_from_pypi(payload)


def installed_version(run=None):
    run = run or subprocess.run
    try:
        r = run([sys.executable, "-m", "yt_dlp", "--version"],
                capture_output=True, text=True, timeout=60)
        lines = (r.stdout or r.stderr or "").strip().splitlines()
        return lines[0].strip()[:40] if lines else ""
    except Exception:  # noqa: BLE001
        return ""


def pip_install(version, run=None):
    """Install one exact version into this venv. (ok, last line of the output)."""
    run = run or subprocess.run
    cmd = [sys.executable, "-m", "pip", "install", "-q", "--no-input",
           "--disable-pip-version-check", "%s==%s" % (PKG, version)]
    try:
        r = run(cmd, capture_output=True, text=True, timeout=900)
    except Exception as e:  # noqa: BLE001
        return False, "pip did not run: %s" % str(e)[:100]
    tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
    return r.returncode == 0, (tail[-1][:200] if tail else "")


def forget_version():
    """The version is cached for the screens; a swap makes that cache a lie."""
    try:
        import ydl
        ydl._ydl_ver_cache["ver"] = None
    except Exception:  # noqa: BLE001
        pass


def samples_summary(rows):
    """{site: ok} for the rows that are supposed to work without his session."""
    out = {}
    for row in rows or []:
        if not isinstance(row, dict) or row.get("needs_cookies"):
            continue
        site = str(row.get("site") or "")
        if site:
            out[site] = bool(row.get("ok"))
    return out


def regression(baseline, now):
    """Sites that worked on the old engine and do not work on the new one."""
    baseline = baseline or {}
    now = now or {}
    return sorted(s for s, ok in baseline.items() if ok and not now.get(s, False))


def should_try(state, now=None, newest="", quiet=True):
    """(yes, why). A day between attempts, a quiet moment for the swap, and a newer version."""
    now = now if now is not None else time.time()
    if state.get("installing"):
        return False, "an update was interrupted; the boot repair owns it"
    if not newest:
        return False, "no newer version offered"
    current = str(state.get("engine") or "")
    if current and _tup(newest) <= _tup(current):
        return False, "already on %s" % current
    last = float(state.get("last_try") or 0)
    if last and now - last < TRY_EVERY:
        return False, "last attempt was %sh ago" % int((now - last) / 3600)
    if not quiet:
        return False, "a download is running"
    return True, "newer engine %s" % newest


async def _tell(tell, text):
    if not tell:
        return
    try:
        await tell(text)
    except Exception as e:  # noqa: BLE001
        log.warning("engine notice failed: %s", str(e)[:120])


async def attempt(*, lock, samples, tell=None, state=None, path=None, newest="",
                  install=None, version=None, wait=LOCK_WAIT):
    """Try one update. Returns {"action": ...} and never raises.

    action is one of: "none" (nothing happened), "moved" (the engine is new and kept),
    "rolled-back" (it regressed and the old one is back), "failed" (it did not install).
    """
    install = install or pip_install
    version = version or installed_version
    path = path or state_path()
    state = dict(state or load_state(path))
    old = str(state.get("engine") or "") or version()
    result = {"action": "none", "from": old, "to": newest}
    if not newest:
        return result

    # the swap waits for the downloads: the same lock a job takes, so a job either
    # finishes before this or starts after it, never in the middle
    got = False
    try:
        got = await asyncio.wait_for(lock.acquire(), timeout=wait)
    except asyncio.TimeoutError:
        log.info("engine update skipped: downloads are still running")
        return result

    global INSTALLING
    try:
        INSTALLING = True
        state["last_try"] = time.time()
        state["installing"] = {"to": newest, "from": old}
        save_state(state, path)
        ok, line = await asyncio.to_thread(install, newest)
        if not ok:
            log.warning("engine install of %s failed: %s", newest, line)
            forget_version()
            state.pop("installing", None)
            save_state(state, path)
            await _tell(tell, "محرّك التنزيل فضل زي ما هو (%s) — محاولة التحديث فشلت." % old)
            result["action"] = "failed"
            return result
        forget_version()
        real = await asyncio.to_thread(version)
        if _tup(real) != _tup(newest):
            log.warning("engine install said ok but %s is what runs", real or "nothing")
            await asyncio.to_thread(install, old)
            forget_version()
            state.pop("installing", None)
            save_state(state, path)
            result["action"] = "failed"
            return result
    finally:
        INSTALLING = False
        if got:
            lock.release()

    # the proof: the sample set must not lose a site it had before
    baseline = state.get("baseline") or {}
    try:
        rows = await samples()
        now = samples_summary(rows)
    except Exception as e:  # noqa: BLE001
        log.warning("engine samples did not run: %s", str(e)[:150])
        now = {}
    lost = regression(baseline, now) if baseline else ([] if any(now.values()) else ["all"])
    if lost:
        log.warning("engine %s lost %s, rolling back to %s", newest, ",".join(lost), old)
        await asyncio.to_thread(install, old)
        forget_version()
        state.pop("installing", None)
        state["last_try"] = time.time()
        save_state(state, path)
        result["action"] = "rolled-back"
        result["lost"] = lost
        await _tell(tell, "حدّثت محرّك التنزيل ورجّعته تاني لأنه وقّع على %s. النسخة القديمة شغالة."
                    % "، ".join(lost[:3]))
        return result

    state.pop("installing", None)
    state["engine"] = newest
    state["baseline"] = now or baseline
    state["moved_at"] = time.time()
    save_state(state, path)
    result["action"] = "moved"
    result["baseline"] = now
    log.warning("engine moved %s -> %s and the samples held", old, newest)
    await _tell(tell, "محرّك التنزيل اتحدّث لـ %s وجرّبته على العينات وشغال ✅" % newest)
    return result


def boot_check(path=None, install=None, version=None):
    """What a boot owes the engine: undo a half-finished update, and put back a version a
    redeploy downgraded. Never invents a version and never installs a newer one.

    pip rewrites files in place, so a phone killed mid-install can leave a package that
    imports and a package that does not. Rather than trust it, the version that was
    running before is installed again: the cost is a minute at boot, once, and the
    alternative is a bot that cannot download anything.

    The second case is the redeploy: the host installs requirements.txt, which still pins
    the version the repo shipped with, so a kept update would be undone on the next
    deploy. The state file remembers the engine that passed the samples, and this puts it
    back. The pin in the repo is not touched, so his checkout stays clean for `git pull`.
    """
    install = install or pip_install
    version = version or installed_version
    path = path or state_path()
    state = load_state(path)
    pending = state.get("installing") or {}
    if pending:
        back = str(pending.get("from") or "")
        to = str(pending.get("to") or "")
        real = version()
        if back and _tup(real) != _tup(to):
            log.warning("engine boot: unfinished update to %s, %s is what runs",
                        to, real or "nothing")
        ok, line = install(back) if back else (False, "no version to go back to")
        forget_version()
        if ok:
            state["engine"] = back
            state.pop("installing", None)
            state["last_try"] = 0.0        # the daily attempt may run again
            save_state(state, path)
            log.warning("engine boot: put %s back (%s)", back, line)
            return {"repaired": True, "engine": back}
        log.warning("engine boot: could not put %s back: %s", back, line)
        return {"repaired": False, "error": line}

    want = str(state.get("engine") or "")
    real = version()
    if want and real and _tup(real) < _tup(want):
        ok, line = install(want)
        forget_version()
        if ok:
            log.warning("engine boot: %s was back on the old pin, %s installed again",
                        real, want)
            return {"repaired": False, "repinned": True, "engine": want}
        log.warning("engine boot: could not put %s back: %s", want, line)
        return {"repaired": False, "repinned": False, "error": line}
    return {"repaired": False, "repinned": False}


async def tick(app=None, *, lock=None, samples=None, tell=None, path=None,
               install=None, version=None, newest_fn=None):
    """One look at the clock. Called at boot and every CHECK_EVERY after it."""
    state = load_state(path)
    if state.get("installing") or state.get("engine"):
        # a half-install or a redeploy that put the old pin back: both are settled here
        fixed = await asyncio.to_thread(boot_check, path, install, version)
        if fixed.get("repaired") or fixed.get("repinned"):
            state = load_state(path)
    if lock is None or samples is None:      # wired lazily: bot imports this module
        try:
            import bot as B
            import sites
            lock = lock if lock is not None else B.JOB_LOCK
            samples = samples if samples is not None else (lambda: sites.run(False))
        except Exception as e:  # noqa: BLE001
            log.info("engine check skipped: %s", str(e)[:120])
            return {"action": "none", "why": "not wired"}
    if tell is None and app is not None:
        async def tell(text):                # one short Arabic line to his own chat
            import bot as B
            owner = B._owner_uid()
            if owner:
                await app.bot.send_message(chat_id=owner, text=text, parse_mode=None)
        tell = tell
    newest, why = await asyncio.to_thread(newest_fn or fetch_newest)
    quiet = not lock.locked()
    due, why2 = should_try(state, time.time(), newest, quiet)
    log.info("engine check: newest=%s (%s) due=%s (%s)", newest or "-", why, due, why2)
    if not due:
        return {"action": "none", "why": why2}
    return await attempt(lock=lock, samples=samples, tell=tell, state=state, path=path,
                         newest=newest, install=install, version=version)


async def loop(app):
    """The daily updater: no cron, so a sleeping phone only delays the check."""
    await asyncio.sleep(150)             # let the boot settle and the first job land
    while True:
        try:
            await tick(app)
        except Exception as e:  # noqa: BLE001
            log.warning("engine loop: %s", str(e)[:200])
        await asyncio.sleep(CHECK_EVERY)
