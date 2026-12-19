from decimal import Decimal

from capitalguard.interfaces.formatting.channel_lifecycle import channel_lifecycle_notice


def test_partial_notice_labels_the_measure_and_remaining_separately():
    text = channel_lifecycle_notice('أُغلق جزء من التوصية', price=Decimal('108.25'), closed_share=25,
                                    remaining=75, result=Decimal('8.25'), basis='PRICE_CHANGE', kind='partial')
    assert 'الحصة المغلقة في هذا الحدث: <code>25%</code>' in text
    assert 'النتيجة الجزئية (عائد سعري): <code>+8.25%</code> · الأساس: تغيّر سعر الدخول' in text
    assert 'دون ترجيح بالحصة' in text and 'الحجم المتبقي: <code>75%</code>' in text
    assert 'النتيجة الكلية' not in text and 'لا يثبت تنفيذ صفقة' in text


def test_missing_or_unrecognized_evidence_is_not_promoted_to_a_result_or_zero():
    text = channel_lifecycle_notice('أُغلقت التوصية عند الوقف', price='nan', result=7,
                                    basis={'unexpected': 'REC-101'}, kind='total', remaining='bad', historical=True)
    assert 'النتيجة الكلية وأساسها: لا يتوفّر قياس مثبت' in text
    assert 'الحجم المتبقي: غير متاح في السجل' in text and 'مراجعة أسعار سابقة' in text
    assert all(x not in text for x in ('REC-101', 'nan', '0%', '+7', 'UTC'))


def test_funded_plan_size_uses_its_own_denominator():
    text = channel_lifecycle_notice(
        'تحقّق الهدف 1 · إغلاق جزئي', price=110, closed_share=40, remaining=60,
        result='4.00', basis='WEIGHTED_EXITS', kind='partial', funded=True)
    assert text.count('من حجم الدخول الموثّق') == 2
    assert '<code>40%</code>' in text and '<code>60%</code>' in text
    assert 'أسعار الخروج بحسب حصة كل جزء مغلق' in text and 'الحجم الأصلي' not in text
