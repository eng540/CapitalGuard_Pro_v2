"""A message that states no market is still a complete signal: the replay runs on the policy series, labelled assumed."""
from types import SimpleNamespace
import pathlib

from capitalguard.application.services.historical_market_replay_service import HistoricalMarketReplayService as R
from capitalguard.application.services.historical_semantic_materialization_service import HistoricalSemanticMaterializationService
from tests.test_historical_semantic_materialization_service import _revision


def test_text_without_a_market_word_is_success_and_says_unspecified(db_session):
    revision = _revision(db_session, "#BTCUSDT LONG Entry 77K SL 76K TP 78K", "m")
    result = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id)
    assert result["status"] == "SUCCESS"
    assert result["canonical"]["market"] is None            # never invented
    assert result["unspecified_fields"] == ["market"] and "market" not in result["missing_fields"]
    assert result["market_resolution"]["source"] is None


def test_other_missing_fields_still_block(db_session):
    revision = _revision(db_session, "#BTCUSDT LONG TP 78K", "n")
    result = HistoricalSemanticMaterializationService().materialize_revision(db_session, revision_id=revision.id)
    assert result["status"] == "INCOMPLETE"


def test_assumed_market_only_chooses_the_price_series_and_is_reset(monkeypatch):
    svc = R()
    seen = {}

    def impl(self, session, **kw):
        seen["fetch"] = self._fetch_market(SimpleNamespace(market=None))
        seen["own"] = self._fetch_market(SimpleNamespace(market="SPOT"))
        return {"status": "COMPLETED"}

    monkeypatch.setattr(R, "_replay_g6_checked", impl)
    svc.replay_g6(None, signal_id=1, materialization_id=1, start=None, replay_end=None, assumed_market="futures")
    assert seen == {"fetch": "FUTURES", "own": "SPOT"}       # the signal's own market always wins
    assert svc._fetch_market(SimpleNamespace(market=None)) is None   # reset: no leak into the next replay
    svc.replay_g6(None, signal_id=1, materialization_id=1, start=None, replay_end=None)
    assert seen["fetch"] is None


def test_every_provider_fetch_uses_the_fetch_market():
    src = pathlib.Path("src/capitalguard/application/services/historical_market_replay_service.py").read_text()
    assert src.count("self._fetch_market(signal)") >= 7
    fwd = pathlib.Path("src/capitalguard/application/services/historical_forwarding_service.py").read_text()
    assert "assumed_market=self.POLICY_ASSUMED_MARKET if not getattr(signal, \"market\", None) else None" in fwd
    assert 'item["market_assumed"]' in fwd
