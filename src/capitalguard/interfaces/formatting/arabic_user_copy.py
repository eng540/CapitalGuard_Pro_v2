"""Source of truth for Arabic user-facing copy migrated to the shared dictionary.

Keys stay internal. Do not use these labels for wire values, routing, diagnostics,
market evidence, or lifecycle decisions. Generate the Web mirror after edits.
"""

from typing import Final

REPLAY_COVERAGE: Final = {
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
        "UNAVAILABLE": "لا تتوفر بيانات أسعار تغطي الفترة المطلوبة",
    },
}


def replay_coverage_label(status: object) -> str:
    return REPLAY_COVERAGE["status"].get(str(status or "").upper(), REPLAY_COVERAGE["unknownStatus"])


REPLAY_EVENTS: Final = {
    "heading": "سجل أحداث المحاكاة",
    "explanation": "يعرض ما سجلته المحاكاة على أسعار سابقة. لا يعني تنفيذ تداول حقيقي.",
    "timeLabel": "وقت الحدث بتوقيت عدن",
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
        "3": "تحقّق الهدف الثالث",
    },
    "names": {
        "ACTIVATED": "تفعيل الدخول",
        "SL": "بلوغ وقف الخسارة",
        "TARGET_HIT": "تحقّق هدف",
        "CLOSED_STOP": "إغلاق عند وقف الخسارة",
        "CLOSED_TARGETS": "إغلاق بتحقيق الأهداف",
        "CLOSE": "إغلاق في المحاكاة",
        "AMBIGUOUS": "تعذّر تحديد ما حدث أولاً",
    },
    "aliases": {
        "ENTRY": "ACTIVATED",
        "ENTRY_HIT": "ACTIVATED",
        "STOP_LOSS": "SL",
        "SL_HIT": "SL",
        "FINAL_CLOSE": "CLOSE",
    },
    "proof": {
        "VERIFIED": "تحققت منه المحاكاة",
        "UNVERIFIED": "لم يُتحقّق منه",
        "INFERRED": "استنتاج من البيانات المتاحة، غير مؤكّد",
        "AMBIGUOUS": "ترتيب الأحداث غير محسوم",
    },
}


def replay_event_label(value: object) -> str:
    """Translate recorded historical event names, without exposing unknown codes."""
    import re

    key = str(value or "").strip().upper()
    match = re.fullmatch(r"TP([1-9][0-9]{0,2})(?:_HIT)?", key)
    if match:
        number = match[1]
        return REPLAY_EVENTS["targets"].get(number, REPLAY_EVENTS["targetNumber"].format(number=number))
    name = REPLAY_EVENTS["aliases"].get(key, key)
    return REPLAY_EVENTS["names"].get(name, REPLAY_EVENTS["unknownEvent"])


def replay_event_proof_label(value: object) -> str:
    return REPLAY_EVENTS["proof"].get(str(value or "").strip().upper(), REPLAY_EVENTS["unknownProof"])


_LEDGER_INCOMPLETE_EXITS = "بيانات الخروج غير مكتملة"
PUBLIC_LEDGER: Final = {
    "stateLabel": "حالة التوصية",
    "closeLabel": "طريقة الإغلاق المسجلة",
    "unknownState": "حالة التوصية غير متاحة",
    "unknownBasis": "طريقة احتساب النتيجة غير متاحة",
    "unknownReason": "سبب عدم القياس غير متاح",
    "state": {
        "PENDING": "بانتظار الدخول",
        "ACTIVE": "نشطة",
        "CLOSED": "مغلقة",
        "CANCELLED": "ملغاة",
    },
    "close": {
        "CLOSED_STOP": "إغلاق عند وقف الخسارة",
        "CLOSED_TARGETS": "إغلاق بعد تحقق جميع الأهداف",
        "CLOSED_MANUAL": "إغلاق يدوي أو إغلاق آخر مسجّل",
    },
    "basis": {
        "WEIGHTED_EXITS": "أسعار الخروج بحسب نسبة كل جزء أُغلق",
        "LEGACY_LAST_EXIT": "سعر الدخول وآخر سعر خروج في السجل القديم",
        "MEASURED": "أحداث السوق المسجّلة",
        "DECLARED": "نتيجة مذكورة في المصدر",
        "EXITS_INCOMPLETE": _LEDGER_INCOMPLETE_EXITS,
    },
    "reason": {
        "PENDING": "التوصية بانتظار الدخول",
        "ACTIVE": "ما زالت التوصية نشطة ولم تُغلق",
        "CANCELLED": "أُلغيت التوصية",
        "EXPIRED_BEFORE_ENTRY": "لم يُسجّل دخول قبل انتهاء صلاحية التوصية",
        "ADMINISTRATIVELY_CLOSED": "أُغلق السجل إدارياً من دون نتيجة سوق",
        "MEASUREMENT_FAILED": "تعذّر قياس النتيجة",
        "OTHER_UNCLASSIFIED": "لم يُحدّد تصنيف هذا السجل",
        "EXITS_INCOMPLETE": _LEDGER_INCOMPLETE_EXITS,
        "NO_RESULT": "لا توجد نتيجة قابلة للقياس",
        "INVALID_DERIVATION_INPUT": "سعر أو اتجاه غير صالح لاحتساب النتيجة",
        "UNPARSABLE_VALUE": "تعذّر قراءة قيمة النتيجة المحفوظة",
        "INVALID_VALUE": "قيمة النتيجة المحفوظة غير صالحة",
    },
}


ANALYST_DASHBOARD: Final = {
    "heading": "أداء سجل توصياتك",
    "scope": "يعرض هذا القسم أداء توصياتك المشمولة في اللوحة، سواء نُشرت أم لا.",
    "firstTargetAverage": "متوسط الوقت من التفعيل إلى أول هدف مسجّل",
    "firstTargetMinutes": "{minutes} دقيقة",
    "firstTargetSample": "عدد التوصيات المغلقة التي شملها القياس: {n}. لكل منها وقت تفعيل وهدف مسجّلان.",
    "noFirstTargetSample": "لا عيّنة مقاسة لهذا المؤشر.",
    "priceNotCapital": "هذه قراءة لتغيّر السعر، لا لعائد رأس المال.",
}


RECORDED_PRICE_LEVELS: Final = {
    "heading": "مستويات السعر المسجّلة",
    "entry": "سعر الدخول المسجّل",
    "stop": "سعر وقف الخسارة المسجّل",
    "target": "الهدف",
    "targetNumber": "الهدف {n}",
    "unavailable": "غير متاح",
    "noLevels": "لا توجد مستويات سعر مختلفة تكفي للرسم.",
    "noTargets": "لا توجد أهداف مسجّلة.",
    "eventsHeading": "الأحداث المسجّلة لهذا السجل",
    "eventsBasis": "حتى ثمانية أحداث من السجل نفسه. الأوقات هي أوقات التسجيل، لا التنفيذ. لا توضع الأحداث على مقياس السعر لأن القراءة لا تربطها بأسعار.",
    "noEvents": "لا أحداث مسجّلة في القراءة الحالية.",
    "disclaimer": "يعرض مستويات السجل فقط؛ لا يعرض حركة السوق ولا يثبت تنفيذ أمر.",
}


CHANNEL_AUDIT: Final = {
    "heading": "تدقيق قناة عبر رابط تيليجرام",
    "intro": "ابدأ بالتحقق من صيغة الرابط. الرابط وحده لا يمنح صلاحية قراءة القناة ولا يدقّق رسائلها. يمكنك تقديم الرسائل التي تريد فحصها.",
    "inputLabel": "رابط قناة تيليجرام",
    "checkLabel": "تحقّق من صيغة الرابط",
    "invalidLink": "لم نتعرّف على رابط قناة تيليجرام. تحقّق من الرابط أو قدّم الرسائل التي تريد فحصها.",
    "privateLink": "هذا رابط دعوة أو رابط خاص. لا يثبت وجود صلاحية قراءة القناة. قدّم الرسائل التي تريد فحصها.",
    "messageLink": "هذا رابط لرسالة واحدة، وليس لسجل القناة. قدّم الرسائل التي تريد فحصها.",
    "deliveryAuditLabel": "مرجع التوصية للتحقق من التسليم (اختياري)",
    "deliveryAuditAction": "طابق مع سجل التسليم",
    "deliveryAuditPending": "جارٍ قراءة سجل التسليم…",
    "deliveryAuditLimit": "الحكم من سجلاتنا فقط. لم نفتح الرابط، ولا يثبت غياب تعديل مرصود أن النص لم يتغيّر.",
    "deliveryAuditPublic": "الرابط لا يبيّن معرّفَي القناة والرسالة معاً. نحتاج رابط رسالة بمعرّفات رقمية للمطابقة مع السجل.",
    "deliveryAuditReferenceNeeded": "أدخل مرجع التوصية العام الذي يبدأ بـ REC- لقراءة سجل تسليمها.",
    "deliveryAuditStates": {
        "verified": "مطابق لسجل التسليم: معرّفا القناة والرسالة يطابقان تسليماً مرسلاً محفوظاً لهذه التوصية.",
        "edited": "رُصد تعديل بعد النشر: يطابق الرابط سجل التسليم، وسُجّل تعديل مادي على الرسالة نفسها.",
        "absent": "ليس ضمن التسليمات المسجلة لهذه التوصية: قرأنا سجل تسليماتها ولم نجده فيه.",
        "unavailable": "غير متاح: لا يتوفر دليل كافٍ للحكم على الرابط.",
    },
    "useAsSource": "استخدم الرابط كمصدر",
    "sourceAdded": "أُضيف الرابط إلى بيانات المصدر. إضافة الرابط لا تمنح صلاحية القراءة ولا تدقّق الرسائل.",
    "linkShapeOnly": {
        "title": "صيغة رابط تيليجرام معروفة",
        "detail": "تعرّفنا على صيغة الرابط فقط. لم نفتح القناة ولم نفحص رسائلها.",
    },
    "suppliedMessages": {
        "title": "تدقيق الرسائل المقدّمة فقط",
        "detail": "شمل التدقيق الرسائل المقدّمة التي تمكّنا من فحصها. لا يمثّل ذلك تدقيق سجل القناة كاملاً.",
    },
    "fullChannelWindow": {
        "title": "تدقيق كامل للفترة المعروضة",
        "detail": "شمل التدقيق سجل رسائل القناة في الفترة المعروضة بعد التحقق من صلاحية القراءة واكتمال التغطية. لا يشمل ما يقع خارجها.",
    },
    "notFullChannel": "لا نعرض تدقيقاً كاملاً إذا لم تثبت صلاحية القراءة أو اكتمال تغطية الفترة.",
    "noAuditedMessages": "لم تُدقّق أي رسالة بعد.",
}


# Personal recommendation state as shown in the trader's two existing views.
TRADER_RECOMMENDATION_STATUS: Final = {
    "unknown": "الحالة غير متاحة",
    "labels": {
        "WATCHLIST": "قيد المتابعة",
        "PENDING_ACTIVATION": "بانتظار التفعيل",
        "ACTIVATED": "صفقة مفعّلة",
        "CLOSED": "صفقة مغلقة",
        "CANCELLED": "أُلغي التتبع",
    },
}


# Display labels for the existing trader position snapshot, not execution data.
TRADER_POSITION_SNAPSHOT: Final = {
    "currentHeading": "المراكز الشخصية · القراءة الحالية",
    "previousHeading": "المراكز الشخصية · آخر قراءة ناجحة",
    "currentPrice": "السعر في القراءة",
    "previousPrice": "السعر (آخر قراءة ناجحة)",
    "currentReturn": "العائد السعري",
    "previousReturn": "العائد السعري (آخر قراءة ناجحة)",
    "measurementNote": "العائد السعري يقيس تغيّر السعر من الدخول بحسب اتجاه المركز، ولا يمثّل ربحاً أو خسارة نقدية. وقت القراءة لا يبيّن وقت رصد كل سعر.",
}


HISTORICAL_INTAKE: Final = {
    "submit": {
        "empty": "أدخل محتوى واحدًا على الأقل.",
        "invalid": "صيغة الإدخال غير صالحة. راجع المحتوى قبل الإرسال.",
        "role": "لا يملك هذا الحساب صلاحية إرسال دفعات تاريخية. افتح حساب المحلل المخوّل.",
        "itemCount": "أرسل دفعة تحتوي على رسالة واحدة إلى خمسة آلاف رسالة.",
        "itemLength": "إحدى الرسائل أطول من خمسين ألف حرف. قسّمها إلى رسائل أقصر وأعد الإرسال.",
        "key": "يلزم مفتاح للعملية. حدّث الصفحة وراجع دفعاتك الأخيرة قبل إعادة إرسال طلب لم تتأكد من نتيجته. لم ينشئ هذا الطلب دفعة.",
        "identity": "تعذّر التحقق من محاولة الإرسال. راجع الدفعات الأخيرة ولا تبدأ محاولة جديدة قبل التحقق.",
        "source": "طريقة إدخال المحتوى غير مدعومة. الصق النص أو اختر ملفًا مدعومًا.",
        "size": "حجم الدفعة أكبر من الحد المسموح. أرسل دفعة أصغر.",
        "rate": "طلبات الاستقبال كثيرة الآن. انتظر قليلًا ثم تحقّق من دفعاتك الأخيرة.",
        "timeout": "لم تصل نتيجة الإرسال في الوقت المحدد. تحقّق من الدفعات الأخيرة قبل إعادة إرسال المحتوى نفسه.",
        "unavailable": "خدمة الاستقبال غير متاحة الآن. تحقّق من الدفعات الأخيرة قبل إعادة إرسال المحتوى نفسه.",
        "unknown": "تعذّر تأكيد نتيجة الإرسال. تحقّق من الدفعات الأخيرة قبل إعادة إرسال المحتوى نفسه.",
    },
    "item": {
        "tooLong": "النص أطول من خمسين ألف حرف، لذلك لم يُقرأ. قسّمه إلى رسائل أقصر.",
        "duplicate": "المحتوى مكرر داخل الدفعة نفسها، فلم يُسجّل مرة أخرى.",
        "unknown": "لم يُسجّل هذا العنصر. راجع محتواه ومصدره.",
    },
}
