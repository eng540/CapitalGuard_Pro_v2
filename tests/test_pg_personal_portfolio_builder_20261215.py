"""بنّاء المحفظة الشخصية - disposable PG proofs (real commits).

Proves: the browse lists only active canonical channels and only that channel's analyzed signals with the
engine's own simulation states; the add goes through the ONE creation hinge and stores the signal's own
values in a WATCHLIST row for the pressing user; a second add creates nothing new; and the channel record
(signals, events, replay runs) is byte-identical after an add - the purity rule of the phase definition."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D

import pytest

from capitalguard.application.services.historical_signal_service import HistoricalSignalService
from capitalguard.application.services.portfolio_builder_service import PortfolioBuilderService, simulation_state
from capitalguard.infrastructure.db.models import (
    ChannelCatalog, HistoricalSignal, HistoricalSignalEvent, HistoricalReplayRun, UserTrade,
)
from capitalguard.infrastructure.db.repository import UserRepository
from tests.test_pg_locking import engine, factory, pytestmark  # noqa: F401
from tests.test_p1_unified_activation_20261206 import _analyst

M = timedelta(minutes=1)
PUB = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)

import itertools
_seq = itertools.count(1)   # channel_catalog is not cascaded by the harness TRUNCATE: unique ids per test


@pytest.fixture
def s(factory):
    sess = factory()
    yield sess
    sess.close()   # never leak an open transaction into the next test's TRUNCATE


def _catalog(s, tg=-100111, code="CH1", title="قناة أولى", active=True):
    n = next(_seq)
    tg = tg - n * 1000
    code = f"{code}{n}"
    catalog = ChannelCatalog(telegram_channel_id=tg, channel_code=code, title=title, is_active=active)
    s.add(catalog)
    s.flush()
    return catalog


def _signal(s, n, catalog, *, activated=False, closed=False, asset="BTCUSDT"):
    analyst, _channel = _analyst(s, tg=882000 + n)
    svc = HistoricalSignalService()
    ev = svc.ingest_evidence(s, source_kind="AUTHORIZED_USER_HISTORY", message_timestamp=PUB, raw_text=f"pb {n}")
    sig = svc.create_signal(s, evidence_id=ev.id, decision_timestamp=PUB, analyst_id=analyst.id, asset=asset,
                            side="LONG", entry=D("100"), stop_loss=D("90"),
                            targets=[{"price": "110", "close_percent": 100}], market="Futures")
    sig.channel_catalog_id = catalog.id
    if activated:
        svc.record_event(s, signal_id=sig.id, event_type="ACTIVATED", event_timestamp=PUB + M, dedup_key=f"pba{n}",
                         market_as_of=PUB + M, data_source="t", price=D("100"))
    if closed:
        svc.record_event(s, signal_id=sig.id, event_type="SL", event_timestamp=PUB + 2 * M, dedup_key=f"pbs{n}",
                         market_as_of=PUB + 2 * M, data_source="t", price=D("90"))
    s.flush()
    return sig


def _trader(s, tg=883001):
    from capitalguard.domain.entities import UserType as UserTypeEntity
    return UserRepository(s).find_or_create(telegram_id=tg, first_name="T", user_type=UserTypeEntity.TRADER, is_active=True)


def _channel_snapshot(s, catalog_id):
    """Every column of every channel-record row for this catalog - the purity comparison basis."""
    signals = (s.query(HistoricalSignal).filter(HistoricalSignal.channel_catalog_id == catalog_id)
               .order_by(HistoricalSignal.id).all())
    sig_ids = [sig.id for sig in signals]
    events = (s.query(HistoricalSignalEvent).filter(HistoricalSignalEvent.signal_id.in_(sig_ids or [-1]))
              .order_by(HistoricalSignalEvent.id).all())
    runs = (s.query(HistoricalReplayRun).filter(HistoricalReplayRun.signal_id.in_(sig_ids or [-1]))
            .order_by(HistoricalReplayRun.id).all())
    def cols(row):
        return {c.name: getattr(row, c.name) for c in row.__table__.columns}
    return ([cols(r) for r in signals], [cols(r) for r in events], [cols(r) for r in runs])


def _add(s, trader, signal, catalog):
    from unittest.mock import MagicMock
    from capitalguard.application.services.creation_service import CreationService
    from capitalguard.infrastructure.db.repository import RecommendationRepository
    svc = PortfolioBuilderService()
    # the REAL dedup ledger (default) so the second-press proof is real; mocks only for outbound side effects
    creation = CreationService(RecommendationRepository(), MagicMock(), MagicMock(), MagicMock())
    creation.alert_service = None
    return asyncio.run(creation.create_watch_from_review_async(
        user_id=str(trader.telegram_user_id),
        trade_data=svc.reading_from_signal(signal),
        original_text=f"portfolio-builder:{signal.public_ref or signal.id}",
        original_published_at=signal.decision_timestamp,
        channel_info=svc.channel_info_from_signal(signal, catalog),
        db_session=s,
    ))


def test_browse_lists_only_active_channels_with_counts(s):
    s.query(ChannelCatalog).delete()   # the harness truncates users only; start from no catalogs
    s.flush()
    one = _catalog(s, tg=-100111, code="CH1")
    two = _catalog(s, tg=-100222, code="CH2", title="قناة ثانية")
    _catalog(s, tg=-100333, code="OFF", title="معطلة", active=False)
    _signal(s, 1, one)
    _signal(s, 2, one)
    _signal(s, 3, two)
    s.commit()
    channels = PortfolioBuilderService().list_channels(s)
    by_prefix = {c["code"][:3]: c for c in channels}
    assert set(by_prefix) == {"CH1", "CH2"}                    # the inactive channel is never listed
    assert by_prefix["CH1"]["signal_count"] == 2 and by_prefix["CH2"]["signal_count"] == 1


def test_browse_lists_only_that_channels_signals_with_states(s):
    s.query(ChannelCatalog).delete()
    s.flush()
    one = _catalog(s, tg=-100111, code="CH1")
    two = _catalog(s, tg=-100222, code="CH2")
    closed = _signal(s, 1, one, activated=True, closed=True)
    never_run = _signal(s, 2, one)
    active = _signal(s, 3, one, activated=True)
    _signal(s, 4, two)
    s.commit()
    items = PortfolioBuilderService().list_signals(s, one)
    assert [i["signal_id"] for i in items] == [active.id, never_run.id, closed.id]   # newest first, this channel only
    assert [i["state"] for i in items] == ["ACTIVE_POSITION", "NOT_RUN", "CLOSED_STOP"]
    assert simulation_state([], 1) == "NOT_RUN"


def test_add_creates_one_watchlist_row_with_the_stored_values(s):
    catalog = _catalog(s, tg=-100111, code="CH1")
    sig = _signal(s, 1, catalog, activated=True)
    trader = _trader(s)
    s.commit()
    result = _add(s, trader, sig, catalog)
    s.commit()
    assert result.get("success") and result.get("trade_id")
    row = s.get(UserTrade, int(result["trade_id"]))
    assert row.user_id == trader.id
    assert str(row.status) in ("WATCHLIST", "UserTradeStatus.WATCHLIST", "UserTradeStatusEnum.WATCHLIST")
    assert row.asset == "BTCUSDT" and row.entry == D("100") and row.stop_loss == D("90")
    assert row.market == "Futures"


def test_second_add_creates_nothing_new(s):
    catalog = _catalog(s, tg=-100111, code="CH1")
    sig = _signal(s, 1, catalog, activated=True)
    trader = _trader(s)
    s.commit()
    first = _add(s, trader, sig, catalog)
    s.commit()
    second = _add(s, trader, sig, catalog)
    s.commit()
    rows = s.query(UserTrade).filter(UserTrade.user_id == trader.id).all()
    assert len(rows) == 1                                       # one item however the hinge answers the second press
    assert first.get("trade_id") and int(first["trade_id"]) == rows[0].id


def test_channel_record_is_byte_identical_after_an_add(s):
    catalog = _catalog(s, tg=-100111, code="CH1")
    sig = _signal(s, 1, catalog, activated=True, closed=True)
    trader = _trader(s)
    s.commit()
    before = _channel_snapshot(s, catalog.id)
    result = _add(s, trader, sig, catalog)
    s.commit()
    assert result.get("success")
    after = _channel_snapshot(s, catalog.id)
    assert before == after                                      # purity: the add writes the user's own rows only


def test_reading_reconstruction_is_faithful(s):
    catalog = _catalog(s, tg=-100111, code="CH1")
    sig = _signal(s, 1, catalog)
    s.commit()
    reading = PortfolioBuilderService.reading_from_signal(sig)
    assert reading["asset"] == "BTCUSDT" and reading["side"] == "LONG"
    assert reading["entry"] == D("100") and reading["stop_loss"] == D("90")
    assert reading["targets"] == [{"price": "110", "close_percent": 100}]
    assert reading["market"] == "Futures"
    info = PortfolioBuilderService.channel_info_from_signal(sig, catalog)
    assert info == {"id": catalog.telegram_channel_id, "title": "قناة أولى"}
