"""ق-9: the simulation completion sweep (the single owner of completion). Disposable PG, real commits.

Proves: an open simulation completes to closure through the one evaluator and the events persist; a second
run no-ops; a never-pressed signal runs from its decision timestamp; the per-cycle cap holds; an already
closed signal is never touched; a provider failure fails the group, never the cycle; and same-series
signals share one grouped fetch."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from capitalguard.application.services.historical_market_replay_service import MarketCandle
from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.application.services.simulation_completion_service import SimulationCompletionService
from capitalguard.infrastructure.db.models import HistoricalSignalEvent
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_p1_unified_activation_20261206 import _analyst


@pytest.fixture
def s(factory):
    sess = factory()
    yield sess
    sess.close()   # never leak an open transaction into the next test's TRUNCATE

M = timedelta(minutes=1)
PUB = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)


def _signal(s, n, *, activated=False, closed=False, asset="BTCUSDT", market="Futures"):
    analyst, _channel = _analyst(s, tg=881000 + n)
    svc = HistoricalSignalService()
    ev = svc.ingest_evidence(s, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=PUB, raw_text=f"q9 {n}")
    sig = svc.create_signal(s, evidence_id=ev.id, decision_timestamp=PUB, analyst_id=analyst.id, asset=asset, side="LONG",
                            entry=D("100"), stop_loss=D("90"), targets=[{"price": "110", "close_percent": 100}],
                            market=market)
    if activated:
        svc.record_event(s, signal_id=sig.id, event_type="ACTIVATED", event_timestamp=PUB + M, dedup_key=f"act{n}",
                         market_as_of=PUB + M, data_source="t", price=D("100"))
    if closed:
        svc.record_event(s, signal_id=sig.id, event_type="SL", event_timestamp=PUB + 2 * M, dedup_key=f"sl{n}",
                         market_as_of=PUB + 2 * M, data_source="t", price=D("90"))
    s.flush()
    return sig


def _g5_signal(s, n, statement):
    from sqlalchemy import select
    from capitalguard.application.services.historical_adjudication_service import HistoricalAdjudicationService
    from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
    from capitalguard.application.services.historical_signal_materialization_service import HistoricalSignalMaterializationService
    from capitalguard.infrastructure.db.models import (HistoricalCanonicalMessage, HistoricalFinancialCandidate,
        HistoricalMessageRevision, HistoricalRecommendationDraft)

    analyst, _ = _analyst(s, tg=881000 + n)
    text = f'#BTCUSDT {statement} LONG Entry 100 SL 90 TP1 110'
    evidence = HistoricalSignalService().ingest_evidence(s, source_kind='AUTHORIZED_USER_HISTORY',
                                                         message_timestamp=PUB, raw_text=text)
    message = HistoricalCanonicalMessage(source_kind='TELEGRAM_FORWARD', source_chat_id=1,
                                         external_message_id=n, first_observed_at=PUB)
    s.add(message); s.flush()
    revision = HistoricalMessageRevision(message_id=message.id, revision_number=1, observed_at=PUB,
                                        source_timestamp=PUB, evidence_id=evidence.id, source_origin_type='CHANNEL',
                                        content_hash=str(n).zfill(64), raw_text=text)
    s.add(revision); s.flush()
    projection = HistoricalSemanticMaterializationService().materialize_revision(s, revision_id=revision.id)
    draft = s.scalar(select(HistoricalRecommendationDraft).where(HistoricalRecommendationDraft.revision_id == revision.id))
    candidate_ids = HistoricalSignalMaterializationService._flatten_candidate_ids(draft.evidence_chain_json)
    for candidate in s.scalars(select(HistoricalFinancialCandidate).where(HistoricalFinancialCandidate.id.in_(candidate_ids))):
        candidate.review_status = 'ACCEPTED'
    HistoricalAdjudicationService().review(s, draft_id=draft.id, reviewer_user_id=analyst.id,
                                             decision='ACCEPTED', note='synthetic source review')
    return HistoricalSignalMaterializationService().materialize(s, draft_id=draft.id), projection, draft, revision, analyst


def _c(t, lo, hi, asset="BTCUSDT"):
    return MarketCandle(asset, "Futures", t, D(str(lo)), D(str(hi)), D(str(lo)), D(str(hi)), D(1), "t")


def _events(s, signal_id):
    return (s.query(HistoricalSignalEvent).filter(HistoricalSignalEvent.signal_id == signal_id)
            .order_by(HistoricalSignalEvent.event_timestamp, HistoricalSignalEvent.id).all())


class _Provider:
    """Grouped-fetch stub: records calls, returns the given candles for any window."""

    def __init__(self, candles=(), error=None):
        self.candles = list(candles)
        self.error = error
        self.calls = []

    def fetch(self, *, asset, market, interval, start, end, limit):
        self.calls.append({"asset": asset, "market": market, "start": start, "end": end})
        if self.error is not None:
            raise self.error
        return list(self.candles), "stub"


def test_open_simulation_completes_to_closure_and_persists(s):
    sig = _signal(s, 1, activated=True)
    now = PUB + 4 * M
    candles = [_c(PUB + 2 * M, 95, 105), _c(PUB + 3 * M, 89, 105)]   # stop touched in the second candle
    out = SimulationCompletionService().complete_one(s, signal_id=sig.id, now=now, candles=candles)
    s.commit()
    assert out["status"] == "CLOSED" and out["new_events"] == 1
    types = [e.event_type for e in _events(s, sig.id)]
    assert types == ["ACTIVATED", "SL"] and _events(s, sig.id)[-1].event_timestamp == PUB + 3 * M


def test_second_completion_after_closure_is_a_noop(s):
    sig = _signal(s, 2, activated=True)
    svc = SimulationCompletionService()
    now = PUB + 4 * M
    svc.complete_one(s, signal_id=sig.id, now=now, candles=[_c(PUB + 2 * M, 95, 105), _c(PUB + 3 * M, 89, 105)])
    s.commit()
    count = s.query(HistoricalSignalEvent).count()
    out = svc.complete_one(s, signal_id=sig.id, now=now + 5 * M, candles=[_c(PUB + 4 * M, 95, 105)])
    s.commit()
    assert out == {"signal_id": sig.id, "status": "ALREADY_CLOSED", "new_events": 0}
    assert s.query(HistoricalSignalEvent).count() == count


def test_never_pressed_signal_runs_from_its_decision_time(s):
    sig = _signal(s, 3)   # no events at all: nobody ever pressed it
    now = PUB + 4 * M
    candles = [_c(PUB + M, 99, 101), _c(PUB + 2 * M, 100, 111)]      # entry fills, then the target
    out = SimulationCompletionService().complete_one(s, signal_id=sig.id, now=now, candles=candles)
    s.commit()
    assert out["status"] == "CLOSED"
    types = [e.event_type for e in _events(s, sig.id)]
    assert types == ["ACTIVATED", "TP1"]


def test_per_cycle_cap_leaves_the_rest_untouched(s):
    sigs = [_signal(s, 10 + i) for i in range(12)]                   # 12 open, never pressed
    quiet = [_c(PUB + M, 101, 105)]                                  # nothing touches entry or stop
    provider = _Provider(quiet)
    results = SimulationCompletionService().sweep(s, now=PUB + 2 * M, provider=provider)
    assert len(results) == 10                                        # the cap: two signals wait for the next cycle
    assert all(r["status"] == "OPEN" for r in results)
    completed_ids = {r["signal_id"] for r in results}
    waiting = [sig.id for sig in sigs if sig.id not in completed_ids]
    assert len(waiting) == 2
    for sig_id in waiting:
        assert _events(s, sig_id) == []                              # untouched, not even read as failed


def test_already_closed_signal_is_never_selected(s):
    closed_sig = _signal(s, 30, activated=True, closed=True)
    open_sig = _signal(s, 31, activated=True)
    provider = _Provider([_c(PUB + 2 * M, 89, 95)])                  # stop for the open one
    results = SimulationCompletionService().sweep(s, now=PUB + 3 * M, provider=provider)
    ids = {r["signal_id"] for r in results}
    assert open_sig.id in ids and closed_sig.id not in ids
    assert [e.event_type for e in _events(s, closed_sig.id)] == ["ACTIVATED", "SL"]   # unchanged


def test_provider_failure_fails_the_group_not_the_cycle(s):
    from capitalguard.infrastructure.market.binance_client import HistoricalMarketProviderError
    sig = _signal(s, 40, activated=True)                             # market="Futures": no SPOT fallback
    provider = _Provider(error=HistoricalMarketProviderError("down"))
    results = SimulationCompletionService().sweep(s, now=PUB + 3 * M, provider=provider)
    assert results == [{"signal_id": sig.id, "status": "PROVIDER_FAILED", "new_events": 0}]
    assert [e.event_type for e in _events(s, sig.id)] == ["ACTIVATED"]


def test_same_series_signals_share_one_grouped_fetch(s):
    a = _signal(s, 50, activated=True)
    b = _signal(s, 51)                                               # never pressed: its window starts at PUB
    provider = _Provider([_c(PUB + 2 * M, 89, 95)])                  # stop for both
    results = SimulationCompletionService().sweep(s, now=PUB + 3 * M, provider=provider)
    assert {r["signal_id"] for r in results} == {a.id, b.id}
    assert len(provider.calls) == 1                                  # grouped by (symbol, interval): one fetch
    assert provider.calls[0]["start"] == PUB                         # the union window starts at the earliest need
    assert [e.event_type for e in _events(s, a.id)] == ["ACTIVATED", "SL"]     # activated: the stop candle closes it
    assert _events(s, b.id) == []                                    # pending: a stop before the entry is not a trade


def test_assumed_market_fallback_cannot_supply_explicit_futures(s, monkeypatch):
    from capitalguard.infrastructure.market.binance_client import HistoricalMarketProviderError

    explicit = _signal(s, 61, activated=True)
    assumed = _signal(s, 62, activated=True)
    assumed.market = None
    s.flush()
    service = SimulationCompletionService()
    monkeypatch.setattr(service.replay, '_assumed_market_policy', lambda: 'FUTURES')

    class Provider(_Provider):
        def fetch(self, **kw):
            self.calls.append(kw['market'].upper())
            if kw['market'].upper() == 'FUTURES':
                raise HistoricalMarketProviderError('futures unavailable')
            return [MarketCandle('BTCUSDT', 'SPOT', PUB + 2 * M,
                                 D('95'), D('96'), D('89'), D('90'), D('1'), 't')], 'fixture'

    provider = Provider()
    results = service.sweep(s, now=PUB + 3 * M, provider=provider)
    assert {r['signal_id']: r['status'] for r in results} == {
        assumed.id: 'CLOSED', explicit.id: 'PROVIDER_FAILED',
    }
    assert provider.calls == ['FUTURES', 'SPOT', 'FUTURES']
    assert [e.event_type for e in _events(s, explicit.id)] == ['ACTIVATED']


def test_first_cycle_includes_a_complete_candle_at_exact_decision_boundary(s):
    sig = _signal(s, 70)
    at_decision = _c(PUB, 100, 105)
    later = _c(PUB + M, 102, 111)
    provider = _Provider([at_decision, later])
    out = SimulationCompletionService().sweep(s, now=PUB + 2 * M, provider=provider)
    assert out == [{'signal_id': sig.id, 'status': 'CLOSED', 'new_events': 2}]
    events = _events(s, sig.id)
    assert [(e.event_type, e.event_timestamp) for e in events] == [('ACTIVATED', PUB), ('TP1', PUB + M)]
    assert provider.calls[0]['start'] == PUB


def test_completion_never_uses_partial_first_candle_or_replays_resume_candle(s):
    sig = _signal(s, 71)
    sig.decision_timestamp = PUB + timedelta(seconds=10)
    s.commit()
    svc = SimulationCompletionService()
    # This candle straddles the original decision. Before-decision prices cannot fill.
    out = svc.complete_one(s, signal_id=sig.id, now=PUB + 2 * M, candles=[_c(PUB, 100, 111), _c(PUB + M, 103, 108)])
    assert out['new_events'] == 0 and _events(s, sig.id) == []

    resumed = _signal(s, 72, activated=True)
    # The resume minute contains a later recorded activation. Its earlier
    # target touch may have preceded that activation, so don't replay it.
    out = svc.complete_one(s, signal_id=resumed.id, now=PUB + 3 * M,
                           candles=[_c(PUB + M, 100, 111), _c(PUB + 2 * M, 101, 109)])
    assert out['new_events'] == 0
    assert [e.event_type for e in _events(s, resumed.id)] == ['ACTIVATED']


def test_still_forming_candle_at_replay_end_produces_no_effect(s):
    # Caller/evaluator contract: the provider's inclusive bound may retain the candle opening
    # exactly at `end`; the evaluator must never let a still-forming candle decide anything.
    sig = _signal(s, 80)
    now = PUB + 2 * M + timedelta(seconds=30)      # the PUB+2M candle is still forming
    candles = [_c(PUB + M, 99, 101), _c(PUB + 2 * M, 100, 111)]   # second one would hit the target
    out = SimulationCompletionService().complete_one(s, signal_id=sig.id, now=now, candles=candles)
    s.commit()
    assert out["status"] == "OPEN" and out["new_events"] == 1      # activation from the closed candle only
    assert [e.event_type for e in _events(s, sig.id)] == ["ACTIVATED"]


@pytest.mark.parametrize('scenario, reason', [
    ('short_wrong_side', 'SANITY_TARGET_WRONG_SIDE'),
    ('invalid_candle', 'INVALID_OHLCV_VALUES'),
    ('after_window', 'CANDLE_AFTER_REPLAY_END'),
    ('unknown_message', None),
])
def test_sweep_logs_only_a_fixed_validator_reason(s, caplog, monkeypatch, scenario, reason):
    from capitalguard.application.services.historical_signal_service import HistoricalSignalValidationError
    from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt

    sig = _signal(s, 72)
    if scenario == 'short_wrong_side':
        sig.side = 'SHORT'  # the existing long target is now on the wrong side
        sig.stop_loss = D('115')
    signal_id = sig.id
    s.commit()
    now = PUB + 3 * M
    service = SimulationCompletionService()
    raw_refusal_text = 'SANITY_TARGET_WRONG_SIDE: RAW_FIXTURE_TEXT_MUST_NOT_APPEAR'
    if scenario == 'unknown_message':
        # Even text resembling an allowlisted code, without a typed reason, never enters logs.
        def fail(*args, **kwargs):
            raise HistoricalSignalValidationError(raw_refusal_text)
        monkeypatch.setattr(service.replay, '_signal_levels', fail)
    candle = {
        'invalid_candle': _c(PUB, 0, 101),
        'after_window': _c(now + M, 99, 101),
    }.get(scenario, _c(PUB, 99, 101))

    result = service.sweep(s, now=now, provider=_Provider([candle]))
    assert result == [{'signal_id': signal_id, 'status': 'FAILED', 'new_events': 0}]
    assert _events(s, signal_id) == []
    assert s.query(HistoricalCompletionAttempt).filter_by(signal_id=signal_id).count() == 0
    prefix = f'q9 sweep: completion failed for signal {signal_id}: HistoricalSignalValidationError'
    warnings = [r.getMessage() for r in caplog.records if r.name == "capitalguard.application.services.simulation_completion_service"]
    assert warnings == [prefix + (f' reason={reason}' if reason else '')]
    assert raw_refusal_text not in caplog.text


@pytest.mark.parametrize("via_sweep", [True, False])
def test_typed_entry_rejection_is_durable_without_trade_or_market_evidence(s, via_sweep):
    from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt, HistoricalSignalEvidence
    from capitalguard.interfaces.telegram.historical_forwarding_handler import _complete_sim_result_text

    sig, projection, *_ = _g5_signal(s, 920 + int(via_sweep), 'Futures')
    assert projection['market_resolution']['source'] == 'EXPLICIT'
    signal_id, original_status, original_entry = sig.id, sig.status, sig.entry
    s.commit()
    evidence_count = s.query(HistoricalSignalEvidence).count()
    now = PUB + 3 * M
    provider = _Provider([_c(PUB, 5, 6)])
    service = SimulationCompletionService()
    expected = {'signal_id': signal_id, 'status': 'ENTRY_REJECTED', 'new_events': 0,
                'reason': 'SANITY_ENTRY_IMPLAUSIBLE'}
    if via_sweep:
        assert service.sweep(s, now=now, provider=provider) == [expected]
    else:
        assert service.complete_one(s, signal_id=signal_id, now=now, provider=provider) == expected
        s.commit()
    assert len(provider.calls) == 1
    s.expire_all()
    assert (sig.status, sig.entry) == (original_status, original_entry)
    assert not sig.eligible_for_ranking and _events(s, signal_id) == []
    assert s.query(HistoricalSignalEvidence).count() == evidence_count
    marker = s.query(HistoricalCompletionAttempt).filter_by(signal_id=signal_id).one()
    assert marker.outcome == 'ENTRY_REJECTED' and marker.attempted_at == now
    assert 'رُفضت المحاكاة نهائيًا' in _complete_sim_result_text(expected)

    provider = _Provider(error=AssertionError('a rejected signal cannot fetch again'))
    later = now + timedelta(days=3)
    with type(s)(bind=s.get_bind()) as fresh:
        assert service.sweep(fresh, now=later, provider=provider) == []
        assert service.complete_one(fresh, signal_id=signal_id, now=later, provider=provider) == expected
        fresh.commit()
        assert fresh.query(HistoricalCompletionAttempt).filter_by(signal_id=signal_id).count() == 1
        assert _events(fresh, signal_id) == []
    assert provider.calls == []


def test_implausible_entry_in_assumed_market_is_not_terminal(s, monkeypatch):
    from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt

    sig = _signal(s, 93, market=None)
    signal_id = sig.id
    s.commit()
    service = SimulationCompletionService()
    monkeypatch.setattr(service.replay, '_assumed_market_policy', lambda: 'FUTURES')
    now = PUB + 3 * M
    assert service.sweep(s, now=now, provider=_Provider([_c(PUB, 5, 6)])) == [
        {'signal_id': signal_id, 'status': 'FAILED', 'new_events': 0}]
    assert not s.query(HistoricalCompletionAttempt).filter_by(signal_id=signal_id).count()
    assert signal_id in [r.id for r, _, _ in service.open_signals(s, now=now)[0]]


@pytest.mark.parametrize('provider, expected', [
    (_Provider(), 'OPEN'),
    (_Provider(error=TimeoutError('synthetic provider outage')), 'PROVIDER_FAILED'),
])
def test_missing_and_retryable_provider_evidence_never_gets_a_terminal_marker(s, provider, expected):
    from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt

    sig = _signal(s, 94)
    signal_id = sig.id
    s.commit()
    service = SimulationCompletionService()
    now = PUB + 3 * M
    assert service.sweep(s, now=now, provider=provider) == [
        {'signal_id': signal_id, 'status': expected, 'new_events': 0}]
    assert not s.query(HistoricalCompletionAttempt).filter_by(signal_id=signal_id).count()
    assert signal_id in [r.id for r, _, _ in service.open_signals(s, now=now)[0]]


@pytest.mark.parametrize('case', ['inferred', 'legacy', 'ambiguous', 'disagreement', 'late_edit'])
def test_persisted_market_without_original_explicit_proof_stays_retryable(s, case):
    from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt

    if case == 'legacy':
        sig = _signal(s, 95, market='Futures')
    else:
        number = 950 + ('inferred', 'ambiguous', 'disagreement', 'late_edit').index(case)
        sig, projection, draft, revision, _ = _g5_signal(
            s, number, 'Leverage 5X' if case == 'inferred' else 'Futures',
        )
        if case == 'inferred':
            assert projection['market_resolution']['source'] == 'INFERRED_FROM_LEVERAGE'
        elif case == 'ambiguous':
            # A contradictory original revision still protects against an explicit-looking projection.
            revision.raw_text += ' and SPOT'
        elif case == 'disagreement':
            draft.evidence_chain_json = {**draft.evidence_chain_json,
                'semantic_materialization': {**projection, 'image_disagreement': ['market']}}
        else:
            revision.source_edit_date = PUB + M
    assert sig.market.upper() == 'FUTURES'
    signal_id = sig.id
    s.commit()
    service = SimulationCompletionService()
    now = PUB + 3 * M
    assert service.sweep(s, now=now, provider=_Provider([_c(PUB, 5, 6)])) == [
        {'signal_id': signal_id, 'status': 'FAILED', 'new_events': 0}]
    assert not s.query(HistoricalCompletionAttempt).filter_by(signal_id=signal_id).count()
    assert [r.id for r, _, _ in service.open_signals(s, now=now)[0]] == [signal_id]


def test_rejections_do_not_fill_candidate_pool_before_older_retryable_signal(s, monkeypatch):
    import capitalguard.application.services.simulation_completion_service as q9
    from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt

    older = _signal(s, 96)
    newer = [_signal(s, n) for n in (97, 98, 99)]
    now = PUB + 3 * M
    s.add_all([HistoricalCompletionAttempt(signal_id=row.id, attempted_at=now, outcome=q9.ENTRY_REJECTED)
               for row in newer])
    s.commit()
    monkeypatch.setattr(q9, 'CANDIDATE_POOL', len(newer))
    service = q9.SimulationCompletionService()
    assert [r.id for r, _, _ in service.open_signals(s, now=now)[0]] == [older.id]
    provider = _Provider([_c(PUB, 95, 101)])
    assert service.sweep(s, now=now, provider=provider) == [
        {'signal_id': older.id, 'status': 'OPEN', 'new_events': 1}]
    assert len(provider.calls) == 1


@pytest.mark.parametrize('commit_fails', [True, False])
def test_manual_rejection_is_only_acknowledged_after_the_real_commit(factory, monkeypatch, commit_fails):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from sqlalchemy import event
    from sqlalchemy.orm import scoped_session
    from capitalguard.infrastructure.db import uow
    from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt, HistoricalImportBatch
    from capitalguard.interfaces.telegram.historical_forwarding_handler import historical_preview_decision_callback

    with factory() as prep:
        signal, _, _, _, owner = _g5_signal(prep, 1000 + int(commit_fails), 'Futures')
        batch = HistoricalImportBatch(batch_ref='synthetic-q9-button', source_kind='TELEGRAM_FORWARD',
                                     manifest_hash='synthetic-q9-button', requested_by_user_id=owner.id,
                                     metadata_json={'complete_sim_offer': {'signal_id': signal.id}})
        prep.add(batch); prep.flush()
        signal_id, batch_id, owner_id = signal.id, batch.id, owner.id
        prep.commit()
    monkeypatch.setattr(SimulationCompletionService, '_fetch_gap', lambda *_a, **_kw: [_c(PUB, 5, 6)])
    sessions = scoped_session(factory)
    monkeypatch.setattr(uow, 'SessionScoped', sessions)
    if commit_fails:
        @event.listens_for(sessions(), 'before_commit')
        def fail_outer_commit(session):
            if not session.in_nested_transaction():
                raise RuntimeError('synthetic commit failure')

    async def assert_already_persisted(text, *, show_alert):
        assert show_alert and 'رُفضت المحاكاة نهائيًا' in text
        with factory() as reader:
            assert reader.query(HistoricalCompletionAttempt).filter_by(signal_id=signal_id).one().outcome == 'ENTRY_REJECTED'
            assert reader.get(HistoricalImportBatch, batch_id).metadata_json['complete_sim_result']['status'] == 'ENTRY_REJECTED'

    query = SimpleNamespace(data=f'historical-preview:{batch_id}:COMPLETE_SIM',
                            answer=AsyncMock(side_effect=assert_already_persisted))
    error_reply = AsyncMock()
    update = SimpleNamespace(effective_user=None, callback_query=query,
                             effective_message=SimpleNamespace(reply_text=error_reply))
    operation = historical_preview_decision_callback(update, SimpleNamespace(), db_user=SimpleNamespace(id=owner_id))
    if commit_fails:
        with pytest.raises(RuntimeError, match='synthetic commit failure'):
            asyncio.run(operation)
        query.answer.assert_not_awaited()
        error_reply.assert_awaited_once_with(uow.SAFE_FAILURE_TEXT)
    else:
        asyncio.run(operation)
        query.answer.assert_awaited_once()
        error_reply.assert_not_awaited()
    with factory() as reader:
        assert reader.query(HistoricalCompletionAttempt).filter_by(signal_id=signal_id).count() == int(not commit_fails)
        metadata = reader.get(HistoricalImportBatch, batch_id).metadata_json
        assert ('complete_sim_result' in metadata) is not commit_fails
        assert _events(reader, signal_id) == []


def _observed_sweep(s, monkeypatch, service, now, provider):
    from types import SimpleNamespace
    from sqlalchemy.orm import scoped_session
    from capitalguard.application.services import simulation_completion_service as q9
    from capitalguard.infrastructure.db import uow
    from capitalguard.interfaces.telegram import simulation_completion_sweeper as job

    scoped = scoped_session(lambda: s)
    monkeypatch.setattr(uow, 'SessionScoped', scoped)
    monkeypatch.setattr(q9, 'SimulationCompletionService', lambda: SimpleNamespace(
        sweep=lambda session, **kw: service.sweep(session, now=now, provider=provider,
                                                  audit_records=kw['audit_records'])))
    return job._run_cycle()


@pytest.mark.parametrize(('mode', 'proof', 'outcome'), [
    ('explicit', 'PROVEN', 'ENTRY_REJECTED'),
    ('inferred', 'NOT_PROVEN', 'FAILED'),
    ('provider-failure', 'NOT_CHECKED', 'PROVIDER_FAILED'),
    ('no-candle', 'NOT_CHECKED', 'OPEN'),
])
def test_sweep_correlates_selection_and_actual_market_proof_without_raw_content(s, caplog, monkeypatch, mode, proof, outcome):
    import logging
    from capitalguard.application.services import simulation_completion_service as q9
    from capitalguard.interfaces.telegram import simulation_completion_sweeper as job
    from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt

    excluded = _signal(s, 1100)
    if mode in ('explicit', 'inferred'):
        n = 1101 if mode == 'explicit' else 1102
        sig, projection, *_ = _g5_signal(s, n, 'Futures' if mode == 'explicit' else 'Leverage 5X')
        assert projection['market_resolution']['source'] == ('EXPLICIT' if mode == 'explicit' else 'INFERRED_FROM_LEVERAGE')
    else:
        sig = _signal(s, 1103)
    signal_id = sig.id
    now = PUB + 3 * M
    # Mark the older fixture already terminal to cover proving exclusion from the complete picked set.
    s.add(HistoricalCompletionAttempt(signal_id=excluded.id, attempted_at=now, outcome=q9.ENTRY_REJECTED))
    s.commit()
    provider = (_Provider(error=RuntimeError('provider-data-must-stay-private')) if mode == 'provider-failure'
                else _Provider([] if mode == 'no-candle' else [_c(PUB, 5, 6)]))
    with caplog.at_level(logging.INFO, logger=job.cycle_log.name):
        result = _observed_sweep(s, monkeypatch, q9.SimulationCompletionService(clock=lambda: 0.0), now, provider)
    assert [r['status'] for r in result] == [outcome]
    for row in result:
        assert 'explicit_market' not in row  # not a new outward result field
    stage = 'FETCH' if mode == 'provider-failure' else 'COMPLETE'
    records = [record.getMessage() for record in caplog.records if record.name == job.cycle_log.name]
    assert records == [f'q9 selection: round={now.isoformat()} picked={signal_id}',
                       f'q9 evidence: round={now.isoformat()} signal={signal_id} explicit_market={proof} outcome={outcome} '
                       f'stage={stage} fetch_s=0.0 eval_s=0.0']
    assert not _events(s, signal_id)
    assert s.query(HistoricalCompletionAttempt).filter_by(signal_id=signal_id).count() == int(mode == 'explicit')


def test_slow_failing_audit_sink_runs_after_all_candidates_and_advisory_unlock(s, monkeypatch):
    from capitalguard.application.services import simulation_completion_service as q9
    from capitalguard.interfaces.telegram import simulation_completion_sweeper as job

    ids = {_signal(s, 1110).id, _signal(s, 1111).id}
    s.commit()
    elapsed = [0.0]
    observations = []

    def slow_sink(*_message):
        # Advancing by more than the whole round would have starved candidates if still under lock.
        elapsed[0] += q9.ROUND_TIME_CAP_SECONDS + 1
        from capitalguard.infrastructure.db import uow
        outer_closed = not s.in_transaction() and not uow.SessionScoped.registry.has()
        connection = s.get_bind().raw_connection()
        try:
            with connection.cursor() as cursor:
                cursor.execute('SELECT pg_try_advisory_lock(%s)', (q9.SWEEP_ADVISORY_LOCK_KEY,))
                available = cursor.fetchone()[0]
                if available:
                    cursor.execute('SELECT pg_advisory_unlock(%s)', (q9.SWEEP_ADVISORY_LOCK_KEY,))
            observations.append((available, outer_closed))
        finally:
            connection.close()
        raise OSError('synthetic failing sink')

    monkeypatch.setattr(job.cycle_log, 'info', slow_sink)
    now = PUB + 3 * M
    results = _observed_sweep(s, monkeypatch, q9.SimulationCompletionService(clock=lambda: elapsed[0]), now, _Provider([_c(PUB, 95, 101)]))
    assert {out['signal_id'] for out in results} == ids
    assert all(out['status'] == 'OPEN' and out['new_events'] == 1 for out in results)
    assert observations == [(True, True)] * 3
    assert all([event.event_type for event in _events(s, signal_id)] == ['ACTIVATED'] for signal_id in ids)


def test_audit_distinguishes_between_item_deadline_from_completed_item(s, caplog, monkeypatch):
    import logging
    from capitalguard.application.services import simulation_completion_service as q9
    from capitalguard.interfaces.telegram import simulation_completion_sweeper as job
    from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt

    older, newer = _signal(s, 1112), _signal(s, 1113)
    older_id, newer_id = older.id, newer.id
    s.commit()
    # Round start, group boundary, fetch bracket, first item bracket, then expire the budget between items.
    ticks = iter([0.] * 7 + [q9.ROUND_TIME_CAP_SECONDS])
    now = PUB + 3 * M
    with caplog.at_level(logging.INFO, logger=job.cycle_log.name):
        out = _observed_sweep(s, monkeypatch, q9.SimulationCompletionService(clock=lambda: next(ticks)), now, _Provider([_c(PUB, 95, 101)]))
    assert out == [{'signal_id': newer_id, 'status': 'OPEN', 'new_events': 1}]
    assert [m.getMessage() for m in caplog.records if m.name == job.cycle_log.name] == [
        f'q9 selection: round={now.isoformat()} picked={newer_id},{older_id}',
        f'q9 evidence: round={now.isoformat()} signal={newer_id} explicit_market=NOT_CHECKED outcome=OPEN '
        f'stage=COMPLETE fetch_s=0.0 eval_s=0.0',
        f'q9 evidence: round={now.isoformat()} signal={older_id} explicit_market=NOT_CHECKED outcome=DEFERRED_DEADLINE '
        f'stage=COMPLETE fetch_s=0.0 eval_s=0.0 marker=STORED',
    ]
    assert not _events(s, older_id)
    deferrals = s.query(HistoricalCompletionAttempt).filter_by(signal_id=older_id).all()
    assert [r.outcome for r in deferrals] == [q9.LEDGER_DEFERRED]   # durable deferral, not an attempt


@pytest.mark.parametrize('lands', [False, True])
def test_sweep_audit_distinguishes_a_checked_market_from_unconfirmed_commit(s, caplog, monkeypatch, lands):
    import logging
    from capitalguard.application.services import simulation_completion_service as q9
    from capitalguard.interfaces.telegram import simulation_completion_sweeper as job
    from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt

    sig, _, *_ = _g5_signal(s, 1114 + int(lands), 'Futures')
    signal_id = sig.id
    s.commit()
    commit = s.commit

    first_commit = [True]

    def missing_confirmation():
        if not first_commit[0]:
            return commit()  # outer scope cleanup is independent of the per-item exception
        first_commit[0] = False
        if lands:
            commit()
        raise OSError('synthetic commit confirmation lost')

    monkeypatch.setattr(s, 'commit', missing_confirmation)
    now = PUB + 3 * M
    with caplog.at_level(logging.INFO, logger=job.cycle_log.name):
        out = _observed_sweep(s, monkeypatch, q9.SimulationCompletionService(clock=lambda: 0.0), now, _Provider([_c(PUB, 5, 6)]))
    assert out == [{'signal_id': signal_id, 'status': 'FAILED', 'new_events': 0}]
    messages = [r.getMessage() for r in caplog.records if r.name == job.cycle_log.name]
    assert messages[-1] == (f'q9 evidence: round={now.isoformat()} signal={signal_id} explicit_market=PROVEN '
                            f'outcome=COMMIT_UNCONFIRMED stage=COMPLETE fetch_s=0.0 eval_s=0.0')
    assert s.query(HistoricalCompletionAttempt).filter_by(signal_id=signal_id).count() == int(lands)


def test_observations_drain_after_outer_rollback_without_masking_worker_error(s, monkeypatch):
    from capitalguard.application.services import simulation_completion_service as q9
    from capitalguard.infrastructure.db import uow
    from capitalguard.interfaces.telegram import simulation_completion_sweeper as job

    sig = _signal(s, 1116)
    signal_id = sig.id
    s.commit()
    seen = []
    now = PUB + 3 * M

    class InterruptedAfterSelection(q9.SimulationCompletionService):
        def sweep(self, session, *, now, provider=None, audit_records=None):
            # A known completed per-item transaction then an unrelated worker error, with
            # an outer read transaction still open when the error propagates.
            super().sweep(session, now=now, provider=provider, audit_records=audit_records)
            self._events(session, signal_id)
            assert session.in_transaction()
            raise RuntimeError('synthetic worker error')

    def sink(message, *args):
        seen.append((s.in_transaction(), uow.SessionScoped.registry.has(), message % args))
        raise OSError('synthetic sink error')

    monkeypatch.setattr(job.cycle_log, 'info', sink)
    with pytest.raises(RuntimeError, match='synthetic worker error'):
        _observed_sweep(s, monkeypatch, InterruptedAfterSelection(clock=lambda: 0.0), now, _Provider([_c(PUB, 95, 101)]))
    assert seen == [(False, False, f'q9 selection: round={now.isoformat()} picked={signal_id}'),
                    (False, False, f'q9 evidence: round={now.isoformat()} signal={signal_id} explicit_market=NOT_CHECKED '
                     f'outcome=OPEN stage=COMPLETE fetch_s=0.0 eval_s=0.0')]
    assert [e.event_type for e in _events(s, signal_id)] == ['ACTIVATED']


def test_consecutive_round_prioritizes_the_deferred_past_a_provider_group_that_reaches_round_deadline(s):
    from capitalguard.application.services import simulation_completion_service as q9
    from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt

    older, _, *_ = _g5_signal(s, 1150, 'Futures')
    newer = _signal(s, 1151, asset='ETHUSDT')
    btc_id, eth_id = older.id, newer.id
    s.commit()
    now = PUB + 3 * M
    elapsed = [0.]
    calls = []

    class SlowGroup:
        def fetch(self, *, asset, **kwargs):
            calls.append(asset)
            if asset == 'ETHUSDT':
                elapsed[0] += q9.ROUND_TIME_CAP_SECONDS
                # The real paginated client raises at the next-send admission guard.
                raise q9._RoundDeadlineReached()
            return [_c(PUB, 5, 6)], 'synthetic'

    first_evidence = []
    first = q9.SimulationCompletionService(clock=lambda: elapsed[0]).sweep(
        s, now=now, provider=SlowGroup(), audit_records=first_evidence,
    )
    assert first == [] and calls == ['ETHUSDT']
    assert any(msg % tuple(args) == (f'q9 evidence: round={now.isoformat()} signal={btc_id} explicit_market=NOT_CHECKED '
                                     f'outcome=DEFERRED_DEADLINE stage=FETCH fetch_s=60.0 eval_s=0.0 marker=STORED')
               for msg, *args in first_evidence)
    deferrals = s.query(HistoricalCompletionAttempt).all()
    assert [(r.signal_id, r.outcome) for r in deferrals] == [(btc_id, q9.LEDGER_DEFERRED)]

    # Start a new worker, with the same admitted set and unchanged per-round budget.
    next_hour = now + timedelta(hours=1)
    second_evidence = []
    second = q9.SimulationCompletionService(clock=lambda: elapsed[0]).sweep(
        s, now=next_hour, provider=SlowGroup(), audit_records=second_evidence,
    )
    assert calls == ['ETHUSDT', 'BTCUSDT', 'ETHUSDT']
    assert [(row['signal_id'], row['status']) for row in second] == [(btc_id, 'ENTRY_REJECTED')]
    # Admission now leads with the ledgered-deferred signal, ahead of the newer one.
    assert first_evidence[0][-1] == f'{eth_id},{btc_id}'
    assert second_evidence[0][-1] == f'{btc_id},{eth_id}'
    assert any(msg % tuple(args) == (f'q9 evidence: round={next_hour.isoformat()} signal={btc_id} explicit_market=PROVEN '
                                     f'outcome=ENTRY_REJECTED stage=COMPLETE fetch_s=0.0 eval_s=0.0')
               for msg, *args in second_evidence)
    assert not _events(s, btc_id)
    # The slow group consumed both rounds' fetch budgets: observed, but never ledgered,
    # so it cannot keep jumping ahead of signals that never got any budget.
    assert s.query(HistoricalCompletionAttempt).filter_by(signal_id=eth_id).count() == 0


def test_service_order_gives_the_deferred_shared_series_item_first_chance_without_extra_fetch(s):
    from capitalguard.application.services import simulation_completion_service as q9
    from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt

    older, newer = _signal(s, 1152), _signal(s, 1153)
    older_id, newer_id = older.id, newer.id
    s.commit()
    provider = _Provider([_c(PUB, 95, 101)])
    now = PUB + 3 * M
    for start, first_id in [(now, newer_id), (now + timedelta(hours=1), older_id)]:
        # Round start, group boundary, fetch bracket, first item bracket, then the budget between items.
        ticks = iter([0.] * 7 + [q9.ROUND_TIME_CAP_SECONDS])
        out = q9.SimulationCompletionService(clock=lambda: next(ticks)).sweep(s, now=start, provider=provider)
        assert out == [{'signal_id': first_id, 'status': 'OPEN', 'new_events': 1}]
    assert len(provider.calls) == 2  # one grouped fetch per round, just as before
    outcomes = sorted(r.outcome for r in s.query(HistoricalCompletionAttempt).all())
    assert outcomes == [q9.LEDGER_DEFERRED] * 2 + ['OPEN'] * 2   # two real attempts; both deferrals ledgered
    assert all([e.event_type for e in _events(s, signal_id)] == ['ACTIVATED'] for signal_id in (older_id, newer_id))


def test_automatic_sweep_does_not_sleep_past_deadline_on_transport_retry(s, monkeypatch):
    import requests
    from capitalguard.application.services import simulation_completion_service as q9
    from capitalguard.infrastructure.db.models import HistoricalCompletionAttempt
    from capitalguard.infrastructure.market import binance_client as binance

    later, _, *_ = _g5_signal(s, 1154, 'Futures')
    early = _signal(s, 1155, asset='ETHUSDT')
    later_id, early_id = later.id, early.id
    s.commit()
    now = PUB + 3 * M
    elapsed, calls, sleeps = [0.], [], []
    monkeypatch.setattr(binance.BinanceClient, '_gate_check', lambda *_: None)
    monkeypatch.setattr(binance.BinanceClient, '_retry_delay', staticmethod(lambda *_: 0.5))

    def sleep(delay):
        sleeps.append(delay)
        elapsed[0] += delay

    class Response:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return [[int((PUB + j * M).timestamp() * 1000), '5', '6', '5', '6', '1'] for j in range(4)]

    def get(_endpoint, *, params, timeout):
        calls.append(params['symbol'])
        if params['symbol'] == 'ETHUSDT':
            elapsed[0] = q9.ROUND_TIME_CAP_SECONDS - 0.25
            raise requests.Timeout('synthetic transport timeout')
        return Response()

    monkeypatch.setattr(binance.requests, 'get', get)
    monkeypatch.setattr(binance.time, 'sleep', sleep)
    audit = []
    results = q9.SimulationCompletionService(clock=lambda: elapsed[0]).sweep(s, now=now, audit_records=audit)
    assert calls == ['ETHUSDT', 'BTCUSDT'] and sleeps == []
    assert [(r['signal_id'], r['status']) for r in results] == [(later_id, 'ENTRY_REJECTED')]
    assert not _events(s, early_id)
    assert [msg % tuple(args) for msg, *args in audit] == [
        f'q9 selection: round={now.isoformat()} picked={early_id},{later_id}',
        f'q9 evidence: round={now.isoformat()} signal={early_id} explicit_market=NOT_CHECKED '
        f'outcome=TRANSPORT_RETRY_DEFERRED stage=FETCH fetch_s=59.8 eval_s=0.0 marker=STORED',
        f'q9 evidence: round={now.isoformat()} signal={later_id} explicit_market=PROVEN '
        f'outcome=ENTRY_REJECTED stage=COMPLETE fetch_s=59.8 eval_s=0.0',
    ]
    early_rows = s.query(HistoricalCompletionAttempt).filter_by(signal_id=early_id).all()
    assert [r.outcome for r in early_rows] == [q9.LEDGER_RETRY_DEFERRED]   # durable, still not an attempt
