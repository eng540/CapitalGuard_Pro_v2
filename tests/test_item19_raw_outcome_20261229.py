"""Item 19 non-blocking reviewer note (2026-12-29 15:37 Aden): win/loss counting
reads the raw result while the exported row is quantized to 0.0001, so a tiny
return (one cent on BTC) displayed 0.0000 / -0.0000 yet counted as win/loss.
Each export row now carries result_outcome from the raw sign (snapshot + CSV)
and a rounded-to-zero value prints unsigned 0.0000. Counting and the
denominator are unchanged.

Realistic prices: BTCUSDT 48,418 USDT (Binance via Finnhub, 2026-12-29
14:37:17 UTC); entry sits at that live price, exits one cent either side.
"""
import csv
import io
from datetime import datetime, timezone
from decimal import Decimal

from capitalguard.application.services import private_ledger_export as ledger
from capitalguard.domain.entities import RecommendationStatus, UserType
from capitalguard.infrastructure.db.models import Recommendation
from capitalguard.infrastructure.db.models.recommendation import RecommendationEvent
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram.private_ledger_csv import ledger_csv

NOW = datetime(2026, 12, 29, 14, 37, tzinfo=timezone.utc)
ENTRY = Decimal('48418')


def _closed(db, uid, exit_price):
    rec = Recommendation(
        analyst_id=uid, status=RecommendationStatus.CLOSED, market='Spot', asset='BTCUSDT',
        entry=ENTRY, side='LONG', stop_loss=Decimal('47500'),
        targets=[{'price': '49500', 'percentage': 100}],
        exit_price=exit_price, created_at=NOW, activated_at=NOW, closed_at=NOW,
    )
    rec.events.append(RecommendationEvent(event_type='ACTIVATED', event_timestamp=NOW, event_data={}))
    rec.events.append(RecommendationEvent(
        event_type='FINAL_CLOSE', event_timestamp=NOW,
        event_data={'price': float(exit_price), 'reason': 'MANUAL'}))
    db.add(rec)
    db.flush()
    return rec


def test_tiny_raw_results_state_counted_outcome_beside_rounded_zero(db_session):
    mine = UserRepository(db_session).find_or_create(
        telegram_id=40602, user_type=UserType.ANALYST, is_active=True)
    _closed(db_session, mine.id, ENTRY + Decimal('0.01'))   # raw +0.0000206...%
    _closed(db_session, mine.id, ENTRY - Decimal('0.01'))   # raw -0.0000206...%
    _closed(db_session, mine.id, ENTRY)                     # exact tie

    snap = ledger.read_private_ledger(db_session, mine.telegram_user_id)

    # Counting from the raw value is unchanged: one win, one loss, one breakeven.
    assert snap['outcome']['denominator'] == 3
    assert snap['outcome']['wins'] == 1
    assert snap['outcome']['losses'] == 1
    assert snap['outcome']['breakeven'] == 1
    by_exit = {Decimal(r['recorded_exit']): r for r in snap['rows']}
    win, loss, tie = by_exit[ENTRY + Decimal('0.01')], by_exit[ENTRY - Decimal('0.01')], by_exit[ENTRY]
    # All three round to unsigned 0.0000 at the persisted 4dp precision...
    assert {win['price_return_pct'], loss['price_return_pct'], tie['price_return_pct']} == {'0.0000'}
    # ...and each row states the outcome the summary counted, from the raw sign.
    assert (win['result_outcome'], loss['result_outcome'], tie['result_outcome']) == (
        'WIN', 'LOSS', 'BREAKEVEN')

    content = list(csv.reader(io.StringIO(ledger_csv(snap).decode('utf-8-sig'))))
    header = content[0]
    assert header[-1] == 'نتيجة العدّ من القيمة الخام قبل التقريب'
    exported = {Decimal(r[10]): (r[12], r[-1]) for r in content if r[0] == 'السجل'}
    assert exported == {
        ENTRY + Decimal('0.01'): ('0.0000', 'WIN'),
        ENTRY - Decimal('0.01'): ('0.0000', 'LOSS'),
        ENTRY: ('0.0000', 'BREAKEVEN'),
    }
