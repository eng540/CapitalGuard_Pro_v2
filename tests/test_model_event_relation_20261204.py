"""Step 1 of the model-decides plan (59996907): the temporal relation comes from the model's meaning
fields. The text regex is only the interim fallback for readings that carry no meaning fields."""
from capitalguard.application.services.frictionless_ingestion_service import FrictionlessIngestionService as S


def test_event_kind_wins_when_present():
    assert S._model_relation({"event_kind": "TARGET_HIT", "message_kind": "UPDATE"}) == ("TARGET_HIT", "TARGET_HIT")
    assert S._model_relation({"event_kind": "CLOSED", "message_kind": "CLOSED_REPORT"}) == ("CLOSE", "CLOSE")
    assert S._model_relation({"event_kind": "LIVE_UPDATE", "message_kind": "UPDATE"}) == ("AMENDMENT", "AMENDMENT")
    assert S._model_relation({"event_kind": "INITIAL", "message_kind": "SIGNAL"}) == ("INITIAL_SIGNAL", "INITIAL_SIGNAL")


def test_message_kind_used_when_event_kind_absent():
    assert S._model_relation({"message_kind": "CLOSED_REPORT"}) == ("CLOSE", "CLOSE")
    assert S._model_relation({"message_kind": "UPDATE"}) == ("AMENDMENT", "AMENDMENT")


def test_signal_and_non_trade_kinds_are_initial_posts():
    for kind in ("SIGNAL", "ANALYSIS", "TEST", "SHOWCASE"):
        assert S._model_relation({"message_kind": kind}) == ("INITIAL_SIGNAL", "INITIAL_SIGNAL")


def test_d25_closed_with_a_full_plan_is_initial():
    # The model marks a full plan as SIGNAL + INITIAL after the D25 prompt fix; even a stray CLOSED with a plan is
    # flipped back to an ordinary recommendation by the temporal decision layer, so it never closes early here.
    assert S._model_relation({"message_kind": "SIGNAL", "event_kind": "INITIAL", "entry": "100", "stop_loss": "90"}) == ("INITIAL_SIGNAL", "INITIAL_SIGNAL")


def test_no_meaning_fields_returns_none_so_the_interim_regex_runs():
    assert S._model_relation({"asset": "BTCUSDT"}) is None
    assert S._model_relation({}) is None
    # The interim fallback itself is unchanged until removal:
    assert S._event_relation("TRADE CLOSED ✅") == ("CLOSE", "CLOSE")
    assert S._event_relation("#BTC long entry 100 stop 90 tp 110") == ("INITIAL_SIGNAL", "INITIAL_SIGNAL")
