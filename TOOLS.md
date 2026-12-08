# أدوات البوت — إيه الشغال وإيه لأ

اتولّد من `python3 tests.py --online` في 2026-12-08 17:36.

## شغال (39)

| الأداة | الدليل |
| --- | --- |
| jobs: quality button binding | lnk:6875ba:q720, legacy kept (0.0s) |
| jobs: capped + queued | max 2 at once, 3 own folders, queue card: في الطابور... جايلك الدور ⏳ (1.0s) |
| jobs: cancel isolation | cancel stayed on its own download; neighbour finished (1.0s) |
| ops: log + stats | 5 kinds, 9 rows logged (0.0s) |
| storage: route stated | 💾 التخزين: مساحة مؤقتة (/tmp/botwork) — ممكن يتمسح مع أي ريستارت (0.0s) |
| storage: backup roundtrip | 12 files zipped, 12 restored, cookies excluded (0.0s) |
| storage: backup refuses traversal | ../ refused (0.0s) |
| tools: sheet ops | 19/19 sheet tools (0.2s) |
| tools: media ops | 9/9 media tools (0.7s) |
| tools: image ops | collage 33468 B, compress 13813 B (0.0s) |
| tools: pdf ops | 2 page image(s), sheet pdf 10587 B (0.1s) |
| tools: calc + archive + table | calc 40, archive ok, 50 B csv (0.5s) |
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

## مش متجرب (17)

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
| tools: tts | needs --online |
| tools: translate | needs --online |
| tools: ai text | needs --online |
| tools: ai image | needs --online |
| guard: normal page fetch | needs --online |
| lane: yt-dlp | needs --online |
| lane: page | needs --online |
| lane: gallery-dl | needs --online |

## مكسور (0)

مفيش حاجة مكسورة في آخر تشغيل.
