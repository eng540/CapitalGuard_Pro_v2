from tests.test_duplicate_card_keeps_stored_data_20261130 import _finalize_dup_card


def _res(market):
    return {"status": "ALREADY_REGISTERED", "replay": None, "previous_semantic_projection": {},
            "canonical_signal": {"asset": "BTCUSDT", "side": "LONG", "entry": "81500", "stop_loss": "81000",
                                 "targets": [{"price": "82000"}, {"price": "82500"}, {"price": "83000"}], "market": market}}


def test_duplicate_card_keeps_the_stored_signal_market(monkeypatch):
    data = _finalize_dup_card(monkeypatch, _res("FUTURES"))["data"]
    assert data.get("market") == "FUTURES", data


def test_duplicate_card_real_builder_shows_the_market(monkeypatch):
    seen = _finalize_dup_card(monkeypatch, _res("FUTURES"), real_card=True)
    text = str(seen.get("sent"))
    assert "السوق" in text
    market_line = text.split("السوق")[1][:40]
    assert "FUTURES" in market_line and "غير محدد" not in market_line


def test_reading_without_market_keeps_the_stored_signal_market():
    from capitalguard.interfaces.telegram.historical_forwarding_handler import _card_data_with_reading

    parsed = {"asset": "BTCUSDT", "side": "LONG", "entry": "81500", "market": "FUTURES"}
    reading = {"asset": "BTCUSDT", "side": "LONG", "entry": "81500", "stop_loss": "81000", "targets": ["82000"]}
    assert _card_data_with_reading(parsed, {}, reading, "SUCCESS")["market"] == "FUTURES"
    # a reading that states its own market wins; no stored market and none in the reading stays empty
    assert _card_data_with_reading(parsed, {}, {**reading, "market": "SPOT"}, "SUCCESS")["market"] == "SPOT"
    assert not _card_data_with_reading({"asset": "X"}, {}, reading, "SUCCESS").get("market")
