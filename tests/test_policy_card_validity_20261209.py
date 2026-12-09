"""Policy PR slice A: 12-hour eligibility from the publish time and 30-minute card validity from the issue stamp.
Both presses (WATCH and PERSONAL) refuse visibly and write nothing. A RETRO_PENDING retry settles a row the owner already
chose inside the windows, so the windows govern the first press only. Real batch rows; the press clock is frozen with
fa.NOW0 (fa._fresh_end, see test_follow_adopts_run_20261208)."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

import tests.test_follow_adopts_run_20261208 as fa
from tests.test_follow_adopts_run_20261208 import _fresh_end  # noqa: F401  (autouse: freezes the press clock at fa.NOW0)
from capitalguard.infrastructure.db.models import UserTrade, UserTradeStatus
from capitalguard.interfaces.telegram import historical_forwarding_handler as h
from tests.test_watch_button_historical_card_20261208 import READING, _batch
from tests.test_watch_first_caller_20261208 import _svc
from tests.test_p1_unified_activation_20261206 import _analyst  # noqa: F401
from tests.test_reconcile_independent_session import registry  # noqa: F401


@pytest.fixture(autouse=True)
def _open_gap(monkeypatch):
    """These tests are about the policy windows, not the walk: the gap answers OPEN unless a test installs its own."""
    async def open_(*a, **k):
        return {"status": "OPEN", "tp_events": []}
    monkeypatch.setattr(h, "_follow_gap_verdict", open_)


def _offer(published_age=30):
    published = fa.NOW0 - timedelta(seconds=published_age)
    return {"reading": dict(READING), "published_at": published.isoformat(), "channel": {"id": -100555, "title": "C"}, "raw_text": "t",
            "run": {"signal_id": 5, "replay_run_id": 9, "coverage_end": fa.END.isoformat(), "lifecycle_status": "ACTIVE_POSITION"}}


def _card(s, u, offer=None, issued_age=None, extra=None):
    b = _batch(s, u, offer=offer if offer is not None else _offer())
    meta = dict(b.metadata_json or {})
    if issued_age is not None:
        meta["card_issued_at"] = (fa.NOW0 - timedelta(seconds=issued_age)).isoformat()
    if extra:
        meta.update(extra)
    b.metadata_json = meta
    s.commit()
    return b


def _call(monkeypatch, fn, s, user, batch_id):
    svc = _svc()
    monkeypatch.setattr("capitalguard.interfaces.telegram.helpers.get_service", lambda *a, **k: svc)
    q = MagicMock()
    q.answer, q.edit_message_reply_markup, q.message.reply_text = AsyncMock(), AsyncMock(), AsyncMock()
    q.message.text_html = None
    asyncio.run(fn(q, MagicMock(), s, user, batch_id))
    return q


def _texts(q):
    return " | ".join(str(c.args[0]) for c in q.message.reply_text.await_args_list)


# --- the helpers ---

def test_eligibility_boundaries():
    young = fa.NOW0 - timedelta(hours=h.ELIGIBILITY_HOURS) + timedelta(seconds=1)
    old = fa.NOW0 - timedelta(hours=h.ELIGIBILITY_HOURS) - timedelta(seconds=1)
    assert h.eligibility_stale(young, fa.NOW0) is None
    assert h.eligibility_stale(old, fa.NOW0) == "ELIGIBILITY_EXPIRED"
    assert h.eligibility_stale(None, fa.NOW0) is None            # missing publish time is the personal side's own refusal
    naive = (fa.NOW0 - timedelta(days=2)).replace(tzinfo=None)
    assert h.eligibility_stale(naive, fa.NOW0) == "ELIGIBILITY_EXPIRED"


def test_card_validity_boundaries_and_fallbacks(registry):
    s = registry()
    u, _ = _analyst(s, 889001)
    fresh = _card(s, u, issued_age=h.CARD_VALIDITY_MINUTES * 60 - 1)
    old = _card(s, u, issued_age=h.CARD_VALIDITY_MINUTES * 60 + 1)
    no_stamp = _card(s, u)                                       # pre-stamp batch: falls back to the row's creation
    assert h.card_validity_expired(fresh.metadata_json, fresh, fa.NOW0) is False
    assert h.card_validity_expired(old.metadata_json, old, fa.NOW0) is True
    assert h.card_validity_expired(no_stamp.metadata_json, no_stamp, fa.NOW0) is False
    assert h.card_issued_at({"card_issued_at": "not-a-date"}, no_stamp) is not None   # a corrupt stamp falls back too


# --- the presses ---

def test_watch_press_refuses_after_12h_and_writes_nothing(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 889002)
    b = _card(s, u, offer=_offer(published_age=12 * 3600 + 1))
    q = _call(monkeypatch, h._watch_press, s, u, b.id)
    assert s.query(UserTrade).count() == 0
    assert "أهلية الـ12 ساعة" in _texts(q)
    s.refresh(b)
    assert "watch_result" not in b.metadata_json and "watch_deferred" not in b.metadata_json


def test_watch_press_refuses_an_expired_card_and_writes_nothing(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 889003)
    b = _card(s, u, issued_age=31 * 60)
    q = _call(monkeypatch, h._watch_press, s, u, b.id)
    assert s.query(UserTrade).count() == 0
    assert "صلاحية البطاقة" in _texts(q)
    s.refresh(b)
    assert "watch_result" not in b.metadata_json


def test_watch_press_inside_both_windows_creates_the_row(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 889004)
    b = _card(s, u, offer=_offer(published_age=11 * 3600), issued_age=29 * 60)
    _call(monkeypatch, h._watch_press, s, u, b.id)
    row = s.query(UserTrade).one()
    assert row.tracking_kind == "WATCH"


def test_personal_press_refuses_after_12h_and_writes_nothing(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 889005)
    b = _card(s, u, offer=_offer(published_age=12 * 3600 + 1))
    q = _call(monkeypatch, h._personal_press, s, u, b.id)
    assert s.query(UserTrade).count() == 0
    assert "أهلية الـ12 ساعة" in _texts(q)
    s.refresh(b)
    assert "personal_result" not in b.metadata_json


def test_personal_press_refuses_an_expired_card_and_writes_nothing(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 889006)
    b = _card(s, u, issued_age=31 * 60)
    q = _call(monkeypatch, h._personal_press, s, u, b.id)
    assert s.query(UserTrade).count() == 0
    assert "صلاحية البطاقة" in _texts(q)
    s.refresh(b)
    assert "personal_result" not in b.metadata_json


def test_personal_press_inside_both_windows_creates_the_row(registry, monkeypatch):
    s = registry()
    u, _ = _analyst(s, 889007)
    b = _card(s, u, offer=_offer(published_age=11 * 3600), issued_age=29 * 60)
    _call(monkeypatch, h._personal_press, s, u, b.id)
    assert s.query(UserTrade).one().status == UserTradeStatus.PENDING_ACTIVATION


def test_a_retro_pending_retry_is_not_blocked_by_the_windows(registry, monkeypatch):
    """The first press created the row inside the windows; the retry settles it. Both windows expired in between: the press
    must reach the gate (here the walk cannot complete, so the row stays RETRO_PENDING), never a policy refusal."""
    s = registry()
    u, _ = _analyst(s, 889008)
    old_end = (fa.NOW0 - timedelta(minutes=5)).replace(second=0, microsecond=0)
    run = {"signal_id": 5, "replay_run_id": 9, "coverage_end": old_end.isoformat(), "lifecycle_status": "ACTIVE_POSITION"}
    offer = _offer(published_age=13 * 3600)
    offer["run"] = run
    b = _card(s, u, offer=offer, issued_age=45 * 60, extra={"personal_result": {"trade_id": 414141, "status": "RETRO_PENDING"}})

    async def hole(*a, **k):
        raise h._GapWalkIncomplete("WALK_HOLE")
    monkeypatch.setattr(h, "_follow_gap_verdict", hole)
    q = _call(monkeypatch, h._personal_press, s, u, b.id)
    text = _texts(q)
    assert "بانتظار اكتمال التتبع" in text                       # the gate answered, not the windows
    assert "أهلية" not in text and "صلاحية البطاقة" not in text
    s.refresh(b)
    assert b.metadata_json["personal_result"]["status"] == "RETRO_PENDING"


def test_the_issue_stamp_is_written_where_the_offer_is_stored():
    """Static guard: the card's issue stamp is written with the watch_offer on the batch (the 30-minute validity counts from it)."""
    import inspect
    import re
    src = re.sub(r"\s+", " ", inspect.getsource(h))
    assert '"watch_offer": watch_offer, "card_issued_at": datetime.now(timezone.utc).isoformat()' in src
