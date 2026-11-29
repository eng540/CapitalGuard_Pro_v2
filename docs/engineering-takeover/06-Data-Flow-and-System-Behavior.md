# 06 - Data Flow & System Behavior

> الحالة: مسودة، coverage-incomplete. الكود @ e4d891859112bad33592cf7a8592f903a8d730c0. ما لم يُقرأ مذكور في 15. نية المنتج غير الموثقة = UNKNOWN.

تدفق: Telegram/WebApp/TradingView ← API (FastAPI) ← خدمات (creation/trade/lifecycle) ← DB؛ AlertService في thread يقرأ الأسعار ويحدّث الصفقات؛ التوجيه إلى المحاكاة عبر replay_g6 (إعادة التوجيه الجزئية: F-02). سلوك الانهيار/إعادة التشغيل للحلقة: مشتبه (F-11) ولم يُشغّل. لا تتبع إنتاجي.

## الـ Replay: تدفق التغطية (قراءة + تشغيل جزئي)
`replay_g6` يجلب شموعاً (يومي ثم 1m عند الحاجة)، يحسب التغطية (`domain/coverage.py`) ويخزنها على run، ثم يمرر الشموع إلى `replay_candles` بـ `refresh_ranking=False` و`data_as_of_status=UNVERIFIABLE`؛ "Lifecycle-First Termination": حالة طرفية تبقى طرفية حتى لو لم يغطِّ المزود بقية النافذة (تعليق الكود L843). قرار إعادة الاستخدام (`historical_replay_decision_service.py`) يرفض أي تغطية غير FULL أو `activation_risk` (GAP_CAN_HIDE_ACTIVATION)، أي أن فجوة قد تخفي التفعيل معروفة للتصميم. لكن `replay_candles` وحدها (والمسار القديم) لا تعرف التغطية: F-02b.
