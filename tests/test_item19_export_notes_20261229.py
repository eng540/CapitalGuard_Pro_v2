"""Item 19 export notes (reviewer, 2026-12-29): derived results leaked Decimal
context precision (28 significant digits) into /export rows, while every stored
result in the system is persisted at 4 decimal places. The export now quantizes
price_return_pct to that same precision. The mixed LEGACY_LAST_EXIT +
WEIGHTED_EXITS denominator stays, declared by basis_mix and per-row basis, and a
recorded exit below the stop (paper stop fill on the observed price) is exported
as recorded.

Realistic prices: BTCUSDT 48,377.42 USDT (Binance via Finnhub, 2026-12-29
12:28 UTC); entry/stop/exit levels sit around that live price.
"""
import csv
import io
import json
import re
from datetime import datetime, timezone
from decimal import Decimal

from capitalguard.application.services import private_ledger_export as ledger
from capitalguard.domain.entities import RecommendationStatus, UserType
from capitalguard.infrastructure.db.models import Recommendation
from capitalguard.infrastructure.db.models.recommendation import RecommendationEvent
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram.private_ledger_csv import ledger_csv

NOW = datetime(2026, 12, 29, 12, 28, tzinfo=timezone.utc)
ENTRY = Decimal('48377.42')
STOP = Decimal('47500')
EXIT_BELOW_STOP = Decimal('47412.35')  # observed capture price through the stop
_FOUR_PLACES = re.compile(r'-?[0-9]+\.[0-9]{4}\Z')


def _analyst(db, chat):
    return UserRepository(db).find_or_create(telegram_id=chat, user_type=UserType.ANALYST, is_active=True)


def _closed(db, uid, *, exit_price, events):
    rec = Recommendation(
        analyst_id=uid, status=RecommendationStatus.CLOSED, market='Spot', asset='BTCUSDT',
        entry=ENTRY, side='LONG', stop_loss=STOP,
        targets=[{'price': '49500', 'percentage': 50}, {'price': '50500', 'percentage': 50}],
        exit_price=exit_price, created_at=NOW, activated_at=NOW, closed_at=NOW,
    )
    for kind, data in events:
        rec.events.append(RecommendationEvent(event_type=kind, event_timestamp=NOW, event_data=data))
    db.add(rec)
    db.flush()
    return rec


def test_export_quantizes_derived_results_and_declares_mixed_basis(db_session):
    mine = _analyst(db_session, 40601)
    # Legacy scalar close on the stop: no partial exits, result derived from
    # entry/exit with the LEGACY_LAST_EXIT basis; exit sits below the stop.
    _closed(db_session, mine.id, exit_price=EXIT_BELOW_STOP, events=(
        ('ACTIVATED', {}),
        ('FINAL_CLOSE', {'price': float(EXIT_BELOW_STOP), 'reason': 'SL_HIT'}),
    ))
    # Scalar close with a recorded partial exit: WEIGHTED_EXITS over the exits.
    _closed(db_session, mine.id, exit_price=EXIT_BELOW_STOP, events=(
        ('ACTIVATED', {}),
        ('PARTIAL', {'price': '49500', 'lifecycle_close_percent': '50'}),
        ('FINAL_CLOSE', {'price': float(EXIT_BELOW_STOP), 'reason': 'SL_HIT'}),
    ))

    snap = ledger.read_private_ledger(db_session, mine.telegram_user_id)

    assert snap['outcome']['denominator'] == 2
    # Legacy stop close loses; the weighted row nets +2.32% x 50% against the
    # stop remainder, so it wins - sign counting is untouched by formatting.
    assert snap['outcome']['losses'] == 1 and snap['outcome']['wins'] == 1
    # One denominator, both bases named with their counts - never hidden.
    assert snap['outcome']['basis_mix'] == {'LEGACY_LAST_EXIT': 1, 'WEIGHTED_EXITS': 1}
    by_basis = {r['result_basis']: r for r in snap['rows']}
    legacy = by_basis['LEGACY_LAST_EXIT']
    weighted = by_basis['WEIGHTED_EXITS']
    # Recorded exit below the stop is exported as recorded, not rewritten to it.
    assert Decimal(legacy['recorded_exit']) == EXIT_BELOW_STOP < STOP
    for row in (legacy, weighted):
        assert _FOUR_PLACES.fullmatch(row['price_return_pct']), row['price_return_pct']
    expected_legacy = ((EXIT_BELOW_STOP - ENTRY) / ENTRY * 100).quantize(Decimal('0.0001'))
    assert legacy['price_return_pct'] == format(expected_legacy, 'f')

    content = list(csv.reader(io.StringIO(ledger_csv(snap).decode('utf-8-sig'))))
    meta = {label: value for section, label, value, *_ in content[1:] if section == 'الملخص'}
    assert json.loads(meta['مزيج الأسس']) == {'LEGACY_LAST_EXIT': 1, 'WEIGHTED_EXITS': 1}
    exported = [r[12] for r in content if r[0] == 'السجل']
    assert all(_FOUR_PLACES.fullmatch(v) for v in exported)
