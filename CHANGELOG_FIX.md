# ChatGPT-Web2API — اصلاح مشاهدهٔ پاسخ

در نسخهٔ ورودی، مرحلهٔ اول در completion_detector.py فقط افزایش تعداد عناصر data-message-author-role=assistant را می‌دید. در DOM گزارش‌شده این تعداد حتی پس از پایان پاسخ صفر بود. در نتیجه مرحلهٔ استخراج اصلاً آغاز نمی‌شد.

## تغییرات

- turn_dom.py جدید است. پیش از ارسال، کلیدهای موجود و مسیر صفحه ثبت می‌شوند. در ساختار دارای data-turn-key و data-talvt-turn-state، نوبت جدید از روی کلید تازه و متن پیام تطبیق داده می‌شود. در ادامه همان کلید خوانده می‌شود. متن از محفظه‌های markdown استخراج می‌شود. کنترل‌ها، دکمه‌ها و بخش thinking از نسخهٔ موقت عنصر حذف می‌شوند. در نبود محفظه، مرز انگلیسی «ChatGPT said:» فقط در صورت تشخیص یک مرز مجزا استفاده می‌شود.
- completion_detector.py متن افزوده را هنگام مشاهده ارسال می‌کند. وضعیت complete همراه متن قابل خواندن پایان مسیر جدید است. وجود Copy، حتی داخل کد، معیار پایان نیست. بازنویسی متن ارسال‌شده خطا ایجاد می‌کند. در DOM قدیمی مسیر قبلی فعال است.
- cdp_driver.py خط مبنا و متن ارسال را به تشخیص‌دهنده می‌دهد، تأیید ارسال را برای نوبت کلیددار گسترش می‌دهد و پس از دریافت متن کامل همان نوبت، انتظار مجدد برای backend را حذف می‌کند.
- chatgpt_dom.py طول پیام را به‌جای متن آن در لاگ تایپ ثبت می‌کند. مسیرهای ارسال، مدل، ورود و API اصلی حفظ شده‌اند.
- tests/test_detector.py منطق polling و tests/test_dom.py یک fixture مرورگر محلی را بررسی می‌کنند. requirements.txt برای نصب از ZIP افزوده شد. آرشیو ورودی حاوی تست یا manifest نصب نبود.

## نصب روی Windows با PowerShell

ZIP را در پوشه‌ای جدید استخراج کنید. در همان پوشه که requirements.txt قرار دارد اجرا کنید.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m chatgpt_web2api start --host 127.0.0.1 --port 8080 --cdp-port 9222
```

در پنجره دوم PowerShell:

```powershell
$body = @{model='auto'; messages=@(@{role='user';content='What is 8+7?'});stream=$false} | ConvertTo-Json -Depth 10
$r = Invoke-RestMethod -Uri 'http://127.0.0.1:8080/v1/chat/completions' -Method Post -ContentType 'application/json' -Body $body -TimeoutSec 120
$r.choices[0].message.content
```

در صورت فعال بودن کلید API در تنظیمات خودتان، هدر Authorization را نیز مطابق تنظیمات قبلی بدهید.

## آزمون و محدودیت

کامپایل پایتون موفق بود. چهار تست واحد آفلاین با transport شبیه‌سازی‌شده و جایگزین موقت import کتابخانه portalocker گذشتند. این تست‌ها پاسخ کوتاه، بلند، فارسی، Markdown و کد، delta تکراری، بازنویسی، تغییر گفتگو و timeout را پوشش دادند. Chromium محیط آزمایش فایل اجرایی نداشت و fixture مرورگر اجرا نشد. برای اجرای آن روی ویندوز:

```powershell
$env:CHROME_PATH = "$env:ProgramFiles\Google\Chrome\Application\chrome.exe"
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

تست زنده با حساب ChatGPT، اجرای Windows/Python 3.13، نصب تمیز، SSE و JSON واقعی، احراز هویت، قطع CDP، Thinking و خروجی غیرمتنی تأیید نشده‌اند. برای نوبت کلیددار با خروجی صرفاً غیرمتنی یا ساختار ناشناخته ممکن است timeout رخ دهد. تطبیق بر اساس کلیدهای قابل مشاهده و پیام است. بازگشت نوبتی خارج از صفحه با همان پیام تکراری می‌تواند تطبیق را مبهم کند. قالب Markdown به صورت متن رندرشده خوانده می‌شود و الزاماً عین منبع Markdown نیست. اگر متن فقط هنگام تکمیل ظاهر شود، SSE ممکن است تنها یک delta بدهد.

## بازگشت

سرویس را با Ctrl+C متوقف کنید و نسخه قبلی را از پوشه اصلی آن اجرا کنید. نصب در پوشه جدا به سورس قبلی دست نمی‌زند.

## Revision 2

پس از ثبت UUID، اگر DOM جواب ندهد، ناظر از ثانیهٔ دوم مسیر موجود خواندن متن نهاییِ همان پیام را نیز بررسی می‌کند. پاسخ فقط در صورت matched و متن نهایی پذیرفته می‌شود. در صورت streaming تنها پسوند جدید ارسال می‌شود. ناظر شروع کار، وضعیت تطبیق و نتیجهٔ جست‌وجو را لاگ می‌کند. متن درخواست از لاگ API حذف شد. مرز ChatGPT said با پاسخ روی همان خط نیز پشتیبانی می‌شود. پنج تست واحد polling با جایگزین موقت import قفل گذشتند، از جمله بازیابی پاسخ با UUID در نبود تطبیق DOM. اجرای زنده Windows و اتصال واقعی SDK هنوز تأیید نشده است.

## Revision 3

REST chat now stops on the first insert verification failure or rate limit. A repeated request with the same credential, model, conversation, project and effective text is rejected with HTTP 422 for five minutes after a browser attempt fails. This per-process guard also covers failures after the SSE headers were sent. Restart clears the guard. Manual repeats within that window are also blocked. The client may still make HTTP requests. A mocked REST regression test exercised stream and non-stream failures and checked that a duplicate never reached navigation.

## Revision 4

Long input now uses consecutive CDP insertions of up to 4096 Python characters. Each long-input command has a 30-second timeout, checks focus beforehand, and disables transport-level replay. Full-text verification still precedes the single send click. The simulated 47,670-character regression checks reconstruction, CRLF boundaries and aborting immediately on a timed-out second chunk. Windows Chrome performance is unverified.

## Revision 5

Set W2A_TEMPORARY_CHAT=1 before launching the server to default REST requests to the shared temporary conversation. Override per request with the boolean temporary_chat. It shares context among opt-in requests handled by this service and is incompatible with explicit conversation/project IDs. The server verifies the temporary-chat URL before sending. If the site removes that indicator the service cannot guarantee continued reuse. Switching out of temporary mode or restarting can start a different shared session.

Long messages in the ProseMirror composer now use one in-page plain-text paste event, with a final rendered-text check. The OS clipboard is untouched. A mismatch logs lengths and first differing character position, without text excerpts. The textarea fallback retains chunked insertion. Nine mocked tests passed; the live editor's paste handler, the temporary-mode URL after navigation and Windows end-to-end operation are unverified.

## Revision 6

The reported revision 5 logs reached verification after Paste. Empty input and failed DOM reads previously returned before logging the reason. The verifier now reports these cases and records lengths and mismatch offsets without logging input text. Long input uses CDP slices with revision 5's filtering of editor placeholder breaks. On mismatch, a delayed second read allows a pending editor update to settle. Sending requires verified text. Ten simulated tests passed. The exact cause on the reported Chrome instance and live long-input success remain unverified.

## Revision 7

Equal lengths and a persistent difference at offset 4031 do not establish which characters changed. This revision removes inter-slice boundaries for the contenteditable editor. The existing editor selection is replaced in one browser insertText edit with a 60-second command limit. Final verification still gates sending, and the textarea path retains the earlier CDP insertion. Eleven simulated tests passed. Actual editing and sending in Windows Chrome remain unverified.

## Revision 8

Revision 7 verified all 47,800 characters on the reported Windows system. The click routine logged “Message sent” before it had verified submission. Revision 8 selects a visible and enabled composer button, checks the hit target and dispatches one CDP mouse click. CDP click replay is disabled and the log now distinguishes dispatch from acknowledgment. Twelve simulated tests passed. Live acknowledgment of the long request remains unverified.

## Revision 9

The editor already accepted equivalent newline and Unicode representations while network correlation compared raw bytes. The POST matcher now applies the editor's normalization, still requires a matching user text and UUID, and matches the send endpoint path even if a query is present. A timeout reports the number of observed send POSTs and the rejection reason without logging text or hashes. Thirteen simulated tests passed. The reported failure still needs live confirmation and may originate before a send POST is created.

## Revision 10

The reported browser emitted one send POST, which failed text correlation. The matcher also accepts equality after trimming outer whitespace, while preserving all interior differences. A remaining mismatch reports normalized trimmed lengths and the first differing offset, without text excerpts. Simulated tests verify acceptance of trimmed input and rejection of changed interior text. The exact transformation on the reported Chrome instance and its HTTP response remain unverified.

## Revision 11

The Windows capture showed a single conversation POST with HTTP 200 after the editor verified the full input, even though the body text differed. Correlation now arms immediately before the click. When exact text matching fails, the listener can correlate the single observed send POST using its own 2xx response and validated user message UUID. Completion still requires a reply associated with that UUID. Multiple POSTs, unrelated responses and HTTP errors cannot trigger this fallback. Fourteen simulated tests passed. Live streaming completion in the reported browser remains unverified.

## Revision 12

The REST API lists the virtual model `gpt_shadow` in `/v1/models`. Requests selecting it always use the shared Temporary Chat page and send with the active web model. Requests in this mode share browser context until the temporary page changes or the service restarts. Explicit conversation and project IDs conflict with this mode. Stream and JSON responses report the virtual model name. Fifteen simulated tests passed. Temporary Chat completion in the live browser was not verified.

## Revision 13

On Windows, the composer uses one Ctrl+V with the Windows clipboard. This replaces the clipboard contents. Text paste is verified before sending. If the editor shows a new attachment and an empty text field, the proxy adds and verifies a short instruction to read the file and answer it. It then uses that instruction for request correlation. Recognition depends on the composer exposing a matching visible attachment removal control. Clipboard and live attachment behavior on Windows remain unverified. Sixteen simulated tests passed.
