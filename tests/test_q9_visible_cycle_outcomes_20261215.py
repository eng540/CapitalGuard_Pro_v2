import asyncio
import logging

from capitalguard.interfaces.telegram import simulation_completion_sweeper as sweep


def test_counts_only_summary_is_visible_under_uvicorn_log_configuration(monkeypatch, caplog):
    from uvicorn.config import LOGGING_CONFIG

    # Reproduce the serving logger levels without replacing pytest's capture.
    root = logging.getLogger()
    server = logging.getLogger('uvicorn.error')
    monkeypatch.setattr(root, 'level', logging.WARNING)
    monkeypatch.setattr(server, 'level', getattr(logging, LOGGING_CONFIG["loggers"]["uvicorn.error"]["level"]))
    monkeypatch.setattr(sweep, '_run_cycle', lambda: [
        {'signal_id': 487, 'status': 'FAILED', 'new_events': 0},
        {'signal_id': 321, 'status': 'CLOSED', 'new_events': 2},
        {'signal_id': 444, 'status': 'OPEN', 'new_events': 1},
    ])
    assert not sweep.log.isEnabledFor(logging.INFO)
    assert sweep.cycle_log.isEnabledFor(logging.INFO)
    asyncio.run(sweep.simulation_completion_sweep_callback(None))
    messages = [r.getMessage() for r in caplog.records if r.name == sweep.cycle_log.name]
    assert messages == ['q9 cycle finished: attempted=3 closed=1 new_events=3 failed=1']
    assert root.level == logging.WARNING


def test_failed_cycle_does_not_claim_a_success_summary(monkeypatch, caplog):
    def reject():
        raise ValueError('secret detail from provider')

    monkeypatch.setattr(sweep, '_run_cycle', reject)
    asyncio.run(sweep.simulation_completion_sweep_callback(None))
    assert 'ValueError' in caplog.text
    assert 'q9 cycle finished' not in caplog.text
    assert 'secret detail' not in caplog.text
