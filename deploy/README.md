# اجرای ChatGPT-Web2API روی VPS لینوکس

روی Ubuntu 24.04 یا Debian 13 با systemd، داخل پوشهٔ ریپو یک دستور اجرا کنید.

```bash
sudo python3 deploy/install.py
```

نصب‌کننده وابستگی‌ها، Chrome یا Chromium، بستهٔ Python و سرویس systemd را نصب می‌کند. در نصب اول کلید API تصادفی می‌سازد و دستور تونل SSH، لینک ورود و رمز موقت پنجرهٔ مرورگر را چاپ می‌کند. نصب خودکار Google Chrome روی Ubuntu به amd64 نیاز دارد.

## ورود و استفاده

1. دستور SSH چاپ‌شده را روی دستگاهی اجرا کنید که می‌خواهید از آن وارد شوید ، در صورت نیاز `SERVER` را با IP سرور عوض کنید و پنجرهٔ ترمینال را باز نگه دارید.
2. لینک چاپ‌شده (`http://127.0.0.1:6080/vnc.html?autoconnect=1&resize=scale`) را باز کنید و رمز موقت VNC را وارد کنید. پنجرهٔ واقعی Chrome سرور با صفحهٔ ChatGPT باز می‌شود. مراحل ورود و تأیید حساب را همان‌جا انجام دهید.
3. بعد از تشخیص ورود، Chrome پروفایل را ذخیره می‌کند، پنجرهٔ ورود بسته می‌شود و systemd سرویس API را بالا می‌آورد. نشانی پایهٔ ایجنت از طریق همان تونل `http://127.0.0.1:8080/v1` است. کلید را روی سرور از `sudo cat /etc/chatgpt-web2api.env` بخوانید و به‌صورت Bearer بفرستید.

اگر پورت محلی 8080 یا 6080 اشغال است، عدد اول همان نگاشت `-L` را در دستور SSH عوض کنید و در URL محلی هم از عدد جدید استفاده کنید. روی خود VPS، API روی `127.0.0.1:8080` است. پورت‌های Chrome، VNC و API را روی فایروال عمومی باز نکنید.

نمونه از همان دستگاهی که تونل روی آن باز است

```bash
read -rsp 'API key: ' WEB2API_KEY
echo
curl -fsS -H "Authorization: Bearer $WEB2API_KEY" http://127.0.0.1:8080/v1/models
curl -fsS --max-time 120 http://127.0.0.1:8080/v1/chat/completions \
  -H "Authorization: Bearer $WEB2API_KEY" -H 'Content-Type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"What is 8+7?"}]}'
unset WEB2API_KEY
```

همهٔ کلیدها به همان حساب و نشست مرورگر دسترسی دارند. درخواست‌های پشت‌سرهم ممکن است زمینهٔ گفتگو را با درخواست قبلی به اشتراک بگذارند. کلید را فقط به ایجنت‌های مورد اعتماد بدهید.

## ورود دوباره و به‌روزرسانی

اگر زمان ۱۵ دقیقه‌ای ورود تمام شد یا نشست ChatGPT منقضی شد، از همان پوشه اجرا کنید.

```bash
sudo python3 deploy/install.py --login
```

در مدت ورود دوباره، API متوقف است. بعد از ورود موفق خودکار بالا می‌آید. برای به‌روزرسانی، نسخهٔ مورد نظر را checkout کنید و دستور نصب را دوباره اجرا کنید. پروفایل در `/var/lib/chatgpt-web2api/chrome-profile` و کلید در فایل تنظیمات موجود باقی می‌مانند.

```bash
sudo journalctl -u chatgpt-web2api-login -u chatgpt-web2api -n 50 --no-pager
```
