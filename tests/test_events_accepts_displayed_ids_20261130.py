"""/events must accept the identifiers the bot displays (OWNER/R-000013, R-000013, REC-..., T-/TRD- for trades)
and the bare number, scoped to the caller's own records. Real handler, real AuditService, real session."""
import inspect
import types
from decimal import Decimal

import pytest

from capitalguard.application.services.audit_service import AuditService
from capitalguard.domain.entities import UserTradeStatus
from capitalguard.infrastructure.db.models import ChannelCatalog, RecommendationChannelRef, RecommendationEvent, UserTrade, UserTradeEvent, UserType
from capitalguard.infrastructure.db.repository import RecommendationRepository, UserRepository

from tests.test_reconcile_independent_session import _make_rec, registry as _base_registry  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.fixture()
def registry(_base_registry):
    """The shared fixture removes the scoped session from the teardown context, which is not the async test's own scope,
    so every test here leaked one pooled connection and the 16th test timed out on the QueuePool. Close what the test opened."""
    opened = []

    def make():
        s = _base_registry()
        opened.append(s)
        return s
    yield make
    for s in opened:
        s.close()


class _Msg:
    def __init__(self):
        self.sent = []

    async def reply_html(self, text, *a, **k):
        self.sent.append(text)


async def _run(c, monkeypatch, session, user, arg, chat_type="private"):
    monkeypatch.setattr(c, "get_service", lambda *a, **k: AuditService(RecommendationRepository(), UserRepository))
    msg = _Msg()
    await inspect.unwrap(c.events_cmd)(types.SimpleNamespace(message=msg, effective_chat=types.SimpleNamespace(type=chat_type)), types.SimpleNamespace(args=[arg]), db_session=session, db_user=user)
    return "\n".join(msg.sent)


def _analyst(s, tg):
    rec = _make_rec(s, tg)
    user = UserRepository(s).find_by_telegram_id(tg)
    user.user_type = UserType.ANALYST
    rec.analyst_sequence = 13
    rec.public_ref = f"REC-TEST{tg}"
    s.add(RecommendationEvent(recommendation_id=rec.id, event_type="CREATED_PENDING", event_data={}))
    cat = ChannelCatalog(telegram_channel_id=-1008100 - tg, title="C", channel_code=f"CH-{tg}")
    s.add(cat); s.flush()
    s.add(RecommendationChannelRef(recommendation_id=rec.id, channel_catalog_id=cat.id, channel_sequence=7))
    s.commit()
    return rec, user


@pytest.mark.parametrize("fmt", ["R-000013", "r-000013", "USR-000001/R-000013", "REC-TEST8101", "7"])  # bare = public channel sequence on the card, not row id
async def test_every_displayed_form_resolves_to_the_events(registry, monkeypatch, fmt):
    from capitalguard.interfaces.telegram import commands as c
    s = registry()
    rec, user = _analyst(s, 8101)
    out = await _run(c, monkeypatch, s, user, fmt.format(id=rec.id))
    assert "سجل أحداث التوصية" in out and "CREATED_PENDING" not in out, out


@pytest.mark.parametrize("bad", ["R-000014", "T-000013", "REC-NOPE", "R-abc", "../etc", "R-0000130", "١٢٣٤٥٦٧٨٩٠١", "999999999"])
async def test_unknown_or_wrong_kind_reference_says_not_found(registry, monkeypatch, bad):
    from capitalguard.interfaces.telegram import commands as c
    s = registry()
    rec, user = _analyst(s, 8102)
    out = await _run(c, monkeypatch, s, user, bad)
    assert "CREATED_PENDING" not in out and "لا يوجد سجل بهذا الرقم" in out, out


async def test_another_users_reference_never_leaks_events(registry, monkeypatch):
    from capitalguard.interfaces.telegram import commands as c
    s = registry()
    rec, owner = _analyst(s, 8103)
    other = UserRepository(s).find_or_create(telegram_id=8104, first_name="O")
    other.user_type = UserType.ANALYST
    s.commit()
    for ref in ("R-000013", "REC-TEST8103"):
        out = await _run(c, monkeypatch, s, other, ref)
        assert "CREATED_PENDING" not in out and "لا يوجد سجل بهذا الرقم" in out, out


async def test_trader_trade_reference_resolves(registry, monkeypatch):
    from capitalguard.interfaces.telegram import commands as c
    s = registry()
    owner = UserRepository(s).find_or_create(telegram_id=8105, first_name="T")
    owner.user_type = UserType.TRADER
    t = UserTrade(user_id=owner.id, asset="BTCUSDT", side="LONG", entry=Decimal("100"), stop_loss=Decimal("90"),
                  targets=[{"price": "200", "close_percent": 100}], status=UserTradeStatus.ACTIVATED,
                  trader_sequence=4, public_ref="TRD-TEST8105")
    s.add(t)
    s.commit()
    s.add(UserTradeEvent(user_trade_id=t.id, event_type="ACTIVATED", event_data={}))
    s.commit()
    for ref in ("T-000004", "USR-9/T-000004", "TRD-TEST8105"):
        out = await _run(c, monkeypatch, s, owner, ref)
        assert "سجل أحداث الصفقة" in out and "ACTIVATED" not in out, ref
    assert "لا يوجد سجل بهذا الرقم" in await _run(c, monkeypatch, s, owner, "R-000004")


async def test_another_analysts_bare_number_is_not_found_and_leaks_nothing(registry, monkeypatch):
    from capitalguard.interfaces.telegram import commands as c
    s = registry()
    rec, owner = _analyst(s, 8106)
    other = UserRepository(s).find_or_create(telegram_id=8107, first_name="O")
    other.user_type = UserType.ANALYST
    s.commit()
    out = await _run(c, monkeypatch, s, other, str(rec.id))
    assert "CREATED_PENDING" not in out and "لا يوجد سجل بهذا الرقم" in out and "Access denied" not in out, out


async def test_arabic_indic_digits_resolve_and_unicode_digits_never_crash(registry, monkeypatch):
    from capitalguard.interfaces.telegram import commands as c
    s = registry()
    rec, user = _analyst(s, 8108)
    arabic = "7".translate({ord(str(i)): "٠١٢٣٤٥٦٧٨٩"[i] for i in range(10)})
    out = await _run(c, monkeypatch, s, user, arabic)
    assert "سجل أحداث التوصية" in out and "CREATED_PENDING" not in out
    assert "لا يوجد سجل بهذا الرقم" in await _run(c, monkeypatch, s, user, "²³")      # superscript digits: isdigit() true, int() fails
    assert "لا يوجد سجل بهذا الرقم" in await _run(c, monkeypatch, s, user, "R-٠٠٠٠١٤")


async def test_usage_text_prefers_the_displayed_reference(registry, monkeypatch):
    from capitalguard.interfaces.telegram import commands as c
    msg = _Msg()
    await inspect.unwrap(c.events_cmd)(types.SimpleNamespace(message=msg), types.SimpleNamespace(args=[]), db_session=object(), db_user=types.SimpleNamespace(user_type=UserType.ANALYST, telegram_user_id=1, id=1))
    assert "/events 1234" in msg.sent[0] and "رقم التوصية كما يظهر على بطاقتها" in msg.sent[0]


async def test_basis_flags_only_in_the_owning_analysts_private_chat(registry, monkeypatch):
    from capitalguard.interfaces.telegram import commands as c
    s = registry()
    rec, owner = _analyst(s, 8110)
    rec.native_order_kind = "LIMIT"
    rec.native_acceptance_revision = "synthetic-private-revision"
    rec.entry_activation_price = Decimal("0")
    s.commit()
    ref = rec.public_ref
    other = UserRepository(s).find_or_create(telegram_id=8111, first_name="O")
    other.user_type = UserType.ANALYST
    s.commit()
    own = await _run(c, monkeypatch, s, owner, ref)
    assert "دليل العائد الأصيل غير كافٍ" in own and "صفر أو غير صالح" in own
    assert "synthetic-private-revision" not in own
    group = await _run(c, monkeypatch, s, owner, ref, chat_type="group")
    assert "سجل أحداث التوصية" in group and "CREATED_PENDING" not in group and "تشخيص أساس النتيجة" not in group
    denied = await _run(c, monkeypatch, s, other, ref)
    assert "لا يوجد سجل بهذا الرقم" in denied and "تشخيص أساس النتيجة" not in denied


async def test_paper_horizon_line_is_private_and_owner_only(registry, monkeypatch):
    from capitalguard.interfaces.telegram import commands as c

    s = registry()
    rec, owner = _analyst(s, 8112)
    rec.native_order_kind = 'BREAKOUT'
    rec.native_price_policy = 'WRITTEN_FIXED'
    rec.native_acceptance_revision = 'spot-paper-v1:' + 'a' * 32
    rec.asset, rec.market = 'BTCUSDT', 'Spot'
    events = RecommendationRepository().get_events_for_recommendation(s, rec.id)
    assert len(events) == 1
    events[0].event_data = {'explicit_order_kind': 'BREAKOUT'}
    other = UserRepository(s).find_or_create(telegram_id=8113, first_name='Other')
    other.user_type = UserType.ANALYST
    s.commit()
    own = await _run(c, monkeypatch, s, owner, rec.public_ref)
    assert 'أفق قبول Spot الورقي: لم يثبت' in own
    assert rec.native_acceptance_revision not in own
    assert 'أفق قبول Spot الورقي' not in await _run(c, monkeypatch, s, owner, rec.public_ref, chat_type='group')
    assert 'أفق قبول Spot الورقي' not in await _run(c, monkeypatch, s, other, rec.public_ref)


async def test_hash_literal_and_ambiguity_guidance(registry, monkeypatch):
    from capitalguard.interfaces.telegram import commands as c
    s = registry()
    rec, user = _analyst(s, 8120)
    assert rec.id != 7  # rendered channel sequence differs from row id
    out = await _run(c, monkeypatch, s, user, "#7")
    assert "سجل أحداث التوصية" in out
    # second channel, same sequence, same analyst -> explicit ambiguity guidance
    rec2, _ = _analyst(s, 8121)
    rec2.analyst_id = user.id
    s.commit()
    out = await _run(c, monkeypatch, s, user, "#7")
    assert "أكثر من قناة" in out and "سجل أحداث التوصية" not in out
