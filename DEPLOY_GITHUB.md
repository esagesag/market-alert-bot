# دليل رفع البوت وتشغيله 24/7 مجاناً على GitHub Actions

تم تجهيز ملف التشغيل التلقائي في `.github/workflows/market_bot.yml` بحيث يشغّل البوت تلقائياً كل **5 دقائق** على سيرفرات GitHub وأنت قافل الكمبيوتر، مع حفظ الكاش والـ Cooldown (15 دقيقة) بين كل دورة والتانية.

> **ملاحظة مهمة عن الباقة المجانية:**
> - على **Repository عام (Public)**: دقائق GitHub Actions **مجانية 100% وبلا حدود** (تقدر تشغّله كل 5 دقائق 24/7 طول الشهر مجاناً).
> - **الأمان 100%:** ملف `.env` مستبعد تماماً في `.gitignore` ومش بيترفع أبداً على GitHub؛ كل المفاتيح بتتحط مشفّرة جوه **GitHub Secrets** (لا أحد يقدر يشوفها غيرك).
> - لو عملت الـ Repository **خاص (Private)**، GitHub بيديك 2,000 دقيقة مجانية شهرياً فقط (لو كل 5 دقائق هيخلصوا في ~7 أيام؛ لو عايزه Private غيّر `cron` في `.github/workflows/market_bot.yml` إلى `"*/15 * * * 1-5"` عشان يفضل جوه الـ 2,000 دقيقة).

---

## الخطوات (5 دقائق فقط):

### 1) أنشئ Repository جديد على GitHub
1. افتح https://github.com/new
2. اكتب الاسم مثلاً: `market-alert-bot`
3. اختار **Public** (للدقائق المجانية غير المحدودة) واضغط **Create repository** (بدون إضافة README أو .gitignore).

### 2) أضف الـ 5 مفاتيح السرية في GitHub Secrets
1. جوه الـ Repository الجديد افتح: **Settings** ← **Secrets and variables** ← **Actions**
2. اضغط **New repository secret** وأضف الـ 5 أسماء دي بنفس القيم الموجودة عندك في `.env`:
   - `CAPITAL_API_KEY`
   - `CAPITAL_IDENTIFIER`
   - `CAPITAL_PASSWORD`
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`

### 3) ارفع الكود من جهازك بأمرين فقط
افتح PowerShell واكتب (مع استبدال `YOUR_USERNAME` باسم حسابك على GitHub):
```powershell
cd D:\Antigravity\projects\market-bot
& "C:\Program Files\Git\cmd\git.exe" remote add origin https://github.com/YOUR_USERNAME/market-alert-bot.git
& "C:\Program Files\Git\cmd\git.exe" push -u origin main
```

### 4) جرّبه فوراً بضغطة زر
1. افتح تبويب **Actions** في الـ Repository على GitHub.
2. اختار **Market Alert Bot (5m 24x7 DEMO)** من القائمة اليسرى.
3. اضغط **Run workflow** عشان تشغّل أول فحص فوراً وتتأكد إن كل حاجة شغالة خضراء ✅.
4. بعدها هيفضل شغال تلقائياً كل 5 دقائق حتى لو قفلت الكمبيوتر!

### تعديل أي إعدادات لاحقاً:
تقدر تعدّل أي رقم في `config.yaml` مباشرة من موقع GitHub نفسه (زر القلم Edit ← Commit)، والتعديل هيتطبق تلقائياً في أول دورة 5 دقائق!
