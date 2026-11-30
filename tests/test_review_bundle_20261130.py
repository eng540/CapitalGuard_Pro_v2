import pytest
from capitalguard.application.services.historical_forwarding_service import _safe_validation_reason
from capitalguard.application.services.historical_signal_service import HistoricalSignalValidationError
from capitalguard.interfaces.telegram.leverage_text import extract_leverage


def test_validation_reason_logged_only_for_our_validation_error():
    assert _safe_validation_reason(HistoricalSignalValidationError("bad interval")) == "bad interval"
    assert _safe_validation_reason(ValueError("secret payload")) == "-"
    assert _safe_validation_reason(RuntimeError("token=abc")) == "-"


@pytest.mark.parametrize("text,exp", [("BTC long 20x", 20), ("x25 entry", 25), ("Leverage: 10", 10), ("رافعة 15", 15)])
def test_leverage_formats(text, exp):
    assert extract_leverage(text) == f"{exp}x"


def test_leverage_conflict_or_absent_gives_none():
    assert extract_leverage("20x and leverage 10") is None
    assert extract_leverage("no lev here") is None


def test_card_shows_leverage_and_duplicate_label_and_renamed_summary():
    import inspect
    from capitalguard.interfaces.telegram import presentation_adapter as pa
    src = inspect.getsource(pa)
    assert "مكتملة الاستخراج" in src and "الرافعة" in src and "قد تكون مكررة" in src  # source-level only, weak


def test_creation_message_uses_html_bold_not_markdown():
    import inspect
    from capitalguard.application.services import creation_service as cs
    src = inspect.getsource(cs)
    assert "<b>تم التثبيت بنجاح!</b>" in src and "**تم التثبيت" not in src  # source-level only, weak
