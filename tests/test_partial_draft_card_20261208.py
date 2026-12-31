"""A chart image read becomes the same editable draft card as a typed recommendation: only values printed with a role
word are filled, nothing is guessed, approval stays closed, and an image draft has no historical-audit button."""
import asyncio
from types import SimpleNamespace
from decimal import Decimal

from capitalguard.interfaces.telegram import text_signal_handler as tsh
from capitalguard.interfaces.telegram import historical_forwarding_handler as hfh


def L(price, role, cls="LABELED"):
    return {"price": price, "role": role, "level_class": cls}


def build(levels, asset="ERAUSDT", plaus=None):
    return tsh.build_preview_from_chart_levels({"asset": asset, "levels": levels}, plaus, 7, None)


def test_only_labeled_roles_fill_fields():
    p = build([L("0.0485", "entry"), L("0.0470", "stop_loss"), L("0.0531", "target"), L("0.0573", "target")])
    assert p["entry"] == Decimal("0.0485") and p["stop_loss"] == Decimal("0.0470")
    assert [t["price"] for t in p["targets"]] == [Decimal("0.0531"), Decimal("0.0573")]
    assert p["side"] is None and p["market"] is None and p["order_type"] is None and p["source"] == "image"


def test_price_only_levels_are_never_assigned():  # the ERA case: no role words
    p = build([L("0.0531", "unknown", "PRICE_ONLY"), L("0.0573", "target", "PRICE_ONLY"), L("0.0470", "stop_loss", "UNLABELED")])
    assert p["entry"] is None and p["stop_loss"] is None and p["targets"] == []
    assert "0.0531" in p["entry_note"] and "0.0470" in p["entry_note"]


def test_two_entry_or_two_stop_candidates_pick_no_winner():
    p = build([L("1", "entry"), L("2", "entry"), L("0.5", "stop_loss"), L("0.4", "stop_loss")])
    assert p["entry"] is None and p["stop_loss"] is None
    for n in ("1", "2", "0.5", "0.4"):
        assert n in p["entry_note"]


def test_bad_prices_are_skipped():
    p = build([L("abc", "target"), L("-3", "target"), L("0", "entry"), L("5", "target")])
    assert p["entry"] is None and [t["price"] for t in p["targets"]] == [Decimal("5")]


def test_incomplete_draft_blocks_approval_and_card_says_image():
    p = build([L("0.0531", "target")])
    b = " ".join(tsh.preview_blockers(p))
    assert "الدخول" in b and "الوقف" in b and "الاتجاه" in b
    assert "مسودة من صورة شارت" in tsh.render_preview_card(p)


def _data(kb):
    return [b.callback_data for row in kb.inline_keyboard for b in row]


def test_image_draft_keyboard_has_edit_buttons_and_no_historical():
    # A single target with no stated share: the shares choice comes first
    # (item 10 contract, same as /log and /newrec) — no approve button
    # exists before the choice, so a queued press can never approve after it.
    preview = build([L("1", "target")])
    d = _data(tsh.preview_keyboard(preview))
    assert any(":ed:values:" in x for x in d) and any(":no:" in x for x in d)
    assert any(":sh:as_written:" in x for x in d)
    assert not any(":ok:" in x for x in d)
    assert not any(":hist:" in x for x in d)
    preview["shares_choice"] = "as_written"
    # ن2: the approve button stays hidden while the order type is unresolved,
    # so expecting it requires a resolved type — LIMIT here, named explicitly
    # rather than inferred from the single target.
    assert preview["order_type"] is None
    assert not any(":ok:" in x for x in _data(tsh.preview_keyboard(preview)))
    preview["order_type"] = "LIMIT"
    d = _data(tsh.preview_keyboard(preview))
    assert any(":ok:" in x for x in d) and not any(":hist:" in x for x in d)
    typed = tsh.preview_keyboard(tsh.new_preview_state("t", {"asset": "BTCUSDT"}, 1, None))
    assert not any(":hist:" in x or ":rr:" in x for x in _data(typed))


class Q:
    def __init__(self): self.answers = []
    async def answer(self, text=None, show_alert=False): self.answers.append((text, show_alert))


def test_hist_callback_refuses_image_draft(monkeypatch):
    p = build([L("1", "target")])
    called = []
    async def boom(*a, **k): called.append(1)
    monkeypatch.setattr(tsh, "_handoff_to_historical", boom)
    q = Q()
    upd = SimpleNamespace(callback_query=q, effective_chat=SimpleNamespace(type="private"), effective_user=SimpleNamespace(id=1))
    q.data = f"txtrec:hist:{p['pid']}"
    ctx = SimpleNamespace(user_data={tsh.PREVIEW_KEY: p})
    user = SimpleNamespace(user_type=None)
    monkeypatch.setattr(tsh, "_is_analyst_user", lambda *a, **k: True)
    asyncio.run(tsh.text_signal_callback(upd, ctx, None, user))
    assert not called and q.answers and q.answers[-1][1] is True


class Msg:
    chat_id = 5; message_id = 9; date = None
    def __init__(self): self.html = []; self.plain = []
    async def reply_html(self, text, **k):
        self.html.append((text, k)); return SimpleNamespace(message_id=77)
    async def reply_text(self, text, **k): self.plain.append(text)


def _run_reply(monkeypatch, user, ctx, wrote=True):
    async def plaus(*a, **k): return {"status": "OK"}
    monkeypatch.setattr("capitalguard.application.services.chart_plausibility.evaluate_chart_plausibility", plaus)
    monkeypatch.setattr(hfh, "_write_chart_levels_record", lambda *a, **k: wrote)
    monkeypatch.setattr(hfh, "PriceService", lambda: None)
    m = Msg()
    reply = {"chart_levels": {"asset": "ERAUSDT", "levels": [L("0.0531", "target")]}}
    asyncio.run(hfh._reply_chart_levels(m, None, user, reply, SimpleNamespace(source_message_timestamp=None), ctx))
    return m


def test_analyst_gets_the_draft_card_and_it_is_stored(monkeypatch):
    monkeypatch.setattr(tsh, "_is_analyst_user", lambda *a, **k: True)
    ctx = SimpleNamespace(user_data={})
    m = _run_reply(monkeypatch, SimpleNamespace(telegram_user_id=1), ctx)
    assert len(m.html) == 1 and not m.plain
    assert ctx.user_data[tsh.PREVIEW_KEY]["source"] == "image" and ctx.user_data[tsh.PREVIEW_KEY]["card_message_id"] == 77


def test_non_analyst_keeps_the_plain_card(monkeypatch):
    monkeypatch.setattr(tsh, "_is_analyst_user", lambda *a, **k: False)
    ctx = SimpleNamespace(user_data={})
    m = _run_reply(monkeypatch, SimpleNamespace(telegram_user_id=1), ctx)
    assert len(m.plain) == 1 and not m.html and tsh.PREVIEW_KEY not in ctx.user_data


def test_redelivery_sends_no_second_card(monkeypatch):
    monkeypatch.setattr(tsh, "_is_analyst_user", lambda *a, **k: True)
    ctx = SimpleNamespace(user_data={})
    m = _run_reply(monkeypatch, SimpleNamespace(telegram_user_id=1), ctx, wrote=False)
    assert not m.html and not m.plain and tsh.PREVIEW_KEY not in ctx.user_data


def test_unassigned_numbers_are_seeded_into_draft_notes():
    p = build([L("0.0531", "unknown", "PRICE_ONLY")])
    assert p["notes"] == p["entry_note"] and "0.0531" in p["notes"]
    assert build([L("1", "target")])["notes"] is None


def test_reply_failure_clears_the_preview(monkeypatch):
    import pytest
    monkeypatch.setattr(tsh, "_is_analyst_user", lambda *a, **k: True)
    async def plaus(*a, **k): return {"status": "OK"}
    monkeypatch.setattr("capitalguard.application.services.chart_plausibility.evaluate_chart_plausibility", plaus)
    monkeypatch.setattr(hfh, "_write_chart_levels_record", lambda *a, **k: True)
    monkeypatch.setattr(hfh, "PriceService", lambda: None)

    class Bad(Msg):
        async def reply_html(self, text, **k): raise RuntimeError("send failed")
    ctx = SimpleNamespace(user_data={})
    reply = {"chart_levels": {"asset": "ERAUSDT", "levels": [L("0.0531", "target")]}}
    with pytest.raises(RuntimeError):
        asyncio.run(hfh._reply_chart_levels(Bad(), None, SimpleNamespace(telegram_user_id=1), reply,
                                            SimpleNamespace(source_message_timestamp=None), ctx))
    assert tsh.PREVIEW_KEY not in ctx.user_data


def _review(**extra):
    from capitalguard.interfaces.telegram.ui_texts import build_review_text_with_price
    d = {"asset": "ERAUSDT", "side": "LONG", "entry": "1", "stop_loss": "0.5", "targets": [{"price": "2", "close_percent": 0}]}
    d.update(extra)
    return build_review_text_with_price(d)


def test_confirmation_card_shows_draft_notes_when_present():
    t = _review(notes="أرقام شوهدت على الصورة دون وصف: 0.0531")
    assert "الملاحظات" in t and "0.0531" in t
    assert "الملاحظات" not in _review() and "الملاحظات" not in _review(notes="  ")


def test_confirmation_card_escapes_and_caps_notes():
    t = _review(notes="<b>x</b>" + "y" * 400)
    assert "&lt;b&gt;" in t and "<b>x</b>" not in t and "y" * 301 not in t
