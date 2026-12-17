from pathlib import Path
"""W3: the Web create path never invents leverage (no silent 20x, no fabricated 'Lev:' note)."""
import pytest

from capitalguard.interfaces.api.routers import webapp as web


def _payload(**kw):
    base = dict(actor_telegram_id=1, asset="BTCUSDT", side="LONG", market="Futures", order_type="LIMIT", entry=100.0,
                stop_loss=95.0, targets_raw="110@100", notes="my note", channel_ids=[])
    base.update(kw)
    return web.AnalystRecommendationPreview(**base) if hasattr(web, "AnalystRecommendationPreview") else web.WebAppSignal(**base)


def test_leverage_has_no_silent_default():
    assert web.WebAppSignal.model_fields["leverage"].default is None if hasattr(web.WebAppSignal, "model_fields") \
        else web.WebAppSignal.__fields__["leverage"].default is None


def test_absent_leverage_is_absent_and_no_fabricated_note():
    cmd = web._web_recommendation_from_payload(_payload())
    assert "leverage_x" not in cmd and cmd["notes"] == "my note" and "Lev" not in cmd["notes"]


def test_explicit_futures_leverage_uses_the_core_field_not_a_note():
    cmd = web._web_recommendation_from_payload(_payload(leverage="10"))
    assert cmd["leverage_x"] == 10 and "Lev" not in cmd["notes"]


def test_spot_never_carries_leverage_and_invalid_values_are_refused():
    from capitalguard.application.services.creation_service import RecommendationValidationError
    assert "leverage_x" not in web._web_recommendation_from_payload(_payload(market="Spot"))
    with pytest.raises(RecommendationValidationError):
        web._web_recommendation_from_payload(_payload(market="Spot", leverage="20"))
    for bad in ("0", "126", "2.5", "x"):
        with pytest.raises(RecommendationValidationError):
            web._web_recommendation_from_payload(_payload(leverage=bad))


def test_display_leverage_is_futures_only_never_a_placeholder():
    from types import SimpleNamespace as NS
    assert web._display_leverage(NS(market="Futures", leverage_x=10)) == 10
    assert web._display_leverage(NS(market="Spot", leverage_x=10)) is None  # legacy Spot row must not show leverage
    assert web._display_leverage(NS(market="Futures", leverage_x=None)) is None
    assert web._display_leverage(NS(market="Futures")) is None
    assert web._display_leverage(NS(market="Futures", leverage_x=True)) is None


def test_no_legacy_placeholder_or_internal_error_text_remains():
    import inspect
    src = inspect.getsource(web)
    assert '"20x"' not in src and "Internal error (" not in src


_STATIC = Path(web.__file__).resolve().parent.parent / "static"


def test_legacy_signal_dashboard_has_no_fabricated_leverage_fallback():
    html = (_STATIC / "signal_dashboard.html").read_text(encoding="utf-8")
    assert "|| '20x'" not in html and '|| "20x"' not in html
    assert ">LONG 20x<" not in html
    assert "Number.isFinite(levNum)" in html  # renders stored leverage only when present


def test_legacy_create_trade_leverage_is_opt_in_and_never_sent_for_spot():
    html = (_STATIC / "create_trade.html").read_text(encoding="utf-8")
    assert 'id="levVal">20x<' not in html
    assert 'id="leverageToggle"' in html and 'id="leverage" min="1" max="125" value="20" disabled' in html
    assert "currentMarket === 'FUTURES' && document.getElementById('leverageToggle').checked ? { leverage:" in html
    assert "leverage: document.getElementById('leverage').value," not in html  # no unconditional/hidden send


def test_dead_legacy_portfolio_html_is_removed_and_no_route_serves_it():
    assert not (_STATIC / "portfolio.html").exists()  # dead duplicate of my_portfolio.html
    main_src = Path(web.__file__).resolve().parent.parent / "main.py"
    src = main_src.read_text(encoding="utf-8")
    assert 'FileResponse("src/capitalguard/interfaces/api/static/portfolio.html")' not in src
    assert 'static/my_portfolio.html' in src and 'static/signal_dashboard.html' in src and 'static/create_trade.html' in src


def test_mounted_legacy_pages_keep_neutral_failure_and_honest_leverage():
    dash = (_STATIC / "signal_dashboard.html").read_text(encoding="utf-8")
    creator = (_STATIC / "create_trade.html").read_text(encoding="utf-8")
    mine = (_STATIC / "my_portfolio.html").read_text(encoding="utf-8")
    assert "|| '20x'" not in dash and 'Number.isFinite(levNum)' in dash
    assert 'id="leverageToggle"' in creator
    assert "e.message" not in mine  # loader stays honest on failure, no diagnostics
