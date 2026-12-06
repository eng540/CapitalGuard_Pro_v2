"""F-59: interactive NER fallback pins.

- indexed markers `tp1: x tp2: y` keep every target (previously only the first
  survived, stored as a single full-exit target);
- order verbs (BUY/SELL) are never returned as the asset;
- a typed percent outside 0-100 rejects the parse instead of being zeroed.
"""
import pytest

from capitalguard.application.services.parsing_service import ParsingService


@pytest.fixture(scope="module")
def parser():
    return ParsingService(parsing_repo_class=object)


def _fallback(parser, text):
    return parser._apply_ner_fallback(parser._normalize_text(text))


def test_indexed_tp_markers_keep_all_targets(parser):
    parsed = _fallback(parser, "Signal: LONG #SOLUSDT entry 150 stop 140 tp1: 160 tp2: 170")
    assert parsed is not None
    assert [t["price"] for t in parsed["targets"]] == [160, 170]


def test_buy_verb_is_not_the_asset(parser):
    parsed = _fallback(parser, "BUY BTC entry 60000 sl 59000 tp 61000 62000")
    assert parsed is not None
    assert parsed["asset"] != "BUY"
    assert parsed["asset"] == "BTCUSDT"
    assert parsed["side"] == "LONG"
    assert len(parsed["targets"]) == 2


def test_sell_verb_is_not_the_asset(parser):
    asset, side = parser._find_asset_and_side(parser._normalize_text("SELL ETH entry 3000 sl 3100 tp 2900"))
    assert asset != "SELL"


@pytest.mark.parametrize("pct", ["150", "-5", "100.5"])
def test_out_of_range_percent_rejects_parse(parser, pct):
    parsed = _fallback(parser, f"BTCUSDT long entry 100 sl 90 tp 110@{pct}%")
    assert parsed is None


@pytest.mark.parametrize("pct", ["0", "50", "100"])
def test_in_range_percent_is_kept(parser, pct):
    parsed = _fallback(parser, f"BTCUSDT long entry 100 sl 90 tp 110@{pct}%")
    assert parsed is not None
    assert parsed["targets"][0]["close_percent"] == float(pct)


def test_same_line_targets_with_shares_all_survive(parser):
    parsed = _fallback(parser, "ETHUSDT LONG Entry: 3000 SL: 2900 Targets: 3100@50% 3200@50%")
    assert parsed is not None
    assert [t["close_percent"] for t in parsed["targets"]] == [50.0, 50.0]


def test_clock_time_after_targets_is_not_a_share(parser):
    """A trailing clock time must not bind to the last target as its share
    (pre-fix regression: '120 @ 12:30' became token '120@12:30', which zeroed
    both percents and lost the last-target-100% convention)."""
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 TP 110 120 @ 12:30")
    assert parsed is not None
    assert [t["close_percent"] for t in parsed["targets"]] == [0.0, 100.0]
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 Targets: 110 120 @ 12:30 UTC")
    assert parsed is not None
    assert [t["close_percent"] for t in parsed["targets"]] == [0.0, 100.0]


def test_follow_on_share_without_percent_sign_binds(parser):
    parsed = _fallback(parser, "ETHUSDT LONG entry 100 sl 90 tp 110 120@50")
    assert parsed is not None
    assert [t["close_percent"] for t in parsed["targets"]] == [0.0, 50.0]


def test_side_first_without_pair_still_rejected(parser):
    """Preserved pre-fix behavior: a bare base after the side word (LONG ETH ...)
    is a rejection, not wrong data (F-59 item 4)."""
    assert _fallback(parser, "LONG ETH Entry: 3000 SL: 2900 Targets: 3100@50% 3200@50%") is None


def test_non_asset_words_never_become_the_asset(parser):
    """Regression pin: scanning past BUY/SELL must not reach words like LEVERAGE."""
    asset, _ = parser._find_asset_and_side(parser._normalize_text("Entry 77K SL 76K TP 78K Leverage 5X"))
    assert asset is None


def test_order_verb_hashtag_is_not_the_asset(parser):
    """The BUY/SELL blacklist entries (not the fallback loop skip) are what stop
    the hashtag path from adopting #BUY/#SELL as the asset: removing the entries
    makes '#BUY BTC ...' return asset 'BUY'."""
    asset, side = parser._find_asset_and_side(parser._normalize_text("#BUY BTC entry 60000 sl 59000 tp 61000"))
    assert asset == "BTCUSDT"
    asset, side = parser._find_asset_and_side(parser._normalize_text("#SELL BTCUSDT entry 60000 sl 61000 tp 59000"))
    assert asset == "BTCUSDT"
    assert side == "SHORT"


def test_valid_signal_unchanged(parser):
    parsed = _fallback(parser, "Buy BTCUSDT entry 60000 sl 59000 tp 61000")
    assert parsed is not None
    assert parsed["asset"] == "BTCUSDT"
    assert parsed["targets"][-1]["close_percent"] == 100.0
