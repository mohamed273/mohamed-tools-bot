#!/usr/bin/env python3
"""Move the yt-dlp pin, but only push when the whole suite is green.

The bot never updates its own download engine at runtime. This script is the one
place the pin in requirements.txt moves:

    python tools/engine_update.py             # check, bump, test, push if green
    python tools/engine_update.py --dry-run    # only say what is available
    python tools/engine_update.py --no-push    # bump and test, leave the commit

Run it from a scheduled job, a CI step, or by hand. It uses whatever git
credentials the environment already has, and rolls the pin back if any step
fails, so production never runs an engine that did not pass selftest and the
functional tests.
"""
import argparse
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REQ = os.path.join(ROOT, "requirements.txt")


def sh(cmd):
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)


def pinned():
    try:
        with open(REQ, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("yt-dlp=="):
                    return line.strip().split("==", 1)[1]
    except OSError:
        return ""
    return ""


def newest():
    """The newest installable version, read from the PyPI JSON API.

    The bot itself reads the index the same way (engineauto.fetch_newest): one source of
    truth, and no `pip index versions`, which needs a newer pip than the phone has.
    """
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    try:
        import engineauto
        ver, why = engineauto.fetch_newest()
    except Exception as e:  # noqa: BLE001
        print("could not read the index: %s" % str(e)[:150])
        return ""
    if not ver:
        print("no version offered: %s" % why)
    return ver


def set_pin(ver):
    with open(REQ, encoding="utf-8") as fh:
        text = fh.read()
    with open(REQ, "w", encoding="utf-8") as fh:
        fh.write(re.sub(r"(?m)^yt-dlp==.*$", "yt-dlp==" + ver, text))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="only report what is available")
    ap.add_argument("--no-push", action="store_true", help="bump and test, do not push")
    args = ap.parse_args()

    old = pinned()
    if not old:
        print("yt-dlp is not pinned in requirements.txt, so there is nothing to bump")
        return 2
    new = newest()
    print("pinned %s | newest %s" % (old, new or "unknown"))
    if not new or new == old:
        print("already on the newest engine, nothing to do")
        return 0
    if args.dry_run:
        print("dry run: would try %s" % new)
        return 0

    set_pin(new)
    steps = [
        ("install the new pin", [sys.executable, "-m", "pip", "install", "-q", "yt-dlp==" + new]),
        ("selftest", [sys.executable, "selftest.py"]),
        ("functional tests", [sys.executable, "tests.py", "--online"]),
        ("site samples", [sys.executable, "sites.py"]),
    ]
    for name, cmd in steps:
        print("== %s" % name)
        r = sh(cmd)
        sys.stdout.write((r.stdout or "")[-1500:])
        if r.returncode != 0:
            sys.stderr.write((r.stderr or "")[-800:])
            sh(["git", "checkout", "--", "requirements.txt"])
            print("%s failed, pin rolled back to %s" % (name, old))
            return 1

    if args.no_push:
        print("suite green on %s, not pushing (--no-push)" % new)
        return 0

    sh(["git", "add", "requirements.txt"])
    c = sh(["git", "commit", "-m", "engine: yt-dlp %s -> %s (suite green)" % (old, new)])
    if c.returncode != 0:
        print("nothing to commit: %s" % (c.stdout or c.stderr or "").strip()[-200:])
        return 1
    p = sh(["git", "push"])
    if p.returncode != 0:
        print("push failed: %s" % (p.stderr or p.stdout or "").strip()[-300:])
        return 1
    print("pushed yt-dlp %s" % new)
    return 0


if __name__ == "__main__":
    sys.exit(main())
