# اختبار القبول الحاسم للتوصيل الحي — 2027-01-01

اعتماد عبدالمجيد 2027-01-01 09:28 عدن. الأساس: `main` الحي
`60adcb8724c42db3c0617ca45aed1bb753b43bc8`.
الملف: `tests/test_live_acceptance_decisive_20270101.py`
(ملف اختبار قبول جديد وهذه الوثيقة فقط؛ لا كود إنتاجي ولا تعديل
اختبارات قائمة).

## ماذا يقرر هذا الاختبار

هل المعمارية المدمجة **تعمل في المسار الحي**، لا هل مكتباتها
خضراء في اختباراتها المنعزلة. نوعا دليل منفصلان عمداً:

1. **بوابات توصيل** (وصول ثابت من نقاط الدخول الإنتاجية):
   `BootProgressResumer` و`WorkerLeaseStore` و
   `SelectiveRecoveryService` يجب أن تكون قابلة للوصول من
   `interfaces/api/main.on_startup` أو `boot.build_services` أو
   `AlertService.start` أو `PriceStreamer` عبر مراجع حقيقية في
   `src` (بناء/تعليق نوع/سمة مسماة صراحة). الإرسال الديناميكي
   (`getattr`/`importlib` بنصوص) لا يحقق البوابة: التوصيل يجب أن
   يبقى مرجعاً صريحاً قابلاً للتدقيق. البوابة شرط لازم لا كافٍ.
   وللمستأنف تحديداً الوصول وحده لا يكفي (مانع المراجع 20241):
   `resume_scope` افتراضياً `generation=None` فيقتني جيل نقطة
   التفتيش مباشرة متجاوزاً ملكية الإيجار، و`resume_all` كما هو
   مدمج لا يمرر جيلاً أصلاً. لذلك تثبت بوابة المستأنف أيضاً
   بتحليل تدفق بيانات حساس للمسار على **كل** استدعاء إنتاجي
   قابل للوصول أن المتصل يمرر `generation=` مشتقاً من
   `LeaseGrant` الذي يعيده `WorkerLeaseStore.acquire` لنفس
   مفتاح النطاق؛ الحذف و`None` والثابت واقتناء نقطة التفتيش
   والاقتناء الخادع (decoy) والنطاق الخاطئ كلها تفشل، وكذلك
   أي استدعاء `resume_all` قابل للوصول لا يمرر تعريفُه جيلاً
   مكتسباً. وصول `resume_all` لم يعد مطلوباً بذاته: اشتراطه
   كان سيفرض حلقة الراحة غير الآمنة؛ حلقة `resume_scope` لكل
   نطاق حاملة الجيل المكتسب هي التوصيل الأقوى، و`resume_all`
   الممرِّر يقبل بالإثبات نفسه فقط.
2. **سلسلة سلوكية** (مكونات الإنتاج مركبة بالترتيب الذي يجب أن
   يركبها التوصيل، على قاعدة بيانات حقيقية): حدث سوق ← تقسيم
   مسار ← سجل دائم ← تقييم ← نتيجة مالية/نقطة تقدم ← إقلاع
   واستئناف بلا فقد وبلا تكرار مالي، عزل رمز مشبع/فاشل عن رمز
   سليم، انتقال ملكية ورفض كتابة المالك القديم كاملة، فجوة
   واسترداد انتقائي بالترتيب الحقيقي، وPostgreSQL حيث يهم
   سلوك اللهجة (CAS الملكية وساعة قاعدة البيانات وأقفال
   التسييج).

أسعار التجهيز مدخلات قبول حتمية؛ لا يدعي هذا الاختبار تغذية
Binance حية ولا عملية حية ولا تسليم Telegram. «القتل» منطقي:
التخلص من كل محرك/جلسة وإعادة فتح قاعدة البيانات نفسها كما
يجدها إقلاع جديد. دالة المقيّم في الحزام تقف حيث يقف المحرك
القائم في التوصيل: تقرأ صفوف السجل المحفوظة للفترة بترتيب
`agg_id` وتودع الانتقال الذي تمليه المستويات المكتوبة
(وقف 95/هدف 110 لتوصية التجهيز)؛ لا تخترع سعراً ولا نتيجة.

## التغطية

| البند | الاختبار | ما يثبته |
|---|---|---|
| توصيل مستأنف الإقلاع | `test_wiring_gate_boot_resumer_passes_acquired_generation` | `resume_scope` قابل للوصول من الإقلاع، وكل استدعاء إنتاجي قابل للوصول يمرر `generation=` مشتقاً من `WorkerLeaseStore.acquire` لنفس النطاق؛ لا `generation=None` ولا `resume_all` غير ممرِّر ولا استدعاء هارب/ديناميكي |
| محلل بوابة الجيل | `test_generation_gate_analyzer_cases` (57 حالة) | حالات قبول: حلقة منح/اقتناء مضمّن/متغير جيل/`grant.key`/معامل مساعد/إرجاع مساعد/قاموس منح/`self` من `__init__`/اسم مستعار محلي/`**{"generation": ...}`/`resume_all` ممرِّر/معاملات مكتوبة النوع/قاموس خدمات/إرجاع منح/`await`/walrus/فرعان يقتنيان/commit ثم close/فرع ميت/اسم مستعار للمفتاح و`normalized`/معامل منح/قاموس أجيال/استدعاء غير مربوط/شرطي يقتني في الفرعين/try يقتني ويرفع/جيل موثق بالتسييج. حالات رفض: `resume_all` وحده، حذف/`None`/ثابت، اقتناء نقطة تفتيش، اقتناء خادع مع علامة، نطاق خاطئ، إعادة تعيين المنح/الجيل، شرطي/فرع `None`، منح الدورة السابقة، معامل مساعد `None`/نطاق خاطئ/هروب كـcallback، اسم مستعار بلا جيل، `getattr` ديناميكي، callable هارب، `**{"generation": None}`، اقتناء ميت خادع، مستقبِل أعيد تعيينه بمزيف، إيجار أعيد تعيينه بنقطة تفتيش، ابتلاع فشل إعادة الاقتناء، rollback، close قبل commit، استدعاء مثبت وآخر `None`، إعادة تعيين المفتاح بعد الاقتناء، حساب/تحويل `int`/`getattr` على الجيل، بناء منح مزيف |
| توصيل الملكية/التسييج | `test_wiring_gate_worker_lease_reachable_in_live_path` | `acquire`+`renew`+`verify_fencing` في المسار الحي |
| توصيل الاسترداد الانتقائي | `test_wiring_gate_selective_recovery_reachable_in_live_path` | `plan`+`capture`+`verify`+`evaluate` في المسار الحي |
| السلسلة الكاملة | `test_chain_event_log_partition_evaluate_checkpoint_restart` | تشبع BTC مسمى+طلب مزامنة وETH غير متأثر؛ سجل/رأس/مرساة ونقاط Received/Persisted=20؛ تقييم 1–10 ونتيجة ملتزمة مالياً؛ قتل/إعادة فتح؛ انتهاء ملكية بساعة القاعدة وانتقال لجيل أعلى؛ تجديد وتسييج؛ رفض تجديد/تسييج/كتابة المالك القديم كاملة بلا صف نتيجة؛ استئناف 11–20 مرة واحدة (`stop_hit` واحد)؛ إقلاع ثانٍ بلا أي تقييم وبلا تكرار مالي؛ العلامة 20 والإيداعات 2 وكل الحدود 20 بلا انتهاكات؛ ETH يستأنف مستقلاً |
| انتقال الملكية | `test_ownership_transfer_evacuation_and_stale_write` | لا سرقة من مالك حي والخاسر لا يرفع الجيل؛ إخلاء عند الحد الملتزم ثم اقتناء بجيل أعلى؛ كتابة قديمة مرفوضة بلا أثر |
| عزل الفاشل | `test_partition_crash_isolates_failing_symbol` | انهيار موجّه BTC يدهور مساره وحده ويطلب مزامنة، ETH يسلّم، وبعد الشفاء يسلّم BTC بالترتيب |
| الفجوة الانتقائية | `test_gap_selective_recovery_true_order_and_isolation` | شمعة لمست الهدف والوقف معاً تحتاج agg؛ الالتقاط ليس تقييماً؛ مدى غير مثبت مرفوض؛ مطبوعات مبعثرة مرفوضة باسم `ids_out_of_order` لا ترتب صامتاً؛ إعادة التقاط مرتبة وتتحقق؛ تصرف محتجَز مسمى بلا اختراع؛ ETH يغلق بلا أثر أثناء احتجاز BTC؛ التقييم بالترتيب الحقيقي: الوقف عند agg 108 قبل هدف 109 فيحكم الوقف المكتوب؛ الحالة والتصرف يبقيان بعد إعادة الفتح ولا فجوة مفتوحة |

السلسلة والملكية والفجوة ممررة بمعاملين: SQLite دائماً،
وPostgreSQL عند ضبط بيئته (أدناه).

## النتيجة الآن على main الحي — حرفياً

التشغيل 2027-01-01 09:59 عدن بعد تقوية بوابة الجيل:

```
3 failed, 61 passed, 3 skipped in 24.78s
```

الفاشل هو بوابات التوصيل الثلاث فقط، وهذا **دليل الفجوة**
المقصود لا عيب في الاختبار:

```
AssertionError: startup resumer is not wired into the live path with an acquired generation (reachability alone can resume with generation=None, bypassing lease ownership):
  BootProgressResumer.resume_scope unreachable from production entry points (startup/build_services/AlertService.start/PriceStreamer). Library-only code is not live wiring.
  no reachable production caller passes generation= derived from WorkerLeaseStore.acquire(...) for the same scope to BootProgressResumer.resume_scope; reachability with generation=None is not live wiring
AssertionError: worker lease/fencing is not wired into the live path: WorkerLeaseStore.acquire, WorkerLeaseStore.renew, WorkerLeaseStore.verify_fencing unreachable from production entry points (startup/build_services/AlertService.start/PriceStreamer). Library-only code is not live wiring.
AssertionError: selective recovery is not wired into the live path: SelectiveRecoveryService.plan, SelectiveRecoveryService.capture, SelectiveRecoveryService.verify, SelectiveRecoveryService.evaluate unreachable from production entry points (startup/build_services/AlertService.start/PriceStreamer). Library-only code is not live wiring.
```

الناجح: حالات محلل بوابة الجيل (57) والسلسلة الكاملة وانتقال
الملكية وعزل الفاشل والفجوة الانتقائية على SQLite (4)،
المجموع 61. المتخطى: معامل PostgreSQL للثلاثة (3) لعدم توفر
PostgreSQL محلي في بيئة التشغيل هذه — لم يُدَّعَ نجاحه.

تحقق إضافي خارج الشجرة على نسخة من `src` الحقيقي (وحدة توصيل
مؤقتة: حلقة لكل نطاق تقتني بـ`WorkerLeaseStore.acquire` ثم
commit ثم `resume_scope(key, generation=grant.generation)`):
البوابة أثبتت الاستدعاء حرفياً
`capitalguard.wiring_sim:14: resume_scope generation= proven from WorkerLeaseStore.acquire for the resumed scope`
بلا انتهاكات، بينما صيغة `resume_all(keys)` وحدها في النسخة
نفسها فشلت حرفياً بأنها لا تمرر جيلاً مكتسباً وستستأنف
بـ`generation=None`. فالفشل الحالي فجوة توصيل لا استحالة في
الاختبار، ونجاح الوصول وحده لم يعد ممكناً.

## التشغيل

```
python -m pytest tests/test_live_acceptance_decisive_20270101.py -q
```

PostgreSQL (نفس حارس الاختبارات المدمرة القائم لأن الملف يفرغ
جداوله: مضيف loopback/socket وقاعدة `cg_test*` ومعرف عنقود
مطابق):

```
CG_TEST_PG_URL=postgresql+psycopg://127.0.0.1:5432/cg_test_acceptance \
CG_TEST_PG_CLUSTER_ID=<system_identifier> \
CG_LIVE_ACCEPTANCE_REQUIRE_PG=1 \
python -m pytest tests/test_live_acceptance_decisive_20270101.py -q
```

مع `CG_LIVE_ACCEPTANCE_REQUIRE_PG=1` غياب PostgreSQL أو عدم
مطابقته **فشل** لا تخطٍّ، فلا تمر بوابة ما بعد الدمج صامتة
دون اللهجة التي يعمل عليها الإنتاج.

## عقود يجب أن يحترمها التوصيل

- مرجع صريح مكتوب النوع لكل مكون (بناء/تعليق/سمة مسماة)؛ لا
  إرسال ديناميكي يخفي المسار الحي عن التدقيق.
- جيل الملكية من `WorkerLeaseStore.acquire` يمرَّر إلى
  `BootProgressResumer.resume_scope(generation=...)` لنفس
  مفتاح النطاق الذي اقتُني له، في **كل** استدعاء إنتاجي قابل
  للوصول؛ ترك `generation=None` أو حذفها يجعل المستأنف يقتني
  جيل نقطة التفتيش مباشرة متجاوزاً الملكية، وهو ما تفعله
  السلسلة السلوكية عمداً بالصورة الصحيحة. الصور المقبولة
  قابلة للتتبع ثابتاً: `grant.generation` أو متغير جيل/اسم
  مستعار منه، اقتناء مضمّن، قاموس منح/أجيال بمفتاح النطاق،
  منح محفوظ في `self` من `__init__` غير المشروط، معامل
  مساعد يثبت كل متصل قابل للوصول أنه يمرر جيلاً مكتسباً
  (ولا يهرب المساعد كـcallback)، أو مساعد يعيد المنح/الجيل.
  `resume_all` يقبل فقط إذا مرر تعريفه `generations` لكل
  نطاق إلى `resume_scope` ومرر المتصل أجيالاً مكتسبة لكل
  نطاق. ما لا يتتبع ثابتاً (جيل عام global، callable محفوظ/
  مرسل، إرسال ديناميكي، `**kwargs` غير مثبت) يفشل مغلقاً
  باسم موضع الاستدعاء، فيبقى التوصيل صريحاً قابلاً للتدقيق.
  إعادة تعيين المستقبِل بفئة أخرى، وابتلاع فشل إعادة
  الاقتناء مع إحياء منح سابق، وrollback أو close قبل commit
  على جلسة الاقتناء، كلها تبطل الإثبات.
- الاسترداد الانتقائي قبل التقييم: `plan → capture → verify →
  evaluate`، والمحتجَز/غير القابل للإثبات مسمى ولا يُخترع له
  تصرف؛ لا إحياء للحاق الكامل المجمد.
- كتابة النتيجة داخل معاملة التسييج نفسها
  (`verify_fencing`/`stage_result_rows`) حتى ترفض كتابة المالك
  القديم كاملة.

## ما يلزم بعد دمج رؤوس التوصيل الثلاثة

1. إعادة تشغيل هذا الملف على رأس الدمج: المتوقع 64 ناجحة
   و3 متخطاة بلا PostgreSQL، و67 ناجحة معه بوضع الاشتراط.
   أي بوابة ما تزال فاشلة تعني أن رأسها لم يوصّل فعلاً،
   وبوابة المستأنف تسمي كل استدعاء لا يمرر جيلاً مكتسباً.
2. تشغيل PostgreSQL بوضع الاشتراط في بيئة عنقود قابل للتصرف
   (وظيفة CI ذات PostgreSQL أو ما يعادلها) وتسجيل النتيجة.
3. القبول الحي بعده لا يستبدل بهذا الملف: نشر، `/ready`
   مستدام، وتوصية حقيقية في قناة الاختبار تثبت السلسلة في
   العملية الحية، وإنهاء تجميد اللحاق عبر الاسترداد الانتقائي
   بقرار عبدالمجيد (BTC 1228 وETH item-26 بترتيبهما الحقيقي)
   قبل أي ادعاء استقرار/توسع.
