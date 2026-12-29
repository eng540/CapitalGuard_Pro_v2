"""Presentation only: serialize the supplied Core snapshot with no financial arithmetic."""
import csv
import io
import json
import re


_FIELDS = (
    'ref', 'asset', 'side', 'market', 'status', 'status_bucket', 'recorded_entry',
    'recorded_exit', 'remaining_pct', 'price_return_pct', 'result_basis', 'result_reason',
    'created_at', 'closed_at', 'result_outcome',
)
_NUMERIC = {'recorded_entry', 'recorded_exit', 'remaining_pct', 'price_return_pct'}
_NUMBER = re.compile(r'-?[0-9]+(?:\.[0-9]+)?\Z')
_HEADER = ('المرجع', 'الأصل', 'الاتجاه', 'السوق', 'الحالة', 'فئة الحالة', 'الدخول المسجل',
           'الخروج المسجل', 'المتبقي %', 'العائد السعري %', 'أساس النتيجة', 'سبب غياب النتيجة',
           'وقت الإنشاء UTC', 'وقت الإغلاق UTC', 'نتيجة العدّ من القيمة الخام قبل التقريب')


def _cell(key: str, value) -> str:
    if value is None:
        return ''
    value = str(value)
    if key in _NUMERIC and _NUMBER.fullmatch(value):
        return value
    stripped = value.lstrip()
    if value[:1] in ('\t', '\r', '\n') or stripped.startswith(('=', '+', '-', '@', '＝', '＋', '－', '＠')):
        return "'" + value
    return value


def ledger_csv(snapshot: dict) -> bytes:
    buff = io.StringIO(newline='')
    writer = csv.writer(buff)
    writer.writerow(('القسم', 'البند', 'القيمة', *_HEADER))
    blank = ('',) * len(_FIELDS)
    metadata = {key: snapshot[key] for key in ('schema', 'as_of_utc', 'scope', 'row_count')}
    metadata.update(snapshot['outcome'])
    labels = {'schema': 'نسخة بنية الملف', 'as_of_utc': 'وقت اللقطة UTC', 'scope': 'نطاق السجل',
              'row_count': 'إجمالي صفوف النطاق', 'method': 'المنهج', 'unit': 'الوحدة',
              'denominator': 'المقام', 'wins': 'الرابحة', 'losses': 'الخاسرة', 'breakeven': 'المتعادلة',
              'win_rate_pct': 'نسبة الفوز %', 'basis_mix': 'مزيج الأسس',
              'basis_denominators': 'مقام كل أساس على حدة', 'not_measurable': 'غير المقاسة',
              'lifecycle_counts': 'أعداد الحالات'}
    for key, value in metadata.items():
        encoded = '' if value is None else json.dumps(value, ensure_ascii=False, sort_keys=True)
        writer.writerow(('الملخص', labels[key], encoded, *blank))
    for item in snapshot['rows']:
        writer.writerow(('السجل', '', '', *(_cell(key, item[key]) for key in _FIELDS)))
    return buff.getvalue().encode('utf-8-sig')
