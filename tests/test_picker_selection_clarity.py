"""Channel picker labels: explicit unselected icon, and a count that equals what Confirm tests (the whole selected set)."""
from types import SimpleNamespace

from capitalguard.interfaces.telegram.keyboards import build_channel_picker_keyboard


def _ch(i, active=True, title=None):
    return SimpleNamespace(telegram_channel_id=i, title=title or f"C{i}", is_active=active)


def _kb(selected, chans, page=1, per_page=6):
    kb = build_channel_picker_keyboard("tok123456789abcdef", chans, selected, page=page, per_page=per_page)
    return [b for row in kb.inline_keyboard for b in row]


def _publish(buttons):
    return next(b.text for b in buttons if "Review Selected" in b.text)


def test_icons_selected_unselected_inactive():
    t = {b.text for b in _kb({-1001}, [_ch(-1001, title="A"), _ch(-1002, title="B"), _ch(-1003, False, "C")])}
    assert {"✅ A", "⬜ B", "❌ C", "🔎 مراجعة المختارة Review Selected (1)"} <= t
    assert not any("☑️" in x for x in t)


def test_empty_selection_shows_zero_and_no_warning():
    b = _kb(set(), [_ch(-1001)])
    assert _publish(b) == "🔎 مراجعة المختارة Review Selected (0)"
    assert b[0].text == "⬜ C-1001"


def test_selected_inactive_listed_channel_counts():
    b = _kb({-1003}, [_ch(-1001), _ch(-1003, False)])
    assert _publish(b) == "🔎 مراجعة المختارة Review Selected (1)"


def test_unlisted_selected_id_is_flagged_not_hidden():
    b = _kb({-1099}, [_ch(-1001), _ch(-1002)])
    assert _publish(b) == "🔎 مراجعة المختارة Review Selected (1) ⚠️ 1 غير مدرجة unlisted"
    b2 = _kb({-1001, -1099}, [_ch(-1001)])
    assert _publish(b2) == "🔎 مراجعة المختارة Review Selected (2) ⚠️ 1 غير مدرجة unlisted"


def test_count_covers_all_pages_not_only_the_current_one():
    chans = [_ch(-1000 - i) for i in range(1, 26)]
    sel = {c.telegram_channel_id for c in chans}
    for page in (1, 5):
        assert _publish(_kb(sel, chans, page=page)) == "🔎 مراجعة المختارة Review Selected (25)"


def test_count_equals_truthiness_confirm_uses():
    # Confirm does `if not selected_ids`: zero label iff the set is empty, for any contents.
    for sel in (set(), {-1001}, {-1099}, {"-1001"}, {0}):
        label = _publish(_kb(sel, [_ch(-1001)]))
        assert label.startswith("🔎 مراجعة المختارة Review Selected (0)") == (not sel)


def test_numeric_string_id_is_counted_and_flagged_since_confirm_would_treat_it_as_nonempty():
    label = _publish(_kb({"-1001"}, [_ch(-1001)]))
    assert label == "🔎 مراجعة المختارة Review Selected (1) ⚠️ 1 غير مدرجة unlisted"


def test_malformed_listed_channel_id_keeps_the_existing_error_keyboard():
    # Pre-existing behavior (row builder coerces ids with int()); the label change must not alter it.
    chans = [_ch(-1001), SimpleNamespace(telegram_channel_id="x", title="bad", is_active=True)]
    t = [b.text for b in _kb({-1001}, chans)]
    assert t == ["❌ خطأ — العودة للمراجعة Back to Review"]


def test_callbacks_unchanged_by_selection():
    chans = [_ch(-1001)]
    assert [b.callback_data for b in _kb({-1001}, chans)] == [b.callback_data for b in _kb(set(), chans)]
