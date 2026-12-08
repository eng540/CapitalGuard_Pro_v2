"""Live defect repro (items 19/20): a re-forward of an already simulated post goes through the DUPLICATE path of
auto_progress_canonical_batch. Its progress item carries the run id but not the run's coverage end, so the Follow offer stored
coverage_end=None and the press adopted nothing. Real batch, real receipts, real run row."""
from datetime import timedelta

from tests.test_duplicate_card_keeps_stored_data_20261130 import _duplicate
from tests.test_historical_forwarding_auto_progression import (FakeProvider, HistoricalForwardingService, SOURCE_TIME, _auto_batch, _candles)
from capitalguard.interfaces.telegram import historical_forwarding_handler as h


def test_the_duplicate_path_item_lacks_coverage_end_and_the_offer_recovers_it(db_session):
    batch, receipt, _, _ = _auto_batch(db_session, raw_text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    svc = HistoricalForwardingService()
    first = svc.auto_progress_canonical_batch(db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3,
                                              provider=FakeProvider(_candles(high=105)))
    dup = _duplicate(db_session, batch)
    res = svc.auto_progress_canonical_batch(db_session, batch_id=dup.batch_id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3,
                                            provider=FakeProvider(_candles(high=105)))
    item = (res.get("items") or [None])[0]
    assert item is not None, (first.get("status"), res)
    assert item.get("duplicate") is True or item.get("recovered_from_db") is True
    assert not item.get("coverage_end")                      # the defect: the item has no coverage end
    run = h._run_for_offer(db_session, item)
    assert run["replay_run_id"] is not None and run["coverage_end"] is not None and run["signal_id"] is not None
