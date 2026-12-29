from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services.historical_structured_review import source_review
from capitalguard.application.services.result_card_service import recommendation_target_exit_evidence
from capitalguard.interfaces.telegram.text_signal_handler import preview_keyboard, render_preview_card
from capitalguard.interfaces.telegram.ui_texts import PortfolioViews


TARGETS = [{"price": p, "close_percent": pct, "pct_observed": True}
           for p, pct in zip(("46464.7842", "46418.2263", "46371.6684"), (30, 50, 20))]


def test_editor_round_trips_bilingual_targets_without_flipping_or_fabricating_values():
    draft = {"pid": "preview", "review_only": True, "source": "forward", "side": "SHORT", "asset": "BTCUSDT", "market": "Futures",
             "entry": "46568", "stop_loss": "46789.4835", "targets": TARGETS,
             "review_missing": ["stop_loss"], "review_conflicts": []}
    body = render_preview_card(draft)
    assert all(f"الهدف {n} \u2066TP{n}\u2069:" in body for n in (1, 2, 3))
    assert "حقول ناقصة" not in body and "الرافعة" not in body and "الملاحظات" not in body and "نوع الطلب" not in body
    rows = '\n'.join(line for line in body.splitlines() if line.startswith('الهدف '))
    assert source_review({"final_reading": draft}, rows)["explicit_target_shares_matched"] is True
    mixed = rows.replace("TP2", "TP3", 1)
    assert ("SHARES_NOT_CARRIED", "targets") in source_review({"final_reading": draft}, mixed)["issues"]
    buttons = preview_keyboard(draft).inline_keyboard[0]
    assert buttons[0].text == "✅ العقود الآجلة Futures" and buttons[0].callback_data == "txtrec:mk:Futures:preview"
    assert buttons[1].text == "فوري Spot" and buttons[1].callback_data == "txtrec:mk:Spot:preview"


@pytest.mark.asyncio
async def test_portfolio_small_sample_never_mixes_bases_or_ranks_quality():
    reply = AsyncMock()
    report = {"total_trades": 5, "win_rate_pct": "20%", "aggregate_score": "-3.91%",
              "basis_groups": [{"basis": "WEIGHTED_EXITS", "count": 3, "sum": "+3.25%"},
                               {"basis": "LEGACY_LAST_EXIT", "count": 2, "sum": "-7.16%"}],
              "closed_window": {"first": "2026-12-01T00:00:00Z", "last": "2026-12-10T00:00:00Z", "dated": 5}}
    await PortfolioViews.render_hub(NS(effective_message=NS(reply_text=reply), callback_query=None), "مالك", report, 0, 0, False)
    text = reply.await_args.args[0]
    assert '+3.25%' in text and '-7.16%' in text and '-3.91%' not in text and '20%' not in text
    assert 'المقام: 3' in text and 'المقام: 2' in text and 'توقيت عدن' in text


def test_target_touch_without_target_linked_accounting_never_shows_an_exit():
    rec = NS(events=[NS(event_type="TP1_HIT", event_data={"price": 90, "amount": 50}),
                     NS(event_type="PARTIAL", event_data={"price": 90, "lifecycle_close_percent": 50}),
                     NS(event_type="TP2_HIT", event_data={"scalar_target_commit": {"price": "88", "partial_close_percent": "40"}}),
                     NS(event_type="TP3_HIT", event_data={"scalar_target_commit": {"price": "87", "partial_close_percent": "0"}})])
    assert recommendation_target_exit_evidence(rec) == {2: (Decimal("88"), Decimal("40"))}


def _market_projection(declared, reading_market):
    from capitalguard.application.services.historical_ai_first_adapter import authoritative_record
    from capitalguard.application.services.historical_ai_routing_record import raw_text_sha256
    from capitalguard.application.services.historical_single_truth import projection_from_record
    text = f"BTCUSDT LONG {declared}\nEntry: 100\nStop Loss: 95\nTP1: 110 (100%)"
    record = {"mode": "AI_FIRST", "raw_text_sha256": raw_text_sha256(text), "final_reading":
              {"asset": "BTCUSDT", "side": "LONG", "entry": "100", "stop_loss": "95", "market": reading_market,
               "targets": [{"price": "110", "close_percent": 100, "pct_observed": True}]}}
    return projection_from_record(authoritative_record(record, text), {}, "FUTURES")


def test_declared_market_absent_from_reading_is_not_filled_by_template():
    # Reading carries no market: it stays absent and nothing is invented --
    # under the named MARKET_NOT_CARRIED hold, so the projection cannot
    # succeed on an assumed series.
    projection = _market_projection("العقود الآجلة", None)
    assert ("MARKET_NOT_CARRIED", "market") in projection["structured_review"]["issues"]
    assert ("MARKET_CONFLICT", "market") not in projection["structured_review"]["issues"]
    assert projection["canonical"]["market"] is None
    assert projection["status"] != "SUCCESS"


def test_conflicting_market_evidence_names_conflict_and_keeps_reading_value():
    projection = _market_projection("العقود الآجلة و Spot", "FUTURES")
    assert projection["canonical"]["market"] == "FUTURES"  # retained, never dropped/replaced
    assert projection["status"] != "SUCCESS"  # held for review by the named conflict
    assert ("MARKET_CONFLICT", "market") in projection["structured_review"]["issues"]
