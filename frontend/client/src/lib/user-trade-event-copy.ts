export type UserTradeEventCopy = { label: string; source: "يدوي" | "آلي" | "نظام"; detail: string };

const eventCopy: Record<string, UserTradeEventCopy> = {
  MANUAL_CLOSE: { label: "إغلاق كامل", source: "يدوي", detail: "أغلق المتداول السجل بسعر موثوق من Core." },
  MANUAL_PARTIAL_CLOSE: { label: "إغلاق جزئي", source: "يدوي", detail: "أغلق المتداول جزءاً من الحجم المفعّل." },
  MANUAL_STOP_MOVED_TO_BREAKEVEN: { label: "نقل الوقف إلى التعادل", source: "يدوي", detail: "نقل Core وقف الخسارة إلى سعر الدخول المحفوظ." },
  MANUAL_PENDING_ENTRY_UPDATED: { label: "تعديل سعر الدخول", source: "يدوي", detail: "عُدّل دخول سجل غير مفعّل بعد تحقق قواعد المخاطرة." },
  PENDING_CANCELLED: { label: "إلغاء سجل معلّق", source: "يدوي", detail: "أُلغي التتبع أو الأمر المعلّق بلا سعر خروج أو PnL." },
  ACTIVATED: { label: "تفعيل الصفقة", source: "آلي", detail: "تحولت الحالة إلى مفعّلة وفق حدث Core." },
  SL: { label: "تحقق وقف الخسارة", source: "آلي", detail: "سجّل Core تحقق وقف الخسارة وفق دورة الحياة." },
};

export function userTradeEventCopy(eventType: string): UserTradeEventCopy {
  const normalized = eventType.trim().toUpperCase();
  if (eventCopy[normalized]) return eventCopy[normalized];
  if (/^TP\d+$/.test(normalized)) return { label: `تحقق ${normalized}`, source: "آلي", detail: "سجّل Core تحقق هدف ضمن دورة الحياة." };
  return { label: normalized.replaceAll("_", " "), source: "نظام", detail: "حدث مسجل من Core." };
}

const localizedEventAliases: Record<string, string> = {
  TRADE_ACTIVATED: "تفعيل الصفقة",
  SL_HIT: "تحقق وقف الخسارة",
  FINAL_CLOSE: "الإغلاق النهائي",
  PARTIAL: "إغلاق جزئي",
  INVALIDATED: "إلغاء قبل الدخول",
  WATCH_CONVERTED: "نُقلت إلى صفقات المتداول",
  SOURCE_CANCELLED: "أُلغي التتبع تبعاً للمصدر",
  SOURCE_CLOSED: "توقّف التتبع تبعاً للمصدر",
  SOURCE_PARTIAL: "إغلاق جزئي تبعاً للمصدر",
  SOURCE_SL_UPDATED: "تعديل الوقف تبعاً للمصدر",
  SOURCE_TARGETS_UPDATED: "تعديل الأهداف تبعاً للمصدر",
  TRACKING_STARTED: "بدء متابعة التوصية",
  LOGGED_DIRECT_INPUT: "تسجيل صفقة مباشرة",
  CREATED: "أُنشئت",
  CREATED_ACTIVE: "أُنشئت مفعّلة",
  EXPIRED: "انتهت الصلاحية دون دخول",
  DATA_UPDATED: "تحديث البيانات",
  SL_UPDATED: "تحديث وقف الخسارة",
  TP_UPDATED: "تحديث الأهداف",
  PROTECTION_UPDATED: "تحديث الحماية",
  ENTRY_LEG_FILLED: "تنفيذ جزء من الدخول",
  PROFIT_STOP_HIT: "بلوغ وقف الربح",
  TIME_BASED_CLOSE: "إغلاق بانتهاء المدة",
  ADMINISTRATIVE_CLOSE: "إغلاق إداري",
  RETRO_SETTLED: "تسوية تاريخية",
  PLAN_EVIDENCE_HELD: "تعليق أدلة الخطة",
  TRACKED_REMINDER_SENT: "إرسال تذكير المتابعة",
  WATCH_EXPIRY_WARNING_SENT: "تحذير انتهاء المتابعة",
};

export function localizedUserTradeEventLabel(eventType: string): string {
  const normalized = eventType.trim().toUpperCase();
  const target = /^(?:WATCH_)?TP([1-9]\d*)(?:_HIT)?$/.exec(normalized);
  if (target) return `تحقق الهدف ${target[1]}`;
  if (Object.hasOwn(localizedEventAliases, normalized)) return localizedEventAliases[normalized];
  const copy = userTradeEventCopy(normalized);
  return copy.source === "نظام" ? "حدث مسجّل في سجل الصفقة" : copy.label;
}
