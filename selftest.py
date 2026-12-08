"""Offline self-check. No network, no Telegram: menus, callbacks, settings, help.

Run it after any change:
    python3 selftest.py
Exit code 0 = clean, 1 = something to fix.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as B  # noqa: E402


class Msg:
    def __init__(self, text=""):
        self.text = text
        self.caption = None
        self.sent = []
        self.edits = []

    async def reply_text(self, t, reply_markup=None, **k):
        self.sent.append(t)
        return self

    async def edit_text(self, t, reply_markup=None, **k):
        self.edits.append(t)
        return self

    async def delete(self):
        return True

    async def answer(self, *a, **k):
        return True


class Q:
    def __init__(self, data):
        self.data = data
        self.message = Msg()

    async def answer(self, *a, **k):
        return True


class Chat:
    id = 9001
    type = "private"
    title = None


class User:
    id = 9001
    full_name = "selftest"


class Upd:
    def __init__(self, q):
        self.callback_query = q
        self.effective_user = User()
        self.effective_chat = Chat()
        self.message = None
        self.effective_message = None


class Ctx:
    def __init__(self):
        self.user_data = {}
        self.chat_data = {}
        self.bot = None


async def main():
    problems = []
    targets = []
    for level, fn in B.MENU_KBS.items():
        try:
            kb = fn()
        except Exception as e:  # noqa: BLE001
            problems.append("menu %s does not build: %s" % (level, e))
            continue
        rows = kb.inline_keyboard
        if not rows:
            problems.append("menu %s has no buttons" % level)
        flat = [b.callback_data for row in rows for b in row]
        back = [d for d in flat if d.startswith("menu:") and d != "menu:" + level]
        if level != "main" and not back:
            problems.append("menu %s has no way back" % level)
        for d in flat:
            if d not in targets:
                targets.append(d)

    dead = []
    for d in targets:
        q = Q(d)
        up = Upd(q)
        up.effective_message = q.message
        try:
            await B.on_callback(up, Ctx())
        except Exception as e:  # noqa: BLE001
            problems.append("callback %s raised %s: %s" % (d, type(e).__name__, str(e)[:80]))
            continue
        if "مش متاح" in " ".join(q.message.sent + q.message.edits):
            dead.append(d)

    for name, fn in (("settings", lambda: B.st_build_text(9001)),
                     ("help", lambda: B.HELP_TEXT),
                     ("commands", lambda: B.CMDS_TEXT),
                     ("main menu", lambda: B.MENU_TEXTS["main"])):
        try:
            text = fn()
        except Exception as e:  # noqa: BLE001
            problems.append("%s does not render: %s" % (name, e))
            continue
        if not (text or "").strip():
            problems.append("%s renders empty" % name)

    print("menus: %d · callbacks: %d · dead: %d" % (len(B.MENU_KBS), len(targets), len(dead)))
    for d in dead:
        print("  DEAD", d)
    for p in problems:
        print("  PROBLEM", p)
    print("OK" if not problems and not dead else "FAILED")
    return 0 if not problems and not dead else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
