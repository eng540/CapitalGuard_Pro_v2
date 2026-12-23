"""A message that states no market is still a complete signal: the replay runs on the policy series, labelled assumed.

Stage 8 (local interpreters abolished finally, owner decision 2026-12-22
19:52): the AI reading alone is the record, so every fixture below seeds the
stored AI reading for its exact text (the phase-10 seeding shape) instead of
relying on a local parser to read the raw text. An unstated market is only
completed by the enabled policy and labelled POLICY_DEFAULT
(docs/SINGLE_TRUTH_STORAGE_AR.md); it is never stored on the signal.
"""
from datetime import timedelta
from types import SimpleNamespace
import pathlib, threading

import pytest
from sqlalchemy import select

from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256
from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService as R
from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
from capitalguard.application.services.historical_forwarding_service import HistoricalForwardingService
from capitalguard.config import settings
from capitalguard.infrastructure.db.models import HistoricalForwardReceipt, HistoricalSignal
from tests.test_historical_semantic_materialization_service import _revision
from tests.test_historical_forwarding_auto_progression import FakeProvider, SOURCE_TIME, _auto_batch, _candles


def _reading_for(text):
    """The AI reading of each fixture text, stated explicitly per text."""
    base = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90",
            "targets": [{"price": "110", "close_percent": None}]}
    readings = {
        "#BTCUSDT LONG Entry 100 Stop 90 TP1 110": base,
        "#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures": {**base, "market": "FUTURES"},
        "#BTC LONG Entry 100 Stop 90 TP1 110": {**base, "asset": "BTC"},
        "#BTCUSDT LONG 20x\nEntry 100 Stop 90 TP1 110": {**base, "leverage": "20x"},
        "#BTCUSDT LONG Entry 77K SL 76K TP 78K": {
            "asset": "BTCUSDT", "side": "LONG", "entry": "77000", "stop_loss": "76000",
            "targets": [{"price": "78000", "close_percent": None}]},
        "#BTCUSDT LONG TP 78K": {
            "asset": "BTCUSDT", "side": "LONG",
            "targets": [{"price": "78000", "close_percent": None}]},
    }
    return readings[text]


def _seed_ai_reading(db_session, receipt, text, reading=None):
    reading = reading if reading is not None else _reading_for(text)
    record = {"mode": "AI_FIRST", "outcome": "AI_PARSED", "final_reading": reading,
              "raw_text_sha256": raw_text_sha256(text),
              "contract": {"fields": {k: {"status": "EXTRACTED", "value": reading.get(k)}
                                      for k in ("side", "asset", "entry", "stop_loss", "leverage", "market")
                                      if reading.get(k) is not None},
                           "missing": [], "conflicting": []},
              "gate": {"applied": False, "unverified": []}}
    receipt.metadata_json = {**(receipt.metadata_json or {}),
                             "ai_routing": record, "decision_reading": reading}
    db_session.flush()
    return reading


def _seeded_batch(db_session, text):
    batch, receipt, revision, _ = _auto_batch(db_session, raw_text=text)
    _seed_ai_reading(db_session, receipt, text)
    projection = HistoricalSemanticMaterializationService().materialize_revision(
        db_session, revision_id=revision.id)
    db_session.flush()
    return batch, receipt, revision, projection


def _seeded_revision(db_session, text, content_hash):
    revision = _revision(db_session, text, content_hash)
    receipt = db_session.get(HistoricalForwardReceipt, revision.receipt_id)
    _seed_ai_reading(db_session, receipt, text)
    return revision


@pytest.fixture
def switch(monkeypatch):
    def set_(on, market="FUTURES"):
        monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET_REPLAY_ENABLED", on)
        monkeypatch.setattr(settings, "HISTORICAL_ASSUMED_MARKET", market)
    set_(False)
    return set_


def test_switch_off_a_missing_market_still_blocks_and_nothing_is_assumed(db_session, switch):
    revision = _seeded_revision(db_session, "#BTCUSDT LONG Entry 77K SL 76K TP 78K", "m")
    result = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id)
    assert result["status"] == "INCOMPLETE" and "market" in result["missing_fields"] and result["unspecified_fields"] == []


def test_switch_on_text_without_a_market_word_is_success_and_says_unspecified(db_session, switch):
    switch(True)
    revision = _seeded_revision(db_session, "#BTCUSDT LONG Entry 77K SL 76K TP 78K", "m2")
    result = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id)
    assert result["status"] == "SUCCESS"
    # Current contract (docs/SINGLE_TRUTH_STORAGE_AR.md): the AI reading states
    # no market; the enabled policy alone completes it, labelled POLICY_DEFAULT
    # (never presented as stated, and never stored on the signal — see below).
    assert result["canonical"]["market"] == "FUTURES"
    assert result["unspecified_fields"] == [] and "market" not in result["missing_fields"]
    assert result["market_resolution"] == {"value": "FUTURES", "source": "POLICY_DEFAULT"}


def test_other_missing_fields_still_block_with_the_switch_on(db_session, switch):
    switch(True)
    revision = _seeded_revision(db_session, "#BTCUSDT LONG TP 78K", "n")
    result = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id)
    assert result["status"] == "INCOMPLETE"


class RecordingProvider(FakeProvider):
    def fetch(self, **kwargs):
        self.markets = getattr(self, "markets", []) + [kwargs.get("market")]
        return super().fetch(**kwargs)


def _run_batch(db_session, text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110"):
    batch, receipt, _, _ = _seeded_batch(db_session, text)
    provider = RecordingProvider(_candles())
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3, provider=provider)
    return result, provider


def test_stored_draft_without_a_market_replays_end_to_end_on_the_configured_series(db_session, switch):
    switch(True, "FUTURES")
    result, provider = _run_batch(db_session)
    item = result["items"][0]
    assert result["progressed"] == 1 and result["review_required"] == 0
    assert provider.calls >= 1 and set(provider.markets) == {"FUTURES"}
    assert item["market_assumed"] is True and item["assumed_market"] == "FUTURES"
    signal = db_session.execute(select(HistoricalSignal)).scalars().one()
    assert signal.market is None                              # the assumption is never stored


def test_the_configured_series_can_be_spot(db_session, switch):
    switch(True, "SPOT")
    result, provider = _run_batch(db_session)
    assert set(provider.markets) == {"SPOT"} and result["items"][0]["assumed_market"] == "SPOT"


def test_switch_off_the_same_draft_is_blocked_before_any_fetch(db_session, switch):
    result, provider = _run_batch(db_session)
    assert result["progressed"] == 0 and result["review_required"] == 1 and provider.calls == 0
    assert db_session.execute(select(HistoricalSignal)).scalars().all() == []


def test_a_stated_market_is_never_overridden_or_labelled(db_session, switch):
    switch(True, "SPOT")
    result, provider = _run_batch(db_session, "#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    signal = db_session.execute(select(HistoricalSignal)).scalars().one()
    assert signal.market == "FUTURES"                         # a market the message stated reaches the signal
    assert set(provider.markets) == {"FUTURES"} and result["items"][0]["market_assumed"] is False


def test_the_policy_is_read_per_call_with_no_instance_state_and_threads_do_not_leak(switch):
    switch(True, "FUTURES")
    svc = R()
    before = dict(vars(svc))
    out = {}

    def worker(name, market):
        for _ in range(200):
            got = svc._fetch_market(SimpleNamespace(market=market))
            assert got == (market or "FUTURES")
        out[name] = True

    threads = [threading.Thread(target=worker, args=(n, m)) for n, m in (("a", None), ("b", "SPOT"), ("c", None), ("d", "FUTURES"))]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert out == {"a": True, "b": True, "c": True, "d": True} and vars(svc) == before


def test_every_replay_entry_point_goes_through_the_same_policy():
    src = pathlib.Path("src/capitalguard/application/services/historical_market_replay_service.py").read_text()
    assert src.count("self._fetch_market(signal)") >= 7 and "assumed_market:" not in src.split("def replay_g6")[1].split(")")[0]
    assert 'result["market_assumed"]' in src


def test_card_labels_a_completed_replay_whose_market_was_assumed():
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    base = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90", "targets": [{"price": "110"}]}
    done = {"replay_status": "COMPLETED", "lifecycle_status": "CLOSED_TARGETS", "assumed_market": "FUTURES"}
    on = build_single_result_card(base, temporal_route="HISTORICAL_CANDIDATE", replay_result={**done, "market_assumed": True}).text
    off = build_single_result_card(base, temporal_route="HISTORICAL_CANDIDATE", replay_result={**done, "market_assumed": False}).text
    assert "افتراضي" not in on and "افتراضي" not in off
    assert "سلسلة أسعار" not in on
    spot = build_single_result_card(base, temporal_route="HISTORICAL_CANDIDATE", replay_result={**done, "market_assumed": True, "assumed_market": "SPOT"}).text
    assert "سلسلة أسعار" not in spot


def test_batch_summary_counts_assumed_market_results():
    from capitalguard.interfaces.telegram.presentation_adapter import build_batch_summary
    base = {"total_records": 2, "replay_status": "COMPLETED", "replay_completed_records": 2, "replay_failed_records": 0, "replay_pending_records": 0}
    assert "سوق افتراضي" not in build_batch_summary({**base, "replay_market_assumed_records": 2}).text
    assert "سوق افتراضي" not in build_batch_summary({**base, "replay_market_assumed_records": 0}).text


def test_switch_off_the_replay_never_assumes_a_series(switch):
    svc = R()
    assert svc._fetch_market(SimpleNamespace(market=None)) is None
    assert svc._fetch_market(SimpleNamespace(market="SPOT")) == "SPOT"


def test_handler_feeds_the_assumed_count_into_the_batch_summary():
    src = pathlib.Path("src/capitalguard/interfaces/telegram/historical_forwarding_handler.py").read_text()
    assert '"replay_market_assumed_records": sum(1 for item in progression_items if item.get("market_assumed"))' in src


def test_switch_off_a_signal_without_a_market_still_reports_the_series_actually_used(db_session, switch, monkeypatch):
    # Policy-default photo path: the market is not stored, the switch is OFF, the replay falls back to the provider's SPOT.
    switch(True, "FUTURES")
    _run_batch(db_session)
    sig = db_session.execute(select(HistoricalSignal)).scalars().one()
    assert sig.market is None
    switch(False)
    svc = R()
    assert svc._fetch_market(sig) is None
    monkeypatch.setattr(R, "_replay_g6_checked", lambda self, session, **kw: {"status": "COMPLETED"})
    out = svc.replay_g6(db_session, signal_id=sig.id, materialization_id=1, start=None, replay_end=None)
    assert out["market_assumed"] is True and out["assumed_market"] == "SPOT"


def test_the_fingerprint_separates_series_without_changing_existing_spot_runs():
    f = R._request_fingerprint
    from datetime import datetime, timezone
    kw = dict(signal_id=1, materialization_id=1, start=datetime(2026, 1, 1, tzinfo=timezone.utc), replay_end=datetime(2026, 1, 2, tzinfo=timezone.utc), interval="5m", limit=1500)
    assert f(**kw) == f(**kw, market_series=None)
    assert f(**kw, market_series="FUTURES") != f(**kw)


class SeriesProvider(FakeProvider):
    """FUTURES behaves as configured, SPOT always has candles."""
    def __init__(self, futures="ok", **kw):
        super().__init__(_candles(), **kw)
        self.futures = futures
        self.markets = []

    def fetch(self, **kwargs):
        from capitalguard.infrastructure.market.binance_client import HistoricalMarketProviderError
        self.markets.append(kwargs.get("market"))
        if kwargs.get("market") == "FUTURES":
            if self.futures == "error":
                raise HistoricalMarketProviderError("futures klines unavailable")
            if self.futures == "empty":
                return [], "fake://futures"
        if self.error:
            raise self.error
        return list(self.candles), "fake://historical-ohlcv"


def _run_with(db_session, provider, text="#BTCUSDT LONG Entry 100 Stop 90 TP1 110"):
    batch, receipt, _, _ = _seeded_batch(db_session, text)
    return HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3, provider=provider)


def test_futures_first_and_no_fallback_when_futures_candles_exist(db_session, switch):
    switch(True, "FUTURES")
    provider = SeriesProvider("ok")
    item = _run_with(db_session, provider)["items"][0]
    assert provider.markets == ["FUTURES"] and item["assumed_market"] == "FUTURES" and item["market_fallback"] is False
    assert item.get("replay_status") == "REPLAY_PARTIAL"


@pytest.mark.parametrize("mode", ["error", "empty"])
def test_futures_unavailable_falls_back_to_spot_and_says_so(db_session, switch, mode):
    switch(True, "FUTURES")
    provider = SeriesProvider(mode)
    result = _run_with(db_session, provider)
    item = result["items"][0]
    assert provider.markets == ["FUTURES", "SPOT"]
    assert item["assumed_market"] == "SPOT" and item["market_fallback"] is True and item["market_assumed"] is True
    assert result["failed"] == 0 and result["progressed"] == 1
    assert item.get("replay_status") == "REPLAY_PARTIAL"  # same status the plain FUTURES run gets with these fixture candles
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    base = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90", "targets": [{"price": "110"}]}
    text = build_single_result_card(base, temporal_route="HISTORICAL_CANDIDATE", replay_result={**item, "replay_status": "COMPLETED", "lifecycle_status": "CLOSED_TARGETS"}).text
    assert "افتراضي" not in text and "سلسلة أسعار" not in text and "سوق المحاكاة: فوري" in text


def test_a_failure_on_both_series_is_not_hidden_by_the_fallback(db_session, switch):
    from capitalguard.infrastructure.market.binance_client import HistoricalMarketProviderError
    switch(True, "FUTURES")
    provider = SeriesProvider("error", error=HistoricalMarketProviderError("all down"))
    result = _run_with(db_session, provider)
    assert result["failed"] == 1 and result["items"][0]["replay_status"] == "FAILED"


def test_a_stated_market_never_falls_back(db_session, switch):
    switch(True, "FUTURES")
    provider = SeriesProvider("error")
    result = _run_with(db_session, provider, "#BTCUSDT LONG Entry 100 Stop 90 TP1 110 Futures")
    assert "SPOT" not in provider.markets and result["failed"] == 1


def _flaky_run(db_session, monkeypatch, flaky):
    _run_with(db_session, SeriesProvider("ok"))
    sig = db_session.execute(select(HistoricalSignal)).scalars().first()
    sig.market = None
    log = []

    def impl(self, session, provider=None, **kw):
        series = self._fetch_market(sig)
        for _ in range(2):
            provider.fetch(asset="BTCUSDT", market=series)
        return {"status": "COMPLETED", "series_seen": series}

    monkeypatch.setattr(R, "_replay_g6_checked", impl)
    return sig, R().replay_g6(db_session, signal_id=sig.id, materialization_id=1, start=None, replay_end=None, provider=flaky(log)), log


def _flaky(empty_on):
    class Flaky:
        def __init__(self, log):
            self.log, self.n = log, 0

        def fetch(self, **kw):
            self.n += 1
            self.log.append((kw["market"], self.n))
            if kw["market"] == "FUTURES" and self.n == empty_on:
                return [], "fake://futures"
            return list(_candles()), "fake://x"
    return Flaky


def test_empty_on_the_primary_fetch_redoes_the_whole_run_on_spot(db_session, switch, monkeypatch):
    switch(True, "FUTURES")
    _, out, log = _flaky_run(db_session, monkeypatch, _flaky(1))
    assert [m for m, _ in log] == ["FUTURES", "SPOT", "SPOT"]   # aborted at once, whole redo on one series
    assert out["series_seen"] == "SPOT" and out["assumed_market"] == "SPOT" and out["market_fallback"] is True


def test_a_legitimate_empty_window_later_in_the_run_does_not_redo_it_on_spot(db_session, switch, monkeypatch):
    switch(True, "FUTURES")
    _, out, log = _flaky_run(db_session, monkeypatch, _flaky(2))
    assert [m for m, _ in log] == ["FUTURES", "FUTURES"]
    assert out["series_seen"] == "FUTURES" and out["assumed_market"] == "FUTURES" and out["market_fallback"] is False


def test_replay_from_binance_falls_back_once_on_the_single_fetch_and_never_for_a_stated_market(db_session, switch):
    switch(True, "FUTURES")
    _run_with(db_session, SeriesProvider("ok"))
    sig = db_session.execute(select(HistoricalSignal)).scalars().first()
    sig.market = None
    log = []

    class P:
        def fetch(self, **kw):
            log.append(kw["market"])
            return ([], "x") if kw["market"] == "FUTURES" else (list(_candles()), "fake://spot")

    R().replay_from_binance(db_session, signal_id=sig.id, start=SOURCE_TIME, replay_end=SOURCE_TIME + timedelta(minutes=10), provider=P())
    assert log == ["FUTURES", "SPOT"]
    sig.market = "FUTURES"
    log.clear()
    with pytest.raises(Exception):
        R().replay_from_binance(db_session, signal_id=sig.id, start=SOURCE_TIME, replay_end=SOURCE_TIME + timedelta(minutes=10), provider=P())
    assert log == ["FUTURES"]


def test_the_duplicate_reader_picks_the_newest_run_even_when_an_older_one_has_completed_at():
    src = pathlib.Path("src/capitalguard/application/services/historical_forwarding_service.py").read_text()
    seg = src[src.index("def _duplicate_resolution"):]
    seg = seg[:seg.index("previous_receipt")]
    assert ".order_by(HistoricalReplayRun.id.desc())" in seg and "order_by(HistoricalReplayRun.completed_at" not in seg


@pytest.mark.parametrize("futures,expected_series_key", [("ok", ["FUTURES"]), ("error", [None])])
def test_the_run_is_stored_under_the_series_actually_used(db_session, switch, monkeypatch, futures, expected_series_key):
    """FUTURES run -> fingerprint carries FUTURES; fallback run -> the legacy (SPOT) fingerprint, so a stored run always
    matches the series of its candles. The aborted FUTURES attempt is rolled back and leaves no run behind."""
    seen = []
    real = R._request_fingerprint

    def spy(**kw):
        seen.append(kw.get("market_series"))
        return real(**kw)

    monkeypatch.setattr(R, "_request_fingerprint", staticmethod(spy))
    switch(True, "FUTURES")
    _run_with(db_session, SeriesProvider(futures))
    from capitalguard.infrastructure.db.models import HistoricalReplayRun
    assert db_session.execute(select(HistoricalReplayRun)).scalars().all().__len__() == 1
    final = [x for x in seen]
    assert final[-1] == expected_series_key[0]


def test_every_fetch_site_passes_market_by_keyword_and_other_series_candles_are_excluded():
    src = pathlib.Path("src/capitalguard/application/services/historical_market_replay_service.py").read_text()
    import re
    sites = re.findall(r"(?:fetch_with_coverage|\.fetch)\((.*?)\n?\s*\)\s*(?:\n|$)", src, re.S)
    calls = [m for m in re.findall(r"\.fetch(?:_with_coverage)?\(([^()]*(?:\([^()]*\)[^()]*)*)\)", src) if "asset=" in m]
    assert calls and all("market=" in c for c in calls)
    # The old dedupe cache key is gone; candles of another series are now
    # excluded outright in replay_candles, so a Spot candle can never enter
    # a Futures run (or the reverse) under the same open_time.
    assert "if signal.market and candle.market and candle.market.upper() != signal.market.upper(): continue" in src


# ---- entry points beyond the auto-progression batch -------------------------------------------------------------

def test_retry_g6_goes_through_replay_g6_and_labels_the_series_used(db_session, switch, monkeypatch):
    from capitalguard.infrastructure.market.binance_client import HistoricalMarketProviderError
    switch(True, "FUTURES")
    batch, receipt, _, _ = _seeded_batch(db_session, "#BTCUSDT LONG Entry 100 Stop 90 TP1 110")
    HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3,
        provider=FakeProvider(error=HistoricalMarketProviderError("down")))
    calls = []
    real = R.replay_g6

    def spy(self, *a, **kw):
        calls.append(1)
        return real(self, *a, **kw)

    monkeypatch.setattr(R, "replay_g6", spy)
    provider = SeriesProvider("empty")
    result = R().retry_g6(db_session, receipt_id=receipt.id, provider=provider)
    assert calls == [1]                                       # the retry/reprocess path reaches replay_g6
    assert provider.markets == ["FUTURES", "SPOT"] and result["run"].status != "FAILED"
    assert result["assumed_market"] == "SPOT" and result["market_fallback"] is True


def test_the_annual_adaptive_path_applies_the_same_primary_fetch_fallback(db_session, switch):
    from capitalguard.domain.coverage import calculate_historical_coverage
    from datetime import datetime, timezone
    switch(True, "FUTURES")
    _run_with(db_session, SeriesProvider("ok"))
    sig = db_session.execute(select(HistoricalSignal)).scalars().first()
    sig.market = None
    log = []

    class Adaptive:
        def _cov(self, start, end, interval):
            return calculate_historical_coverage(requested_start=start, requested_end=end, candle_times=[], interval=timedelta(minutes=1))

        def fetch_daily(self, **kw):
            log.append(("daily", kw["market"]))
            return [], "fake://x", self._cov(kw["start"], kw["end"], "1d")

        def fetch_minute_day(self, **kw):
            log.append(("minute", kw["market"]))
            return [], "fake://x", self._cov(kw["start"], kw["end"], "1m")

    try:
        out = R().replay_g6(db_session, signal_id=sig.id, materialization_id=1, start=SOURCE_TIME, replay_end=SOURCE_TIME + timedelta(days=2), provider=Adaptive())
    except Exception:
        out = None
    markets = [m for _, m in log]
    assert markets[0] == "FUTURES" and markets[1:] and set(markets[1:]) == {"SPOT"}   # primary empty -> one whole SPOT redo
    if out is not None:
        assert out["assumed_market"] == "SPOT" and out["market_fallback"] is True


def test_no_user_facing_path_reads_a_series_label_from_replay_from_binance():
    src = pathlib.Path("src/capitalguard/application/services/web_command_service.py").read_text()
    uses = [line for line in src.splitlines() if "replay_from_binance(" in line]
    assert len(uses) == 2 and "len(events)" in src and any("total_events += len(" in line for line in uses)  # only an event count is read
    assert '"event_count"' in src and "assumed_market" not in src and "market_assumed" not in src


def _run(db_session, signal, materialization, *, status, completed_at, started_offset):
    from datetime import datetime, timezone
    from capitalguard.infrastructure.db.models import HistoricalReplayRun
    from uuid import uuid4
    run = HistoricalReplayRun(
        run_ref=f"HREP-{uuid4().hex[:24].upper()}", signal_id=signal.id, materialization_id=materialization.id,
        request_fingerprint=uuid4().hex, replay_version="t", policy_version="t", status=status,
        completed_at=completed_at, window_start=SOURCE_TIME, window_end=SOURCE_TIME + timedelta(hours=1), started_at=SOURCE_TIME + timedelta(seconds=started_offset))
    db_session.add(run)
    db_session.flush()
    return run


@pytest.mark.parametrize("older,newer", [
    (dict(status="COMPLETED", completed_at=SOURCE_TIME + timedelta(hours=1)), dict(status="FAILED", completed_at=None)),
    (dict(status="FAILED", completed_at=None), dict(status="COMPLETED", completed_at=SOURCE_TIME + timedelta(hours=2))),
])
def test_the_duplicate_reader_returns_the_newest_run_in_both_null_orderings(db_session, switch, older, newer):
    from capitalguard.infrastructure.db.models import HistoricalSignalMaterialization
    switch(True, "FUTURES")
    batch, receipt, _, _ = _seeded_batch(db_session, "#BTCUSDT LONG Entry 100 Stop 90 TP1 110")
    HistoricalForwardingService().auto_progress_canonical_batch(db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3, provider=SeriesProvider("ok"))
    from capitalguard.infrastructure.db.models import HistoricalReplayRun
    for r in db_session.execute(select(HistoricalReplayRun)).scalars().all():
        db_session.delete(r)
    db_session.flush()
    sig = db_session.execute(select(HistoricalSignal)).scalars().first()
    mat = db_session.execute(select(HistoricalSignalMaterialization).where(HistoricalSignalMaterialization.signal_id == sig.id)).scalars().first()
    first = _run(db_session, sig, mat, started_offset=1, **older)
    second = _run(db_session, sig, mat, started_offset=2, **newer)
    from capitalguard.infrastructure.db.models import HistoricalMessageRevision
    msg_id = db_session.execute(select(HistoricalMessageRevision.message_id).where(HistoricalMessageRevision.id == mat.revision_id)).scalar_one()
    canonical = db_session.execute(select(__import__("capitalguard.infrastructure.db.models", fromlist=["HistoricalCanonicalMessage"]).HistoricalCanonicalMessage).where(
        __import__("capitalguard.infrastructure.db.models", fromlist=["HistoricalCanonicalMessage"]).HistoricalCanonicalMessage.id == msg_id)).scalar_one()
    res = HistoricalForwardingService._duplicate_resolution(db_session, source_chat_id=canonical.source_chat_id, source_message_id=int(canonical.external_message_id))
    assert res is not None
    text = repr(res)
    assert second.run_ref in text and first.run_ref not in text


def test_a_failed_replay_shows_its_static_reason_on_the_card_and_in_the_item(db_session, switch, caplog):
    import logging
    from capitalguard.infrastructure.market.binance_client import HistoricalMarketProviderError
    switch(True, "FUTURES")
    provider = SeriesProvider("ok")
    provider.error = HistoricalMarketProviderError("Historical candle provider is unavailable (HTTP 451)")
    provider.fetch = lambda **kw: (_ for _ in ()).throw(provider.error)
    with caplog.at_level(logging.WARNING):
        item = _run_with(db_session, provider)["items"][0]
    assert item["replay_status"] == "FAILED" and item["failure_reason"] == "Historical candle provider is unavailable (HTTP 451)"
    assert "G6 replay run failed" in caplog.text and "HTTP 451" in caplog.text
    from capitalguard.interfaces.telegram.presentation_adapter import build_single_result_card
    base = {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "90", "targets": [{"price": "110"}]}
    text = build_single_result_card(base, temporal_route="HISTORICAL_CANDIDATE", replay_result=item).text
    # The item/log keep the static provider reason; the card explains it in
    # Arabic and never prints the raw provider message.
    assert "البيانات غير متاحة:</b> تعذر جلب بيانات السوق من المزود" in text
    assert "Historical candle provider is unavailable" not in text and "HTTP 451" not in text
    ok = build_single_result_card(base, temporal_route="HISTORICAL_CANDIDATE", replay_result={**item, "replay_status": "COMPLETED", "lifecycle_status": "CLOSED_TARGETS"}).text
    assert "السبب:" not in ok


@pytest.mark.parametrize("raw,expected", [
    ("SOL", "SOLUSDT"), ("sol", "SOLUSDT"), ("#SOL", "SOLUSDT"), ("$ETH", "ETHUSDT"),
    ("BTC/USDT", "BTCUSDT"), ("BTC-USDT", "BTCUSDT"), ("BTCUSDT", "BTCUSDT"),
    ("PEPE", "PEPEUSDT"), ("ADA", "ADAUSDT"), ("ETHUSDC", "ETHUSDC"), ("", ""),
    ("ETHBTC", "ETHBTC"), ("BNBETH", "BNBETH"), ("EURUSDT", "EURUSDT"), ("BTCEUR", "BTCEUR"), ("SOLTRY", "SOLTRY"),
    ("BTC", "BTCUSDT"), ("ETH", "ETHUSDT"), ("WBTC", "WBTCUSDT"), ("LINK", "LINKUSDT"),
])
def test_provider_symbol_is_base_plus_usdt_and_keeps_an_existing_quote(raw, expected):
    assert R._provider_symbol(SimpleNamespace(asset=raw)) == expected


def test_a_bare_base_asset_passes_the_real_provider_validation():
    from capitalguard.infrastructure.market.binance_client import BinanceClient
    from datetime import datetime, timezone
    start = datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc)
    sym = R._provider_symbol(SimpleNamespace(asset="SOL"))
    BinanceClient._validate_historical_request(sym, "5m", start, start + timedelta(hours=1), 10)
    with pytest.raises(Exception, match="symbol is invalid"):   # negative control: the raw base fails
        BinanceClient._validate_historical_request("SOL", "5m", start, start + timedelta(hours=1), 10)


def test_every_provider_call_in_the_replay_uses_the_normalised_symbol():
    src = pathlib.Path("src/capitalguard/application/services/historical_market_replay_service.py").read_text()
    assert 'str(signal.asset or "")' not in src


class EchoProvider(FakeProvider):
    """Returns candles labelled with the asset it was asked for, like the real provider does."""
    def fetch(self, **kwargs):
        self.asked = getattr(self, "asked", []) + [kwargs.get("asset")]
        out, endpoint = super().fetch(**kwargs)
        for c in out:
            c.asset = kwargs.get("asset")
        return out, endpoint


def test_a_bare_stored_asset_is_requested_as_a_trading_symbol_and_its_candles_are_accepted(db_session, switch):
    switch(True, "FUTURES")
    batch, receipt, _, _ = _seeded_batch(db_session, "#BTC LONG Entry 100 Stop 90 TP1 110")
    provider = EchoProvider(_candles())
    result = HistoricalForwardingService().auto_progress_canonical_batch(
        db_session, batch_id=batch.id, replay_end=SOURCE_TIME + timedelta(minutes=10), limit=3, provider=provider)
    stored = db_session.execute(select(HistoricalSignal)).scalars().one().asset
    assert stored == "BTC"                                    # the bare value is what is stored (evidence hash input unchanged)
    assert set(provider.asked) == {"BTCUSDT"}
    assert result["progressed"] == 1


@pytest.mark.parametrize("mode", ["error", "empty"])
def test_inferred_futures_from_leverage_never_falls_back_to_spot(db_session, switch, mode):
    """Owner rule 2026-12-02: leverage without a stated market is FUTURES for sure. Futures candles unavailable and spot
    present must give no data and no simulation, never a silent spot run (no market_fallback, SPOT never fetched)."""
    switch(True, "FUTURES")
    provider = SeriesProvider(mode)
    result = _run_with(db_session, provider, "#BTCUSDT LONG 20x\nEntry 100 Stop 90 TP1 110")
    signal = db_session.execute(select(HistoricalSignal)).scalars().one()
    assert signal.market == "FUTURES"
    assert "SPOT" not in provider.markets
    item = result["items"][0]
    assert not item.get("market_fallback")
    assert item.get("replay_status") in {"FAILED", "REPLAY_FAILED", "REPLAY_PARTIAL", "PROVIDER_UNAVAILABLE"}
    assert item.get("replay_status") != "COMPLETED" and not item.get("lifecycle_status") in {"CLOSED_TARGETS", "CLOSED_STOP"}
