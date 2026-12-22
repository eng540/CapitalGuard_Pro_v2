# CG-A06 — موجة توحيد المحركات والمسارات المتوازية (2026-12-22)

الأساس: `6af3dde9`. اعتماد عبدالمجيد P0+P1 2026-12-22 16:53 عدن.
التوحيد الكامل أكبر من دفعة آمنة واحدة؛ هذه الموجة أكبر جزء مغلق ببوابة،
والباقي مهام مسماة أدناه لا ادعاء اكتمال.

## الجرد بأدلة (ملف:سطر على الأساس) والحكم

| الوظيفة | المسارات | الاستدعاء الحي | الحكم |
|---|---|---|---|
| محرك قاعدة Core | `db/base.py:31` (pooler fix, recycle 1800)، `db/models/base.py:26` (بلا أي منهما)، `db/uow.py:56` (keepalives, بلا pooler fix, recycle 3600) + قاعدتا `Base` منفصلتا metadata | `pending_reminder_service.py:28`، `routers/auth.py:7`، `backup_service.py:891,918`، وكل handlers عبر `SessionScoped` | **وُحّد**: محرك واحد في `db/base.py` باتحاد الإعدادات، `Base` واحدة، `models/base.py` إعادة تصدير + `JSON_TYPE`، `uow` يربط جلسته (`expire_on_commit=False`) بنفس المحرك. لا تغيير مسار استيراد أو دلالة جلسة |
| نماذج | `db/models.py` (74 سطراً) مظلّل بحزمة `db/models/` (لا يُستورد أبداً، مثبت بـ`find_spec`)؛ `db/models/channel.py:14` نموذج `Channel` مكرر على جدول `channels` بأعمدة بلا ترحيل، صفر استيراد | الحي هو `models/recommendation.py:37` | **حُذف الملفان** |
| كاش شموع | `historical_market_replay_service.py:120` `CandleCache`، مفتاح بلا فاصل (تصادم يومي/دقيقة)، بحث خطي، بلا حد حجم | يُنشأ في `:212` ولا يُقرأ في إنتاج إطلاقاً؛ الاستعمال الوحيد اختبار | **حُذف** مع معامل المنشئ. إعادة إدخال كاش قرار CG-A12 مستقبلي بمفتاح يشمل الفاصل |
| محاكاة تاريخية رسمية | `historical_market_replay_service` (G6) + `replay_measurement.measure` | تدقيق قناة `channel_audit_service.py:41`، توجيه تاريخي، دورة حياة | **المسار الرسمي الوحيد للقياس**؛ يبقى |
| سيناريو منطقة دخول | `entry_zones.simulate_zones` + `entry_zone_overlay` | حي عبر `historical_forwarding_service.py:944` `_attach_zones`، قرار مالك D27 (أمر عند أول حافة، تراكب عرض/قياس، المحاكي الرسمي لا يتغير) | **لا يُحذف** (وظيفة حية بقرار)؛ مهمة A06-3 أدناه لعزله عن أي مجموع رسمي بإثبات |
| استخراج | AI-first (`historical_ai_shadow`/`historical_ai_routing`) مقابل single-truth (`historical_single_truth`/`single_truth_extraction`) بعلم `HISTORICAL_AI_ROUTING_MODE`، ومحلل محلي (`parsing_service`/`historical_parser_service`) | الفروع الثلاثة في `channel_audit_service.py:529-559` و`historical_forwarding_handler.py:1552-1585` و`text_signal_handler.py:1001-1032`؛ D06 يمنع `SINGLE_TRUTH`، D08 قراءة AI هي السجل والمحلل المحلي لا يقرر، وسجلات SINGLE_TRUTH المحفوظة تبقى مقروءة (`docs/SINGLE_TRUTH_STORAGE_AR.md`) | **لا حذف في هذه الموجة**: قيمة العلم الحية غير مثبتة هنا، وحذف فرع قد يكسر قراءة سجلات محفوظة. مهمة A06-2 |
| استراتيجية/تنبيه | `application/strategy/engine.py` + `infrastructure/core_engine.py` | الأول محرك استراتيجية حي (`boot.py:38`، `alert_service.py:62`)؛ الثاني كاش سعر لا محرك (`core_cache`) | لا توازي وظيفي؛ التسمية مضللة فقط. مهمة A06-4 |
| تنفيذ أموال حقيقية | `autotrade_service` + `infrastructure/execution/binance_exec.py` | خامد بقرار مستقر، غير موصول | يبقى معزولاً كما هو مقرر؛ لا مساس |
| نطاق تدقيق قديم | `channel_audit_scope.py:98-133` حدود legacy | سقف انتقال مقصود لطلبات بلا حدود مسجلة، يُوسم مصدره على الإيصال | يبقى؛ ليس مساراً ميتاً. علم `CHANNEL_AUDIT_ENABLED` ميت في src (تعليقات فقط)، ضوابط المالك هي الحاكمة |

## مهام مسماة متبقية (لا اكتمال مدعى)

- **A06-2 استخراج بمسار واحد**: إثبات قيمة `HISTORICAL_AI_ROUTING_MODE` الحية من بيئة النشر (بلا قراءة أسرار)، ثم حذف الفرع غير الحي من الفروع الثلاثة مع إبقاء قراءة السجلات المحفوظة بنمطه، وتضييق المحلل المحلي إلى fallback معلن عند سقوط AI فقط. بوابة: رحلة توجيه + تدقيق + إنشاء نصي حية بنفس النتائج.
- **A06-3 عزل سيناريو المناطق**: إثبات آلي أن نتائج `entry_zones` لا تدخل أي مجموع/إحصاء رسمي (وسم سيناريو افتراضي فقط)، أو توحيد قواعده مع G6 (وقف-أولاً مقابل غموض صادق، حصص متساوية مقابل رفض اختراع). بوابة D27 لا تُكسر.
- **A06-4 تسمية/حدود**: إعادة تسمية `core_engine` إلى كاش صريح أو دمجها في خدمة السعر، بلا تغيير سلوك.
- **A06-5 محرك CLI**: `owner_controls.py:600` ينشئ محركاً لمرة واحدة بأداة تشخيص؛ توحيده على المحرك الواحد إن ثبت أن رابطه هو نفسه دائماً.

## إغلاق مرحلتي 8–9 (2026-12-22)

- **A06-2 استخراج بمسار واحد — جزئي مثبت**: حُذف قرار المفسرات المحلية
  (`regex_parser` في ai-service، `HistoricalParserService.parse`،
  قوالب/NER/`extract_trade_data` في `ParsingService`) بعد إثبات صفر
  مستدعٍ إنتاجي لقرارها؛ الباقي تعليم/حجب حتمي وحسابات نظام فقط.
  فرع علم `HISTORICAL_AI_ROUTING_MODE` (single-truth) باقٍ بحد مسمى:
  قيمة العلم الحية غير مثبتة من هنا، وسجلاته المحفوظة تبقى مقروءة؛
  حذفه يحتاج إثبات قيمة حية لا قرار مالك.
- **A06-3 عزل سيناريو المناطق — وُسم**: نتائج `entry_zone_overlay`
  غير الرسمية تحمل `scenario_only=True, official_denominator=False`؛
  أمر الحافة D27 وحده `official_result=True`.
- **A06-4 تسمية — تم**: `core_engine` ← `price_cache` (كاش سعر).
- **A06-5 محرك CLI — تم**: `owner_controls` على المحرك الواحد أو
  إعداداته المثبتة (`connect_args_for`)، لا `create_engine` عارٍ.
