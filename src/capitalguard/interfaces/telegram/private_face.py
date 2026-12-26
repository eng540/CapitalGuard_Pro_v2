"""One Arabic private-bot face (outputs package D).

Every refusal in the private bot is built here from one template:
what did not happen + why + the next step (with an action button when one
exists) + where to ask when that helps.  Surfaces must not invent their own
refusal wording, English headings, dead links, or internal identifiers.
Financial terms on a card stay English (2k face); the actions around it are
Arabic.  Times shown here name their zone (Asia/Aden) explicitly.
"""
from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

ADEN = timezone(timedelta(hours=3))  # Asia/Aden is UTC+3 year-round.


def _h(value) -> str:
    return html.escape(str(value), quote=False)


def aden_time(value) -> str:
    """A named-zone Aden timestamp; never a bare ISO/UTC string on the face."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return "وقت غير مثبت"
    if not isinstance(value, datetime):
        return "وقت غير مثبت"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ADEN).strftime("%Y-%m-%d %H:%M") + " بتوقيت عدن"


def duration_ar(seconds) -> str:
    """Arabic duration: «10 دقائق», «ساعة و5 دقائق», «8 أيام و21 ساعة»."""
    try:
        total = max(0, int(round(float(seconds))))
    except (TypeError, ValueError):
        return "مدة غير مثبتة"
    if total < 60:
        return "أقل من دقيقة" if total else "الآن"
    minutes, _ = divmod(total, 60)
    if minutes < 60:
        return "دقيقة واحدة" if minutes == 1 else "دقيقتان" if minutes == 2 else f"{minutes} دقائق"
    hours, mins = divmod(minutes, 60)
    if hours < 24:
        head = "ساعة واحدة" if hours == 1 else "ساعتان" if hours == 2 else f"{hours} ساعات"
        return head + (f" و{duration_ar(mins * 60)}" if mins else "")
    days, hrs = divmod(hours, 24)
    head = "يوم واحد" if days == 1 else "يومان" if days == 2 else f"{days} أيام"
    return head + (f" و{duration_ar(hrs * 3600)}" if hrs else "")


def refusal(what: str, why: str, step: str, *, contact: str | None = None) -> str:
    """The single refusal template: ما لم يحدث + سبب + خطوة (+ جهة)."""
    lines = [f"⚠️ <b>{_h(what)}</b>", f"السبب: {_h(why)}", f"الخطوة التالية: {_h(step)}"]
    if contact:
        lines.append(f"جهة المتابعة: {_h(contact)}")
    return "\n".join(lines)


# --- subscription: one wording, one path, a real link or no button at all ---

def subscription_refusal(channel_title: str | None, invite_link: str | None,
                         *, owner_reason: str | None = None):
    """(text, keyboard) for a non-subscriber. Never a dead placeholder link."""
    invite_link = real_invite_link(invite_link)
    name = f"«{channel_title}»" if channel_title else "قناة التحديثات"
    why = f"استخدام البوت يتطلب الاشتراك في {name} أولاً."
    if owner_reason:
        why += f" قيد المالك المعلن: {owner_reason}"
    text = refusal("لم يبدأ الاستخدام بعد", why,
                   f"اشترك في {name} ثم اضغط «تحقّق من الاشتراك» هنا.")
    if invite_link:
        text += f"\nرابط القناة: {invite_link}"
    rows = []
    if invite_link:
        rows.append([InlineKeyboardButton(f"📢 الاشتراك في {name}", url=invite_link)])
    rows.append([InlineKeyboardButton("🔄 تحقّق من الاشتراك", callback_data="verify_sub")])
    return text, InlineKeyboardMarkup(rows)


def subscription_verified(channel_title: str | None) -> str:
    name = f"«{channel_title}»" if channel_title else "قناة التحديثات"
    return f"✅ تم التحقق من اشتراكك في {name}. أهلاً بك في CapitalGuard."


def subscription_failed(channel_title: str | None):
    name = f"«{channel_title}»" if channel_title else "قناة التحديثات"
    text = refusal("لم يثبت الاشتراك بعد",
                   f"حسابك لا يظهر مشتركاً في {name} حتى الآن.",
                   f"اشترك في {name} ثم اضغط «تحقّق من الاشتراك» مرة أخرى.")
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 تحقّق من الاشتراك", callback_data="verify_sub")]])
    return text, kb


def inactive_account_refusal(reason: str | None = None) -> str:
    return refusal(
        "لم يُفعَّل حسابك بعد",
        reason or "حسابك مسجّل لكنه غير مفعّل، فلا تُنفَّذ الأوامر الشخصية قبل التفعيل.",
        "أرسل /start لإكمال التفعيل، وإن بقي الحساب غير مفعّل تواصل مع إدارة CapitalGuard من قناة التحديثات.",
        contact="إدارة CapitalGuard",
    )


def analyst_only_refusal() -> tuple[str, InlineKeyboardMarkup]:
    text = refusal(
        "لم يُنفَّذ هذا الأمر",
        "هذا الأمر للمحللين، وحسابك متداول. المتاح لك الآن: محفظتك وصفقاتك ومتابعة التوصيات.",
        "افتح محفظتك، أو اطلب الترقية إلى محلل إن كنت تنشر توصيات في قناتك.",
    )
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("📂 محفظتي", callback_data="mgmt:hub"),
        InlineKeyboardButton("🎓 طلب الترقية إلى محلل", callback_data="upgrade:request"),
    ]])
    return text, kb


def trader_paste_explanation() -> tuple[str, InlineKeyboardMarkup]:
    text = refusal(
        "لم تُنشأ توصية من هذا النص",
        "لصق نص توصية لإنشائها ونشرها مسار المحلل، وحسابك متداول. "
        "مسارك المتاح: متابعة توصيات المحللين وتسجيل صفقاتك، وقراءة أي نص خارجي دون حفظ بأمر /audit_text، "
        "والتدقيق التاريخي يكون بإعادة توجيه منشور القناة الأصلية.",
        "افتح محفظتك، أو اطلب الترقية إلى محلل إن كنت تنشر توصيات في قناتك.",
    )
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("📂 محفظتي", callback_data="mgmt:hub"),
        InlineKeyboardButton("🎓 طلب الترقية إلى محلل", callback_data="upgrade:request"),
    ]])
    return text, kb


def admin_only_refusal() -> str:
    return refusal(
        "لم يُنفَّذ أمر الإدارة",
        "هذا الأمر لمالك النظام وحده، وحسابك ليس حساب المالك.",
        "استخدم /commands لعرض الأوامر المتاحة لحسابك، أو /help للمساعدة.",
    )


def unknown_command_text() -> str:
    return refusal(
        "لم يُنفَّذ هذا الأمر",
        "الأمر غير معروف في CapitalGuard.",
        "استخدم /commands لعرض الأوامر المتاحة لحسابك، أو /help للمساعدة.",
    )


def orphan_button_text() -> str:
    return refusal(
        "لم يُنفَّذ هذا الزر",
        "انتهت الجلسة التي ينتمي إليها هذا الزر أو استُبدلت بجلسة أحدث.",
        "ابدأ من جديد من /start أو من القائمة الحالية، فلا يضيع ما حُفظ فعلاً.",
    )


def owner_restriction_text(surface_label: str, reason: str) -> str:
    """An owner restriction shown in private with its own text and reason."""
    return refusal(
        f"لم تُفتح {surface_label} الآن",
        f"قيّدها مالك النظام. سبب القيد المعلن: {reason or 'لم يعلن المالك سبباً بعد.'}",
        "جرّب بقية الأسطح المتاحة من /commands، وسيظهر رفع القيد هنا عند حدوثه.",
        contact="مالك النظام",
    )


def plan_limit_text(limit_label: str, resets_at, *, alternative: str | None = None) -> str:
    step = alternative or "انتظر تصفير العدد أو استخدم الأسطح التي لا يغطيها هذا الحد من /commands."
    return refusal(
        "لم تُنفَّذ العملية الآن",
        f"بلغت حد خطتك في {limit_label}. يتصفّر العدد {aden_time(resets_at)}.",
        step,
    )


def read_limit_text(limit_label: str, window_seconds, *, alternative: str) -> str:
    return refusal(
        "لم تُقرأ الرسالة الآن",
        f"بلغت حد القراءة المؤقت: {limit_label}، ويتاح من جديد خلال {duration_ar(window_seconds)}.",
        alternative,
    )


def waiting_text(what: str, expected_seconds=None) -> str:
    """A waiting notice with a named duration and «لا تعِد الإرسال»."""
    bound = f" خلال {duration_ar(expected_seconds)} عادة" if expected_seconds else ""
    return (f"⏳ جارٍ {what}{bound}. لا تعِد الإرسال؛ "
            "ستصلك هنا رسالة الإغلاق بالنتيجة عند الاكتمال.")


def error_certain_text(saved: bool, published: bool, *, step: str) -> str:
    """An injected/unexpected error that states plainly what did/did not land."""
    state = ("حُفظت التوصية ونُشرت فعلاً" if saved and published else
             "حُفظت التوصية ولم تُنشر بعد" if saved else
             "لم يُحفظ شيء ولم يُنشر شيء")
    return refusal("حدث خطأ غير متوقع", f"{state}، فلا حاجة لتكرار الإرسال.", step)


def error_uncertain_text(*, step: str) -> str:
    return refusal(
        "حدث خطأ غير متوقع",
        "لا نستطيع الجزم الآن إن كان الحفظ أو النشر قد تم، لذلك مُنع التكرار حتى لا تتضاعف التوصية. "
        "مسودتك باقية كما هي.",
        step,
    )


def backup_line(at=None, *, ok: bool = True) -> str:
    when = f" {aden_time(at)}" if at else ""
    return (f"✅ أُنشئت النسخة الاحتياطية وأُرسلت إليك{when}." if ok else
            "⚠️ لم تُنشأ النسخة الاحتياطية. لم يتغيّر شيء في البيانات؛ أعد المحاولة أو راجع سجل التشغيل.")


# --- help per role, with a recent-market example named as an example ---

def help_text(role: str) -> str:
    """role: 'trader' | 'analyst' | 'owner' | 'guest'."""
    common = [
        "<b>المساعدة</b>",
        "أعد توجيه توصية من قناتها الأصلية، نصاً أو صورة، لقراءتها وتدقيقها تاريخياً.",
        "لقراءة نص خارجي دون حفظ استخدم /audit_text ثم أرسل النص.",
        "إذا ظهرت رسالة «جارٍ…» لا تعِد الإرسال؛ تصلك رسالة الإغلاق بالنتيجة.",
        "مثال على التنسيق فقط — الأسعار توضيحية وليست سعر السوق الحالي: <code>BTCUSDT LONG Futures entry 97000 stop 95500 tp 99000 101000</code>",
    ]
    if role in ("analyst", "owner"):
        common += [
            "",
            "<b>للمحلل</b>",
            "ألصق نص توصيتك هنا لإنشاء توصية جديدة الآن: تظهر معاينة واحدة هي وجه البطاقة كما سيُنشر بقيمه حرفياً (ويُضاف عند التسليم رقمها ورابط قناتها)، "
            "تعدّلها أو تعتمدها وتنشرها، ولا يُحفظ أو يُنشر شيء قبل اعتمادك.",
            "طرق الإنشاء الخمس في /newrec، والموجّه خطوة بخطوة، والإنشاء البصري في صفحة Web، "
            "ومسودات TradingView في /tvdrafts لا تُنشر إلا بعد معاينتك واعتمادك.",
            "مثال على التنسيق فقط — الأسعار توضيحية وليست سعر السوق الحالي (عدّلها لسعرك):",
            "<code>BTCUSDT LONG Futures entry 97000 stop 95500 tp 99000 101000</code>",
            "التصحيح: من لوحة التوصية بعد النشر عدّل الوقف أو الأهداف، ويظهر لك القديم ← الجديد "
            "للتأكيد قبل أي تغيير، والإلغاء لا يغيّر شيئاً.",
            "/channels قنواتك وربطها · /pending توصياتك المعلقة · /analyst_profile ملفك",
        ]
    if role in ("trader", "owner"):
        common += [
            "",
            "<b>للمتداول</b>",
            "/myportfolio محفظتك ومتابعاتك · /mytrades صفقاتك · /log تسجيل صفقة شخصية",
            "/find_analysts اكتشاف المحللين · /compare_analyst مقارنة قنوات محلل",
            "إنشاء التوصيات ونشرها للمحللين؛ لطلب الترقية أرسل /upgrade.",
        ]
    if role == "owner":
        common += ["", "<b>للمالك</b>", "/admin لوحة الإدارة وقيود الأسطح وطلبات الترقية"]
    if role == "guest":
        common += ["", "أرسل /start للبدء والتحقق من الاشتراك والتفعيل."]
    common += ["", "/commands دليل الأوامر المتاحة لحسابك · /help هذه المساعدة"]
    return "\n".join(common)


CREATION_METHODS_TEXT = (
    "🚀 <b>إنشاء توصية جديدة</b>\n\n"
    "<b>الأسرع: ألصق نص التوصية هنا مباشرة</b> — يقرأه النظام وتظهر معاينة واحدة تعدّلها أو تعتمدها وتنشرها.\n\n"
    "الطرق الخمس، وفرق كل واحدة:\n"
    "1) <b>لصق نص</b> — الأسرع إن كانت التوصية مكتوبة عندك.\n"
    "2) <b>الإنشاء البصري في صفحة Web</b> — حقول مرئية، وهو الطريق الوحيد لدخول MARKET بسعر السوق الحي.\n"
    "3) <b>الموجّه خطوة بخطوة</b> — أربع خطوات بأزرار: الأصل، الاتجاه والسوق، نوع الدخول، الأسعار.\n"
    "4) <b>المحرر المنظّم</b> — نموذج عربي بسطور مسماة تلصقه مرة واحدة.\n"
    "5) <b>السطر السريع</b> — سطر واحد بأرقام مرتبة لمن اعتاده.\n\n"
    "في كل الطرق: معاينة واحدة هي وجه البطاقة كما سيُنشر بقيمه حرفياً، ويُضاف عند التسليم رقمها ورابط قناتها، ولا نشر قبل اعتمادك."
)


def channel_link_word_text() -> str:
    return (
        "لربط قناة: أضف البوت مسؤولاً فيها بصلاحيتي نشر الرسائل وحذفها، ثم أرسل /link_channel "
        "وأعد توجيه رسالة من القناة دون إخفاء المصدر. عند نجاح الربط ستصل قناتك رسالة اختبار واحدة "
        "معلنة هنا قبل ظهورها، لتتأكد أن النشر يعمل."
    )


_CHANNEL_TITLE_CACHE: dict = {}


async def updates_channel_title(bot, chat_id) -> str | None:
    """The real updates-channel title, fetched once; None if unprovable."""
    if not chat_id:
        return None
    if chat_id in _CHANNEL_TITLE_CACHE:
        return _CHANNEL_TITLE_CACHE[chat_id]
    title = None
    try:
        chat = await bot.get_chat(chat_id)
        title = getattr(chat, "title", None) or None
    except Exception:
        title = None
    _CHANNEL_TITLE_CACHE[chat_id] = title
    return title


def real_invite_link(link) -> str | None:
    """A configured invite link only; a placeholder is never shown."""
    if not link or not isinstance(link, str):
        return None
    link = link.strip()
    if not link.startswith("https://t.me/") or link.rstrip("/").endswith("YourChannel"):
        return None
    return link


def post_link(channel_username, telegram_channel_id, message_id) -> str | None:
    if not message_id:
        return None
    if channel_username:
        return f"https://t.me/{str(channel_username).lstrip('@')}/{message_id}"
    cid = str(telegram_channel_id or "")
    if cid.startswith("-100") and cid[4:].isascii() and cid[4:].isdigit():
        return f"https://t.me/c/{cid[4:]}/{message_id}"
    return None


def publication_receipt(*, asset, side, channel_title, delivered: bool,
                        link: str | None = None, reason: str | None = None,
                        market_entry=None, market_delta_pct=None,
                        status_label: str | None = None,
                        qualified_ref: str | None = None) -> str:
    """Final per-channel publish receipt: channel named, delivery state,
    post link as text, MARKET recorded entry with signed delta. Never a
    trailing «بانتظار» and never a raw internal reference."""
    title = channel_title.strip() if isinstance(channel_title, str) else ""
    name = f"«{title}»" if title else "القناة المقصودة"
    asset_text = asset.strip() if isinstance(asset, str) else ""
    side_text = side.strip() if isinstance(side, str) else ""
    if side_text.upper() not in ("LONG", "SHORT"):
        side_text = ""
    head = f"{asset_text or 'التوصية'} {side_text}".strip()
    if delivered:
        lines = [f"✅ نُشرت توصية {head} في {name}."]
        if status_label:
            lines.append(f"حالتها عند النشر: {status_label}.")
        if market_entry is not None:
            delta = ""
            if market_delta_pct is not None:
                delta = f" · الفرق عن سعر المعاينة {float(market_delta_pct):+.2f}%"
            lines.append(f"سعر دخول MARKET المسجل: {market_entry}{delta}.")
        lines.append(f"رابط المنشور: {link}" if link else
                     "رابط المنشور يظهر على بطاقة القناة؛ افتح القناة لرؤيته.")
        return "\n".join(lines)
    text = refusal(
        f"لم تُنشر توصية {head} في {name}",
        reason or "تعذّر تسليم البطاقة إلى القناة.",
        "راجع حالة التسليم من سجل التوصية ثم أعد الإرسال من مسار الحالة؛ "
        "لا تعيد إنشاء التوصية حتى لا تتكرر.")
    if qualified_ref:
        text += f"\nالمرجع: {qualified_ref}"
    return text


def activation_receipt(*, asset, channel_title=None, link=None, status_label=None,
                       qualified_ref=None) -> str:
    """What actually happened at this point: the record is committed and
    monitoring is indexed. No Telegram pin is performed or confirmed here,
    so the receipt never claims one; a post link is shown only when a
    delivered post row already exists."""
    lines = [f"✅ حُفظت توصية {_h(str(asset))} وفُعّلت مراقبتها."]
    if status_label:
        lines.append(f"الحالة: {_h(str(status_label))}.")
    if channel_title:
        lines.append(f"قناة النشر: «{_h(str(channel_title))}».")
    if qualified_ref:
        lines.append(f"المرجع: {_h(str(qualified_ref))}.")
    if link:
        lines.append(f"رابط المنشور: {link}")
    return "\n".join(lines)


# Back-compat name; the text no longer claims a Telegram pin.
pin_receipt = activation_receipt
