# دليل تشغيل المرحلة 5 — التشغيل المستمر 24/7 (DEMO / تنبيهات فقط)

البوت يفحص السوق تلقائياً بعد كل إغلاق شمعة **5 دقائق مغلقة** (`00, 05, 10, ..., 55` UTC + 8 ثواني)، ويكتب سجلات دوارة آمنة (بدون أي أسرار) في `logs/market_bot.log` وحالة الصحة في `data/cache/bot_health.json`.

> **ميزة التعديل السريع:** أي تعديل في `config.yaml` (حدود الفلتر، الإشارات، درجة التوافق، التوقيت) يتطبق تلقائياً في **أول دورة 5m تالية** بدون حتى ما تحتاج تعيد تشغيل البوت!

---

## الخيار 1: تشغيل مباشر على جهازك (Windows)
- **تجربة دورة واحدة بدون إرسال تليجرام:**
```powershell
D:\Antigravity\projects\market-bot\.venv\Scripts\python.exe D:\Antigravity\projects\market-bot\run_bot_24x7.py --once --dry-run --no-wait
```
- **تشغيل مستمر 24/7 في نافذة PowerShell (الإيقاف بـ `Ctrl+C`):**
```powershell
D:\Antigravity\projects\market-bot\.venv\Scripts\python.exe D:\Antigravity\projects\market-bot\run_bot_24x7.py
```
- **أو تشغيله تلقائياً في الخلفية عبر Windows Task Scheduler:**
```powershell
powershell -ExecutionPolicy Bypass -File D:\Antigravity\projects\market-bot\deploy\install_windows_task.ps1
Start-ScheduledTask -TaskName "MarketAlertBot24x7"
```

---

## الخيار 2: تشغيل 24/7 على سيرفر Linux (VPS) عبر `systemd`
1. انسخ المشروع إلى `/opt/market-bot` وأنشئ البيئة الوهمية:
```bash
cd /opt/market-bot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```
2. أنشئ ملف `.env` محلياً على السيرفر ببيانات Capital.com DEMO وتليجرام (`chmod 600 .env`).
3. فعّل الخدمة:
```bash
sudo cp deploy/market-bot.service /etc/systemd/system/market-bot.service
sudo systemctl daemon-reload
sudo systemctl enable --now market-bot
```
4. متابعة السجلات وإعادة التشغيل بعد أي تعديل كود:
```bash
sudo journalctl -u market-bot -f
sudo systemctl restart market-bot
```

---

## الخيار 3: تشغيل 24/7 عبر Docker Compose
```bash
docker compose up -d --build
docker compose logs -f
```
