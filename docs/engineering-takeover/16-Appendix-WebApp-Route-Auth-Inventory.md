# 16 - Appendix: WebApp route auth inventory (46 routes)

> مسودة. الكود @ e4d891859112bad33592cf7a8592f903a8d730c0، `src/capitalguard/interfaces/api/routers/webapp.py`. الجدول مُولَّد بمسح نصي لجسم كل دالة (heuristic) ثم صُحّح يدوياً للمسارات التي قرأتها فعلاً؛ **لا يعادل مراجعة سطر بسطر** لكل مسار.

مفاتيح الأعمدة: KEY = `require_core_service_key` (مفتاح خدمة Bearer) ظاهر في الدالة؛ INITDATA = مصادقة initData الخاصة بـ Telegram (HMAC فقط، بلا فحص auth_date: F-03)؛ ACTOR = `actor_telegram_id` في الطلب.

| Method | Path | KEY | INITDATA | ACTOR | ملاحظة قراءة |
|---|---|---|---|---|---|
| POST | `/telegram/verify` | Y | Y | - |  |
| GET | `/price` | - | - | - | بلا مصادقة (F-15) |
| GET | `/channels` | - | Y | - |  |
| GET | `/recommendations/channels` | Y | - | Y |  |
| GET | `/recommendations/assets` | Y | - | - |  |
| GET | `/recommendations/{public_ref:path}/publication` | Y | - | Y |  |
| POST | `/recommendations/preview` | Y | Y | Y | `resolve_webapp_actor`: initData أو مفتاح الخدمة (قُرئ) |
| POST | `/recommendations/confirm` | Y | Y | Y | `resolve_webapp_actor` (قُرئ) |
| POST | `/create` | Y | Y | Y | deprecated؛ `resolve_webapp_actor` (قُرئ) |
| GET | `/portfolio` | - | Y | - |  |
| GET | `/read-models/trader/{telegram_id}` | Y | - | - |  |
| GET | `/read-models/trader/{telegram_id}/recommendations` | Y | - | - |  |
| GET | `/read-models/trader/{telegram_id}/recommendations/{public_ref:path}` | Y | - | - |  |
| GET | `/read-models/trader/{telegram_id}/historical` | Y | - | - |  |
| GET | `/read-models/analysts` | Y | - | - |  |
| GET | `/read-models/analyst/{telegram_id}/dashboard` | Y | - | - |  |
| GET | `/read-models/signals` | Y | - | - |  |
| POST | `/historical/intake` | Y | - | Y |  |
| GET | `/historical/intake` | Y | - | Y |  |
| GET | `/historical/intake/{batch_id}/report` | Y | - | Y |  |
| POST | `/historical/intake/{batch_id}/items/{item_id}/correction` | Y | - | Y |  |
| GET | `/historical/intake/{batch_id}` | Y | - | Y |  |
| GET | `/owner/review-batches` | Y | - | Y |  |
| POST | `/owner/review-batches` | Y | - | Y |  |
| POST | `/owner/review-batches/{batch_id}/ingest-evidence` | Y | - | Y |  |
| POST | `/owner/historical-signals/{signal_id}/replay-binance` | - | - | - | HTTP 410 متقاعد (قُرئ) |
| POST | `/owner/historical-drafts/{draft_id}/materialize` | Y | - | Y |  |
| POST | `/owner/review-batches/{batch_id}/replay-binance` | Y | - | Y |  |
| POST | `/owner/historical-signals/{signal_id}/continuum-handoff/decision` | Y | - | Y |  |
| POST | `/owner/historical-signals/{signal_id}/continuum-handoff/execute` | Y | - | Y |  |
| POST | `/owner/continuum-trades/{public_ref}/activate` | Y | - | Y |  |
| POST | `/owner/historical-signals/{signal_id}/g6-replay` | Y | - | Y |  |
| POST | `/owner/historical-receipts/{receipt_id}/replay-retry` | Y | - | Y |  |
| GET | `/owner/operations-feed` | Y | - | Y |  |
| GET | `/owner/r5-readiness` | Y | - | Y |  |
| GET | `/owner/historical-quality` | Y | - | Y |  |
| GET | `/owner/historical-trust-readiness` | Y | - | Y |  |
| GET | `/performance` | - | Y | - |  |
| GET | `/funnel` | - | Y | - |  |
| POST | `/action` | - | - | - | HTTP 410 متقاعد (قُرئ) |
| POST | `/read-models/trader/{telegram_id}/recommendations/{public_ref:path}/commands/close` | Y | - | Y |  |
| POST | `/read-models/trader/{telegram_id}/recommendations/{public_ref:path}/commands/cancel` | Y | - | Y |  |
| POST | `/read-models/trader/{telegram_id}/recommendations/{public_ref:path}/commands/partial-close` | Y | - | Y |  |
| POST | `/read-models/trader/{telegram_id}/recommendations/{public_ref:path}/commands/move-stop-to-breakeven` | Y | - | Y |  |
| POST | `/read-models/trader/{telegram_id}/recommendations/{public_ref:path}/commands/update-entry` | Y | - | Y |  |
| GET | `/signal/{rec_id}` | - | - | - | بلا مصادقة (F-15) |

## قراءة
- المسارات الثلاثة `preview/confirm/create` تقبل **initData وحده** كمصادقة؛ وبما أن التحقق بلا `auth_date` (F-03)، فإن initData مسرَّب أو قديم يكفي لإنشاء/تأكيد توصيات بهوية صاحبه إلى أجل غير مسمّى (استنتاج من القراءة، لم يُشغَّل بحمل حقيقي؛ سقف العمر لا يتحقق في الخادم).
- مسارا `/action` و`replay-binance` الفردي متقاعدان (410): نتيجة جيدة وتدل على تقليص سطح قديم.
- مسارات الأوامر على صفقات المتداول تتطلب مفتاح الخدمة وتقارن `command.actor_telegram_id` بـ `{telegram_id}` في المسار (قُرئ مثال `close`)؛ مصدر الثقة هو خادم الواجهة الذي يمرر الهوية.
- UNKNOWN: ملكية الصف داخل كل أمر (عبر `WebCommandService`) لم تُراجع لكل مسار.

## ملكية الصف داخل WebCommandService (قُرئ 23:00)
- الأوامر الستة على `UserTrade` (close/cancel/partial-close/move-stop-to-breakeven/update-entry والتفعيل continuum) تبحث بـ `UserTrade.user_id == actor.id` **و** `public_ref` (L652, 735, 801, 866, 939, 1003): الملكية مفروضة على مستوى الصف، وهذا يخفف قلق F-32 في مسار الويب (F-32 يخص مسار Telegram/خدمة التوصيات).
- أوامر المالك تمر بـ `_require_owner`: يقارن `settings.TELEGRAM_ADMIN_CHAT_ID` بـ actor كنص (L45-52). ملاحظة (UNKNOWN، لم تُختبر): إن كان `TELEGRAM_ADMIN_CHAT_ID` معرّف مجموعة/قناة سالباً فلن يطابق أي مستخدم فيتعطل مسار المالك؛ والاعتماد على معرّف واحد ثابت بلا قائمة مالكين.
- idempotency: مفتاح فريد عالمياً، و`request_hash` يضم actor والهدف والحمولة، فإعادة استعمال المفتاح بأمر مختلف أو بهوية مختلفة ترفض (L106-116). أثر جانبي صغير: رسالة الرفض تؤكد وجود المفتاح لغير صاحبه (LOW، نظري).
- الشرط F-33 قائم: هذه الأوامر تستدعي lifecycle_service الذي ينفّذ `rebuild_alerts=False` للتعادل وتعديل الدخول.
