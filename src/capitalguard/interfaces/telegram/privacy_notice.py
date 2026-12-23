"""Pre-registration notice. No consent claim, DB session, or Telegram state here."""
from functools import wraps

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from capitalguard.config import settings
from .owner_web_app_menu import configured_web_app_origin
from .role_menu import private_user

NOTICE = (
    'قبل البدء: يحفظ CapitalGuard معرّف حساب Telegram واسمك الأول واسم المستخدم إن وجد '
    'لربط الحساب والتحقق من الوصول. مدة الاحتفاظ مصرّحة لكل فئة بيانات في سياسة الخصوصية '
    'المرتبطة أدناه (الحساب والجلسة، سجل المتابعة والنشر، المحتوى والمرفقات، سجلات التشغيل '
    'والنسخ الاحتياطية)، وفيها أيضاً كيفية طلب حذف بياناتك.'
)
UNAVAILABLE = 'لا تتوفر سياسة الخصوصية الآن. لم نبدأ تسجيل حسابك. حاول لاحقًا.'
PRIVATE_ONLY = 'افتح محادثة خاصة مع البوت لرؤية سياسة الخصوصية وبدء الاستخدام.'


async def send_privacy_notice(update, *, next_step: str = '') -> bool:
    message = update.effective_message
    if message is None:
        return False
    if private_user(update) is None:
        await message.reply_text(PRIVATE_ONLY)
        return False
    origin = configured_web_app_origin(settings.TELEGRAM_WEB_APP_URL)
    if not origin:
        await message.reply_text(UNAVAILABLE)
        return False
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton('سياسة الخصوصية', url=origin + '/privacy')]])
    await message.reply_text(NOTICE + next_step, reply_markup=keyboard)
    return True


async def privacy_cmd(update, context):
    await send_privacy_notice(update)


def before_start_storage(handler):
    @wraps(handler)
    async def wrapper(update, context, *args, **kwargs):
        if settings.TELEGRAM_PRIVACY_NOTICE_ENABLED and not await send_privacy_notice(update):
            return
        return await handler(update, context, *args, **kwargs)
    return wrapper
