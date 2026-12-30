"""F-70: analyst/Telegram-controlled text interpolated into parse_mode=HTML replies is escaped."""
import html
import types

import pytest

P = '<b>ev"il</b> & <i>'
E = html.escape(P)


def _unwrap(fn):
    while hasattr(fn, "__wrapped__"):
        fn = fn.__wrapped__
    return fn


class _Msg:
    def __init__(self):
        self.sent = []

    async def reply_html(self, text, **k):
        self.sent.append(text)

    async def reply_text(self, text, **k):
        self.sent.append(text)


_C_CONTRACT = {
    "inputs": {"received": 1, "accounted": 1, "reconciled": True, "unaccounted": 0, "breakdown": {"closed_stop": 1}},
    "outcome": {"measurable": {"count": 1, "win": 1, "loss": 0, "breakeven": 0, "closed_records": 1,
                               "win_rate_pct": 100.0, "sum_price_return_pct": None},
                "not_measurable": {}, "target_hits": {"hit": 0, "of": 1, "unjudgeable": 0, "basis": "ACTIVATED_RECORDS"}},
    "eligibility": {"min_sample": 1, "gate": "DECLARED_DENOMINATOR", "measurable_count": 1, "ratios_shown": True, "reason": None},
    "r_multiple": {"availability": "NOT_ELIGIBLE", "reason": "RISK_SERIES_NOT_STORED"},
    "active_partial": 0, "scope": {"kind": "analyst", "id": 7}, "contract": "summary_c_v1",
}


def _assert_escaped(sent, expect_escaped=True):
    assert sent, "handler did not reach reply_html"
    text = "\n".join(sent)
    assert P not in text and "<i>ev" not in text
    if expect_escaped:
        assert E in text


@pytest.mark.asyncio
async def test_channels_cmd_escapes_channel_title(monkeypatch):
    from capitalguard.interfaces.telegram import commands as c

    class _CR:
        def __init__(self, s):
            pass

        def list_by_analyst(self, uid, only_active=False):
            return [types.SimpleNamespace(title=P, is_active=True)]

    monkeypatch.setattr(c, "ChannelRepository", _CR)
    msg = _Msg()
    await _unwrap(c.channels_cmd)(types.SimpleNamespace(message=msg), types.SimpleNamespace(args=[]),
                                  db_session=None, db_user=types.SimpleNamespace(id=1))
    _assert_escaped(msg.sent)


@pytest.mark.asyncio
async def test_find_analysts_escapes_public_name_and_code(monkeypatch):
    from capitalguard.interfaces.telegram import commands as c

    rec = {"public_name": P, "analyst_code": P, "analyst_id": 7, "eligible_for_ranking": True, "sample_size": 9, "minimum_sample_size": 5,
           "win_rate_pct": 50.0, "total_pnl_pct": 1.0, "specialty_market": None, "strategy_style": None,
           "max_drawdown_pct": 1.0, "risk_exposure_pct": 1.0, "active_recommendations": 0, "freshness_days": None}

    class _S:
        def __init__(self, **k):
            pass

        def find_analysts(self, *a, **k):
            return [rec]

    monkeypatch.setattr(c, "AnalystDiscoveryService", _S)
    from capitalguard.application.services import summary_contract as sc
    monkeypatch.setattr(sc, "summarize_analyst", lambda *a, **k: _C_CONTRACT)
    msg = _Msg()
    await _unwrap(c.find_analysts_cmd)(types.SimpleNamespace(message=msg), types.SimpleNamespace(args=[]),
                                       db_session=None, db_user=None)
    _assert_escaped(msg.sent)


@pytest.mark.asyncio
async def test_compare_analyst_escapes_code_filters_and_channel_fields(monkeypatch, db_session):
    from capitalguard.interfaces.telegram import commands as c

    class _Repo:
        def __init__(self, s):
            pass

        def find_analyst_by_identity(self, ident):
            return types.SimpleNamespace(id=1, analyst_code=P, first_name=P)

    # Real selection path: the channel now comes from a real DB population, not a mocked service.
    from capitalguard.infrastructure.db.models import ChannelCatalog, RecommendationChannelRef

    catalog = ChannelCatalog(telegram_channel_id=-200009, title=P, channel_code=P)
    db_session.add(catalog)
    db_session.flush()
    # The record matches the (normalized) applied filters, so the real selection keeps the channel.
    rec = _db_rec(1, asset=P.upper(), market=P)
    db_session.add(rec)
    db_session.flush()
    db_session.add(RecommendationChannelRef(recommendation_id=rec.id, channel_catalog_id=catalog.id, channel_sequence=1))
    db_session.flush()

    monkeypatch.setattr(c, "UserRepository", _Repo)
    from capitalguard.application.services import summary_contract as sc
    monkeypatch.setattr(sc, "summarize_channel", lambda *a, **k: _C_CONTRACT)
    msg = _Msg()
    ctx = types.SimpleNamespace(args=["AN-1", f"market={P}", f"asset={P}"])
    await _unwrap(c.compare_analyst_cmd)(types.SimpleNamespace(message=msg), ctx, db_session=db_session, db_user=None)
    _assert_escaped(msg.sent)
    text = "\n".join(msg.sent)
    assert text.count(E) >= 4  # name, market, asset, channel_title (code stays in record)


@pytest.mark.asyncio
async def test_start_restricted_and_welcome_escape_first_name(monkeypatch):
    from capitalguard.interfaces.telegram import commands as c

    class _UR:
        def __init__(self, s):
            pass

        def find_or_create(self, **k):
            return types.SimpleNamespace(is_active=True, user_type=c.UserType.TRADER)

    async def no(*a, **k):
        return False

    async def yes(*a, **k):
        return True

    async def unexpected_menu_io(*args, **kwargs):
        dispatch = kwargs.get("dispatch")
        if dispatch is not None:
            await dispatch(c.role_menu.Menu(True, True, False, False, True), None)
        return True  # E: role menu refreshes for every private user

    monkeypatch.setattr(c, "UserRepository", _UR)
    monkeypatch.setattr(c.settings, "TELEGRAM_ROLE_MENU_TEST_CHAT_ID", 777)
    monkeypatch.setattr(c.role_menu, "refresh_display", unexpected_menu_io)
    monkeypatch.setattr(c.role_menu, "clear_display", unexpected_menu_io)
    user = types.SimpleNamespace(id=5, first_name=P, username="u")
    for gate, expect_name in ((no, False), (yes, True)):
        monkeypatch.setattr(c, "_check_channel_membership", gate)
        msg = _Msg()
        update = types.SimpleNamespace(message=msg, effective_user=user,
                                       effective_chat=types.SimpleNamespace(type="private", id=user.id))
        await _unwrap(c.start_cmd)(update, types.SimpleNamespace(args=[], user_data={}, bot=object()), db_session=None)
        _assert_escaped(msg.sent, expect_escaped=expect_name)
        if not expect_name:
            assert "لم يبدأ الاستخدام بعد" in msg.sent[0] and P not in msg.sent[0] and E not in msg.sent[0]


@pytest.mark.asyncio
async def test_start_track_deeplink_escapes_service_labels(monkeypatch):
    from capitalguard.interfaces.telegram import commands as c

    class _UR:
        def __init__(self, s):
            pass

        def find_or_create(self, **k):
            return types.SimpleNamespace(is_active=True, user_type=c.UserType.TRADER, telegram_user_id=5)

    async def yes(*a, **k):
        return True

    class _TS:
        async def create_trade_from_recommendation(self, *a, **k):
            return {"success": True, "source_public_ref": P, "source_analyst_code": P, "channel_code": P,
                    "status": P, "display_ref": P, "asset": P}

    monkeypatch.setattr(c, "UserRepository", _UR)
    monkeypatch.setattr(c, "_check_channel_membership", yes)
    monkeypatch.setattr(c, "get_service", lambda *a, **k: _TS())
    async def authorized(*_args, **_kwargs):
        return types.SimpleNamespace(source=types.SimpleNamespace(recommendation_id=7))
    monkeypatch.setattr(c, "authorize_scalar_source", authorized)
    msg = _Msg()
    await _unwrap(c.start_cmd)(types.SimpleNamespace(message=msg, effective_message=msg, effective_chat=types.SimpleNamespace(id=5, type="private"), effective_user=types.SimpleNamespace(id=5, first_name="x", username="u")),
                               types.SimpleNamespace(args=["track_7"], user_data={}, bot=types.SimpleNamespace()), db_session=None)
    _assert_escaped(msg.sent)
    text = "\n".join(msg.sent)
    # Unqualified service labels/refs/status are never echoed: Arabic fallbacks
    # replace them, and only the asset is shown (HTML-escaped exactly once).
    assert text.count(E) == 1
    assert "بدأت المتابعة" in text and "إشارة محلل" in text and "القناة غير متاحة" in text
    assert text.count("المرجع غير متاح") == 2 and "الحالة غير متاحة" in text


@pytest.mark.asyncio
async def test_start_track_deeplink_error_text_is_escaped(monkeypatch):
    from capitalguard.interfaces.telegram import commands as c

    class _UR:
        def __init__(self, s):
            pass

        def find_or_create(self, **k):
            return types.SimpleNamespace(is_active=True, user_type=c.UserType.TRADER, telegram_user_id=5)

    async def yes(*a, **k):
        return True

    class _TS:
        async def create_trade_from_recommendation(self, *a, **k):
            return {"success": False, "error": P}

    monkeypatch.setattr(c, "UserRepository", _UR)
    monkeypatch.setattr(c, "_check_channel_membership", yes)
    monkeypatch.setattr(c, "get_service", lambda *a, **k: _TS())
    async def authorized(*_args, **_kwargs):
        return types.SimpleNamespace(source=types.SimpleNamespace(recommendation_id=7))
    monkeypatch.setattr(c, "authorize_scalar_source", authorized)
    msg = _Msg()
    await _unwrap(c.start_cmd)(types.SimpleNamespace(message=msg, effective_message=msg, effective_chat=types.SimpleNamespace(id=5, type="private"), effective_user=types.SimpleNamespace(id=5, first_name="x", username="u")),
                               types.SimpleNamespace(args=["track_7"], user_data={}, bot=types.SimpleNamespace()), db_session=None)
    # A non-Arabic service error is never echoed (escaped or not): the fixed
    # Arabic refusal replaces it, with a single warning sign.
    assert msg.sent == ["⚠️ تعذر التحقق من المنشور المصدر. افتح رابط المتابعة من المنشور الأصلي أو حدّث بطاقته."], msg.sent
    assert P not in msg.sent[0] and E not in msg.sent[0]


def _events_update_ctx(events=None, exc=None):
    from capitalguard.interfaces.telegram import commands as c

    class _Audit:
        def get_recommendation_events_for_user(self, rid, uid, session=None, *, is_admin=False):
            if exc:
                raise exc
            return events

    msg = _Msg()
    return c, msg, types.SimpleNamespace(message=msg), types.SimpleNamespace(args=["5"]), _Audit()


@pytest.mark.asyncio
async def test_events_cmd_escapes_type_mode_timestamp(monkeypatch):
    ev = [{"type": P, "timestamp": P, "data": {"mode": P}}]
    c, msg, upd, ctx, audit = _events_update_ctx(ev)
    monkeypatch.setattr(c, "get_service", lambda *a, **k: audit)
    await _unwrap(c.events_cmd)(upd, ctx, db_session=None,
                                db_user=types.SimpleNamespace(user_type=c.UserType.ANALYST, telegram_user_id=1, id=1))
    _assert_escaped(msg.sent)
    text = "\n".join(msg.sent)
    # Type and mode are presented through Arabic labels (unknown -> generic),
    # never echoed; only the timestamp is shown, HTML-escaped exactly once.
    assert text.count(E) == 1
    assert "سجل أحداث التوصية" in text and "حدث مسجّل" in text and "وضع غير متاح" in text


@pytest.mark.asyncio
async def test_events_cmd_escapes_value_error_text(monkeypatch):
    c, msg, upd, ctx, audit = _events_update_ctx(exc=ValueError(P))
    monkeypatch.setattr(c, "get_service", lambda *a, **k: audit)
    await _unwrap(c.events_cmd)(upd, ctx, db_session=None,
                                db_user=types.SimpleNamespace(user_type=c.UserType.ANALYST, telegram_user_id=1, id=1))
    # An unknown ValueError text is no longer echoed at all (see test_commands_value_error_disclosure.py); nothing raw leaks.
    assert msg.sent and P not in "".join(msg.sent) and "<b>ev" not in "".join(msg.sent)


def _u16(s):
    return len(s.encode("utf-16-le")) // 2


async def _run_events(monkeypatch, ev):
    c, msg, upd, ctx, audit = _events_update_ctx(ev)
    monkeypatch.setattr(c, "get_service", lambda *a, **k: audit)
    await _unwrap(c.events_cmd)(upd, ctx, db_session=None,
                                db_user=types.SimpleNamespace(user_type=c.UserType.ANALYST, telegram_user_id=1, id=1))
    return msg.sent


@pytest.mark.asyncio
async def test_events_cmd_long_list_is_cut_on_whole_lines_with_marker_within_utf16_bound(monkeypatch):
    ev = [{"type": "EVENT_%03d" % i, "timestamp": "2026-11-29T10:00:00", "data": {"mode": "AUTO"}} for i in range(300)]
    sent = await _run_events(monkeypatch, ev)
    out = sent[0]
    assert _u16(out) <= 4096 and out.endswith("(القائمة مقتطعة)")
    body = out.split("\n")[1:-1]
    assert body and all(l.endswith("2026-11-29T10:00:00") for l in body)  # only complete lines
    assert out.count("<b>") == out.count("</b>")
    assert out.startswith("<b>📜 سجل أحداث التوصية")
    assert "حدث مسجّل" in out and "تلقائي" in out and "EVENT_" not in out
    assert 0 < len(body) < 300


@pytest.mark.asyncio
async def test_events_cmd_many_non_bmp_emoji_stay_within_utf16_bound(monkeypatch):
    ev = [{"type": "😀" * 20, "timestamp": "2026-11-29T10:00:00", "data": {"mode": "😀" * 10}} for _ in range(300)]
    out = (await _run_events(monkeypatch, ev))[0]
    assert _u16(out) <= 4096 and len(out) < _u16(out)  # code points are fewer than UTF-16 units here
    assert out.endswith("(القائمة مقتطعة)")
    assert "😀" not in out  # unknown type/mode are labelled in Arabic, never echoed


@pytest.mark.asyncio
async def test_events_cmd_entities_and_oversize_first_line_stay_whole_and_non_empty(monkeypatch):
    ev = [{"type": "OK", "timestamp": "&" * 5000, "data": {}}, {"type": "OK", "timestamp": "t", "data": {}}]
    out = (await _run_events(monkeypatch, ev))[0]
    assert out and "سجل أحداث التوصية" in out and _u16(out) <= 4096 and out.endswith("(القائمة مقتطعة)")
    assert "· نظامي · t" in out and "&" not in out  # oversize line omitted whole, short line kept
    ev2 = [{"type": "OK", "timestamp": "&" * 700, "data": {}} for _ in range(10)]
    out2 = (await _run_events(monkeypatch, ev2))[0]
    import re
    assert not re.search(r"&(?!amp;)", out2) and _u16(out2) <= 4096 and out2.endswith("(القائمة مقتطعة)")


@pytest.mark.asyncio
@pytest.mark.parametrize("huge", ["A" * 9000, "\u4e2d" * 5000, "\U0001F600" * 3000, "&" * 3000, "<" * 3000])
async def test_events_cmd_single_huge_event_is_omitted_whole_never_oversize(monkeypatch, huge):
    ev = [{"type": "OK", "timestamp": huge, "data": {}}, {"type": "OK", "timestamp": "t", "data": {}}]
    out = (await _run_events(monkeypatch, ev))[0]
    assert _u16(out) <= 4000
    assert out.startswith("<b>📜 سجل أحداث التوصية") and "· نظامي · t" in out and out.endswith("(القائمة مقتطعة)")
    assert huge[:20] not in out and "<<" not in out
    import re
    assert not re.search(r"&(?!amp;|lt;|gt;|quot;|#)", out)


@pytest.mark.asyncio
async def test_events_cmd_unexpected_error_logs_type_only(monkeypatch):
    import logging

    SECRET = "SECRET-ev-ABC"
    c, msg, upd, ctx, audit = _events_update_ctx(exc=RuntimeError(SECRET))
    monkeypatch.setattr(c, "get_service", lambda *a, **k: audit)
    records = []

    class H(logging.Handler):
        def emit(self, record):
            records.append(record)

    h = H(level=logging.DEBUG)
    c.log.addHandler(h)
    old = (c.log.level, c.log.disabled)
    c.log.setLevel(logging.DEBUG)
    c.log.disabled = False
    try:
        await _unwrap(c.events_cmd)(upd, ctx, db_session=None,
                                    db_user=types.SimpleNamespace(user_type=c.UserType.ANALYST, telegram_user_id=1, id=1))
    finally:
        c.log.removeHandler(h)
        c.log.setLevel(old[0])
        c.log.disabled = old[1]
    assert records
    text = "\n".join(r.getMessage() + repr(r.args) + str(r.exc_info) for r in records)
    assert SECRET not in text and "RuntimeError" in text


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [0, 1])
async def test_events_cmd_exact_budget_boundary(monkeypatch, extra):
    """Freeze the 4000 budget and marker reservation: a line landing exactly on the budget is kept (output
    is exactly 4000 units with the marker), one unit more is omitted."""
    title_len = _u16("<b>📜 سجل أحداث التوصية · المرجع غير متاح</b>")
    marker_len = _u16("\n… (القائمة مقتطعة)")
    budget = 4000 - marker_len

    def line_len(n):
        return _u16(f"• <b>حدث مسجّل</b> · نظامي · {'A' * n}")

    n = 1
    while title_len + 1 + line_len(n) < budget + extra:
        n += 1
    assert title_len + 1 + line_len(n) == budget + extra
    ev = [{"type": "OK", "timestamp": "A" * n, "data": {}}, {"type": "OK", "timestamp": "t", "data": {}}]
    out = (await _run_events(monkeypatch, ev))[0]
    if extra == 0:
        assert _u16(out) == 4000 and "A" * n in out and "· نظامي · t" not in out and out.endswith("(القائمة مقتطعة)")
    else:
        assert "A" * n not in out and "· نظامي · t" in out and _u16(out) < 4000 and out.endswith("(القائمة مقتطعة)")


@pytest.fixture(autouse=True)
def _numeric_events_target(monkeypatch):
    """These tests exercise rendering/error text with a numeric id and no DB; reference resolution has its own tests."""
    from capitalguard.interfaces.telegram import commands as _c
    monkeypatch.setattr(_c, "_resolve_events_target", lambda session, user, raw: int(raw))


@pytest.mark.anyio
async def test_registered_find_analysts_command_receives_its_injections(monkeypatch, db_session):
    """Regression (fcffebc9): the guards must stay on the registered command, not a helper.

    Calls the command EXACTLY as telegram does - no db_session/db_user kwargs - so it only
    works if @uow_transaction and @require_active_user wrap find_analysts_cmd itself.
    """
    from capitalguard.interfaces.telegram import commands as c

    msg = _Msg()
    update = types.SimpleNamespace(
        message=msg, callback_query=None,
        effective_user=types.SimpleNamespace(id=424242),
    )
    class _Scoped:
        def __call__(self):
            return db_session

        def remove(self):
            pass

    monkeypatch.setattr("capitalguard.infrastructure.db.uow.SessionScoped", _Scoped())
    monkeypatch.setattr(
        "capitalguard.infrastructure.db.uow.UserRepository",
        lambda session: types.SimpleNamespace(find_by_telegram_id=lambda tid: None),
    )
    active = types.SimpleNamespace(is_active=True)
    monkeypatch.setattr("capitalguard.interfaces.telegram.auth.get_db_user", lambda *a, **k: active)
    await c.find_analysts_cmd(update, types.SimpleNamespace(args=[]))  # empty real population
    assert any("لا محللين مطابقين" in sent for sent in msg.sent), "command never reached its guarded body"

    # Non-empty path through the same real guards against a REAL population: no mocked discovery.
    analyst = _mk_analyst(db_session, 434343, "Guarded Analyst")
    db_session.add(_db_rec(analyst.id))
    db_session.flush()
    msg2 = _Msg()
    update2 = types.SimpleNamespace(message=msg2, callback_query=None,
                                    effective_user=types.SimpleNamespace(id=424242))
    await c.find_analysts_cmd(update2, types.SimpleNamespace(args=[]))
    assert any("Guarded Analyst" in sent for sent in msg2.sent), "guarded body never rendered a record"


def test_basis_mix_formatter_is_pure_and_escapes_unknown_labels():
    """Regression (fcffebc9): the formatter is undecorated and escapes every non-allowlist label."""
    from capitalguard.interfaces.telegram import commands as c

    assert not hasattr(c._c_basis_mix_note, "__wrapped__"), "helper must stay pure: no decorators on it"
    note = c._c_basis_mix_note({"WEIGHTED_EXITS": 2, "EVIL<tag>": 1})
    assert "EVIL<tag>" not in note and "EVIL&lt;tag&gt;" in note
    assert c._c_basis_mix_note({}) == ""
    assert c._c_basis_mix_note(None) == ""


def _db_rec(analyst_id, *, status="CLOSED", exit_price="110", entry="100", events=("ACTIVATED", "SL_HIT"), side="LONG", asset="BTCUSDT", market=None):
    from decimal import Decimal

    from capitalguard.domain.entities import ExitStrategy, OrderType
    from capitalguard.infrastructure.db.models import Recommendation, RecommendationEvent

    rec = Recommendation(
        analyst_id=analyst_id, asset=asset, market=market, side=side,
        entry=Decimal(entry), stop_loss=Decimal("90"),
        targets=[{"price": "120", "close_percent": 100}],
        status=status, order_type=OrderType.MARKET,
        exit_strategy=ExitStrategy.CLOSE_AT_FINAL_TP,
        exit_price=Decimal(exit_price) if exit_price is not None else None,
        is_shadow=False,
    )
    rec.events = [RecommendationEvent(event_type=e, event_data={}) for e in events]
    return rec


def _mk_analyst(db_session, telegram_id, name):
    from capitalguard.domain.entities import UserType
    from capitalguard.infrastructure.db.models import AnalystProfile
    from capitalguard.infrastructure.db.repository import UserRepository

    analyst = UserRepository(db_session).find_or_create(
        telegram_id=telegram_id, user_type=UserType.ANALYST, first_name=name)
    db_session.add(AnalystProfile(user_id=analyst.id, public_name=name, is_public=True))
    db_session.flush()
    return analyst


@pytest.mark.anyio
async def test_find_analysts_shows_unknown_counts_from_a_real_population(db_session):
    """Reviewer fixture rule: the command runs against a real DB population, no mocked contract."""
    from capitalguard.interfaces.telegram import commands as c

    analyst = _mk_analyst(db_session, 515151, "Real Analyst")
    db_session.add(_db_rec(analyst.id))                                    # closed, stop evidence
    db_session.add(_db_rec(analyst.id, status="PENDING", exit_price=None, events=()))
    db_session.flush()

    msg = _Msg()
    await _unwrap(c.find_analysts_cmd)(types.SimpleNamespace(message=msg), types.SimpleNamespace(args=[]),
                                       db_session=db_session, db_user=None)
    text = "\n".join(msg.sent)
    assert "Real Analyst" in text
    assert "نسبة الفوز: 100.0% من 1 مغلقة مقاسة" in text  # contract ratio with its declared denominator
    assert "تنتظر التفعيل: 1" in text  # the pending record is named, never dropped
    assert "سجلات غير مصنفة" not in text  # no unknowns in this population, no line
    assert "Drawdown" not in text  # no legacy-engine metrics alongside the contract


@pytest.mark.anyio
async def test_compare_analyst_includes_channels_without_closed_legacy_records(db_session):
    """Reviewer: the comparison population is the C contract's, so a channel whose records are
    all still active still appears - a legacy closed-only selection must never hide it."""
    from capitalguard.infrastructure.db.models import ChannelCatalog, RecommendationChannelRef
    from capitalguard.interfaces.telegram import commands as c

    analyst = _mk_analyst(db_session, 626262, "Compare Analyst")
    closed_only = ChannelCatalog(telegram_channel_id=-200001, title="ClosedChan", channel_code="CH-CLOSED")
    active_only = ChannelCatalog(telegram_channel_id=-200002, title="ActiveChan", channel_code="CH-ACTIVE")
    db_session.add_all([closed_only, active_only])
    db_session.flush()
    rec_closed = _db_rec(analyst.id)
    rec_active = _db_rec(analyst.id, status="ACTIVE", exit_price=None, events=("ACTIVATED",))
    db_session.add_all([rec_closed, rec_active])
    db_session.flush()
    db_session.add(RecommendationChannelRef(recommendation_id=rec_closed.id, channel_catalog_id=closed_only.id, channel_sequence=1))
    db_session.add(RecommendationChannelRef(recommendation_id=rec_active.id, channel_catalog_id=active_only.id, channel_sequence=1))
    db_session.flush()

    identity = str(analyst.analyst_code or analyst.public_ref)
    msg = _Msg()
    await _unwrap(c.compare_analyst_cmd)(types.SimpleNamespace(message=msg),
                                         types.SimpleNamespace(args=[identity]),
                                         db_session=db_session, db_user=None)
    text = "\n".join(msg.sent)
    assert "ClosedChan" in text and "ActiveChan" in text  # the active-only channel does not disappear


@pytest.mark.anyio
async def test_find_analysts_ranks_by_the_contract_not_a_legacy_top10(db_session):
    """Reviewer: the legacy service top-10 must never pre-filter the contract ranking.

    W's contract ratio (100% over 4 measured) beats every competitor (80%), but its legacy
    win rate (4/6 with two unmeasurable losses) ranks it 11th - the old head dropped it.
    """
    from capitalguard.interfaces.telegram import commands as c

    w = _mk_analyst(db_session, 717171, "Contract Best")
    for _ in range(4):
        db_session.add(_db_rec(w.id, exit_price="110"))
    for _ in range(2):
        db_session.add(_db_rec(w.id, exit_price="90", side="SIDEWAYS"))  # unmeasurable: invalid side
    for n in range(10):
        other = _mk_analyst(db_session, 727200 + n, f"Legacy Peer {n}")
        for _ in range(4):
            db_session.add(_db_rec(other.id, exit_price="110"))
        db_session.add(_db_rec(other.id, exit_price="90"))
    db_session.flush()

    msg = _Msg()
    await _unwrap(c.find_analysts_cmd)(types.SimpleNamespace(message=msg), types.SimpleNamespace(args=[]),
                                       db_session=db_session, db_user=None)
    text = "\n".join(msg.sent)
    assert "Contract Best" in text, "the contract-best analyst was pre-filtered by a legacy top-10"
    assert "Legacy Peer" in text and text.index("Contract Best") < text.index("Legacy Peer")


@pytest.mark.anyio
async def test_find_analysts_contract_best_arrives_beyond_100_candidates(db_session):
    """Owner: no legacy cap decides candidacy - with more than 100 candidates, the contract-best
    analyst is still ranked and displayed after the Core sort."""
    from capitalguard.interfaces.telegram import commands as c

    for n in range(105):
        other = _mk_analyst(db_session, 818100 + n, f"Crowd {n:03d}")
        # Assert on a real runner-up, not an arbitrary name in a tie cut to ten.
        # Crowd 000 is 7/8 (87.5%); the other Crowd candidates are 5/6 (83.33%).
        for _ in range(7 if n == 0 else 5):
            db_session.add(_db_rec(other.id, exit_price="110"))
        db_session.add(_db_rec(other.id, exit_price="90"))
    best = _mk_analyst(db_session, 818999, "Beyond The Cap")
    for _ in range(6):
        db_session.add(_db_rec(best.id, exit_price="110"))  # 6/6 wins: 100%
    db_session.flush()

    msg = _Msg()
    await _unwrap(c.find_analysts_cmd)(types.SimpleNamespace(message=msg), types.SimpleNamespace(args=[]),
                                       db_session=db_session, db_user=None)
    text = "\n".join(msg.sent)
    assert "Beyond The Cap" in text, "a legacy cap pre-filtered the contract-best analyst"
    assert text.index("Beyond The Cap") < text.index("Crowd 000")


@pytest.mark.anyio
async def test_compare_analyst_selection_applies_the_same_filters_as_the_summary(db_session):
    """Owner: one Core population definition - a channel whose records are all outside the
    applied asset filter does not appear in the comparison."""
    from capitalguard.infrastructure.db.models import ChannelCatalog, RecommendationChannelRef
    from capitalguard.interfaces.telegram import commands as c

    analyst = _mk_analyst(db_session, 838383, "Filter Analyst")
    btc = ChannelCatalog(telegram_channel_id=-200011, title="BtcChan", channel_code="CH-BTC")
    eth = ChannelCatalog(telegram_channel_id=-200012, title="EthChan", channel_code="CH-ETH")
    db_session.add_all([btc, eth])
    db_session.flush()
    rec_btc = _db_rec(analyst.id, asset="BTCUSDT")
    rec_eth = _db_rec(analyst.id, asset="ETHUSDT")
    db_session.add_all([rec_btc, rec_eth])
    db_session.flush()
    db_session.add(RecommendationChannelRef(recommendation_id=rec_btc.id, channel_catalog_id=btc.id, channel_sequence=1))
    db_session.add(RecommendationChannelRef(recommendation_id=rec_eth.id, channel_catalog_id=eth.id, channel_sequence=1))
    db_session.flush()

    identity = str(analyst.analyst_code or analyst.public_ref)
    msg = _Msg()
    await _unwrap(c.compare_analyst_cmd)(types.SimpleNamespace(message=msg),
                                         types.SimpleNamespace(args=[identity, "asset=ETHUSDT"]),
                                         db_session=db_session, db_user=None)
    text = "\n".join(msg.sent)
    assert "EthChan" in text
    assert "BtcChan" not in text  # out-of-scope channel: one population, same filters
