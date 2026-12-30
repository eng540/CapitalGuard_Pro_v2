"""Item 19 remainder (reviewer re-check 2026-12-29 20:27 Aden on c4aed66):
the export file declares each basis denominator (LEGACY_LAST_EXIT 2,
WEIGHTED_EXITS 3), but the file summary still showed the combined 5
unlabelled and the bot caption showed "المقام: 5" alone.

The combined denominator itself is the A1 contract value (basis_mix stated,
never hidden; settled in 0545072) and stays in the machine-readable summary;
clarity is presentation-only: the summary labels it a counting total, and
the caption declares each basis denominator separately. Presentation counts
only here -- no market prices involved.
"""
import csv
import io
import json

from capitalguard.interfaces.telegram.private_ledger_csv import (
    export_denominator_caption,
    ledger_csv,
)


def _snapshot(basis_denominators):
    denominator = sum(g['denominator'] for g in basis_denominators.values())
    return {
        'schema': 'capitalguard_private_ledger_v1',
        'as_of_utc': '2026-12-29T17:27:00+00:00',
        'scope': {'kind': 'ANALYST_RECOMMENDATIONS'},
        'row_count': denominator,
        'outcome': {
            'method': 'summary_c_v1', 'unit': 'PRICE_RETURN_PCT',
            'denominator': denominator,
            'wins': sum(g['wins'] for g in basis_denominators.values()),
            'losses': sum(g['losses'] for g in basis_denominators.values()),
            'breakeven': sum(g['breakeven'] for g in basis_denominators.values()),
            'win_rate_pct': None,
            'basis_mix': {b: g['denominator'] for b, g in basis_denominators.items()},
            'basis_denominators': basis_denominators,
            'not_measurable': 0, 'lifecycle_counts': {},
        },
        'rows': [],
    }


def _summary(snapshot):
    table = list(csv.reader(io.StringIO(ledger_csv(snapshot).decode('utf-8-sig'))))
    return {label: value for section, label, value, *_ in table if section == 'الملخص'}


def test_two_bases_caption_and_summary_label_the_combined_total():
    # The reviewer's exact case: legacy 2, weighted 3, combined 5.
    snap = _snapshot({
        'LEGACY_LAST_EXIT': {'denominator': 2, 'wins': 0, 'losses': 2,
                             'breakeven': 0, 'win_rate_pct': '0.00'},
        'WEIGHTED_EXITS': {'denominator': 3, 'wins': 3, 'losses': 0,
                           'breakeven': 0, 'win_rate_pct': '100.00'},
    })
    caption = export_denominator_caption(snap['outcome'])
    assert 'آخر خروج LEGACY_LAST_EXIT: 2' in caption
    assert 'مخارج موزونة WEIGHTED_EXITS: 3' in caption
    assert 'المجموع 5 للعدّ فقط' in caption
    assert 'المقام: 5' not in caption
    summary = _summary(snap)
    assert 'المقام' not in summary  # no unlabelled combined denominator
    assert json.loads(summary['المقام المجمع (مجموع للعدّ فقط)']) == 5
    assert json.loads(summary['مقام كل أساس على حدة']) == snap['outcome']['basis_denominators']


def test_single_basis_caption_shows_that_basis_without_a_total():
    snap = _snapshot({
        'WEIGHTED_EXITS': {'denominator': 3, 'wins': 2, 'losses': 1,
                           'breakeven': 0, 'win_rate_pct': '66.67'},
    })
    caption = export_denominator_caption(snap['outcome'])
    assert caption == 'المقام: مخارج موزونة WEIGHTED_EXITS: 3 صفًا مغلقًا مقاسًا.'
    assert 'للعدّ فقط' not in caption
    assert json.loads(_summary(snap)['المقام المجمع (مجموع للعدّ فقط)']) == 3


def test_no_measured_basis_caption_states_zero_without_invented_basis_zeros():
    snap = _snapshot({})
    caption = export_denominator_caption(snap['outcome'])
    assert caption == 'المقام: 0 — لا صفوف مغلقة مقاسة بعد.'
    assert 'LEGACY_LAST_EXIT' not in caption and 'WEIGHTED_EXITS' not in caption
    assert json.loads(_summary(snap)['المقام المجمع (مجموع للعدّ فقط)']) == 0
