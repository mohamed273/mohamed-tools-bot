# بوت أدوات محمد — دليل التشغيل

البوت ده بيشتغل على تيليجرام، بياخد فيديو أو صوت ويعمل عليه تحويلات، وبيحوّل الكلام العربي لصوت.

## الملفات

| الملف | وظيفته |
| --- | --- |
| `bot.py` | كود البوت |
| `Dockerfile` | بيبني السيرفر وينزّل ffmpeg |
| `requirements.txt` | المكتبات (python-telegram-bot, edge-tts) |
| `render.yaml` | إعدادات النشر على Render |

## الخطوة ١ — ريبو على GitHub

1. افتح github.com من المتصفح.
2. دوس على `+` فوق على اليمين ← **New repository**.
3. الاسم: `mohamed-tools-bot` — واختار **Private**.
4. دوس **Create repository**.
5. في الصفحة اللي هتفتح دوس على رابط **uploading an existing file**.
6. ارفع الملفات الأربعة: `bot.py`, `Dockerfile`, `requirements.txt`, `render.yaml`.
7. دوس **Commit changes**.

## الخطوة ٢ — Render

1. افتح render.com ← **Get Started** ← **GitHub**.
2. وافق على Render في جيت هاب، واختار **Only select repositories** ← `mohamed-tools-bot`.
3. من الداشبورد: **New** ← **Blueprint** ← اختار الريبو ← **Apply**.
4. لما يطلب `TELEGRAM_BOT_TOKEN`: افتح BotFather ← `/mybots` ← البوت ← **API Token** ← كوبي، والصقها.
5. دوس **Apply**. استنى لحد ما الحالة تبقى **Live**، وهتاخد لينك زي `https://mohamed-tools-bot.onrender.com`.

## الخطوة ٣ — خليه صاحي (مهم)

السيرفر المجاني بينام لو مفيش زيارات ١٥ دقيقة، والبوت مش هيصحى لوحده وهو في وضع polling.

1. افتح cron-job.org وسجّل بإيميل (مجاني، بدون كارت).
2. **Create cronjob**.
3. العنوان: لينك الخدمة + `/health` — مثال `https://mohamed-tools-bot.onrender.com/health`.
4. كل ١٠ دقايق ← **Save**.

بديل لو مش عايز حساب تاني: في Render ← **Environment** ← زوّد `MODE` = `webhook`. ساعتها تيليجرام نفسه بيصحّي السيرفر لما تبعت رسالة، بس أول رد بعد النوم ممكن ياخد دقيقة.

## حدود لازم تعرفها

- أقصى ملف داخل: **20 ميجا** (حد تيليجرام للبوتات).
- أقصى ملف خارج: **50 ميجا**.
- السيرفر المجاني 0.1 CPU / 512MB، فالعمليات على الفيديو بتاخد وقت (تقريباً وقت الفيديو أو أكتر).
- ابعت الفيديو كـ **ملف** مش كصورة، عشان تيليجرام مبيضغطهوش.

## تشغيل محلي (اختياري)

```bash
pip install -r requirements.txt
export TELEGRAM_BOT_TOKEN=...   # التوكن من BotFather
python bot.py
```

`PORT` افتراضي 10000. `MODE=polling` (افتراضي) أو `MODE=webhook` مع `PUBLIC_URL`.
