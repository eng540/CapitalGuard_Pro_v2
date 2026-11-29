# 09 - Technology Assessment
> الحالة: مسودة بمصادر. الكود @ e4d891859112bad33592cf7a8592f903a8d730c0.

## المكدس الحالي (من الكود)
FastAPI + SQLAlchemy + Alembic + Postgres + Redis؛ python-telegram-bot؛ ai_service مستقل (fal/LLM + regex)؛ frontend: Node BFF + React/Vite + drizzle (قاعدة بيانات ثانية للـ frontend: `frontend/drizzle`)؛ حاويات Docker/compose، supervisord يشغّل api فقط.
## ملاحظات تقنية مؤكدة
- مصدر الأسعار ومحرك المحاكاة يعتمدان على Binance REST؛ حد الشموع (1500) غير مؤكد رسمياً (انظر 13).
- كل العمال (AlertService thread، outbox worker `api/main.py#L336`) داخل عملية API: توسّع أفقي (عدة نسخ) يضاعف العمال (لا قفل مختار بـ SKIP LOCKED: F-16)؛ مشتبه لم يُشغَّل.
- SQLite في الاختبارات مقابل Postgres في الإنتاج: سلوك القفل `with_for_update` لا يُختبر فعلياً في SQLite.
## بدائل (اقتراحات، لا قرارات؛ التكلفة/الأفضلية UNKNOWN)
| المشكلة | بديل | ملاحظة |
|---|---|---|
| عمال داخل API | عملية worker مستقلة (برنامج ثانٍ في supervisord أو خدمة compose) | يحل F-11 جزئياً؛ يُبقي نفس الكود |
| طابور outbox | `SELECT ... FOR UPDATE SKIP LOCKED` + إعادة تعيين PROCESSING القديمة بمهلة | تغيير صغير داخل الخدمة نفسها (F-16) |
| حد معدل | استعمال slowapi المثبّت فعلاً أو reverse proxy | لا تبعية جديدة |
| جلسة WebApp | initData في ترويسة Authorization + فحص auth_date + JWT قصير | تتوافق مع https://docs.telegram-mini-apps.com/platform/authorizing-user |
لم تُقارن بدائل إطار العمل (مثل استبدال FastAPI) لأن لا دليل على أن الإطار هو المشكلة.

## إضافة (دفعة 61): مقارنة بمصادر رسمية (الحالة: مصدر رسمي أو UNVERIFIED)
| الموضوع | ما يقوله المصدر الرسمي | الكود المفحوص | الحكم |
|---|---|---|---|
| حد شموع Spot klines | `limit` الافتراضي 500 والأقصى 1000 (مستودع Binance الرسمي https://raw.githubusercontent.com/binance/binance-spot-api-docs/master/rest-api.md ، قسم GET /api/v3/klines، لقطة جُلبت أثناء التدقيق) | `MAX_KLINES_LIMIT = 1500` في infrastructure/market/binance_client.py L23 هو سقف التحقق والقيمة الافتراضية للمعامل؛ المسار الفعلي (historical_ohlcv_provider) يقصّ الطلب إلى `PROVIDER_PAGE_LIMIT = 1000` | يُحسم الشك السابق في doc 09: 1500 ليس حداً لـ Spot. الأثر كامن (LOW): أي استدعاء مباشر لـ `get_historical_ohlcv(market="SPOT")` بدون limit يطلب 1500 وقد يرفضه Binance (لم يُشغَّل ضد Binance). حد Futures klines: UNVERIFIED هنا (صفحة التوثيق الرسمية لم تُجلب بنجاح بالأداة) |
| حدود الإرسال في Telegram | في محادثة واحدة: تجنّب أكثر من رسالة/ثانية؛ في مجموعة: لا أكثر من 20 رسالة/دقيقة؛ بث جماعي: حوالي 30 رسالة/ثانية، وإلا تأتي أخطاء 429 (https://core.telegram.org/bots/faq) | infrastructure/notify/telegram.py L78-84 يلتقط `RetryAfter` وينام `retry_after` ثم يعيد؛ لم تُفحص سرعة تفريغ الـ outbox مقابل 20/دقيقة للقناة (UNTESTED) | يغطي الكود سلوك 429 الأساسي؛ تأكيد معدل الإرسال الفعلي لقنوات كثيرة غير مُختبر |
| مصدر الأسعار الحي | تدفق Spot وتدفق USD-M Futures منفصلان (روابط في F-49) | البث الحي الوحيد المفحوص هو Spot | انظر F-49 |
| إصدارات الاعتماديات | لم تُقارن بمصادر رسمية في هذه الدفعة | requirements.txt يثبّت اعتماديات (python-telegram-bot 21.4، fastapi>=0.141.1 إلخ) | UNVERIFIED؛ لا حكم على حداثة الإصدارات |

## Addendum (batch 111): official-source checks of the two items that were UNVERIFIED
Checked on 2026-11-29 (the date of the audit run). Source pages are snapshots fetched during the audit; they can change.

| Item | Official statement (source) | Repository value | Status |
|---|---|---|---|
| Futures (USD-M) klines `limit` | "Default 500; max 1500"; request weight rises with the limit: [1,100) 1, [100,500) 2, [500,1000] 5, >1000 10 (https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data, section Kline/Candlestick Data; the page text was read through a search excerpt and a fetch that returned only part of the page, so the exact table location is not re-read in full) | `PROVIDER_PAGE_LIMIT = 1000` (historical_ohlcv_provider.py L12), `binance_client.get_historical_ohlcv` passes `limit` to both Spot and Futures endpoints; Spot max is 1000 (doc 09, batch 61) | Compliant: 1000 is within both maxima. Weight 5 per Futures page at 500-1000 rows. CONFIRMED against the official page; not exercised against the live API. |
| Dependency pins exist on PyPI | PyPI JSON pages for each exact pin returned a page (https://pypi.org/pypi/<package>/<version>/json): python-telegram-bot 21.4, httpx 0.27.2, SQLAlchemy 2.0.32, psycopg 3.2.1, passlib 1.7.4, redis 5.0.7, websockets 12.0, prometheus-client 0.20.0, sentry-sdk 2.8.0, alembic 1.13.2, pydantic-settings 2.3.4, supervisor 4.2.5, slowapi 0.1.9, uvicorn 0.30.6, Telethon 1.44.0, fastapi 0.141.1, starlette 1.0.1, python-dotenv 1.2.2, requests 2.33.0, spacy 3.8.15, pytest 9.0.3, PyJWT 2.10.0 | requirements.txt, requirements-history-connector.txt | CONFIRMED: every checked pin or lower bound exists, so none breaks installation by itself. Whether the whole set resolves together was not tested (no install was run). |
| Dependency currency | Latest versions seen on PyPI on that date (from the first "version" field of each JSON page, which is truncated at about 50 KB): fastapi 0.165.0, starlette 1.10.0, python-telegram-bot 22.8, httpx 0.29.0, SQLAlchemy 2.1.9, redis 8.2.0, Telethon 1.46.0, spacy 3.8.18, PyJWT 2.15.1, requests 2.34.2, uvicorn 0.55.0, psycopg 3.3.9, passlib 1.9.5, slowapi 0.1.10 | Several pins are older than the latest (python-telegram-bot 21.4, httpx 0.27.2, SQLAlchemy 2.0.32, redis 5.0.7, passlib 1.7.4); the fastapi range (>=0.141.1,<0.142) excludes the latest | Information only. No security advisory was looked up, so no vulnerability claim is made; an older pin is not a defect by itself. UNVERIFIED for advisories. |
