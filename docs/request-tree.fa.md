# درخت جریان درخواست Kestrel

[نمای کلی](assets/request-tree-overview.svg) · [گراف برداری کامل (SVG)](assets/request-tree.svg)

این نمودار مسیر پیش‌فرض JSON bridge و owned pool را نشان می‌دهد. شماره‌ها ترتیب مراحل اصلی هستند؛ شاخه‌های فرعی یا حالت‌های جایگزین الزاماً همگی اجرا نمی‌شوند. مسیر تعمیر فقط پس از تکمیل تأییدشده و نبود متن زنده قابل استفاده است. Responses API جریانی فعلاً بافرشده است و LiveRepair به مسیر Chat Completions مجاز محدود است.

## 01. ورود درخواست — API / Runtime

- [`Runtime.middleware()`](../chatgpt_web2api/kestrel.py): شناسه درخواست، احراز هویت و ظرفیت ورودی را کنترل می‌کند.
- [`POST /v1/chat/completions`](../chatgpt_web2api/api_server.py): درخواست Chat به مسیر مشترک وارد می‌شود.
- [`POST /v1/responses`](../chatgpt_web2api/responses_adapter.py): ورودی Responses توسط chat_body() به ساختار Chat تبدیل می‌شود.
- [`validate_chat() / validate()`](../chatgpt_web2api/api_contract.py): ساختار پیام‌ها، مدل، ابزار و فرمت پاسخ بررسی می‌شود.
- [`normalize_messages()`](../chatgpt_web2api/json_bridge.py): پیام‌ها و تاریخچه ابزار را نرمال می‌کند؛ رسانه نامعتبر رد می‌شود.

## 02. صف و انتخاب مکالمه — Affinity / Pool

- [`RestOwnedPool.handle()`](../chatgpt_web2api/rest_owned_pool.py): کنترل سلامت حساب و تعیین کلید مالکیت نشست.
- [`ConversationHistory.match()`](../chatgpt_web2api/conversation_affinity.py): تاریخچه دقیق و معتبر همان کلاینت را پیدا می‌کند.
  - [`match found`](../chatgpt_web2api/conversation_affinity.py): فقط پیام‌های جدید به مکالمه تأییدشده فرستاده می‌شوند.
  - [`no match`](../chatgpt_web2api/conversation_affinity.py): در حالت عادی تاریخچه کامل ارسال می‌شود.
- [`Dispatcher.submit()`](../chatgpt_web2api/async_dispatch.py): درخواست را در صف محدود و متناسب با نشست قرار می‌دهد.
- [`DynamicPool.lease()`](../chatgpt_web2api/dynamic_pool.py): یک worker و تب مرورگر را به درخواست اختصاص می‌دهد.
- [`catalog_reference()`](../chatgpt_web2api/conversation_affinity.py): ContextPrism: استفاده مجدد از کاتالوگ دقیق ابزار؛ معمولاً دو بار.
  - [`verified tool result`](../chatgpt_web2api/conversation_affinity.py): در مرز نتیجه کامل ابزار، یک بار اضافه مجاز است؛ سپس refresh.

## 03. آماده‌سازی پیام — Bridge / Prompt

- [`_handle_chat()`](../chatgpt_web2api/api_server.py): در worker ورودی را بررسی و مدل و مسیر مکالمه را تعیین می‌کند.
- [`uses_plain_text()`](../chatgpt_web2api/json_bridge.py): اگر ابزار غیرفعال و فرمت text باشد، پاسخ متن ساده است.
- [`prompt()`](../chatgpt_web2api/json_bridge.py): تاریخچه، نتیجه ابزار و قرارداد خروجی را در پیام مشترک می‌سازد.
  - [`post_tool_turn()`](../chatgpt_web2api/json_bridge.py): PostToolGuard: پس از tool/function قرارداد JSON را تکرار می‌کند.
  - [`encode_prompt()`](../chatgpt_web2api/json_bridge.py): برای پیام‌های بزرگ نمایش معادل Unicode escape را اعمال می‌کند.
- [`duplicate / circuit checks`](../chatgpt_web2api/api_server.py): ارسال نامطمئن تکراری یا حساب مسدود را متوقف می‌کند.

## 04. آماده‌سازی تب و مدل — Browser / UI

- [`RecoveryManager.prepare()`](../chatgpt_web2api/recovery_manager.py): بازیابی وضعیت مرورگر پیش از ارسال؛ مسیر مالکیت بررسی می‌شود.
- [`navigate_conversation()`](../chatgpt_web2api/cdp_driver.py): باز کردن مکالمه موجود، یا navigate_new_chat() برای مسیر جدید.
- [`ForegroundGate.scope()`](../chatgpt_web2api/rest_owned_pool.py): مالکیت تب و foreground را برای عملیات حساس کنترل می‌کند.
- [`UI.set_effort()`](../chatgpt_web2api/model_modes.py): مدل و effort را از getter بررسی و در صورت نیاز setter اجرا می‌کند.
  - [`getChatGPTModel() / setChatGPTModel()`](../chatgpt_web2api/model_modes.py): Helper مرورگر فقط effort را تغییر می‌دهد؛ نتیجه باید تأیید شود.

## 05. ارسال و تطبیق POST — CDP / Identity

- [`_bridge_response() → _bridge_collect()`](../chatgpt_web2api/api_server.py): نوع SSE یا JSON را مشخص و دریافت پاسخ را شروع می‌کند.
- [`CDPDriver.send_and_stream()`](../chatgpt_web2api/cdp_driver.py): آمادگی composer و تب را بررسی و عملیات ارسال را هماهنگ می‌کند.
  - [`IdentityListener.arm_capture_scope()`](../chatgpt_web2api/identity_listener.py): قبل از ارسال، شنود POST و پاسخ SSE همان درخواست را آماده می‌کند.
  - [`window.sendMessage()`](../chatgpt_web2api/cdp_driver.py): پیام را با helper مرورگر درج و یک بار ارسال می‌کند.
  - [`_process_send_post()`](../chatgpt_web2api/identity_listener.py): شناسه پیام و متن واقعی POST را با انتظار تطبیق می‌دهد.
    - [`input_guard.assess()`](../chatgpt_web2api/input_guard.py): InputGuard: اختلاف JSON را ثبت می‌کند؛ حالت strict رد می‌کند.
  - [`wait_for_captured_uuid()`](../chatgpt_web2api/identity_listener.py): شناسه قطعی یا POST یکتای پذیرفته‌شده را تأیید می‌کند.
  - [`_open_network_stream()`](../chatgpt_web2api/identity_listener.py): استریم پاسخ همان POST موفق را از CDP باز می‌کند.

## 06. دریافت و بازسازی Delta — Network / DeltaGuard

- [`NetworkReply.feed() / event()`](../chatgpt_web2api/network_reply.py): قطعه‌های SSE را دریافت و رویدادهای شبکه را تفسیر می‌کند.
- [`NetworkReply.updates()`](../chatgpt_web2api/network_reply.py): فقط کاندیدای عمومی پاسخ را به صورت Delta یا snapshot می‌دهد.
  - [`ContentStream.feed()`](../chatgpt_web2api/live_content.py): LiveContent: فقط رشته content را از JSON استخراج می‌کند.
  - [`ContentStream.rebase()`](../chatgpt_web2api/live_content.py): DeltaGuard: snapshot جدید را با متن قبلاً ارسال‌شده تطبیق می‌دهد.
  - [`live_content() / write_live_frame()`](../chatgpt_web2api/api_server.py): متن سازگار را زنده به Chat SSE می‌نویسد؛ ابزار هنوز ارسال نمی‌شود.
- [`NetworkReply.result()`](../chatgpt_web2api/network_reply.py): پایان SSE، هویت و پاسخ نهایی را تأیید می‌کند.

## 07. اعتبارسنجی پاسخ نهایی — Strict / StreamGuard

- [`stream_guard.parse_reply()`](../chatgpt_web2api/stream_guard.py): ابتدا parse سخت‌گیرانه، سپس در صورت نیاز ترمیم محلی محدود.
  - [`json_bridge.strict_loads()`](../chatgpt_web2api/json_bridge.py): JSON معتبر را بدون کلید تکراری و اعداد غیرمجاز می‌خواند.
  - [`repair() / normalize_syntax()`](../chatgpt_web2api/stream_guard.py): فقط خطاهای نحوی مشخص، کنترل‌ها، کاما یا wrapper محدود را اصلاح می‌کند.
  - [`json_bridge.parse_reply()`](../chatgpt_web2api/json_bridge.py): content، refusal، نام ابزار، آرگومان و tool_choice را اعتبارسنجی می‌کند.
    - [`check_schema()`](../chatgpt_web2api/json_bridge.py): schema پشتیبانی‌شده را روی داده اعتبارسنجی می‌کند.
- [`ContentStream.remaining()`](../chatgpt_web2api/live_content.py): مطمئن می‌شود متن نهایی با پیشوند ارسال‌شده دقیقاً سازگار است.

## 08. شاخه پاسخ نامعتبر — LiveRepair / Error

- [`no visible content → _bridge_repair()`](../chatgpt_web2api/api_server.py): فقط یک درخواست اصلاح فرمت در همان تب و مکالمه تأییدشده.
  - [`LiveRepair → _bridge_collect()`](../chatgpt_web2api/api_server.py): در Chat SSE مجاز، projector تازه می‌سازد و متن اصلاحی زنده می‌رسد.
  - [`guarded_parse_reply()`](../chatgpt_web2api/api_server.py): پاسخ اصلاحی دوباره کامل اعتبارسنجی می‌شود.
  - [`visible content / failed repair`](../chatgpt_web2api/api_server.py): اگر متن قبلاً ارسال شده یا اصلاح شکست بخورد، خطا؛ بدون replay.
- [`api_errors.classify() / make_error()`](../chatgpt_web2api/api_errors.py): کد خطای پایدار؛ ارسال نامطمئن به عنوان قابل retry اعلام نمی‌شود.

## 09. ساخت و تحویل خروجی — Chat / Responses

- [`Chat Completions · stream:false`](../chatgpt_web2api/api_server.py): یک JSON با message و finish_reason به کلاینت می‌رسد.
  - [`Chat Completions · stream:true`](../chatgpt_web2api/api_server.py): فریم‌های زنده content، سپس باقیمانده، ابزار معتبر و پایان.
- [`responses_adapter.result()`](../chatgpt_web2api/responses_adapter.py): پاسخ استاندارد Responses را از پیام اعتبارسنجی‌شده می‌سازد.
  - [`responses_adapter.stream_response()`](../chatgpt_web2api/responses_adapter.py): رویدادهای typed SSE فعلاً پس از اعتبارسنجی کامل تولید می‌شوند.
- [`ConversationHistory.remember()`](../chatgpt_web2api/conversation_affinity.py): پاسخ موفق و مکالمه مشاهده‌شده را برای نوبت بعد ثبت می‌کند.
  - [`PendingToolChats.update()`](../chatgpt_web2api/conversation_affinity.py): مکالمه را تا دریافت نتیجه ابزارهای باقی‌مانده حفظ می‌کند.
- [`Runtime.middleware()`](../chatgpt_web2api/kestrel.py): پس از آزاد شدن lease، فریم‌های پایانی و DONE را می‌فرستد.

## 10. حلقه ابزار و پایش — Client / Telemetry

- [`Client executes function`](../chatgpt_web2api/api_server.py): کلاینت ابزار را اجرا می‌کند؛ Kestrel ابزار را اجرا نمی‌کند.
  - [`tool_call_id → next API request`](../chatgpt_web2api/conversation_affinity.py): نتیجه با شناسه فراخوانی در درخواست بعد به مرحله ۰۱ برمی‌گردد.
- [`audit_event() / Runtime`](../chatgpt_web2api/kestrel.py): شناسه، زمان‌بندی، خطاها و وضعیت اعتبارسنجی و تحویل را ثبت می‌کند.
  - [`SendTrace.mark() / emit()`](../chatgpt_web2api/send_trace.py): زمان ارسال، POST، تطبیق هویت و helper را اندازه می‌گیرد.
  - [`HTTPStream.event()`](../deploy/client_trace.py): ClientTrace اختیاری: رسیدن فریم به شبکه کانتینر انتخاب‌شده.
  - [`OwnedDriverBrowser.prepare() / recycle()`](../chatgpt_web2api/rest_owned_pool.py): در مسیر جانبی، worker را گرم و پس از مصرف برای استفاده امن آماده می‌کند.

## تنظیمات مهم

| متغیر | پیش‌فرض | عملکرد |
| --- | --- | --- |
| `KESTREL_CONTEXT_PRISM` | `1` | استفاده مجدد محدود از کاتالوگ تأییدشده |
| `KESTREL_POST_TOOL_GUARD` | `1` | قرارداد JSON پس از ابزار و تعویق محدود refresh |
| `KESTREL_LIVE_CONTENT` | `1` | ارسال زنده content در Chat SSE مجاز |
| `KESTREL_LIVE_REPAIR` | `1` | استریم اصلاح فرمت وقتی هنوز متنی ارسال نشده |
| `KESTREL_STREAM_GUARD` | `1` | ترمیم نحوی محدود با اعتبارسنجی نهایی |
| `KESTREL_PROMPT_ENCODING` | `auto` | Encoding معادل برای پیام‌های بزرگ‌تر از ۱۶۰۰۰ کاراکتر |
| `KESTREL_INPUT_GUARD` | `audit` | ثبت اختلاف ورودی؛ strict اختیاری |
| `KESTREL_SEND_TRACE` | `1` | زمان‌بندی مراحل ارسال |
| `KESTREL_CLIENT_TRACE` | `1` | زمان ثبت فریم سرور؛ مشاهده شبکه کلاینت سرویس مستقل و اختیاری است |

**محدودیت‌ها:** ابزارها فقط پس از اعتبارسنجی ارسال می‌شوند و اجرای آن‌ها مسئولیت کلاینت است. پاسخ زنده قابل پس گرفتن نیست. مشاهده شبکه کلاینت زمان نمایش UI را اندازه نمی‌گیرد. لاگ بدنه درخواست/پاسخ تنظیمات جداگانه دارد و نباید عمومی شود.
