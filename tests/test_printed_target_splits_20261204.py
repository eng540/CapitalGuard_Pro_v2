"""Owner live test 2026-12-04, superseded 2026-12-22 19:52: a split the post
prints ("TP2: 0.145 (20%)") but the AI reading omitted is never copied into
the reading by local code. It stays null/unobserved; local evidence only
flags/blocks downstream. Only an AI-carried split is marked observed."""
import pathlib
import pytest
from capitalguard.application.services.historical_ai_routing import _mark_stated_splits
from capitalguard.application.services.closed_result import classify_closed_result
from capitalguard.interfaces.telegram.measurement_card import measurement_card

FX = pathlib.Path(__file__).parent / "fixtures"


def _ai_default(prices):
    # what the text route returns today: no shares, last target 100
    return {"targets": [{"price": p, "close_percent": 0.0 if i < len(prices) - 1 else 100.0} for i, p in enumerate(prices)]}


@pytest.mark.parametrize("name,prices,expected", [
    ("closed_doge_20261204.txt", ["0.147", "0.145", "0.142", "0.135", "0.13"], [20, 20, 20, 20, 20]),
    ("closed_xrp_20261204.txt", ["2.15", "2.1", "2.05", "1.9"], [20, 30, 30, 20]),
    ("pending_btc_20261204.txt", ["92500", "90000", "87000", "77000"], [20, 10, 20, 50]),
])
def test_printed_split_absent_from_ai_reading_is_never_filled(name, prices, expected):
    out = _mark_stated_splits(_ai_default(prices), (FX / name).read_text(encoding="utf-8"))["targets"]
    assert [t["close_percent"] for t in out] == [None] * len(prices)  # raw split not copied in
    assert all(t["pct_observed"] is False for t in out)
    # The same split carried by the AI reading itself is marked observed.
    carried = {"targets": [{"price": p, "close_percent": float(e)} for p, e in zip(prices, expected)]}
    out2 = _mark_stated_splits(carried, (FX / name).read_text(encoding="utf-8"))["targets"]
    assert [t["close_percent"] for t in out2] == [float(e) for e in expected]
    assert all(t["pct_observed"] is True for t in out2)


def test_unsigned_only_and_complete_set_only():
    t = _ai_default(["1", "2"])
    # signed gains are not shares
    assert not any(x["pct_observed"] for x in _mark_stated_splits(t, "TP1: 1 (+5%)\nTP2: 2 (+10%)")["targets"])
    # does not sum to 100
    assert not any(x["pct_observed"] for x in _mark_stated_splits(t, "TP1: 1 (20%)\nTP2: 2 (20%)")["targets"])
    # one target without a share
    assert not any(x["pct_observed"] for x in _mark_stated_splits(t, "TP1: 1 (50%)\nTP2: 2")["targets"])
    # no text
    assert not any(x["pct_observed"] for x in _mark_stated_splits(t, "")["targets"])


def test_model_split_wins_when_it_is_stated():
    h = {"targets": [{"price": "1", "close_percent": 60.0}, {"price": "2", "close_percent": 40.0}]}
    out = _mark_stated_splits(h, "TP1: 1 (60%)\nTP2: 2 (40%)")["targets"]
    assert [t["close_percent"] for t in out] == [60.0, 40.0] and out[0]["pct_observed"] is True


def test_closed_fixtures_are_labelled_with_declared_result():
    assert classify_closed_result((FX / "closed_doge_20261204.txt").read_text(encoding="utf-8"))["stated_result_pct"] == "+6.23"
    assert classify_closed_result((FX / "closed_xrp_20261204.txt").read_text(encoding="utf-8"))["stated_result_pct"] == "+6.03"
    assert classify_closed_result((FX / "pending_btc_20261204.txt").read_text(encoding="utf-8")) is None


def test_card_shows_declared_and_simulated_side_by_side_and_labels_events():
    m = {"status": "COMPLETED_TARGETS", "pnl_pct": 5.67, "r_multiple": 1.2, "timeline": [], "targets": []}
    t = measurement_card(m, verdict=("AGREE", "CLAIM_PROFIT_MEASURED_PROFIT"), stated_pct="+6.23")
    assert "النتيجة المعلنة في المصدر" in t and "+6.23%" in t and "+5.67%" in t and "من المحاكاة" in t
    t2 = measurement_card(m, verdict=("UNVERIFIABLE", "PARTIAL_COVERAGE"), stated_pct="+6.23")
    assert "+6.23%" in t2  # shown even when the verdict is unverifiable


def test_closed_label_survives_emoji_between_label_and_number():
    # The owner's live cards were not labelled: the post prints an emoji (rendered as an image) after "Result:".
    base = (FX / "closed_doge_20261204.txt").read_text(encoding="utf-8")
    emo = base.replace("Result:  +6.23%", "Result: \U0001F7E2 +6.23%").replace("Exit: 0.13000", "Exit: \U0001F3AF 0.13000")
    got = classify_closed_result(emo)
    assert got == {"stated_result_pct": "+6.23", "exit_price": "0.13000"}
    neg = classify_closed_result("\U0001F534 TRADE CLOSED\nNet Result: \U0001F534 -4.50%")
    assert neg["stated_result_pct"] == "-4.50"
    assert classify_closed_result("Trade closed manually, see you") is None


def test_share_after_bracketed_gain_is_not_locally_filled():
    # "TP1: 93,100.00 (0.1%) 50%": even a cleanly printed share is evidence
    # only; absent from the AI reading it stays null/unobserved.
    out = _mark_stated_splits(_ai_default(["93100", "93200", "93400"]),
                              (FX / "closed_radar_20261204.txt").read_text(encoding="utf-8"))["targets"]
    assert [t["close_percent"] for t in out] == [None, None, None]
    assert not any(t["pct_observed"] for t in out)
    assert classify_closed_result((FX / "closed_radar_20261204.txt").read_text(encoding="utf-8"))["stated_result_pct"] == "+0.27"


def test_gain_percentages_alone_are_never_shares():
    # TURBO post: only bracketed gains (they do not sum to 100)
    txt = "TP1: 0.00249 (0.4%)\nTP2: 0.00240 (4.2%)\nTP3: 0.00230 (8.7%)"
    out = _mark_stated_splits(_ai_default(["0.00249", "0.0024", "0.0023"]), txt)["targets"]
    assert not any(t["pct_observed"] for t in out)
