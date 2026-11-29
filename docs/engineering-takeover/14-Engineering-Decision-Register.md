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

- UNKNOWN (F-64b): when a MARKET recommendation cannot get a trusted live price, should creation reject, or fall back to the typed entry and activate (current behavior)? Owner decision, not asked of the user by this audit.
