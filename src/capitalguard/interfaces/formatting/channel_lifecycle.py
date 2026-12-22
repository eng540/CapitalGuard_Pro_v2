"""Plain Arabic, public-safe presentation of recorded channel lifecycle effects."""
from decimal import Decimal, InvalidOperation


_BASIS = {
    'PRICE_CHANGE': 'تغيّر سعر الدخول إلى سعر هذا الإغلاق، دون ترجيح بالحصة',
    'WEIGHTED_EXITS': 'أسعار الخروج بحسب حصة كل جزء مغلق',
    'LEGACY_LAST_EXIT': 'سعر الدخول وآخر سعر خروج مسجّل',
    'LAST_EXIT_ONLY': 'آخر سعر خروج فقط؛ المخارج غير مكتملة فلا نتيجة موزونة بعد',
}


def _number(value):
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() and abs(number) < Decimal('1e22') else None


def _plain(value):
    return format(value.normalize(), 'f') if value else '0'


def channel_lifecycle_notice(title, *, price=None, closed_share=None, remaining=None, result=None,
                             basis=None, kind=None, funded=False, no_position=False, historical=False):
    """Only controlled labels and numeric facts. No identifiers, timestamps, or private/execution claims."""
    lines = [f'<b>{title}</b>']
    level = _number(price)
    if level is not None and level > 0:
        lines.append(f'السعر المسجّل: <code>{_plain(level)}</code>')
    unit = 'من حجم الدخول الموثّق' if funded else 'من الحجم الأصلي'
    portion = _number(closed_share)
    if portion is not None and 0 < portion <= 100:
        lines.append(f'الحصة المغلقة في هذا الحدث: <code>{_plain(portion)}%</code> {unit}')
    if kind in {'partial', 'total'}:
        label = 'النتيجة الجزئية' if kind == 'partial' else 'النتيجة الكلية'
        value = _number(result)
        if value is not None and isinstance(basis, str) and basis in _BASIS:
            lines.append(f'{label} (عائد سعري): <code>{value:+.2f}%</code> · الأساس: {_BASIS[basis]}')
        else:
            lines.append(f'{label} وأساسها: لا يتوفّر قياس مثبت في السجل.')
    if no_position:
        outstanding = 'لا مركز مفتوح'
    else:
        share = _number(remaining)
        outstanding = f'<code>{_plain(share)}%</code> {unit}' if share is not None and 0 <= share <= 100 else 'غير متاح في السجل'
    lines.append(f'الحجم المتبقي: {outstanding}')
    if historical:
        lines.append('سُجّل بعد مراجعة أسعار سابقة.')
    lines.append('هذا تحديث للتوصية؛ لا يثبت تنفيذ صفقة.')
    return '\n'.join(lines)
