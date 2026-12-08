# أدوات البوت — إيه الشغال وإيه لأ

اتولّد من `python3 tests.py --online` في 2026-12-08 17:36.

## شغال (46)

| الأداة | الدليل |
| --- | --- |
| jobs: quality button binding | lnk:065aa2:q720, legacy kept (0.0s) |
| jobs: capped + queued | max 2 at once, 3 own folders, queue card: في الطابور... جايلك الدور ⏳ (1.0s) |
| jobs: cancel isolation | cancel stayed on its own download; neighbour finished (1.0s) |
| storage: route stated | 💾 التخزين: مساحة مؤقتة (/tmp/botwork) — ممكن يتمسح مع أي ريستارت (0.0s) |
| storage: backup roundtrip | 11 files zipped, 11 restored, cookies excluded (0.0s) |
| storage: backup refuses traversal | ../ refused (0.0s) |
| tools: sheet ops | 19/19 sheet tools (0.2s) |
| tools: media ops | 9/9 media tools (0.5s) |
| tools: image ops | collage 33468 B, compress 13813 B (0.0s) |
| tools: pdf ops | 2 page image(s), sheet pdf 10587 B (0.1s) |
| tools: calc + archive + table | calc 40, archive ok, 50 B csv (0.5s) |
| tools: tts | 25776 B, 4.3s arabic speech (0.9s) |
| tools: translate | 'صباح الخير يا صديقي' (0.2s) |
| tools: ai text | 2 + 2 = 4. (0.3s) |
| tools: ai image | (768, 768), 48237 B (7.1s) |
| menu suite (selftest) | OK (0.5s) |
| sheets: create + list | 1 workbook(s) (0.0s) |
| sheets: save + reopen | 3 data rows back from disk (0.0s) |
| sheets: apply edit ops | column added, 2 note(s) (0.0s) |
| sheets: export csv | 95 bytes (0.0s) |
| sheets: stats | == شيت «المخزن»: 3 صف بيانات، 4 عمود (0.0s) |
| stock: summary | 🏪 «مخزن تجربة» — ٣ صنف (0.0s) |
| offers: compare | 🔍 «أرز مصري» — لقيت ٢ عروض من ٢ مصادر: (0.0s) |
| offers: price watch | 1 watch(es), 0 hit(s) (0.0s) |
| settings: persistence | toggle round trip, page 8 (0.0s) |
| settings: youtube panel | 4 buttons, session=none (0.0s) |
| deen: ayah | 📖 سُورَةُ البَقَرَةِ — آية 255 (0.0s) |
| deen: adhkar | 📿 أذكار المساء (0.0s) |
| deen: prayer times | 🕌 مواقيت الصلاة في بورسعيد — 2026-12-08 (0.0s) |
| ocr: arabic + english | فاتورة 2 ~ ‎wh‏ _ ” > النور / اسم الصنف: أرز مصري / ‎Total: 500 EGP‏ (0.6s) |
| pdf: build + merge | 34966 bytes, 2 pages after merge (0.0s) |
| qr: generate | 709 bytes (0.0s) |
| media: mp4 -> mp3 | 33583 bytes, 2.0s audio (0.0s) |
| media: thumbnail | 8943 bytes (0.0s) |
| media: 9:16 | 720x1280 (0.3s) |
| media: gif | 132467 bytes (0.0s) |
| guard: refuse internal addresses | 23/23 refused (0.0s) |
| guard: public sites still allowed | public http/https still allowed (0.0s) |
| guard: link message | اللينك ده بيوصّل لعنوان جوّه السيرفر نفسه، ومش هينفع أفتحه م (0.0s) |
| guard: download lane | download lane refused before writing (0.0s) |
| guard: redirect hop | redirect to 169.254.169.254 refused (0.5s) |
| guard: response size cap | 3145728 bytes, capped at 3145728 (0.5s) |
| guard: normal page fetch | bbc arabic: 594612 chars (0.1s) |
| lane: yt-dlp | title: Video by instagram (1.6s) |
| lane: page | 1 route(s) (0.3s) |
| lane: gallery-dl | 10 image(s) in 0.4s (0.4s) |

## مش متجرب (9)

| الأداة | ليه |
| --- | --- |
| ai — سكريبت / تلخيص / خطاب / كلام / إدارة قناة / فيديو من نص | the model call itself is covered by ai_ask; these four need Telegram text state |
| ai — ترجمة صورة / وصف صورة | needs Telegram photo context (translate_text is covered) |
| photos — اكتب على الصورة | needs Telegram photo context |
| photos — اطلع إطارات | needs the album context (frame grab itself is covered) |
| video — فيديو من صور | needs the album context |
| deen — قرآن وأذكار الجروبات | needs a group message |
| settings — دخول المواقع (cookies) واختباره | needs his browser and a logged-in session |
| settings — مسح المتابعات / الجروبات / الشيتات / إعادة الضبط | destructive: needs his tap, not a test |
| links — تنزيل فعلي من يوتيوب/ريديت/فيسبوك | needs his cookie file |

## مكسور (0)

مفيش حاجة مكسورة في آخر تشغيل.
