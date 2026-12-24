"""Leverage input (إدخال رافعة الفيوتشر), 2026-12-07.

Scope pinned by the owner-approved study: one nullable integer leverage_x on recommendations and
user_trades, the single valid_leverage rule (integer 1..125), optional input in every creation path,
Futures only, the card header reads the stored field first (notes stay a legacy fallback), and a stored
leverage feeds a labeled margin-return view beside the canonical unlevered price return. No guessing:
an unclear value is rejected or left empty, never adjusted.
"""
from tests.reviewed_creation_fixture import persist_reviewed_fixture
import asyncio
import inspect
import types
from decimal import Decimal

import pytest
from telegram import InlineKeyboardMarkup

from capitalguard.application.services.creation_service import (
    RecommendationValidationError,
    _validate_leverage_x,
)
from capitalguard.domain.entities import Recommendation as RecommendationEntity
from capitalguard.infrastructure.db.models import Recommendation, UserTrade
from capitalguard.infrastructure.db.repository import RecommendationRepository
from capitalguard.interfaces.telegram import forward_parsing_handler as fph
from capitalguard.interfaces.telegram import ui_texts
from capitalguard.interfaces.telegram.keyboards import build_editable_review_card
from capitalguard.interfaces.telegram.leverage_text import valid_leverage
from capitalguard.interfaces.telegram.parsers import parse_editor_command, parse_rec_command
from tests.test_p1_unified_activation_20261206 import PAYLOAD, _analyst, _service  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401


# ---- 1. data model: nullable integer on both tables + one migration on the current head ----

def test_orm_columns_nullable_integer():
    for model in (Recommendation, UserTrade):
        col = model.__table__.c["leverage_x"]
        assert col.nullable is True
        assert isinstance(col.type, __import__("sqlalchemy").Integer)


def test_domain_entity_field_defaults_none():
    e = RecommendationEntity(
        asset=types.SimpleNamespace(), side=types.SimpleNamespace(), entry=types.SimpleNamespace(),
        stop_loss=types.SimpleNamespace(), targets=types.SimpleNamespace(),
    )
    assert e.leverage_x is None


def test_migration_chains_off_current_head():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parent.parent / "alembic" / "versions" / "20261207_add_leverage_x.py"
    spec = importlib.util.spec_from_file_location("mig_leverage_x", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "20261207_add_leverage_x"
    assert mod.down_revision == "20261207_add_plans_and_caps"


# ---- 2. the single validation rule is reused, never reimplemented ----

@pytest.mark.parametrize("value,expected", [("20", 20), ("20x", 20), (1, 1), (125, 125)])
def test_valid_leverage_accepts(value, expected):
    assert valid_leverage(value) == expected


@pytest.mark.parametrize("value", [0, 126, "abc", "", None, -5])
def test_valid_leverage_rejects(value):
    assert valid_leverage(value) is None


def test_service_rule_is_valid_leverage_futures_only():
    assert _validate_leverage_x(None, "Futures") is None
    assert _validate_leverage_x(None, "Spot") is None
    assert _validate_leverage_x("20x", "Futures") == 20
    with pytest.raises(RecommendationValidationError):
        _validate_leverage_x("abc", "Futures")
    with pytest.raises(RecommendationValidationError):
        _validate_leverage_x(126, "Futures")
    with pytest.raises(RecommendationValidationError) as ei:
        _validate_leverage_x(20, "Spot")
    assert "Futures only" in str(ei.value)


# ---- 3. Quick Command: optional trailing leverage marker ----

@pytest.mark.parametrize("tail,expected", [
    ("20x", 20), ("x20", 20), ("lev:15", 15), ("lev 15", 15), ("LEVERAGE:10", 10),
    ("رافعة 25", 25), ("الرافعة: 5", 5),
])
def test_quick_command_trailing_leverage(tail, expected):
    parsed = parse_rec_command(f"BTCUSDT LONG 60000 59000 61000 62000 {tail}")
    assert parsed is not None
    assert parsed["leverage_x"] == expected
    assert len(parsed["targets"]) == 2  # the marker is never swallowed as a target


def test_quick_command_without_leverage_unchanged():
    parsed = parse_rec_command("BTCUSDT LONG 60000 59000 61000 62000")
    assert parsed is not None and "leverage_x" not in parsed


@pytest.mark.parametrize("tail", ["0x", "126x", "lev:abc", "200x"])
def test_quick_command_invalid_leverage_marker_rejects_whole_command(tail):
    # no guessing: a marker-shaped but out-of-range leverage refuses the command entirely
    assert parse_rec_command(f"BTCUSDT LONG 60000 59000 61000 {tail}") is None


# ---- 3b. Text Editor: leverage key, English and Arabic ----

_EDITOR_BASE = "Asset: BTCUSDT\nSide: LONG\nEntry: 60000\nSL: 59000\nTPs: 61000 62000"


@pytest.mark.parametrize("line,expected", [
    ("leverage: 20", 20), ("lev: 7", 7), ("رافعة: 30", 30), ("الرافعة: 12", 12),
])
def test_editor_leverage_key(line, expected):
    parsed = parse_editor_command(_EDITOR_BASE + "\n" + line)
    assert parsed is not None and parsed["leverage_x"] == expected


def test_editor_unclear_leverage_left_empty_not_guessed():
    parsed = parse_editor_command(_EDITOR_BASE + "\nleverage: abc")
    assert parsed is not None
    assert not parsed["leverage_x"]  # left empty; the review card stays the place to fix it


# ---- 4. creation persists the field; Spot and unclear values are refused ----

def test_creation_stores_leverage_on_futures(registry, monkeypatch):
    s = registry()
    svc, _ = _service(monkeypatch)
    analyst, _ch = _analyst(s, 880201)
    asyncio.run(persist_reviewed_fixture(svc,
        str(analyst.telegram_user_id), s, **dict(PAYLOAD, leverage_x=20)))
    assert s.query(Recommendation).one().leverage_x == 20


def test_creation_without_leverage_stays_null(registry, monkeypatch):
    s = registry()
    svc, _ = _service(monkeypatch)
    analyst, _ch = _analyst(s, 880202)
    asyncio.run(persist_reviewed_fixture(svc, str(analyst.telegram_user_id), s, **PAYLOAD))
    assert s.query(Recommendation).one().leverage_x is None


def test_creation_refuses_leverage_on_spot(registry, monkeypatch):
    s = registry()
    svc, _ = _service(monkeypatch)
    analyst, _ch = _analyst(s, 880203)
    with pytest.raises(RecommendationValidationError):
        asyncio.run(persist_reviewed_fixture(svc,
            str(analyst.telegram_user_id), s, **dict(PAYLOAD, market="Spot", leverage_x=10)))
    assert s.query(Recommendation).count() == 0


def test_creation_refuses_unclear_leverage(registry, monkeypatch):
    s = registry()
    svc, _ = _service(monkeypatch)
    analyst, _ch = _analyst(s, 880204)
    with pytest.raises(RecommendationValidationError):
        asyncio.run(persist_reviewed_fixture(svc,
            str(analyst.telegram_user_id), s, **dict(PAYLOAD, leverage_x=126)))
    assert s.query(Recommendation).count() == 0


# ---- 4b. repository mapping round-trips the field for both record types ----

def test_entity_mapping_carries_leverage(registry):
    s = registry()
    analyst, _ch = _analyst(s, 880205)
    rec = Recommendation(
        analyst_id=analyst.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"),
        stop_loss=Decimal("95"), targets=[{"price": "110", "close_percent": 100}],
        status="ACTIVE", market="Futures", leverage_x=25,
    )
    s.add(rec)
    s.commit()
    entity = RecommendationRepository._to_entity(rec)
    assert entity.leverage_x == 25


def test_user_trade_mapping_carries_leverage(registry):
    s = registry()
    analyst, _ch = _analyst(s, 880206)
    trade = UserTrade(
        user_id=analyst.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"),
        stop_loss=Decimal("95"), targets=[{"price": "110", "close_percent": 100}],
        status="WATCHLIST", leverage_x=10,
    )
    s.add(trade)
    s.commit()
    entity = RecommendationRepository._to_entity_from_user_trade(trade)
    assert entity.leverage_x == 10


def test_tracked_trade_inherits_source_leverage(registry, monkeypatch):
    """create_trade_from_recommendation copies the stored leverage onto the tracking UserTrade."""
    s = registry()
    svc, _ = _service(monkeypatch)
    # the borrowed helper's trigger mock reads .market, which UserTrade does not have; use a neutral one
    svc.alert_service.build_trigger_data_from_orm = lambda rec: {"asset": rec.asset, "id": rec.id}
    analyst, _ch = _analyst(s, 880207)
    asyncio.run(persist_reviewed_fixture(svc,
        str(analyst.telegram_user_id), s, **dict(PAYLOAD, leverage_x=15)))
    rec = s.query(Recommendation).one()

    async def go():
        return await svc.create_trade_from_recommendation(str(analyst.telegram_user_id), rec.id, s)

    out = asyncio.run(go())
    assert out.get("success") or out.get("trade_id")
    trade = s.query(UserTrade).one()
    assert trade.leverage_x == 15


# ---- 5. forward review card: edit button sets/clears with the same rule ----

def test_review_card_shows_leverage_button_state():
    kb = build_editable_review_card({"asset": "BTC", "side": "LONG", "entry": 1,
                                     "stop_loss": 0.5, "targets": [{"price": 2}]})
    texts = [b.text for row in kb.inline_keyboard for b in row]
    assert any("الرافعة: —" in t for t in texts)
    kb2 = build_editable_review_card({"asset": "BTC", "side": "LONG", "entry": 1,
                                      "stop_loss": 0.5, "targets": [{"price": 2}], "leverage_x": 20})
    texts2 = [b.text for row in kb2.inline_keyboard for b in row]
    assert any("الرافعة: 20x" in t for t in texts2)
    datas = [b.callback_data for row in kb2.inline_keyboard for b in row]
    assert any("leverage" in (d or "") for d in datas)


def _unwrap(fn):
    return inspect.unwrap(fn)


def _ctx(extra=None):
    d = {
        fph.CURRENT_EDIT_DATA_KEY: {"asset": "BTC", "side": "LONG", "entry": 1, "stop_loss": 0.5,
                                    "targets": [{"price": 2, "close_percent": 100}]},
        fph.ORIGINAL_PARSED_DATA_KEY: {"asset": "BTC", "side": "LONG", "entry": 1, "stop_loss": 0.5,
                                       "targets": [{"price": 2, "close_percent": 100}]},
        fph.ORIGINAL_MESSAGE_ID_KEY: 5,
        fph.FORWARD_AUDIT_DATA_KEY: {"channel_info": {"title": "c"}, "original_published_at": None},
    }
    d.update(extra or {})
    return types.SimpleNamespace(user_data=d, bot=types.SimpleNamespace(username="b"))


async def _correct_leverage(monkeypatch, text):
    sent = []

    async def fake_edit(bot, chat_id, mid, text=None, reply_markup=None, parse_mode="HTML", **k):
        sent.append({"text": text, "reply_markup": reply_markup})
        return True

    monkeypatch.setattr(fph, "smart_safe_edit", fake_edit)
    monkeypatch.setattr(fph, "get_service", lambda *a, **k: object())

    async def delete():
        return None

    upd = types.SimpleNamespace(message=types.SimpleNamespace(text=text, delete=delete),
                                effective_user=types.SimpleNamespace(id=1),
                                effective_chat=types.SimpleNamespace(id=1))
    ctx = _ctx({fph.EDITING_FIELD_KEY: "leverage"})
    state = await _unwrap(fph.correction_value_handler)(
        upd, ctx, None, types.SimpleNamespace(id=1, telegram_user_id=1))
    return state, ctx, sent


@pytest.mark.asyncio
async def test_forward_card_sets_valid_leverage(monkeypatch):
    state, ctx, sent = await _correct_leverage(monkeypatch, "20")
    assert ctx.user_data[fph.CURRENT_EDIT_DATA_KEY]["leverage_x"] == 20
    assert sent[-1]["text"].startswith("✅ Value updated.")
    assert fph.EDITING_FIELD_KEY not in ctx.user_data


@pytest.mark.asyncio
async def test_forward_card_clears_leverage_on_none(monkeypatch):
    state, ctx, sent = await _correct_leverage(monkeypatch, "none")
    assert ctx.user_data[fph.CURRENT_EDIT_DATA_KEY]["leverage_x"] is None
    assert sent[-1]["text"].startswith("✅ Value updated.")


@pytest.mark.asyncio
async def test_forward_card_rejects_unclear_leverage_and_reattempts(monkeypatch):
    state, ctx, sent = await _correct_leverage(monkeypatch, "abc")
    assert "leverage_x" not in ctx.user_data[fph.CURRENT_EDIT_DATA_KEY]
    assert sent[-1]["text"].startswith("⚠️ <b>Invalid Input:</b>")
    assert "Leverage" in sent[-1]["text"]
    assert state == fph.AWAIT_CORRECTION_VALUE


# ---- 6. display: header reads the field first; notes stay the legacy fallback ----

def _rec_ns(leverage_x=None, notes="", status="ACTIVE", exit_price=None, entry="100", events=None):
    return types.SimpleNamespace(
        id=1, asset=types.SimpleNamespace(value="BTCUSDT"), side=types.SimpleNamespace(value="LONG"),
        entry=Decimal(entry), entry_activation_price=None, stop_loss=Decimal("90"), targets=[],
        status=types.SimpleNamespace(value=status), events=events or [], exit_price=exit_price,
        live_price=None, open_size_percent=100, market="Futures", notes=notes, leverage_x=leverage_x)


def test_header_prefers_stored_field_over_notes():
    header = ui_texts._build_header(_rec_ns(leverage_x=20, notes="Lev: 50x"), "bot")
    assert "20x" in header and "50x" not in header


def test_header_notes_are_legacy_fallback_only():
    header = ui_texts._build_header(_rec_ns(leverage_x=None, notes="Lev: 50x"), "bot")
    assert "50x" in header
    header_none = ui_texts._build_header(_rec_ns(), "bot")
    assert "x</b>" not in header_none


def test_review_text_shows_leverage_when_in_draft():
    draft = {"asset": "BTCUSDT", "side": "LONG", "entry": Decimal("60000"), "stop_loss": Decimal("59000"),
             "targets": [{"price": Decimal("61000"), "close_percent": 100}], "leverage_x": 20}
    text = ui_texts.build_review_text_with_price(draft)
    assert "20x" in text and "20xx" not in text  # face 2k market line
    text_none = ui_texts.build_review_text_with_price({k: v for k, v in draft.items() if k != "leverage_x"})
    assert "20x" not in text_none


# ---- 7. stored leverage feeds the labeled margin view beside the unlevered result ----

def test_closed_card_shows_labeled_margin_return():
    rec = _rec_ns(leverage_x=20, status="CLOSED", exit_price=Decimal("110"))
    line = ui_texts._margin_return_line(rec)
    assert "على الهامش (20x" in line
    assert "+200.00%" in line  # +10% price return × 20 leverage
    dashboard = ui_texts._build_status_dashboard(rec)
    assert "على الهامش" in dashboard and "قبل الرسوم والتمويل" in dashboard
    # the canonical price return stays as-is beside it
    assert "النتيجة:" in dashboard


def test_margin_line_matches_margin_view_exactly():
    from capitalguard.application.services.result_views import margin_view
    rec = _rec_ns(leverage_x=10, status="CLOSED", exit_price=Decimal("105"))
    view = margin_view(Decimal("100"), "LONG", [{"price": Decimal("105"), "pct": 100}], 10)
    expected = float(view["margin_return_pct_before_costs"])
    assert f"{expected:+.2f}%" in ui_texts._margin_return_line(rec)


# ---- 4c. forward user-trade path: leverage persists, and Spot is refused there too ----

def _forward_service():
    from unittest.mock import MagicMock
    from capitalguard.application.services.creation_service import CreationService
    dedup = MagicMock()
    dedup.check_and_record = MagicMock(return_value=types.SimpleNamespace(duplicate=False, ledger=object()))
    svc = CreationService(RecommendationRepository(), MagicMock(), MagicMock(), MagicMock(), dedup_service=dedup)
    svc.alert_service = None
    return svc


_FWD_DATA = {
    "asset": "BTCUSDT", "side": "LONG", "entry": Decimal("60000"), "stop_loss": Decimal("59000"),
    "targets": [{"price": Decimal("62000"), "close_percent": 100.0}],
}


def test_forward_trade_persists_leverage(registry):
    """Pin (mirrors the #548 shape): a forwarded trade carrying leverage stores it on the row."""
    s = registry()
    analyst, _ch = _analyst(s, 880208)
    svc = _forward_service()

    async def go():
        return await svc.create_trade_from_forwarding_async(
            user_id=str(analyst.telegram_user_id), trade_data=dict(_FWD_DATA, leverage_x=10),
            original_text="fwd", db_session=s, status_to_set="WATCHLIST",
            original_published_at=None, channel_info=None)

    out = asyncio.run(go())
    assert out.get("success") is True
    assert s.query(UserTrade).one().leverage_x == 10


def test_forward_trade_refuses_leverage_on_spot(registry):
    """user_trades has no market column, so the Futures-only guard reads trade_data.market."""
    s = registry()
    analyst, _ch = _analyst(s, 880209)
    svc = _forward_service()

    async def go():
        return await svc.create_trade_from_forwarding_async(
            user_id=str(analyst.telegram_user_id),
            trade_data=dict(_FWD_DATA, market="Spot", leverage_x=10),
            original_text="fwd", db_session=s, status_to_set="WATCHLIST",
            original_published_at=None, channel_info=None)

    out = asyncio.run(go())
    assert out == {'success': False, 'error': 'Leverage applies to Futures only; Spot trades carry no leverage.'}
    assert s.query(UserTrade).count() == 0


def test_forward_trade_spot_without_leverage_still_works(registry):
    s = registry()
    analyst, _ch = _analyst(s, 880210)
    svc = _forward_service()

    async def go():
        return await svc.create_trade_from_forwarding_async(
            user_id=str(analyst.telegram_user_id), trade_data=dict(_FWD_DATA, market="Spot"),
            original_text="fwd", db_session=s, status_to_set="WATCHLIST",
            original_published_at=None, channel_info=None)

    out = asyncio.run(go())
    assert out.get("success") is True
    assert s.query(UserTrade).one().leverage_x is None


# ---- 4d. typed input is never adjusted: fractional leverage is refused, not truncated ----

def test_strict_leverage_refuses_fractional():
    from capitalguard.interfaces.telegram.leverage_text import strict_leverage
    assert strict_leverage("20.9") is None
    assert strict_leverage("20.9x") is None
    assert strict_leverage("20") == 20
    assert strict_leverage("20x") == 20
    assert strict_leverage(None) is None


def test_creation_refuses_fractional_leverage():
    with pytest.raises(RecommendationValidationError):
        _validate_leverage_x("20.9", "Futures")


def test_editor_fractional_leverage_left_empty():
    parsed = parse_editor_command(_EDITOR_BASE + "\nlev: 20.9")
    assert parsed is not None and not parsed["leverage_x"]


@pytest.mark.asyncio
async def test_forward_card_rejects_fractional_leverage(monkeypatch):
    state, ctx, sent = await _correct_leverage(monkeypatch, "20.9")
    assert "leverage_x" not in ctx.user_data[fph.CURRENT_EDIT_DATA_KEY]
    assert sent[-1]["text"].startswith("⚠️ <b>Invalid Input:</b>")


# ---- 3c. no silent forms: spaced bare and multiplication-sign forms are explicit ----

@pytest.mark.parametrize("tail,expected", [("20 x", 20), ("×20", 20), ("20 ×", 20)])
def test_quick_command_spaced_and_multiplication_forms(tail, expected):
    parsed = parse_rec_command(f"BTCUSDT LONG 60000 59000 61000 62000 {tail}")
    assert parsed is not None and parsed["leverage_x"] == expected


def test_quick_command_spaced_out_of_range_rejects():
    assert parse_rec_command("BTCUSDT LONG 60000 59000 61000 200 x") is None


# ---- 6b. /log (DIRECT_INPUT) confirm screen shows the typed leverage ----

def test_log_review_text_shows_leverage():
    from capitalguard.interfaces.telegram import log_handler
    text = log_handler._review_text(dict(_FWD_DATA, leverage_x=20))
    assert "20x" in text and "20xx" not in text  # face 2k market line
    assert "الرافعة" not in log_handler._review_text(dict(_FWD_DATA))


# ---- 7b. margin display floor: never below -100%, labeled as possible liquidation ----

def test_margin_line_floors_at_liquidation():
    # (92-100)/100 = -8% price return; x20 raw margin -160% is impossible (liquidation first)
    rec = _rec_ns(leverage_x=20, status="CLOSED", exit_price=Decimal("92"))
    line = ui_texts._margin_return_line(rec)
    assert "-100.00%" in line and "-160" not in line
    assert "تصفية محتملة" in line


def test_margin_line_ordinary_loss_has_no_liquidation_label():
    rec = _rec_ns(leverage_x=20, status="CLOSED", exit_price=Decimal("98"))
    line = ui_texts._margin_return_line(rec)
    assert "-40.00%" in line and "تصفية محتملة" not in line



def test_no_margin_line_without_stored_leverage():
    rec = _rec_ns(leverage_x=None, status="CLOSED", exit_price=Decimal("110"))
    assert ui_texts._margin_return_line(rec) == ""
    assert "على الهامش" not in ui_texts._build_status_dashboard(rec)


# ---- 11. review round 2: fractional leverage in the quick command is refused, never truncated or dropped ----

@pytest.mark.parametrize("tail", [
    "lev:20.9", "leverage=20.9", "رافعة:20.9", "20.9x", "x20.9", "20.9 ×", "20.9 x", "lev 20.9",
])
def test_quick_command_fractional_leverage_rejects_whole_command(tail):
    # never truncated to 20, never silently dropped as an invalid target: the command is refused
    assert parse_rec_command(f"BTCUSDT LONG 60000 59000 61000 {tail}") is None


def test_quick_command_integer_forms_still_parse_after_strict_switch():
    for tail, expected in [("20x", 20), ("x20", 20), ("20 x", 20), ("×20", 20), ("lev:20", 20), ("lev 20", 20)]:
        got = parse_rec_command(f"BTCUSDT LONG 60000 59000 61000 {tail}")
        assert got is not None and got["leverage_x"] == expected, tail


# ---- 12. review round 2 (their side): strict_leverage unit-marker x, spaced x-first form ----

@pytest.mark.parametrize("value", ["2x0", "x2x", "20x9", "xx20", "20xx"])
def test_strict_leverage_refuses_x_inside_the_number(value):
    # x is a unit marker only (one leading or trailing); an x inside the digits is bad input,
    # never silently stripped and re-read ("2x0" must not become 20)
    from capitalguard.interfaces.telegram.leverage_text import strict_leverage
    assert strict_leverage(value) is None


@pytest.mark.parametrize("value,expected", [("20x", 20), ("x20", 20), ("×20", 20), ("20×", 20), ("20", 20)])
def test_strict_leverage_unit_marker_forms(value, expected):
    from capitalguard.interfaces.telegram.leverage_text import strict_leverage
    assert strict_leverage(value) == expected


@pytest.mark.parametrize("tail", ["x 20", "× 20", "x ٢٠", "x 200"])
def test_quick_command_spaced_x_first_rejects_as_unclear(tail):
    # "x 20" is leverage-shaped but ambiguous: refuse the command, never read 20 as a bare target
    # with the leverage silently dropped
    assert parse_rec_command(f"BTCUSDT LONG 60000 59000 61000 {tail}") is None


# ---- 13. follow-up after merge: malformed leverage-shaped tokens reject, never fall through to targets ----

@pytest.mark.parametrize("tail", ["2x0", "20xx", "xx20", "x2x", "20x9", "lev:2x0"])
def test_quick_command_malformed_leverage_token_rejects_whole_command(tail):
    # leverage-shaped but in no accepted form: refused as unclear, matching the text editor.
    # Previously these failed strict parsing and fell through as invalid price targets, so the
    # command was accepted with the leverage silently dropped ("Leverage: —" on the review card).
    assert parse_rec_command(f"BTCUSDT LONG 60000 59000 61000 {tail}") is None


def test_quick_command_ordinary_targets_unaffected_by_malformed_guard():
    got = parse_rec_command("BTCUSDT LONG 60000 59000 61000 62000 63000 20x")
    assert got["leverage_x"] == 20
    assert [t["price"] for t in got["targets"]] == [Decimal("61000"), Decimal("62000"), Decimal("63000")]
