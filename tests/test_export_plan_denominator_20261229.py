"""Item 19 (2026-12-29): /export said "denominator zero" after three recorded
zone-plan closures. The analyst export scope was the shared scalar projection,
which withholds every structured-plan row before the summary contract can
measure it. The actor's own private ledger must include their own plans and
count a closed plan through its recorded FINAL_CLOSE weighted result."""
import csv
import io
import json
from datetime import datetime, timezone
from decimal import Decimal

from capitalguard.application.services import private_ledger_export as ledger
from capitalguard.domain.entities import RecommendationStatus, UserType
from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX
from capitalguard.infrastructure.db.models import Recommendation
from capitalguard.infrastructure.db.models.recommendation import RecommendationEvent
from capitalguard.infrastructure.db.repository import UserRepository
from capitalguard.interfaces.telegram.private_ledger_csv import ledger_csv

NOW = datetime(2026, 12, 29, 7, 32, tzinfo=timezone.utc)
REVISION = 'telegram-plan:export-denominator-fixture'


def _analyst(db, chat):
    return UserRepository(db).find_or_create(telegram_id=chat, user_type=UserType.ANALYST, is_active=True)


def _zone_plan(db, uid, status, *, weighted='-3.0612', shadow=False, revision=REVISION):
    # Realistic live shape (reviewer witness 2026-12-29): zone plan activated at
    # 1568 and closed on its stop; entry column carries the recorded entry.
    rec = Recommendation(
        analyst_id=uid, status=status, market='Futures', asset='ETHUSDT', entry=Decimal(1568),
        side='LONG', stop_loss=Decimal(1520),
        targets=[{'price': '1650', 'percentage': 50}, {'price': '1720', 'percentage': 50}],
        exit_price=Decimal(1520) if status == RecommendationStatus.CLOSED else None,
        is_shadow=shadow, created_at=NOW,
        activated_at=NOW if status != RecommendationStatus.PENDING else None,
        closed_at=NOW if status == RecommendationStatus.CLOSED else None,
        native_order_kind='PLAN', native_price_policy='ENGINE_PLAN',
        native_acceptance_revision=revision,
        entry_plan_terms={'legs': [
            {'kind': 'LIMIT', 'price': '1568', 'weight': '60', 'price_to': '1550'},
            {'kind': 'LIMIT', 'price': '1550', 'weight': '40', 'price_to': None}],
            'close_interval_ms': None, 'close_inclusive': True},
    )
    if status != RecommendationStatus.PENDING:
        rec.events.append(RecommendationEvent(
            event_type='ACTIVATED', event_timestamp=NOW,
            event_data={'mode': 'NATIVE_PLAN', 'revision': revision,
                        'plan_effect': {'kind': 'FILL', 'leg': 0, 'position': 1, 'price': '1568'},
                        'entry_basis': '1568', 'funded_share': '60'}))
    if status == RecommendationStatus.CLOSED:
        close = {'price': 1520.0, 'reason': 'SL_HIT', 'mode': 'NATIVE_PLAN', 'revision': revision,
                 'plan_effect': {'kind': 'STOP', 'position': 2, 'price': '1520', 'close_share': '60'},
                 'entry_basis': '1568', 'funded_share': '60'}
        if weighted is not None:
            close.update({'result_basis': 'WEIGHTED_EXITS', 'weighted_price_return_pct': weighted})
        rec.events.append(RecommendationEvent(
            event_type='FINAL_CLOSE', event_timestamp=NOW, event_data=close))
    db.add(rec)
    db.flush()
    return rec


def test_export_counts_own_closed_zone_plans_in_denominator(db_session):
    mine = _analyst(db_session, 40501)
    other = _analyst(db_session, 40502)
    for _ in range(3):
        _zone_plan(db_session, mine.id, RecommendationStatus.CLOSED)
    _zone_plan(db_session, mine.id, RecommendationStatus.ACTIVE)
    _zone_plan(db_session, mine.id, RecommendationStatus.CLOSED, shadow=True)
    _zone_plan(db_session, other.id, RecommendationStatus.CLOSED)

    snap = ledger.read_private_ledger(db_session, mine.telegram_user_id)

    assert snap['row_count'] == 4  # 3 closed + 1 active own plans; shadow/other withheld
    assert snap['outcome']['denominator'] == 3
    assert snap['outcome']['losses'] == 3 and snap['outcome']['wins'] == 0
    assert snap['outcome']['basis_mix'] == {'WEIGHTED_EXITS': 3}
    assert snap['outcome']['lifecycle_counts']['closed_stop'] == 3
    assert snap['scope']['kind'] == 'ANALYST_RECOMMENDATIONS'
    assert snap['scope']['outside_scope'] == ['SHADOW', 'NATIVE_PAPER']
    measured = [r for r in snap['rows'] if r['price_return_pct'] is not None]
    assert len(measured) == 3
    assert {r['price_return_pct'] for r in measured} == {'-3.0612'}
    assert {r['status_bucket'] for r in measured} == {'closed_stop'}

    content = list(csv.reader(io.StringIO(ledger_csv(snap).decode('utf-8-sig'))))
    meta = {label: value for section, label, value, *_ in content[1:] if section == 'الملخص'}
    assert json.loads(meta['المقام المجمع (مجموع للعدّ فقط)']) == 3


def test_closed_plan_without_recorded_result_is_named_not_measured(db_session):
    mine = _analyst(db_session, 40503)
    _zone_plan(db_session, mine.id, RecommendationStatus.CLOSED, weighted=None)
    _zone_plan(db_session, mine.id, RecommendationStatus.CLOSED,
               revision=PAPER_REVISION_PREFIX + 'b' * 32)

    snap = ledger.read_private_ledger(db_session, mine.telegram_user_id)

    # The paper row stays outside scope; the unmeasured plan row is present and
    # named, never silently dropped and never given a derived substitute value.
    assert snap['row_count'] == 1
    assert snap['outcome']['denominator'] == 0
    assert snap['rows'][0]['price_return_pct'] is None
    assert snap['rows'][0]['result_reason']
    assert snap['outcome']['not_measurable']
