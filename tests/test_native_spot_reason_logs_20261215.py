import logging
import re
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import SQLAlchemyError

from capitalguard.application.services.native_stage_b_spot_live import LiveSpotEvidenceOwner
from capitalguard.infrastructure.db.native_spot_probe_gate import PostgresSpotProbeGate, log


@pytest.mark.parametrize('fault,expected,matched', [
    ('no_match', 'committed_no_match', False), ('match', 'committed_match', True),
    ('sql', 'sql_failed_before_commit', False), ('commit', 'commit_unconfirmed', False),
])
def test_gate_keeps_its_contract_and_logs_fixed_claim_results(caplog, fault, expected, matched):
    conn = MagicMock()
    conn.execute.return_value.scalar_one_or_none.return_value = 1 if fault != 'no_match' else None
    if fault == 'sql':
        conn.execute.side_effect = SQLAlchemyError('sensitive raw details')

    @contextmanager
    def tx():
        yield conn
        if fault == 'commit':
            raise SQLAlchemyError('sensitive commit details')

    gate = PostgresSpotProbeGate(SimpleNamespace(dialect=SimpleNamespace(name='postgresql'), begin=tx))
    with caplog.at_level(logging.INFO, logger=log.name):
        assert (gate.claim() is not None) is matched
        assert (gate.claim() is not None) is matched
    rows = [r.getMessage() for r in caplog.records if r.name == log.name]
    assert rows[:-1] == [
        f'native_spot gate operation=claim outcome={expected}',
        *(['native_spot gate operation=post_nonmatch_snapshot outcome=row_missing'] if fault == 'no_match' else []),
    ]
    snapshot = 'row_missing' if fault == 'no_match' else 'not_sampled'
    assert re.fullmatch(fr'native_spot gate operation=claim_check outcome={expected} snapshot={snapshot} '
                        r'checked_at=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}\+00:00', rows[-1])
    assert 'sensitive' not in caplog.text


@pytest.mark.parametrize('claim_method,periodic_operation', [
    ('claim', 'claim_check'), ('claim_writer', 'writer_claim_check'),
])
def test_periodic_log_sink_failure_keeps_successful_gate_claim(monkeypatch, caplog, claim_method, periodic_operation):
    conn = MagicMock()
    conn.execute.return_value.scalar_one_or_none.return_value = 1

    @contextmanager
    def tx():
        yield conn

    attempted = []

    def bad_periodic_sink(template, *args):
        if f'operation={periodic_operation} ' in template:
            attempted.append(True)
            raise OSError('fixture log sink unavailable')

    gate = PostgresSpotProbeGate(SimpleNamespace(dialect=SimpleNamespace(name='postgresql'), begin=tx))
    monkeypatch.setattr(log, 'info', bad_periodic_sink)
    claim = getattr(gate, claim_method)
    with caplog.at_level(logging.DEBUG, logger=log.name):
        assert claim() is not None
        assert claim() is not None
    assert len(attempted) == 1
    assert [record.getMessage() for record in caplog.records if record.name == log.name] == [
        'swallowed exception at native_spot_probe_gate:claim_check_log: OSError',
    ]
    assert all(record.exc_info is None for record in caplog.records)
    assert 'fixture log sink unavailable' not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize('fault,expected', [
    ('claim', 'claim_not_confirmed'), ('snapshot', 'snapshot_sql_failed'),
    ('begin', 'observation_start_not_confirmed'), ('local', 'local_retry_wait'),
])
async def test_pre_attempt_refusals_cannot_contact_venue_or_change_counters(caplog, fault, expected):
    gate = SimpleNamespace(claim=MagicMock(return_value=None if fault == 'claim' else 'private-token'),
                           finish=MagicMock(return_value=True), begin_observation=MagicMock(return_value=False))
    snap = MagicMock(return_value=())
    if fault == 'snapshot':
        snap.side_effect = SQLAlchemyError('private context')
    owner = LiveSpotEvidenceOwner(gate, SimpleNamespace(snapshot=snap))
    owner._observe = AsyncMock()
    if fault == 'local':
        owner._retry_not_before = float('inf')
    with caplog.at_level(logging.INFO, logger=log.name):
        assert await owner.probe_once(None) is False
        assert await owner.probe_once(None) is False
    owner._observe.assert_not_awaited()
    assert owner.diagnostics()['native_spot_probe_attempts'] == 0
    assert [r.getMessage() for r in caplog.records if r.name == log.name] == [f'native_spot probe outcome={expected}']
    assert gate.finish.call_count == (2 if fault == 'snapshot' else 0)
    assert gate.begin_observation.call_count == (2 if fault == 'begin' else 0)
