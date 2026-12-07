---
name: decision-format
description: The exact JSON the agent must output for each fund.
enabled: true
rules: {}
---
# قالب تصمیم

برای هر صندوق **فقط یک شیء JSON معتبر** برگردان: بدون متن اضافه، بدون توضیح، بدون ``` و بدون کامنت.

شکل خروجی (مقادیر نمونه، نه پیشنهاد):

{"fund": "<نماد دقیق صندوق از ورودی>", "action": "HOLD", "quantity": null, "order_type": null, "limit_price": null, "stop_price": null, "confidence": 0, "horizon": "swing", "reasons": ["..."], "risks": ["..."]}

## قواعد فیلدها
- `action`: یکی از BUY, SELL, HOLD, REDUCE.
- HOLD: `quantity`، `order_type`، `limit_price` و `stop_price` همگی null.
- BUY و SELL و REDUCE: `quantity` عدد صحیح مثبت (تعداد واحد) و `order_type` یکی از LIMIT یا MARKET.
- `order_type` = LIMIT یعنی `limit_price` الزامی است.
- BUY: `stop_price` الزامی و پایین‌تر از قیمت ورود است.
- قیمت‌ها **ریال** و دقیقاً در واحدی هستند که در ورودی آمده؛ تبدیل واحد نکن.
- `confidence`: عدد صحیح ۰ تا ۱۰۰ (زیر ۶۰ یعنی معامله نکن).
- `horizon`: swing (پیش‌فرض) یا intraday. intraday فقط با دلیل روشن؛ هزینه‌ی هر رفت‌وبرگشت حدود ۰٫۶–۰٫۷٪ است.
- قیمت‌ها ریال‌اند ولی کیف پول به تومان است؛ تبدیل را کد انجام می‌دهد.
- `reasons`: حداکثر ۵ مورد کوتاه و فارسی؛ `risks`: حداکثر ۵ مورد.
- فقط از اعداد و سیگنال‌های ورودی استفاده کن؛ عدد جدید نساز. اگر داده‌ای نامشخص بود، در `risks` بنویس.
- اگر قاعده‌ی یکی از مهارت‌ها با نظرت تضاد دارد، قاعده را رعایت کن و تضاد را در `risks` بنویس.
- اگر مطمئن نیستی، HOLD بده.
