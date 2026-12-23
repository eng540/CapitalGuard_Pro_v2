from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

from capitalguard.infrastructure.db.models import PublicationDelivery, RecommendationStatusEnum as S
from tests.test_alert_loop_lifecycle_e2e import _Env, CHANNEL, TP2
from tests.test_ordered_spot_reconciliation_20261217 import UTC

START = datetime(2020, 1, 2, tzinfo=UTC)
from tests.test_reconcile_independent_session import registry  # noqa: F401


@pytest.mark.parametrize('state', [S.ACTIVE, S.PENDING])
def test_explicit_no_market_closure_persists_reason_anchors_one_notice_and_reads_back(registry, monkeypatch, state):
    monkeypatch.setenv('ALERT_SPOT_FEED_ENABLED', '1')
    monkeypatch.setenv('ALERT_SCALAR_SPOT_CUTOVER_UTC', START.replace(microsecond=0).strftime('%Y-%m-%dT%H:%M:%SZ'))
    env = _Env(registry, 'LONG', state, '100', '90', TP2, True, market='Spot', created_active=state == S.ACTIVE)
    row = env.rec()
    row.created_at = START - timedelta(seconds=1)
    row.public_ref = f'REC-ADMIN-SPOT-{row.id}'
    env.s.add(PublicationDelivery(recommendation_id=row.id, telegram_channel_id=CHANNEL, telegram_message_id=20,
                                  operation='CREATE', status='SENT', idempotency_key=f'seed-admin:{row.id}'))
    env.s.commit()
    monkeypatch.setattr(env.life.alert_service, 'schedule_administrative_index_refresh', MagicMock())
    svc = env.life
    review = svc.administrative_spot((env.rec_id,), actor=1)
    assert review['status'] == 'REVIEW_REQUIRED', review
    assert env.rec().status == state
    assert svc.administrative_spot((env.rec_id,), actor=2, apply_key=review['key'])['status'] == 'REFUSED'
    wrong = svc.administrative_spot((env.rec_id,), actor=1, apply_key='0' * 64)
    assert wrong['status'] == 'REFUSED' and env.rec().status == state
    done = svc.administrative_spot((env.rec_id,), actor=1, apply_key=review['key'])
    assert done['status'] == 'CLOSED', done
    env.s.expire_all()
    row = env.rec()
    assert row.status == S.CLOSED and row.exit_price is None and row.open_size_percent == 0
    event = row.events[-1]
    assert event.event_type == 'ADMINISTRATIVE_CLOSE'
    assert event.event_data['reason'] == 'PRIOR_SPOT_FEED_OUTAGE'
    assert event.event_data['market_result'] is False
    assert not {'price', 'pnl', 'venue_aggregate_id', 'observed_at'} & event.event_data.keys()
    assert row.closed_at.replace(tzinfo=UTC) == event.event_timestamp.replace(tzinfo=UTC)
    notices = env.s.query(PublicationDelivery).filter_by(recommendation_id=row.id, operation='CLOSE').all()
    assert len(notices) == 1 and notices[0].payload_json['lifecycle_reply_to'] == 20
    assert 'لا نتيجة سوق مسجّلة' in notices[0].payload_json['text']
    assert svc.administrative_spot((env.rec_id,), actor=1, apply_key=review['key'])['status'] == 'ALREADY_CLOSED'
    assert env.s.query(PublicationDelivery).filter_by(recommendation_id=row.id, operation='CLOSE').count() == 1


def test_changed_original_aborts_entire_explicit_batch(registry, monkeypatch):
    monkeypatch.setenv('ALERT_SPOT_FEED_ENABLED', '1')
    monkeypatch.setenv('ALERT_SCALAR_SPOT_CUTOVER_UTC', '2020-01-02T00:00:00Z')
    from capitalguard.infrastructure.db.models import PublishedMessage
    first = _Env(registry, 'LONG', S.ACTIVE, '100', '90', TP2, True, market='Spot', created_active=True)
    second = _Env(registry, 'LONG', S.PENDING, '101', '90', TP2, True, market='Spot')
    for env in (first, second):
        row = env.rec()
        row.created_at = datetime(2020, 1, 1, tzinfo=UTC)
        env.s.add(PublicationDelivery(recommendation_id=row.id, telegram_channel_id=CHANNEL, telegram_message_id=20,
                                      operation='CREATE', status='SENT', idempotency_key=f'seed-batch:{row.id}'))
        env.s.commit()
    svc = first.life
    ids = (first.rec_id, second.rec_id)
    review = svc.administrative_spot(ids, actor=1)
    assert review['status'] == 'REVIEW_REQUIRED', review
    second.s.query(PublishedMessage).filter_by(recommendation_id=second.rec_id).one().telegram_message_id = 21
    second.s.commit()
    result = svc.administrative_spot(ids, actor=1, apply_key=review['key'])
    assert result == {'status': 'REFUSED', 'reason': f'ORIGINAL_CHANNEL_POST_NOT_PROVEN:{second.rec_id}'}
    assert [first.rec().status, second.rec().status] == [S.ACTIVE, S.PENDING]
    assert 'ADMINISTRATIVE_CLOSE' not in first.types() + second.types()
    assert first.s.query(PublicationDelivery).filter_by(operation='CLOSE').count() == 0


def test_card_explicitly_says_non_market_closure():
    from types import SimpleNamespace as NS
    from capitalguard.interfaces.telegram.ui_texts import _build_status_dashboard
    card = _build_status_dashboard(NS(status=S.CLOSED, entry=100, exit_price=None,
        events=[NS(event_type='ADMINISTRATIVE_CLOSE')]))
    assert 'إغلاق إداري' in card and 'ليس نتيجة سوق' in card and '%' not in card


@pytest.mark.asyncio
@pytest.mark.parametrize('chat_type,actor,called', [('private', 77, True), ('group', 77, False), ('private', 78, False)])
async def test_admin_review_routes_only_for_numeric_owner_in_private(monkeypatch, chat_type, actor, called):
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock, Mock
    from capitalguard.interfaces.telegram import admin_commands, helpers
    from capitalguard.application.services.spot_administrative_closure import NOTICE
    monkeypatch.setattr(admin_commands.settings, 'TELEGRAM_ADMIN_CHAT_ID', '77')
    review = Mock(return_value={'status': 'REVIEW_REQUIRED', 'key': 'a' * 64,
        'rows': [(1, 'REC-A', 'ACTIVE', None, [], [(CHANNEL, (5, 20))])]})
    monkeypatch.setattr(helpers, 'get_service', Mock(return_value=NS(administrative_spot=review)))
    send = AsyncMock()
    update = NS(effective_chat=NS(type=chat_type), effective_user=NS(id=actor), effective_message=NS(reply_text=send))
    await admin_commands.close_stale_recommendations_cmd(update, NS(args=['spot_admin_review:1']))
    if called:
        review.assert_called_once_with((1,), actor=77, apply_key=None)
        text = send.await_args.args[0]
        assert NOTICE in text and f'{CHANNEL}/20' in text and ('spot_admin_apply:1:' + 'a' * 64) in text
    else:
        review.assert_not_called()
        send.assert_not_awaited()


def test_administrative_exclusions_are_named_and_prior_partial_not_imputed():
    from types import SimpleNamespace as NS
    from capitalguard.application.services.summary_contract import summarize_records
    from capitalguard.application.services.result_card_service import recommendation_recorded_result
    from capitalguard.interfaces.telegram.presentation_adapter import _c_contract_lines
    admin = NS(status=S.CLOSED, exit_price=None, events=[NS(event_type='ACTIVATED'),
        NS(event_type='PARTIAL', event_data={'lifecycle_close_percent': 40, 'price': 110}),
        NS(event_type='ADMINISTRATIVE_CLOSE')])
    data = summarize_records([admin], scope={'kind': 'analyst'})
    assert data['outcome']['measurable']['count'] == 0
    assert data['outcome']['denominator']['excluded'] == {'administratively_closed': 1}
    assert data['r_multiple']['denominator_exclusions'] == {'administratively_closed': 1}
    assert recommendation_recorded_result(admin)['derive_allowed'] is False
    assert 'خارج مقام R' in '\n'.join(_c_contract_lines(data))
    assert admin.events[1].event_data == {'lifecycle_close_percent': 40, 'price': 110}


def test_pending_notice_preserves_entire_batch_readiness_until_ack(registry, monkeypatch):
    from capitalguard.application.services.spot_administrative_closure import pending_notice_ids
    from capitalguard.application.services.alert_service import _IndexSnapshot
    monkeypatch.setenv('ALERT_SPOT_FEED_ENABLED', '1')
    monkeypatch.setenv('ALERT_SCALAR_SPOT_CUTOVER_UTC', '2020-01-02T00:00:00Z')
    env = _Env(registry, 'LONG', S.ACTIVE, '100', '90', TP2, True, market='Spot', created_active=True)
    env.s.add(PublicationDelivery(recommendation_id=env.rec_id, telegram_channel_id=CHANNEL, telegram_message_id=20,
                 operation='CLOSE', status='PENDING', idempotency_key='one-notice',
                 payload_json={'administrative_scope_ids': list(range(1,9))}))
    env.s.commit()
    monkeypatch.setattr(env.svc, '_index_coverage_current_locked', lambda _: True)
    snapshot = _IndexSnapshot()
    snapshot.pending_administrative_notice_ids = pending_notice_ids(env.s)
    env.svc.active_triggers = snapshot
    assert env.svc.scalar_spot_reconciliation_held_count() == 8
    env.s.query(PublicationDelivery).filter_by(operation='CLOSE').one().status = 'SENT'
    env.s.commit()
    snapshot.pending_administrative_notice_ids = pending_notice_ids(env.s)
    assert env.svc.scalar_spot_reconciliation_held_count() == 0


def test_closed_batch_receipt_read_uses_committed_actor_scope_and_keeps_legacy_ids_missing(registry, monkeypatch):
    from capitalguard.application.services.spot_administrative_closure import administrative_receipts
    monkeypatch.setenv('ALERT_SPOT_FEED_ENABLED', '1')
    monkeypatch.setenv('ALERT_SCALAR_SPOT_CUTOVER_UTC', '2020-01-02T00:00:00Z')
    env = _Env(registry, 'LONG', S.ACTIVE, '100', '90', TP2, True, market='Spot', created_active=True)
    monkeypatch.setattr(env.svc, 'schedule_administrative_index_refresh', MagicMock())
    rec = env.rec(); rec.created_at = START - timedelta(seconds=1)
    env.s.add(PublicationDelivery(recommendation_id=rec.id, telegram_channel_id=CHANNEL, telegram_message_id=20,
                                  operation='CREATE', status='SENT', idempotency_key='receipt-create'))
    env.s.commit(); ids = (rec.id,)
    key = env.life.administrative_spot(ids, actor=1)['key']
    assert env.life.administrative_spot(ids, actor=1, apply_key=key)['status'] == 'CLOSED'
    sentinel = env.s.query(PublicationDelivery).filter_by(operation='CLOSE').one()
    sentinel.status = 'SENT'; sentinel.sent_at = START; sentinel.attempts = 1; sentinel.telegram_message_id = 20
    env.s.commit()
    assert administrative_receipts(ids, actor=2, key=key) is None
    assert administrative_receipts(ids, actor=1, key='0'*64) is None
    legacy, = administrative_receipts(ids, actor=1, key=key)
    assert legacy['delivery_status'] == 'SENT' and legacy['attempts'] == 1 and legacy['sent_at'] == START.isoformat()
    assert legacy['original_post_id'] == 20 and legacy['reply_message_id'] is None
    sentinel.payload_json = dict(sentinel.payload_json, telegram_reply_message_id=601)
    env.s.commit()
    current, = administrative_receipts(ids, actor=1, key=key)
    assert current['original_post_id'] == 20 and current['reply_message_id'] == 601
    assert env.s.query(PublicationDelivery).filter_by(operation='CLOSE').count() == 1
