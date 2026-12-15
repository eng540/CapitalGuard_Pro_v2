"""Log-only Spot correlation, with no network or persistent state."""
import asyncio
import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from capitalguard.application.services.native_stage_b_spot_live import LiveSpotEvidenceOwner, _log


@pytest.mark.asyncio
@pytest.mark.parametrize('sample,finish_ok,expected_match,result,finish', [
    ('match', True, True, 'page_verified', 'confirmed'),
    ('unverified', True, False, 'page_unverified', 'confirmed'),
    ('match', False, False, 'page_verified', 'unconfirmed'),
    ('timeout', True, False, 'observation_unconfirmed', 'not_attempted'),
    ('throttle', True, False, 'provider_throttled', 'confirmed'),
    ('throttle_unknown', True, False, 'provider_throttled', 'not_attempted'),
    ('reject', True, False, 'provider_rejected', 'confirmed'),
])
async def test_counted_outcome_correlates_only_after_original_counter_update(
        caplog, sample, finish_ok, expected_match, result, finish):
    gate = SimpleNamespace(claim=MagicMock(return_value='claim-must-not-appear'),
                           begin_observation=MagicMock(return_value=True), finish=MagicMock(return_value=finish_ok))
    owner = LiveSpotEvidenceOwner(gate)
    req = httpx.Request('GET', 'https://provider-data-must-not-appear.invalid/')
    response = httpx.Response(403 if sample == 'reject' else 429, request=req,
                              headers={} if sample == 'throttle_unknown' else {'Retry-After': '75'})
    error = httpx.HTTPStatusError('exception-data-must-not-appear', request=req, response=response)
    owner._observe = AsyncMock(return_value=('payload-must-not-appear',) if sample == 'match' else None)
    if sample == 'timeout':
        owner._observe.side_effect = TimeoutError('exception-data-must-not-appear')
    elif sample in ('throttle', 'throttle_unknown', 'reject'):
        owner._observe.side_effect = error
    # A refused claim before and after the counted call consumes no ordinal.
    with caplog.at_level(logging.INFO, logger=_log.name):
        gate.claim.return_value = None
        assert await owner.probe_once(None) is False
        assert owner.diagnostics()['native_spot_probe_attempts'] == 0
        gate.claim.return_value = 'claim-must-not-appear'
        assert await owner.probe_once(None) is expected_match
        gate.claim.return_value = None
        assert await owner.probe_once(None) is False
    rows = [r.getMessage() for r in caplog.records if r.name == _log.name and 'observation ' in r.getMessage()]
    assert len(rows) == 2
    start = re.fullmatch(r'native_spot observation started epoch=([a-f0-9]{16}) seq=1', rows[0])
    assert start is not None
    receipt = ('unconfirmed' if sample == 'timeout' else
               'rest_rejected' if sample in ('throttle', 'throttle_unknown', 'reject') else 'not_observed')
    assert rows[1] == (f'native_spot observation counted epoch={start[1]} seq=1 attempt=1 '
                       f'match={int(expected_match)} result={result} finish={finish} '
                       f'receipt={receipt} '
                       'coverage=not_observed entry_match=not_observed write=not_observed')
    assert owner.diagnostics()['native_spot_probe_attempts'] == 1
    assert owner.diagnostics()['native_spot_probe_matches'] == int(expected_match)
    assert 'must-not-appear' not in caplog.text
    if finish == 'not_attempted':
        gate.finish.assert_not_called()
    else:
        gate.finish.assert_called_once_with('claim-must-not-appear', 75 if sample == 'throttle' else 60)
    owner._observe.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_observation_never_claims_count_and_sequence_is_not_reused(caplog):
    gate = SimpleNamespace(claim=MagicMock(return_value='private-claim'), begin_observation=MagicMock(return_value=True),
                           finish=MagicMock(return_value=True))
    owner = LiveSpotEvidenceOwner(gate)
    owner._observe = AsyncMock(side_effect=asyncio.CancelledError)
    with caplog.at_level(logging.INFO, logger=_log.name):
        with pytest.raises(asyncio.CancelledError):
            await owner.probe_once(None)
        assert owner.diagnostics()['native_spot_probe_attempts'] == 0
        gate.finish.assert_not_called()
        owner._observe = AsyncMock(return_value=(1, 2))
        assert await owner.probe_once(None) is True
    rows = [r.getMessage() for r in caplog.records if r.name == _log.name and 'observation ' in r.getMessage()]
    assert len(rows) == 3
    assert rows[0].endswith('seq=1') and rows[1].endswith('seq=2')
    assert 'seq=2 attempt=1 match=1 result=page_verified finish=confirmed' in rows[2]
    assert 'private-claim' not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize('fault', ['logging_sink', 'epoch_source'])
async def test_observability_failure_cannot_change_gate_or_diagnostics(monkeypatch, fault):
    from capitalguard.application.services import native_stage_b_spot_live as live

    gate = MagicMock()
    gate.claim.return_value = 'private-claim'
    gate.begin_observation.return_value = True
    gate.finish.return_value = True
    seen = []

    def report(message, *args):
        if message.startswith('native_spot observation '):
            seen.append(message.split()[2])
            raise OSError('synthetic log sink fault')

    monkeypatch.setattr(live._log, 'info', report)
    if fault == 'epoch_source':
        monkeypatch.setattr(live, 'token_hex', MagicMock(side_effect=OSError('synthetic entropy fault')))
    owner = LiveSpotEvidenceOwner(gate)
    owner._observe = AsyncMock(return_value=(1, 2))
    assert await owner.probe_once(None) is True
    assert [c[0] for c in gate.method_calls] == ['claim', 'begin_observation', 'finish']
    gate.finish.assert_called_once_with('private-claim', 60)
    owner._observe.assert_awaited_once()
    stats = owner.diagnostics()
    assert stats['native_spot_probe_attempts'] == stats['native_spot_probe_matches'] == 1
    assert stats['native_spot_transport_verified'] is True
    assert stats['native_spot_acceptance_order_verified'] is False
    assert seen == (['started', 'counted'] if fault == 'logging_sink' else [])


def test_branch_summary_is_bounded_and_does_not_mix_candidate_outcomes():
    from capitalguard.application.services.native_stage_b_spot_trace import Coverage, Match, ProbeTrace, Receipt, Write

    singleton = ProbeTrace(((94556, 'fixture-private-revision'),))
    many = ProbeTrace(((94556, 'fixture-private-revision'), (94557, 'other-private-revision')))
    for _ in range(50):
        for trace in (singleton, many):
            trace.note(Receipt.VERIFIED)
            trace.note(Coverage.FENCE_COMMITTED)
            trace.note(Match.ORDERED_CROSS_STAGED)
            trace.note(Write.ACTIVATION_COMMIT_CONFIRMED)
            trace.note('private-raw-payload')
    assert singleton.summary() == ('verified', 'fence_committed', 'ordered_cross_staged', 'activation_commit_confirmed')
    assert many.summary() == ('verified', 'multi_candidate', 'multi_candidate', 'multi_candidate')
