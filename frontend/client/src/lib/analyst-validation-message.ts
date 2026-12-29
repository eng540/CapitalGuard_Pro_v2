export type AnalystValidationMessage = {
  field: "entry" | "stop_loss" | "targets" | "channels" | "service" | "form";
  title: string;
  message: string;
};

const confirmationRejectionCodes = new Set([
  "MARKET_REVIEW_CHANGED", "MARKET_PREVIEW_ALREADY_USED", "PREVIEW_REQUIRED",
  "VALIDATION_ERROR", "COMMAND_REJECTED", "INVALID_TARGETS", "UNSUPPORTED_VENUE_SYMBOL", "VENUE_SYMBOL_CATALOG_UNAVAILABLE",
  "LIMIT_ENTRY_WRONG_SIDE", "STOP_ENTRY_ALREADY_REACHED",
]);

export function analystConfirmRejectionReason(data: unknown): string | undefined {
  if (!data || typeof data !== "object" || !("code" in data) || data.code !== "BAD_REQUEST" || !("analystConfirmReason" in data)) return;
  const reason = data.analystConfirmReason;
  if (typeof reason === "string" && confirmationRejectionCodes.has(reason)) return reason;
}

export function analystValidationMessage(rawError: string): AnalystValidationMessage {
  const raw = rawError.toLowerCase();
  if (raw === "unsupported_venue_symbol") {
    return { field: "form", title: "الرمز غير مدعوم في المنصة والسوق المحددين", message: "التأكيد معطّل. اختر زوجاً مدعوماً مثل BTCUSDT واطلب معاينة جديدة؛ لم تُحفظ توصية." };
  }
  if (raw === "venue_symbol_catalog_unavailable") {
    return { field: "service", title: "تعذّر التحقق من قائمة رموز السوق", message: "التأكيد معطّل حتى يتحقق Core من الرمز. أعد المعاينة لاحقاً؛ لم تُحفظ توصية." };
  }
  if (raw === "market_preview_outside_band") {
    return { field: "entry", title: "نطاق دخول السوق", message: "سعر المنصة خارج نطاق الدخول المعتمد. لم تُحفظ توصية؛ راجع النطاق ثم أعد المعاينة." };
  }
  if (raw === "market_preview_quote_stale") {
    return { field: "entry", title: "سعر المنصة غير حديث", message: "لم يتوفر سعر سوق حديث ومؤرّخ. لم تُحفظ توصية؛ انتظر سعراً حديثاً وأعد المعاينة." };
  }
  if (raw === "market_preview_invalid_band") {
    return { field: "entry", title: "نطاق دخول السوق", message: "عدّل الانزلاق أو الوقف والأهداف حتى يبقى نطاق السعر داخل الوقف وأقرب هدف، ثم أعد المعاينة." };
  }
  if (raw === "market_preview_already_used") {
    return { field: "entry", title: "المعاينة استُخدمت سابقاً", message: "لم تُنشأ توصية جديدة. تحقّق من نتيجة المحاولة السابقة أولاً." };
  }
  if (raw === "preview_required") {
    return { field: "entry", title: "معاينة جديدة مطلوبة", message: "اطلب معاينة موقعة جديدة قبل التأكيد." };
  }
  if (raw === "limit_entry_wrong_side") {
    return { field: "entry", title: "دخول LIMIT في الجهة الخاطئة من السعر الحالي", message: "اضبط دخول LIMIT في جهة الانتظار من السعر الحي: شراء LONG عند السعر أو دونه، وبيع SHORT عند السعر أو فوقه. أو استخدم STOP_MARKET للاختراق أو MARKET للدخول الفوري. لم تُحفظ توصية." };
  }
  if (raw === "stop_entry_already_reached") {
    return { field: "entry", title: "دخول STOP_MARKET بلغته الأسعار", message: "اضبط دخول STOP_MARKET أمام السعر الحي: أعلى منه للشراء وأدنى منه للبيع. لم تُحفظ توصية." };
  }
  if (raw === "command_rejected" || raw === "validation_error") {
    return { field: "form", title: "رفض Core الشروط", message: "لم يُقبل الطلب. راجع الشروط ثم أعد المعاينة." };
  }
  if (raw.includes("market_review_changed")) {
    return { field: "entry", title: "تغيّر سعر المنصة", message: "لم تُحفظ التوصية. أعد المعاينة وراجع الأهداف وسعر الدخول قبل التأكيد." };
  }
  if (raw.includes("entry price") || raw.includes('"entry"') || raw.includes("entry")) {
    return { field: "entry", title: "سعر الدخول", message: "أدخل سعراً موجباً لأمر Limit أو Stop Market. أمر Market يأخذ السعر الحي من Core تلقائياً." };
  }
  if (raw.includes("stoploss") || raw.includes("stop_loss") || raw.includes('"stop"')) {
    return { field: "stop_loss", title: "وقف الخسارة", message: "أدخل وقف خسارة موجباً ومتوافقاً مع اتجاه الصفقة." };
  }
  if (raw.includes("targets") || raw.includes("target")) {
    return { field: "targets", title: "الأهداف", message: "أدخل أهدافاً صالحة واجعل مجموع نسب الإغلاق 100%." };
  }
  if (raw.includes("channel") || raw.includes("publication")) {
    return { field: "channels", title: "القنوات", message: "اختر قنوات نشطة تملك صلاحية النشر إليها، أو احفظ التوصية بلا قنوات." };
  }
  if (raw.includes("analyst_creation_timeout") || raw.includes("timed out") || raw.includes("timeout") || raw.includes("unavailable") || raw.includes("aborted")) {
    return { field: "service", title: "انتهت مهلة الرد", message: "لم يصل رد مؤكد خلال المهلة. لم تُعتمد المعاينة؛ تحقق من الاتصال ثم أعد المحاولة، وفي التأكيد أعد بنفس التأكيد حتى لا تتكرر التوصية." };
  }
  return { field: "form", title: "التحقق", message: "تعذرت المعاينة. راجع الحقول المطلوبة ثم حاول مجدداً؛ لم تُنشأ توصية." };
}
