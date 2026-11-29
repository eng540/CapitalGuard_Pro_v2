# 07 - Security & Reliability

> الحالة: مسودة، coverage-incomplete. الكود @ e4d891859112bad33592cf7a8592f903a8d730c0. ما لم يُقرأ مذكور في 15. نية المنتج غير الموثقة = UNKNOWN.

مؤكد: F-03 (auth_date)، F-04 (initData في query)، F-08 (webhook بلا dedup)، F-09 (rate limiting غير مطبق رغم الادعاء). المصادقة JWT/webhook "جيدة" = قراءة ثابتة فقط. ai_service: لم يُدقَّق (SSRF/auth غير معروف). لا اختبار اختراق حي أُجري. الموثوقية: F-06، F-11.

## إضافات بعد التعمق
- نموذج الثقة: واجهة frontend (Node BFF) تستدعي النواة بـ `Authorization: Bearer <API_KEY>` وتمرر `actor_telegram_id` كمعامل؛ النواة تتحقق بـ `require_core_service_key` (compare_digest، 503 إذا المفتاح غير مضبوط) على 37 من 46 route (`routers/webapp.py#L201-L210`). الـ BFF يُنتحل منه أي actor لو سُرّب المفتاح: مفتاح واحد مشترك بلا تدوير/نطاق (مشتبه، قراءة).
- المسارات العشرة بلا هذا المفتاح تعتمد initData أو لا شيء: `/price`, `/signal/{id}` بلا أي شيء (F-15).
- Outbox: F-16. ai_service: F-18 (لم يُشغَّل).
- بقي بلا تدقيق: lifecycle_service (1276 سطراً) قُرئت منها مواضع القفل فقط (`with_for_update` عند الأسطر 353, 817, 855, 890, 916, 946)، trade_service، entitlement_service.

## الموثوقية: مراقبة صحة AlertService (F-11)
`/live` و`/ready` و`/health` معرّفة في `interfaces/api/main.py#L395-L450`. `/ready` يعكس `degraded_tasks` لمهام asyncio المسجلة فقط؛ ثريد AlertService لا يدخل فيه. فشل المراقبة الصامت يعني ألا يُفعَّل دخول/TP/SL دون أي إنذار صحي (مرتبط بـ F-01 في الأثر). الاقتراح: كشف `is_alive()` وآخر tick زمنياً ضمن `/ready` + مقياس Prometheus. هذا اقتراح لا تحقق تشغيلي.

## تحديث ai_service (متسق مع 13)
- F-18: لا مصادقة على نقاط ai_service؛ compose لا ينشر منفذاً (التعرض يعتمد على النشر الفعلي: UNKNOWN).
- F-28 (مصحَّح): الاتساق الرقمي يُفحص داخل ai_service؛ يبقى اختبار حقن الأوامر غير منفَّذ.
- F-29 (مشروط، AI_ROUTER_ENABLED=1، الافتراضي 0): نص غير توصية ⇒ رسالة "provider unavailable" مضللة (شُغّل مع HTTP مُحاكى)، وثلاث إخفاقات متتالية أو 4xx تفتح دائرة المسار process-local. لم تُختبر مزودات فعلية.
- F-30: قائمة سماح المضيفين للمسار JSON؛ مسار legacy من بيئة المشغّل.
