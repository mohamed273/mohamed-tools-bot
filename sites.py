"""Which sites actually work, measured instead of guessed.

    python3 sites.py            # resolve each link, print the table
    python3 sites.py --download # also download one file per site (slower)

Every row is a real public link and a real run of the bot's own resolver, so the
table in README.md can be regenerated instead of trusted.
"""
import argparse
import asyncio
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as B  # noqa: E402

SITES = [
    ("إنستجرام (ريل)", "https://www.instagram.com/reel/Chunk8-jurw/"),
    ("ديلي موشن", "https://www.dailymotion.com/video/x3nuglq"),
    ("بلوسكاي", "https://bsky.app/profile/bsky.app/post/3l3vgf77uco2g"),
    ("ويكيميديا (معرض صور)", "https://commons.wikimedia.org/wiki/Category:Big_Buck_Bunny"),
]


async def one(name, url, download=False):
    t0 = time.time()
    row = {"name": name, "url": url, "how": "", "note": ""}
    try:
        if "commons.wikimedia.org" in url:
            urls, _secs = await asyncio.wait_for(B.gallery_resolve(url), 60)
            imgs = [u for u in urls if B._is_image(u)]
            row["how"] = "gallery-dl"
            row["ok"] = bool(imgs)
            row["note"] = "%d صورة" % len(imgs)
        else:
            info, how, _tried, raw = await asyncio.wait_for(
                B.resolve_media(url, name, None), 45)
            row["ok"] = bool(info)
            row["how"] = how
            row["note"] = (info or {}).get("title") or (raw or "")[-60:]
            if info and download:
                outdir = os.path.join(B.WORK, "sites")
                os.makedirs(outdir, exist_ok=True)
                path, err = await asyncio.wait_for(
                    B._grab(info, "v", outdir, int(time.time()), B._Quiet()), 120)
                row["ok"] = bool(path)
                row["note"] = ("%s %.1f ميجا" % (path.rsplit(".", 1)[-1], os.path.getsize(path) / 1e6)
                               if path else (err or "")[:60])
    except Exception as e:  # noqa: BLE001
        row["ok"] = False
        row["note"] = "%s: %s" % (type(e).__name__, str(e)[:60])
    row["secs"] = time.time() - t0
    return row


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--download", action="store_true", help="also fetch one file per site")
    args = ap.parse_args()
    rows = []
    for name, url in SITES:
        rows.append(await one(name, url, args.download))
    print("\n%-22s %-6s %-11s %-6s %s" % ("الموقع", "الحالة", "الطريقة", "الوقت", "التفاصيل"))
    print("-" * 96)
    for r in rows:
        print("%-22s %-6s %-11s %5.1fs %s" % (
            r["name"], "شغال" if r["ok"] else "مش شغال", r["how"] or "-", r["secs"], r["note"][:44]))
    good = sum(1 for r in rows if r["ok"])
    print("\n%d من %d شغالين" % (good, len(rows)))
    return 0 if good == len(rows) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
