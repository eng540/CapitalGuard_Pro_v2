// Generated from arabic_user_copy.py; do not edit by hand.
export const replayCoverageCopy = {
  "heading": "نتيجة المحاكاة التاريخية ليست نهائية",
  "consequence": "لن يُعتمد إغلاق أو ربح كامل للصفقة ما دامت بيانات الأسعار لا تغطي الفترة المطلوبة بالكامل.",
  "statusLabel": "حالة بيانات الأسعار",
  "ratioLabel": "نسبة شموع الأسعار المتوفرة من المطلوب",
  "unknownRatio": "غير متاحة",
  "fromLabel": "بداية البيانات المتاحة",
  "throughLabel": "نهاية البيانات المتاحة",
  "unknownStatus": "حالة التغطية غير متاحة",
  "retryLabel": "إعادة جلب البيانات والمحاكاة",
  "retryExplain": "يطلب هذا الزر بيانات الأسعار مرة أخرى ويعيد المحاكاة. لا يفتح صفقة.",
  "noRetryExplain": "لا تستخدم هذه النتيجة للحكم النهائي على الصفقة.",
  "status": {
    "FULL": "تغطية كاملة للفترة المطلوبة",
    "PARTIAL_WINDOW": "تغطية جزئية (جزء من الفترة غير متاح)",
    "GAPPED": "توجد فترات بلا بيانات أسعار",
    "UNAVAILABLE": "لا تتوفر بيانات أسعار تغطي الفترة المطلوبة"
  }
} as const;
export const replayEventCopy = {
  "heading": "سجل أحداث المحاكاة",
  "explanation": "يعرض ما سجلته المحاكاة على أسعار سابقة. لا يعني تنفيذ تداول حقيقي.",
  "timeLabel": "وقت الحدث (UTC)",
  "unknownTime": "وقت الحدث غير متاح",
  "priceLabel": "السعر عند الحدث",
  "returnLabel": "النتيجة المسجلة عند الحدث",
  "proofLabel": "التحقق من الحدث",
  "unknownProof": "حالة التحقق غير متاحة",
  "unknownEvent": "نوع الحدث غير متاح",
  "targetNumber": "تحقّق الهدف رقم {number}",
  "targets": {
    "1": "تحقّق الهدف الأول",
    "2": "تحقّق الهدف الثاني",
    "3": "تحقّق الهدف الثالث"
  },
  "names": {
    "ACTIVATED": "تفعيل الدخول",
    "SL": "بلوغ وقف الخسارة",
    "TARGET_HIT": "تحقّق هدف",
    "CLOSED_STOP": "إغلاق عند وقف الخسارة",
    "CLOSED_TARGETS": "إغلاق بتحقيق الأهداف",
    "CLOSE": "إغلاق في المحاكاة",
    "AMBIGUOUS": "تعذّر تحديد ما حدث أولاً"
  },
  "aliases": {
    "ENTRY": "ACTIVATED",
    "ENTRY_HIT": "ACTIVATED",
    "STOP_LOSS": "SL",
    "SL_HIT": "SL",
    "FINAL_CLOSE": "CLOSE"
  },
  "proof": {
    "VERIFIED": "تحققت منه المحاكاة",
    "UNVERIFIED": "لم يُتحقّق منه",
    "INFERRED": "استنتاج من البيانات المتاحة، غير مؤكّد",
    "AMBIGUOUS": "ترتيب الأحداث غير محسوم"
  }
} as const;
export const publicLedgerCopy = {
  "stateLabel": "حالة التوصية",
  "closeLabel": "طريقة الإغلاق المسجلة",
  "unknownState": "حالة التوصية غير متاحة",
  "unknownBasis": "طريقة احتساب النتيجة غير متاحة",
  "unknownReason": "سبب عدم القياس غير متاح",
  "state": {
    "PENDING": "بانتظار الدخول",
    "ACTIVE": "نشطة",
    "CLOSED": "مغلقة",
    "CANCELLED": "ملغاة"
  },
  "close": {
    "CLOSED_STOP": "إغلاق عند وقف الخسارة",
    "CLOSED_TARGETS": "إغلاق بعد تحقق جميع الأهداف",
    "CLOSED_MANUAL": "إغلاق يدوي أو إغلاق آخر مسجّل"
  },
  "basis": {
    "WEIGHTED_EXITS": "أسعار الخروج بحسب نسبة كل جزء أُغلق",
    "LEGACY_LAST_EXIT": "سعر الدخول وآخر سعر خروج في السجل القديم",
    "MEASURED": "أحداث السوق المسجّلة",
    "DECLARED": "نتيجة مذكورة في المصدر",
    "EXITS_INCOMPLETE": "بيانات الخروج غير مكتملة"
  },
  "reason": {
    "PENDING": "التوصية بانتظار الدخول",
    "ACTIVE": "ما زالت التوصية نشطة ولم تُغلق",
    "CANCELLED": "أُلغيت التوصية",
    "EXPIRED_BEFORE_ENTRY": "لم يُسجّل دخول قبل انتهاء صلاحية التوصية",
    "ADMINISTRATIVELY_CLOSED": "أُغلق السجل إدارياً من دون نتيجة سوق",
    "MEASUREMENT_FAILED": "تعذّر قياس النتيجة",
    "OTHER_UNCLASSIFIED": "لم يُحدّد تصنيف هذا السجل",
    "EXITS_INCOMPLETE": "بيانات الخروج غير مكتملة",
    "NO_RESULT": "لا توجد نتيجة قابلة للقياس",
    "INVALID_DERIVATION_INPUT": "سعر أو اتجاه غير صالح لاحتساب النتيجة",
    "UNPARSABLE_VALUE": "تعذّر قراءة قيمة النتيجة المحفوظة",
    "INVALID_VALUE": "قيمة النتيجة المحفوظة غير صالحة"
  }
} as const;
export const analystDashboardCopy = {
  "heading": "أداء سجل توصياتك",
  "scope": "يعرض هذا القسم أداء توصياتك المشمولة في اللوحة، سواء نُشرت أم لا.",
  "firstTargetAverage": "متوسط الوقت من التفعيل إلى أول هدف مسجّل",
  "firstTargetMinutes": "{minutes} دقيقة",
  "firstTargetSample": "عدد التوصيات المغلقة التي شملها القياس: {n}. لكل منها وقت تفعيل وهدف مسجّلان.",
  "noFirstTargetSample": "لا عيّنة مقاسة لهذا المؤشر.",
  "priceNotCapital": "هذه قراءة لتغيّر السعر، لا لعائد رأس المال."
} as const;
export const recordedPriceLevelsCopy = {
  "heading": "مستويات السعر المسجّلة",
  "entry": "سعر الدخول المسجّل",
  "stop": "سعر وقف الخسارة المسجّل",
  "target": "الهدف",
  "targetNumber": "الهدف {n}",
  "unavailable": "غير متاح",
  "noLevels": "لا توجد مستويات سعر مختلفة تكفي للرسم.",
  "noTargets": "لا توجد أهداف مسجّلة.",
  "disclaimer": "يعرض مستويات السجل فقط؛ لا يعرض حركة السوق ولا يثبت تنفيذ أمر."
} as const;
