"""Which sites actually work, measured instead of guessed.

    python3 sites.py            # resolve every sample link, print the table
    python3 sites.py --download # also download one file per sample (slower)
    python3 sites.py --json     # the rows as JSON, for a job to parse

SAMPLES is the stable, public set of links that the suite and the daily
maintenance job use, so the check is repeatable from the repo alone instead of
inventing URLs each time. Every row was resolved by hand on its `verified` date.
`needs_cookies` marks a site that only answers once his own session is loaded
(🔑 دخول المواقع) — this script cannot log in, so that row is reported as
unverifiable here rather than counted as a failure.
"""
import argparse
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as B  # noqa: E402

VERIFIED = "2026-12-08"

SAMPLES = [
    {"site": "youtube", "name": "يوتيوب",
     "url": "https://www.youtube.com/watch?v=aqz-KE-bpKQ",
     "needs_cookies": True, "verified": VERIFIED,
     "how": "بيحتاج جلسة يوتيوب غالبًا (١ من ٣ محاولات عدّت من غيرها)"},
    {"site": "instagram", "name": "إنستجرام (ريل)",
     "url": "https://www.instagram.com/reel/Chunk8-jurw/",
     "needs_cookies": False, "verified": VERIFIED, "how": "yt-dlp"},
    {"site": "pinterest", "name": "بينترست (فيديو)",
     "url": "https://www.pinterest.com/pin/664281013778109217/",
     "needs_cookies": False, "verified": VERIFIED, "how": "yt-dlp"},
    {"site": "x", "name": "إكس (تويتر)",
     "url": "https://x.com/NASA/status/2039473910987534599",
     "needs_cookies": False, "verified": VERIFIED, "how": "yt-dlp"},
    {"site": "soundcloud", "name": "ساوند كلاود",
     "url": "https://soundcloud.com/forss/flickermood",
     "needs_cookies": False, "verified": VERIFIED, "how": "yt-dlp"},
    {"site": "tiktok", "name": "تيك توك",
     "url": "https://www.tiktok.com/@scout2015/video/6718335390845095173",
     "needs_cookies": False, "verified": VERIFIED, "how": "yt-dlp"},
    {"site": "dailymotion", "name": "ديلي موشن",
     "url": "https://www.dailymotion.com/video/x3nuglq",
     "needs_cookies": False, "verified": VERIFIED, "how": "yt-dlp"},
    {"site": "bluesky", "name": "بلوسكاي",
     "url": "https://bsky.app/profile/bsky.app/post/3l3vgf77uco2g",
     "needs_cookies": False, "verified": VERIFIED, "how": "yt-dlp"},
    {"site": "bbc", "name": "بي بي سي (صفحة فيديو)",
     "url": "https://www.bbc.com/news/av/uk-68741324",
     "needs_cookies": False, "verified": VERIFIED, "how": "طريق بي بي سي (الصفحة)"},
    {"site": "streamable", "name": "ستريمبل",
     "url": "https://streamable.com/moo",
     "needs_cookies": False, "verified": VERIFIED, "how": "وسوم الصفحة (mp4 على CDN)"},
    {"site": "capcut", "name": "كاب كات (قالب)",
     "url": "https://www.capcut.com/template-detail/The-Best-Duo/7578570587396705589",
     "needs_cookies": False, "verified": VERIFIED, "how": "وسوم الصفحة (mp4 على CDN)"},
    {"site": "vimeo", "name": "فيميو",
     "url": "https://vimeo.com/76979871",
     "needs_cookies": False, "verified": VERIFIED, "how": "وسوم الصفحة (صفحة التشغيل)"},
    {"site": "vk", "name": "في كيه",
     "url": "https://vk.com/video-22822305_456241864",
     "needs_cookies": False, "verified": VERIFIED, "how": "yt-dlp"},
]


async def one(row, download=False):
    t0 = time.time()
    out = {"site": row["site"], "name": row["name"], "url": row["url"],
           "needs_cookies": bool(row.get("needs_cookies")), "ok": False,
           "how": "", "note": "", "secs": 0.0}
    try:
        info, how, _tried, raw = await asyncio.wait_for(
            B.resolve_media(row["url"], row["name"], None), 45)
        out["ok"] = bool(info and info.get("url"))
        out["how"] = how
        out["note"] = ((info or {}).get("title") or (raw or ""))[-60:]
        if out["ok"] and download:
            outdir = os.path.join(B.WORK, "sites")
            os.makedirs(outdir, exist_ok=True)
            path, err = await asyncio.wait_for(
                B._grab(info, "v", outdir, int(time.time()), B._Quiet()), 120)
            out["ok"] = bool(path)
            out["note"] = ("%s %.1f ميجا" % (path.rsplit(".", 1)[-1], os.path.getsize(path) / 1e6)
                           if path else (err or "")[:60])
    except Exception as e:  # noqa: BLE001
        out["note"] = "%s: %s" % (type(e).__name__, str(e)[:70])
    out["secs"] = round(time.time() - t0, 1)
    return out


def verdict(row):
    if row["ok"]:
        return "شغال"
    if row["needs_cookies"]:
        return "محتاج جلسة"
    return "مش شغال"


async def run(download=False):
    rows = []
    for row in SAMPLES:
        rows.append(await one(row, download))
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--download", action="store_true", help="also fetch one file per sample")
    ap.add_argument("--json", action="store_true", help="print the rows as JSON")
    args = ap.parse_args()
    rows = asyncio.run(run(args.download))
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        print("%-14s %-10s %-6s %-22s %s" % ("site", "verdict", "secs", "how", "note"))
        for r in rows:
            print("%-14s %-10s %-6s %-22s %s" % (r["site"], verdict(r), r["secs"],
                                                 r["how"] or "-", (r["note"] or "")[:40]))
    broken = [r["site"] for r in rows if not r["ok"] and not r["needs_cookies"]]
    if broken:
        print("\nمش شغال النهاردة: %s" % ", ".join(broken))
        return 1
    print("\nكل العينات اللي مش محتاجة جلسة شغالة ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
