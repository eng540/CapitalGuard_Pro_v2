# 14 - Engineering Decision Register

> الحالة: مسودة، coverage-incomplete. الكود @ e4d891859112bad33592cf7a8592f903a8d730c0. ما لم يُقرأ مذكور في 15. نية المنتج غير الموثقة = UNKNOWN.

| القرار | الحالة | الخيارات |
|---|---|---|
| قاعدة تفعيل الدخول (touch مقابل cross) | UNKNOWN، يحتاج المالك | A: touch-of-level للحي والـ Replay؛ B: لكل order_type قاعدته؛ C: إبقاء الفرق ووسمه |
| دعم STOP_MARKET | UNKNOWN | إزالة من الواجهة / تنفيذ فعلي / وسمه غير مدعوم |
| مصير G7 contracts | UNKNOWN | ربط بالتشغيل / أرشفة |
| سبب استخدام thread للمراقبة | UNKNOWN | لا توثيق |
| تعريف pnl_percentage للصفقة (آخر خروج أم موزون بالحجم) | UNKNOWN، يحتاج المالك | A: موزون بحجم الخروجات (يتطلب تخزين الخروجات)؛ B: الإبقاء مع تسمية "عائد آخر خروج"؛ C: عرض الاثنين |
| ملاحظة عن F-19: وثائق الكود تقول إن aggregate_score هو "مجموع عوائد السعر على مستوى الصفقة وليس عائد رأس مال" (`performance_repository.py` docstring و`performance_service.py#L27`) | موثّق جزئياً | الموزون بالحجم غير مذكور؛ UNKNOWN |
| إعادة فتح C-04 (المقياس المحفظي) لمعالجة F-19/F-22 | تاريخ تصميم في المستودع (C-04 مجمّد سابقاً)؛ لا يمنع التحليل؛ أي تغيير فعلي قرار المالك لاحقاً | A: قرار مستقل لتعريف pnl_percentage وإصلاح مفتاح الواجهة؛ B: ترك C-04 وتوثيق القيد في الواجهة |

- (F-64b is not a finding; it is a label for decision D4 below.) UNKNOWN (D4): when a MARKET recommendation cannot get a trusted live price, should creation reject, or fall back to the typed entry and activate (current behavior)? Owner decision, not asked of the user by this audit.

## Complete owner decision list (added in the doc 19 review; ids used by the registry)
The table above listed 7 decisions; doc 18 section 6 names more UNKNOWN items that had no row here. All of them, one place:

| Id | Decision | Findings blocked until answered |
|---|---|---|
| D1 | Entry activation rule (touch vs cross) and what STOP_MARKET/LIMIT/MARKET mean | F-01, F-05 (F-55), F-51 |
| D2 | Definition of pnl_percentage (last exit vs size-weighted) and whether to reopen C-04 | F-19, F-22 and the NUM chain |
| D3 | Are `/signal/{id}` and `/price` meant to be public? If yes, which fields | F-15, F-17 |
| D4 | MARKET recommendation with no trusted live price: reject, or fall back to the typed entry | F-27, F-64 |
| D5 | Are the history connector, Continuum handoff and backup loop meant to be live | F-67, F-68, F-73 |
| D6 | Is the Redis price feed the production monitoring path (REDIS_URL state UNKNOWN)? | F-49, F-56, F-11, F-81 |
| D7 | Do tracked user trades inherit the recommendation's profit protection | F-75 (part), F-57 |
| D8 | Channel linking, channel uniqueness per analyst, and admin gating policy | F-32, F-42, F-43, F-47, F-74 |
| D9 | Who may see a private channel's signals (track_<id>) | F-46 |
| D10 | Commercial model, pricing, entitlements enforcement | F-23 |
| D11 | Keep or archive the G7 contract modules | F-07, F-39 |
| D12 | Intended status of AutoTrade/BinanceExec (never wire it without a separate safety review) | F-38 |
