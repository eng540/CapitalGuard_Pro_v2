"""Owner 80134611: a forward whose simulation FAILED shows the editable draft card from the stored reading, and an edit re-runs the
simulation (same reader, same historical path) with the edited values, dated at the ORIGINAL publish time and the stored channel."""
import asyncio
import inspect
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from capitalguard.interfaces.telegram import historical_forwarding_handler as hfh
from capitalguard.interfaces.telegram import text_signal_handler as tsh

PUB = datetime(2026, 12, 8, 9, 30, tzinfo=timezone.utc)
CH = {"id": -1001, "title": "Gold Channel"}
READING = {"asset": "BTCUSDT", "side": "LONG", "entry": "47000", "stop_loss": "46000",
           "targets": [{"price": "48000", "close_percent": None}, {"price": "49000", "close_percent": None}], "market": "Futures"}


def _preview(**kw):
    p = tsh.forward_preview_from_reading("raw text", dict(READING, targets=[{"price": Decimal("48000")}]), 7, PUB, CH)
    p.update(kw)
    return p


@pytest.mark.parametrize("status", ["REVIEW_REQUIRED", "REPLAY_FAILED", "FAILED", "PROGRESSION_FAILED", "NOT_MATERIALIZED"])
def test_a_failed_simulation_offers_the_edit(status):
    assert hfh._edit_allowed([{"replay_status": status}]) is True


@pytest.mark.parametrize("status", ["COMPLETED", "COMPLETED_UNVERIFIABLE", "ACTIVE", "PENDING_ORDER", "REPLAY_PENDING",
                                    "PROVIDER_UNAVAILABLE", "PARTIAL", "BLOCKED", "", "NEW"])
def test_anything_else_offers_no_edit(status):
    assert hfh._edit_allowed([{"replay_status": status}]) is False


def test_edit_needs_exactly_one_item():
    assert hfh._edit_allowed([]) is False and hfh._edit_allowed(None) is False
    assert hfh._edit_allowed([{"replay_status": "REPLAY_FAILED"}] * 2) is False


def test_the_result_card_wiring_uses_the_edit_gate():
    src = inspect.getsource(hfh)
    assert 'allowed_actions = ["EDIT", "DISMISS"]' in src and "if _edit_allowed(progression_items):" in src
    assert 'if action == "EDIT":' in src


def test_draft_from_reading_is_a_forward_preview_with_channel_and_original_time():
    p = _preview()
    assert tsh._is_forward(p) and p["channel_info"] == CH
    assert p["message_date"] == PUB.isoformat() and p["asset"] == "BTCUSDT" and p["raw_text"] == "raw text"
    data = [b.callback_data for row in tsh.preview_keyboard(p).inline_keyboard for b in row]
    assert f"txtrec:rr:{p['pid']}" in data and f"txtrec:fw:{p['pid']}" in data
    assert not any(":hist:" in d or ":ok:" in d for d in data)


def test_the_rerun_button_exists_only_on_forward_previews():
    typed = tsh.new_preview_state("t", {"asset": "BTCUSDT"}, 1, PUB)
    assert not any(":rr:" in (b.callback_data or "") for row in tsh.preview_keyboard(typed).inline_keyboard for b in row)


def test_rendered_text_carries_the_edited_values():
    p = _preview(entry=Decimal("47500"), stop_loss=Decimal("46500"), side="SHORT",
                 targets=[{"price": Decimal("45000")}, {"price": Decimal("44000")}])
    text = tsh.render_forward_text(p)
    assert text.splitlines() == ["BTCUSDT SHORT", "Market: Futures", "Entry: 47500", "SL: 46500", "TP1: 45000", "TP2: 44000"]


def _ctx():
    return SimpleNamespace(user_data={}, bot=SimpleNamespace(send_message=AsyncMock()), job_queue=SimpleNamespace(run_once=lambda *a, **k: None))


def _upd():
    q = SimpleNamespace(answer=AsyncMock(), edit_message_text=AsyncMock(),
                        message=SimpleNamespace(message_id=9, chat_id=5,
                                                reply_html=AsyncMock(return_value=SimpleNamespace(message_id=10))))
    return SimpleNamespace(callback_query=q, effective_chat=SimpleNamespace(id=5), effective_user=SimpleNamespace(id=5)), q


def test_rerun_hands_the_edited_values_to_the_historical_path_with_the_original_channel_and_time(monkeypatch):
    seen = {}

    async def fake(update, context, db_session=None, db_user=None, **kw):
        seen["details"] = hfh._origin_details(update.message)
        await update.message.reply_text("📥")  # acknowledged receipt
        seen["text"] = update.message.text
        seen["corrected"] = kw["corrected_reading"]
        seen["request"] = kw["correction_request_id"]
        seen["date"] = update.message.date

    monkeypatch.setattr(hfh, "direct_historical_forward_handler", fake)
    p = _preview(entry=Decimal("47500"))
    upd, q = _upd()
    asyncio.run(tsh._handoff_to_historical(upd, _ctx(), MagicMock(), SimpleNamespace(id=1), p))
    d = seen["details"]
    assert d["source_chat_id"] == -1001 and d["source_title"] == "Gold Channel"
    assert d["origin_type"] == "CHANNEL" and d["source_timestamp"] == PUB
    assert seen["text"] is None and seen["date"] == PUB
    assert Decimal(str(seen["corrected"]["entry"])) == Decimal("47500") and seen["request"]


def test_rerun_without_a_stored_channel_is_refused_not_guessed(monkeypatch):
    called = AsyncMock()
    monkeypatch.setattr(hfh, "direct_historical_forward_handler", called)
    p = _preview(channel_info=None)
    upd, q = _upd()
    ctx = _ctx()
    asyncio.run(tsh._handoff_to_historical(upd, ctx, MagicMock(), SimpleNamespace(id=1), p))
    called.assert_not_called()
    ctx.bot.send_message.assert_awaited()


def test_typed_creation_preview_cannot_enter_historical_handoff(monkeypatch):
    handoff = AsyncMock(side_effect=AssertionError("a new recommendation is not historical"))
    monkeypatch.setattr(hfh, "direct_historical_forward_handler", handoff)
    p = tsh.new_preview_state("typed raw", {"asset": "BTCUSDT"}, 3, PUB)
    upd, q = _upd()
    ctx = _ctx()
    ctx.user_data[tsh.PREVIEW_KEY] = p
    asyncio.run(tsh._handoff_to_historical(upd, ctx, MagicMock(), SimpleNamespace(id=1), p))
    handoff.assert_not_awaited()
    q.edit_message_text.assert_not_awaited()
    assert q.answer.await_args.kwargs.get("show_alert") is True
    assert tsh.get_preview(ctx) is p


def _press(action, p, ctx=None):
    upd, q = _upd()
    q.data = f"txtrec:{action}:{p['pid']}"
    ctx = ctx or SimpleNamespace(user_data={tsh.PREVIEW_KEY: p}, bot=SimpleNamespace(send_message=AsyncMock()))
    asyncio.run(tsh.text_signal_callback(upd, ctx, db_session=MagicMock(), db_user=SimpleNamespace(id=1)))
    return q


def test_rr_callback_refuses_a_typed_preview_and_a_blocked_forward(monkeypatch):
    handoff = AsyncMock()
    monkeypatch.setattr(tsh, "_handoff_to_historical", handoff)
    typed = tsh.new_preview_state("t", {"asset": "BTCUSDT", "side": "LONG", "entry": Decimal("47000"), "stop_loss": Decimal("46000"),
                                         "targets": [{"price": Decimal("48000"), "close_percent": 100}], "market": "Futures"}, 1, PUB)   # complete: only the forward guard can refuse it
    typed["order_type"] = "LIMIT"
    assert not tsh.preview_blockers(typed)
    q = _press("rr", typed)
    assert q.answer.call_args.kwargs.get("show_alert") is True
    bad = _preview(stop_loss=Decimal("48500"))                      # stop above entry for a LONG
    q = _press("rr", bad)
    assert q.answer.call_args.kwargs.get("show_alert") is True
    handoff.assert_not_called()
    # a valid forward rerun first demands the documented correction reason
    valid = _preview()
    q = _press("rr", valid)
    assert q.answer.call_args.kwargs.get("show_alert") is True
    q.message.reply_html.assert_awaited_once()
    handoff.assert_not_called()
    valid["edit_reason"] = "الوقف في الأصل 46500 لا 46000"
    _press("rr", valid)
    handoff.assert_awaited_once()


def test_edit_press_shows_the_draft_from_the_stored_reading(monkeypatch):
    shown = {}

    async def fake_show(message, context, preview, **kw):
        shown["preview"] = preview

    monkeypatch.setattr(tsh, "show_forward_draft", fake_show)
    monkeypatch.setattr(tsh, "send_edit_reason_prompt", AsyncMock())  # the prompt has its own real-path tests (test_edit_reason_prompt_20261209)
    offer = {"reading": READING, "published_at": PUB.isoformat(), "raw_text": "raw", "channel": CH}
    batch = SimpleNamespace(requested_by_user_id=1, metadata_json={"edit_offer": offer})
    session = MagicMock(); session.get.return_value = batch
    q = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(message_id=4))
    asyncio.run(hfh._edit_press(q, SimpleNamespace(user_data={}), session, SimpleNamespace(id=1), 11))
    p = shown["preview"]
    assert tsh._is_forward(p) and p["asset"] == "BTCUSDT" and p["channel_info"] == CH and p["message_date"] == PUB.isoformat()


@pytest.mark.parametrize("owner,meta", [(2, {"edit_offer": {"reading": READING, "published_at": PUB.isoformat()}}), (1, {})])
def test_edit_press_refuses_another_user_or_a_missing_offer(monkeypatch, owner, meta):
    show = AsyncMock()
    monkeypatch.setattr(tsh, "show_forward_draft", show)
    session = MagicMock(); session.get.return_value = SimpleNamespace(requested_by_user_id=owner, metadata_json=meta)
    q = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(message_id=4))
    asyncio.run(hfh._edit_press(q, SimpleNamespace(user_data={}), session, SimpleNamespace(id=1), 11))
    assert q.answer.call_args.kwargs.get("show_alert") is True
    show.assert_not_called()


def test_edit_press_refuses_a_missing_publish_time(monkeypatch):
    show = AsyncMock()
    monkeypatch.setattr(tsh, "show_forward_draft", show)
    session = MagicMock(); session.get.return_value = SimpleNamespace(requested_by_user_id=1, metadata_json={"edit_offer": {"reading": READING, "raw_text": "r"}})
    q = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(message_id=4))
    asyncio.run(hfh._edit_press(q, SimpleNamespace(user_data={}), session, SimpleNamespace(id=1), 11))
    show.assert_not_called()


def test_edit_offer_needs_channel_time_and_text():
    receipt = SimpleNamespace(source_chat_id=-1001, raw_text="raw")
    sess = MagicMock(); sess.get.return_value = receipt
    rec = {"metadata": {"forwarding_receipt_id": 3, "source_message_timestamp": PUB, "source_title": "Gold"}}
    data = dict(READING)
    offer = hfh._edit_offer_for_single_card(sess, [(data, rec, "PARSED")], "x")
    assert offer["channel"] == {"id": -1001, "title": "Gold"} and offer["raw_text"] == "raw" and offer["published_at"] == PUB.isoformat()
    for broken in (SimpleNamespace(source_chat_id=None, raw_text="raw"), SimpleNamespace(source_chat_id=-1001, raw_text="")):
        sess.get.return_value = broken
        assert hfh._edit_offer_for_single_card(sess, [(data, rec, "PARSED")], "x") is None
    assert hfh._edit_offer_for_single_card(sess, [], "x") is None


# ---- v4.1 4d-4: the previous values and an edit event are kept before the simulation re-runs ----
def _batch_session(md=None, owner=1):
    batch = SimpleNamespace(requested_by_user_id=owner, metadata_json=md)
    s = MagicMock(); s.get.return_value = batch
    return s, batch


def test_edit_press_remembers_the_batch_and_the_prior_values():
    shown = {}

    async def fake_show(message, context, preview, **kw):
        shown["p"] = preview
    offer = {"reading": READING, "published_at": PUB.isoformat(), "raw_text": "raw", "channel": CH}
    s, _ = _batch_session({"edit_offer": offer})
    q = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(message_id=4))
    import pytest as _p
    mp = _p.MonkeyPatch(); mp.setattr(tsh, "show_forward_draft", fake_show); mp.setattr(tsh, "send_edit_reason_prompt", AsyncMock())  # the prompt has its own real-path tests (test_edit_reason_prompt_20261209)
    try:
        asyncio.run(hfh._edit_press(q, SimpleNamespace(user_data={}), s, SimpleNamespace(id=1), 11))
    finally:
        mp.undo()
    assert shown["p"]["edit_batch_id"] == 11 and shown["p"]["prior_values"]["entry"] == "47000"


def test_record_forward_edit_appends_before_after_who_and_when():
    s, batch = _batch_session({"edit_offer": {"x": 1}})
    p = _preview(entry=Decimal("47500"), edit_batch_id=11, prior_values=dict(READING))
    assert hfh.record_forward_edit(s, SimpleNamespace(id=1), p) is True
    row = batch.metadata_json["edit_log"][0]
    assert row["by_user_id"] == 1 and row["at"] and row["before"]["entry"] == "47000" and row["after"]["entry"] == "47500"
    assert batch.metadata_json["edit_offer"] == {"x": 1}                # nothing existing is removed


def test_a_second_edit_chains_from_the_first_edits_values_and_never_overwrites_it():
    s, batch = _batch_session()
    p = _preview(entry=Decimal("47500"), edit_batch_id=11, prior_values=dict(READING))
    hfh.record_forward_edit(s, SimpleNamespace(id=1), p)
    p["entry"] = Decimal("47800")
    hfh.record_forward_edit(s, SimpleNamespace(id=1), p)
    first, second = batch.metadata_json["edit_log"]
    assert first["after"]["entry"] == "47500" and second["before"]["entry"] == "47500" and second["after"]["entry"] == "47800"


@pytest.mark.parametrize("kw", [dict(edit_batch_id=None), dict(edit_batch_id=11)])
def test_record_forward_edit_writes_nothing_without_a_batch_or_for_another_user(kw):
    s, batch = _batch_session(owner=2)
    if kw["edit_batch_id"] is None:
        s.get.return_value = None
    assert hfh.record_forward_edit(s, SimpleNamespace(id=1), _preview(**kw)) is False
    assert batch.metadata_json is None


def test_rerun_records_the_edit_before_it_replays(monkeypatch):
    from capitalguard.application.services import historical_confirmed_correction as corrections

    order = []
    monkeypatch.setattr(corrections, "bind_source", lambda *a, **k: (SimpleNamespace(id=11), SimpleNamespace(id=12), object()))
    monkeypatch.setattr(corrections, "confirmed_record", lambda values: values)
    monkeypatch.setattr(corrections, "store_confirmation", lambda *a, **k: (order.append("store") or object(), True))
    monkeypatch.setattr(tsh, "correction_blockers", lambda values: [])
    monkeypatch.setattr(hfh.HistoricalForwardingService, "_canonical_auto_batch", lambda *a: True)
    monkeypatch.setattr(hfh, "record_forward_edit", lambda *a, **k: order.append("log") or True)
    async def queue(*args, **kwargs):
        order.append("replay")
    monkeypatch.setattr(hfh, "_queue_direct_intake_result", queue)
    result = asyncio.run(hfh._accept_confirmed_correction(
        object(), SimpleNamespace(chat_id=3), object(), SimpleNamespace(id=1),
        dict(source_chat_id=-1001, source_message_id=5, source_timestamp=PUB), "a" * 32,
        binding={}, values=_preview(edit_batch_id=11)))
    assert result["receipt_id"] == 12 and result["correction_request_id"] == "a" * 32
    assert order == ["store", "log", "replay"]


def test_edit_log_entry_carries_the_outcome_before_and_an_optional_reason():
    s, batch = _batch_session()
    batch.status = "REVIEW_REQUIRED"
    p = _preview(entry=Decimal("47500"), edit_batch_id=11, prior_values=dict(READING), edit_reason="  the analyst typo  ")
    assert hfh.record_forward_edit(s, SimpleNamespace(id=1), p) is True
    row = batch.metadata_json["edit_log"][0]
    assert row["outcome_before"] == {"batch_status": "REVIEW_REQUIRED"} and row["reason"] == "the analyst typo"


def test_a_missing_or_blank_reason_never_stops_the_edit_and_leaves_no_reason_key():
    for reason in ({}, {"edit_reason": ""}, {"edit_reason": "   "}):
        s, batch = _batch_session()
        p = _preview(entry=Decimal("47500"), edit_batch_id=11, prior_values=dict(READING), **reason)
        assert hfh.record_forward_edit(s, SimpleNamespace(id=1), p) is True
        assert "reason" not in batch.metadata_json["edit_log"][0]


def test_a_very_long_reason_is_cut_not_refused():
    s, batch = _batch_session()
    p = _preview(entry=Decimal("47500"), edit_batch_id=11, prior_values=dict(READING), edit_reason="x" * 900)
    assert hfh.record_forward_edit(s, SimpleNamespace(id=1), p) is True
    assert len(batch.metadata_json["edit_log"][0]["reason"]) == 500
