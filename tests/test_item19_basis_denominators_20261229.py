"""Item 19 remainder (reviewer re-check 2026-12-29 19:46 Aden): LEGACY_LAST_EXIT
and WEIGHTED_EXITS sat in one export denominator with only basis_mix counts
declared, so the single presented win rate could mask opposite per-basis
outcomes. The combined A1/D2 denominator and its counts stay exactly as they
were; each basis now also carries its own declared denominator with its
wins/losses/breakeven and win rate, reconciling to the combined counts.

Realistic prices: BTCUSDT 48,094.70 USDT on the live bot card 2026-12-29
19:43 Aden (live-verify note); entry/stop/exit levels sit around that price.
"""
import csv
import io
import json
from datetime import datetime, timezone
from decimal import Decimal

from capitalguard.application.services import private_ledger_export as ledger
from capitalguard.domain.entities import RecommendationStatus, UserTradeStatus, UserType
from capitalguard.infrastructure.db.models import Recommendation, UserTrade
from capitalguard.infrastructure.db.models.recommendation import RecommendationEvent
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram.private_ledger_csv import ledger_csv

NOW = datetime(2026, 12, 29, 16, 43, tzinfo=timezone.utc)
ENTRY = Decimal('48094.70')
STOP = Decimal('47200')
WIN_EXIT = Decimal('48900')
LOSS_EXIT = Decimal('47150')  # observed capture through the stop


def _user(db, chat, role):
    return UserRepository(db).find_or_create(telegram_id=chat, user_type=role, is_active=True)


def _closed(db, uid, *, exit_price, events):
    rec = Recommendation(
        analyst_id=uid, status=RecommendationStatus.CLOSED, market='Spot', asset='BTCUSDT',
        entry=ENTRY, side='LONG', stop_loss=STOP,
        targets=[{'price': '48900', 'percentage': 50}, {'price': '49800', 'percentage': 50}],
        exit_price=exit_price, created_at=NOW, activated_at=NOW, closed_at=NOW,
    )
    for kind, data in events:
        rec.events.append(RecommendationEvent(event_type=kind, event_timestamp=NOW, event_data=data))
    db.add(rec)
    db.flush()
    return rec


def test_export_declares_each_basis_denominator_beside_combined(db_session):
    mine = _user(db_session, 40701, UserType.ANALYST)
    # Legacy plain closes: one win, one loss (no partial exits recorded).
    _closed(db_session, mine.id, exit_price=WIN_EXIT, events=(
        ('ACTIVATED', {}),
        ('FINAL_CLOSE', {'price': float(WIN_EXIT), 'reason': 'TARGETS'})))
    _closed(db_session, mine.id, exit_price=LOSS_EXIT, events=(
        ('ACTIVATED', {}),
        ('FINAL_CLOSE', {'price': float(LOSS_EXIT), 'reason': 'SL_HIT'})))
    # Weighted close: 10% out at the win exit, the remainder through the stop,
    # so the weighted result loses while the legacy rows split win/loss.
    _closed(db_session, mine.id, exit_price=LOSS_EXIT, events=(
        ('ACTIVATED', {}),
        ('PARTIAL', {'price': str(WIN_EXIT), 'lifecycle_close_percent': '10'}),
        ('FINAL_CLOSE', {'price': float(LOSS_EXIT), 'reason': 'SL_HIT'})))

    snap = ledger.read_private_ledger(db_session, mine.telegram_user_id)
    outcome = snap['outcome']

    # Combined denominator and counting unchanged.
    assert outcome['denominator'] == 3
    assert outcome['wins'] == 1 and outcome['losses'] == 2 and outcome['breakeven'] == 0
    assert outcome['basis_mix'] == {'LEGACY_LAST_EXIT': 2, 'WEIGHTED_EXITS': 1}
    # Each basis is now its own declared denominator with its own outcome.
    assert outcome['basis_denominators'] == {
        'LEGACY_LAST_EXIT': {'denominator': 2, 'wins': 1, 'losses': 1,
                             'breakeven': 0, 'win_rate_pct': '50.00'},
        'WEIGHTED_EXITS': {'denominator': 1, 'wins': 0, 'losses': 1,
                           'breakeven': 0, 'win_rate_pct': '0.00'},
    }
    # Rows untouched: every measured row still carries basis + counted outcome.
    assert sorted((r['result_basis'], r['result_outcome']) for r in snap['rows']) == [
        ('LEGACY_LAST_EXIT', 'LOSS'), ('LEGACY_LAST_EXIT', 'WIN'),
        ('WEIGHTED_EXITS', 'LOSS')]

    content = list(csv.reader(io.StringIO(ledger_csv(snap).decode('utf-8-sig'))))
    meta = {label: value for section, label, value, *_ in content[1:] if section == 'الملخص'}
    assert json.loads(meta['مقام كل أساس على حدة']) == outcome['basis_denominators']
    assert json.loads(meta['المقام المجمع (مجموع للعدّ فقط)']) == 3


def test_trader_export_declares_each_basis_denominator(db_session):
    trader = _user(db_session, 40702, UserType.TRADER)
    for pnl, basis in ((Decimal('1.6742'), 'WEIGHTED_EXITS'),
                       (Decimal('-1.9639'), None),          # legacy: NULL basis
                       (Decimal('0.0000'), None)):          # legacy breakeven
        db_session.add(UserTrade(
            user_id=trader.id, asset='BTCUSDT', side='LONG', market='Spot',
            entry=ENTRY, stop_loss=STOP, targets=[], status=UserTradeStatus.CLOSED,
            activated_at=NOW, closed_at=NOW, pnl_percentage=pnl, pnl_basis=basis))
    db_session.flush()

    snap = ledger.read_private_ledger(db_session, trader.telegram_user_id)
    outcome = snap['outcome']
    assert outcome['denominator'] == 3
    assert outcome['wins'] == 1 and outcome['losses'] == 1 and outcome['breakeven'] == 1
    assert outcome['basis_denominators'] == {
        'LEGACY_LAST_EXIT': {'denominator': 2, 'wins': 0, 'losses': 1,
                             'breakeven': 1, 'win_rate_pct': '0.00'},
        'WEIGHTED_EXITS': {'denominator': 1, 'wins': 1, 'losses': 0,
                           'breakeven': 0, 'win_rate_pct': '100.00'},
    }
