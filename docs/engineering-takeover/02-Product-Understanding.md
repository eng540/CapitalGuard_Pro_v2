# 02 - Product Understanding
> مسودة، coverage-incomplete. الكود @ e4d891859112bad33592cf7a8592f903a8d730c0. المصدر الأساسي للفهم: وثائق المستودع نفسها (README قصير من 25 سطراً؛ `docs/FINANCIAL_TRADING_REALITY_R2.md`؛ `docs/metrics_contract.md`؛ `docs/R5_COMMERCIAL_GUARDRAIL.md`؛ `docs/OWNER_DECISION_RECORD_20260821.md` كوثيقة تاريخية فقط).

## ما هو المنتج اليوم (وثّقه المستودع)
- "تتبع دورة حياة التوصيات + إعادة بناء ومحاكاة تاريخية + سجلات أدلة"، وليس نظام تنفيذ حي (`FINANCIAL_TRADING_REALITY_R2.md` §18). الحدّ الدلالي: Lifecycle Tracking ≠ Real Execution.
- مكونات: بوت Telegram، API (FastAPI)، واجهة ويب (React + BFF Node) للمتداول/المحلل/المالك، استخراج توصيات من نص/صور (ai_service)، مسار "Historical Forwarding" لتحويل رسائل قنوات قديمة إلى إشارات تاريخية مُراجَعة ثم محاكاتها (G6) مع تصنيف تغطية.
- مبدأ منتج معلن في الواجهة: "Evidence قبل السمعة"، "Review قبل الإجراء"، "No auto-execution" (`frontend/client/src/pages/Home.tsx`).
- المقاييس المعتمدة: `docs/metrics_contract.md` (Win Rate، Total PnL %، Profit Factor، Drawdown...) ومنها الشرط أن يظهر كل مقياس بالفترة وحجم العينة وإصدار العقد.
- مرحلة المنتج: Alpha/UAT غير تجاري؛ لا دفع ولا اشتراكات ولا Copy Trading ولا Auto Trade (حسب `OWNER_DECISION_RECORD` كسجل تاريخي، وتؤكده الشيفرة: لا بنية دفع، F-23).

## UNKNOWN (لم يوثَّق في ما قُرئ)
- الجمهور المستهدف وشرائحه، النموذج التجاري والتسعير، الامتثال التنظيمي لتوصيات مالية، قرار نوع الأمر (LIMIT/STOP_MARKET) وقاعدة تفعيل الدخول (F-01/F-05)، تعريف pnl_percentage مع الخروج الجزئي (F-19).
## ملاحظة
فجوة بين ادعاء README ("منتج جاهز للتشغيل" و"محمية بمفتاح API + Rate limiting") وما نُفّذ فعلاً (F-09) وما تقوله وثائق المستودع نفسها (Alpha/UAT).
