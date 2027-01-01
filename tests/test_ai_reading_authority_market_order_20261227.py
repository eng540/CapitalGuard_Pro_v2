"""AI reading alone owns market/order_type (owner correction 2026-12-27).

The deterministic explicit-selector detector no longer writes, replaces or
nulls the AI reading's market/order_type in the present-text preview, and
the entry candle is requested in the reading's market. The engine only
refuses a proven logical conflict (SHORT/leverage on Spot) and applies
clue inference to fields the reading left unstated.

Prices are realistic: BTCUSDT ~49,800 on Binance Spot at 18:02 Aden
2026-12-27, so stop 49,000 / targets 50,000-50,500 are live-market levels.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from capitalguard.application.services.historical_ai_routing import _hydrate
from capitalguard.interfaces.telegram import text_signal_handler as tsh

OWNER_TEXT = (
    'BTCUSDT\n'
    '📈 LONG\n'
    '🪙 السوق Spot.\n'
    'Entry دخول فوري\n'
    'TP1 50000 Close 50%\n'
    'TP2 50500 Close 50%\n'
    'SL 49,000'
)
TARGETS = [{'price': '50000', 'close_percent': 50.0},
           {'price': '50500', 'close_percent': 50.0}]


def _reader(monkeypatch, **overrides):
    data = {'asset': 'BTCUSDT', 'side': 'LONG', 'entry_kind': 'MARKET',
            'market': 'SPOT', 'stop_loss': '49000', 'targets': TARGETS}
    data.update(overrides)
    monkeypatch.setattr(tsh, 'read_signal_text', AsyncMock(
        return_value=SimpleNamespace(stage='READ', data=data)))
    candle = AsyncMock(return_value={
        'price': '49800', 'source': 'test-candle', 'asset': 'BTCUSDT',
        'market': 'SPOT', 'at': '2026-12-27T18:02:00+03:00'})
    monkeypatch.setattr(tsh, '_resolve_market_entry', candle)
    return candle


@pytest.mark.asyncio
async def test_owner_text_literal_is_spot_market_without_blocker(monkeypatch):
    candle = _reader(monkeypatch)
    preview = await tsh.build_preview_from_text(OWNER_TEXT, 9100777, 1, None)
    assert (preview['market'], preview['order_type']) == ('Spot', 'MARKET')
    assert str(preview['entry']) == '49800'
    assert tsh.preview_blockers(preview) == []
    # The candle is requested in the reading's market, Spot only.
    assert candle.await_args.kwargs['market'] == 'Spot'


@pytest.mark.asyncio
async def test_owner_text_with_ai_order_type_market_stays_spot_market(monkeypatch):
    _reader(monkeypatch, order_type='MARKET')
    preview = await tsh.build_preview_from_text(OWNER_TEXT, 9100777, 1, None)
    assert (preview['market'], preview['order_type']) == ('Spot', 'MARKET')
    assert tsh.preview_blockers(preview) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('market_line', [
    'أرى أن السوق Spot مناسب الآن',          # prose mention
    'السوق Spot\nMarket: Futures',          # conflicting selectors
    'BTCUSDT LONG not Futures',              # negation
    'ننتظر السوق',                            # no selector at all
])
async def test_ai_spot_reading_is_never_nulled_by_the_detector(monkeypatch, market_line):
    _reader(monkeypatch)
    text = OWNER_TEXT.replace('🪙 السوق Spot.', market_line)
    preview = await tsh.build_preview_from_text(text, 9100777, 1, None)
    assert preview['market'] == 'Spot'
    assert preview['order_type'] == 'MARKET'
    assert 'اختر السوق (Futures أو Spot)' not in tsh.preview_blockers(preview)


@pytest.mark.asyncio
async def test_ai_market_and_order_type_are_never_replaced_by_selectors(monkeypatch):
    # Text selectors say Spot/LIMIT; the AI reading says Futures/STOP_MARKET.
    # The reading is the record (human correction is the documented path).
    _reader(monkeypatch, market='FUTURES', order_type='STOP_MARKET',
            entry_kind='LIMIT', entry='50100')
    text = ('BTCUSDT LONG\nMarket: Spot\nOrder: LIMIT\nEntry: 50100\n'
            'TP1 51000 Close 50%\nTP2 51500 Close 50%\nSL 49,000')
    preview = await tsh.build_preview_from_text(text, 9100777, 1, None)
    assert (preview['market'], preview['order_type']) == ('Futures', 'STOP_MARKET')


@pytest.mark.asyncio
async def test_short_on_spot_is_refused_by_the_engine_not_rewritten(monkeypatch):
    _reader(monkeypatch, side='SHORT', entry_kind='LIMIT', entry='49800',
            order_type='LIMIT', stop_loss='50500',
            targets=[{'price': '49000', 'close_percent': 50.0},
                     {'price': '48500', 'close_percent': 50.0}])
    text = ('BTCUSDT SHORT\n🪙 السوق Spot.\nEntry: 49800\n'
            'TP1 49000 Close 50%\nTP2 48500 Close 50%\nSL 50,500')
    preview = await tsh.build_preview_from_text(text, 9100777, 1, None)
    assert preview['market'] == 'Spot'  # refused, never rewritten to Futures
    blockers = tsh.preview_blockers(preview)
    assert any('سبوت يدعم الاتجاه LONG فقط' in b for b in blockers)


@pytest.mark.asyncio
@pytest.mark.parametrize('text', [
    # Prose, negation and conflict: the AI left the market unstated, so the
    # engine invents none and the preview asks the analyst to choose.
    'BTCUSDT LONG\nأرى أن السوق Spot مناسب الآن\nEntry: 49800\nTP1 50000 Close 50%\nTP2 50500 Close 50%\nSL 49,000',
    'BTCUSDT LONG not Futures\nEntry: 49800\nTP1 50000 Close 50%\nTP2 50500 Close 50%\nSL 49,000',
    'BTCUSDT LONG\nالسوق Spot\nMarket: Futures\nEntry: 49800\nTP1 50000 Close 50%\nTP2 50500 Close 50%\nSL 49,000',
])
async def test_unstated_ai_market_stays_unstated(monkeypatch, text):
    _reader(monkeypatch, market=None, entry_kind='LIMIT', entry='49800')
    preview = await tsh.build_preview_from_text(text, 9100777, 1, None)
    assert preview['market'] is None
    assert 'اختر السوق (Futures أو Spot)' in tsh.preview_blockers(preview)


@pytest.mark.asyncio
async def test_conflicting_order_selector_left_unresolved_is_not_guessed(monkeypatch):
    _reader(monkeypatch, entry_kind='LIMIT', entry='49800')
    text = ('BTCUSDT LONG\n🪙 السوق Spot.\nOrder: LIMIT\nOrder: MARKET\n'
            'Entry: 49800\nTP1 50000 Close 50%\nTP2 50500 Close 50%\nSL 49,000')
    preview = await tsh.build_preview_from_text(text, 9100777, 1, None)
    assert preview['market'] == 'Spot'
    assert preview['order_type'] is None
    assert any('اختر نوع الطلب' in b for b in tsh.preview_blockers(preview))


def test_hydrate_carries_ai_market_and_order_type():
    raw = {'asset': 'BTCUSDT', 'side': 'LONG', 'entry': '49800',
           'stop_loss': '49000', 'market': 'SPOT', 'order_type': 'stop market',
           'targets': [{'price': '50000', 'close_percent': 50}]}
    out = _hydrate(raw)
    assert out['market'] == 'SPOT'
    assert out['order_type'] == 'STOP_MARKET'
    # A malformed enum is refused as a value, never reinterpreted.
    assert 'order_type' not in _hydrate({**raw, 'order_type': 'whenever'})


def test_single_truth_reading_carries_ai_order_type_with_evidence():
    # The single-truth reader is the present-text route for a typed draft:
    # its schema must carry the AI's order_type (BREAKOUT here), evidence-
    # bound, into the routing data — dropping it left the deterministic
    # selector as the only source (CI #8294 paper-breakout failures).
    from capitalguard.application.services import historical_single_truth as hs
    from capitalguard.application.services import single_truth_extraction as S

    text = 'BTCUSDT LONG Spot BREAKOUT\nEntry: 49800\nStop: 49000\nTP1: 50000@50%\nTP2: 50500@50%'
    reply = {
        'message_kind': 'SIGNAL',
        'asset': {'value': 'BTCUSDT', 'evidence': 'BTCUSDT'},
        'side': {'value': 'LONG', 'source': 'STATED', 'evidence': 'LONG'},
        'entry_kind': 'SINGLE', 'entries': [{'price': '49800', 'evidence': 'Entry: 49800'}],
        'stop_loss': {'value': '49000', 'evidence': 'Stop: 49000'},
        'targets': [{'price': '50000', 'pct': 50, 'evidence': 'TP1: 50000@50%'},
                    {'price': '50500', 'pct': 50, 'evidence': 'TP2: 50500@50%'}],
        'market': {'value': 'SPOT', 'evidence': 'Spot'},
        'order_type': {'value': 'BREAKOUT', 'evidence': 'BREAKOUT'},
    }
    reading = S.parse_reading(reply)
    assert reading.order_type == 'BREAKOUT'
    assert S.verify(text, reading) == []
    assert hs._data(reading)['order_type'] == 'BREAKOUT'
    assert hs._reading_json(reading)['order_type'] == 'BREAKOUT'
    # An order type the message does not name is refused by evidence, and a
    # malformed enum is refused as a value — never reinterpreted locally.
    bad = S.parse_reading({**reply, 'order_type': {'value': 'LIMIT', 'evidence': 'LIMIT'}})
    assert [f.code for f in S.verify(text, bad)] == ['ORDER_TYPE_NOT_STATED']
    with pytest.raises(ValueError):
        S.parse_reading({**reply, 'order_type': {'value': 'whenever', 'evidence': 'BREAKOUT'}})


def _verify_order(phrase, claimed, evidence):
    from capitalguard.application.services import single_truth_extraction as S

    text = (f'BTCUSDT LONG Spot {phrase}\nEntry: 49800\nStop: 49000\n'
            'TP1: 50000@50%\nTP2: 50500@50%')
    reply = {
        'message_kind': 'SIGNAL',
        'asset': {'value': 'BTCUSDT', 'evidence': 'BTCUSDT'},
        'side': {'value': 'LONG', 'source': 'STATED', 'evidence': 'LONG'},
        'entry_kind': 'SINGLE', 'entries': [{'price': '49800', 'evidence': 'Entry: 49800'}],
        'stop_loss': {'value': '49000', 'evidence': 'Stop: 49000'},
        'targets': [{'price': '50000', 'pct': 50, 'evidence': 'TP1: 50000@50%'},
                    {'price': '50500', 'pct': 50, 'evidence': 'TP2: 50500@50%'}],
        'market': {'value': 'SPOT', 'evidence': 'Spot'},
        'order_type': {'value': claimed, 'evidence': evidence},
    }
    return [f.code for f in S.verify(text, S.parse_reading(reply))]


@pytest.mark.parametrize('phrase,claimed,evidence', [
    # The evidence word is only the tail of a longer named order type in
    # the message: it names that compound, never the claimed type.
    ('STOP MARKET', 'MARKET', 'MARKET'),               # reviewer HOLD case
    ('STOP-MARKET', 'MARKET', 'MARKET'),
    ('STOP_LIMIT', 'LIMIT', 'LIMIT'),
    ('STOP LIMIT', 'LIMIT', 'LIMIT'),
    ('TAKE PROFIT MARKET', 'MARKET', 'MARKET'),
    ('TAKE PROFIT LIMIT', 'LIMIT', 'LIMIT'),
    ('TRAILING STOP MARKET', 'STOP_MARKET', 'STOP MARKET'),
    ('TRAILING STOP LIMIT', 'LIMIT', 'LIMIT'),
    ('ستوب فوري', 'MARKET', 'فوري'),
    ('ستوب محدد', 'LIMIT', 'محدد'),
    ('unlimited', 'LIMIT', 'LIMIT'),
    ('supermarket', 'MARKET', 'MARKET'),
    # The quoted evidence itself names a different type than claimed.
    ('STOP MARKET', 'MARKET', 'STOP MARKET'),
    ('STOP LIMIT', 'LIMIT', 'STOP LIMIT'),
    ('TRAILING STOP MARKET', 'STOP_MARKET', 'TRAILING STOP MARKET'),
    ('STOP MARKET BREAKOUT', 'BREAKOUT', 'STOP MARKET'),
    ('LIMIT MARKET', 'LIMIT', 'LIMIT MARKET'),
])
def test_order_evidence_must_name_the_claimed_type_itself(phrase, claimed, evidence):
    assert _verify_order(phrase, claimed, evidence) == ['ORDER_TYPE_NOT_STATED']


@pytest.mark.parametrize('phrase,claimed,evidence', [
    ('LIMIT', 'LIMIT', 'LIMIT'),
    ('MARKET', 'MARKET', 'MARKET'),
    ('STOP MARKET', 'STOP_MARKET', 'STOP MARKET'),
    ('BREAK OUT', 'BREAKOUT', 'BREAK OUT'),
    ('BREAKOUT', 'BREAKOUT', 'BREAKOUT'),
    ('أمر محدد', 'LIMIT', 'محدد'),
    ('دخول فوري', 'MARKET', 'فوري'),                  # owner literal wording
    ('ستوب ماركت', 'STOP_MARKET', 'ستوب ماركت'),
    ('اختراق', 'BREAKOUT', 'اختراق'),
    # A standalone mention beside a compound still names the claimed type.
    ('MARKET entry, stop market later', 'MARKET', 'MARKET'),
    ('LIMIT entry, stop limit later', 'LIMIT', 'LIMIT'),
])
def test_order_evidence_naming_the_claimed_type_passes(phrase, claimed, evidence):
    assert _verify_order(phrase, claimed, evidence) == []


# The two literal live samples (reviewer 19599/19617, re-checked live
# 2026-12-31 16:53 Aden on 03ddfcc6): committed test texts match them
# exactly (reviewer note 19666 — no Average segment, no altered values).
LITERAL_MARKET = 'BTCUSDT Futures LONG order_type=MARKET | Entry: 49500 @60% | Entry: 49200 @40% | Stop: 48800 | TP1: 50500 @50% | TP2: 51500 @50%'
LITERAL_STOP_MARKET = 'BTCUSDT Futures LONG order_type=STOP_MARKET | Entry: 49500 | Stop: 48800 | TP1: 50500 @50% | TP2: 51500 @50%'


def _literal_reply(text, order_type=None):
    ladder = '49200' in text
    return {
        'message_kind': 'SIGNAL',
        'asset': {'value': 'BTCUSDT', 'evidence': 'BTCUSDT'},
        'side': {'value': 'LONG', 'source': 'STATED', 'evidence': 'LONG'},
        'entry_kind': 'LADDER' if ladder else 'SINGLE',
        'entries': ([{'price': '49500', 'pct': 60, 'evidence': 'Entry: 49500 @60%'},
                     {'price': '49200', 'pct': 40, 'evidence': 'Entry: 49200 @40%'}]
                    if ladder else [{'price': '49500', 'evidence': 'Entry: 49500'}]),
        'stop_loss': {'value': '48800', 'evidence': 'Stop: 48800'},
        'targets': [{'price': '50500', 'pct': 50, 'evidence': 'TP1: 50500 @50%'},
                    {'price': '51500', 'pct': 50, 'evidence': 'TP2: 51500 @50%'}],
        'market': {'value': 'FUTURES', 'evidence': 'Futures'},
        'order_type': ({'value': order_type, 'evidence': f'order_type={order_type}'}
                       if order_type else {'value': None, 'evidence': ''}),
    }


@pytest.mark.parametrize('text', [LITERAL_MARKET, LITERAL_STOP_MARKET])
def test_labelled_order_type_dropped_by_reading_is_reasked(text):
    from capitalguard.application.services import single_truth_extraction as S
    codes = [f.code for f in S.verify(text, S.parse_reading(_literal_reply(text)))]
    assert codes == ['ORDER_TYPE_DROPPED']


@pytest.mark.parametrize('text,selector', [
    (LITERAL_MARKET, 'order_type=MARKET'),
    (LITERAL_STOP_MARKET, 'order_type=STOP_MARKET'),
])
def test_dropped_feedback_quotes_exact_selector_and_shape(text, selector):
    # Live 2026-12-31 on 03ddfcc6 both literal samples stayed unstated
    # through every re-ask: the generic note never quoted the selector.
    from capitalguard.application.services import single_truth_extraction as S
    failures = [f for f in S.verify(text, S.parse_reading(_literal_reply(text)))
                if f.code == 'ORDER_TYPE_DROPPED']
    assert len(failures) == 1
    assert selector in failures[0].question()
    assert '"evidence": "' + selector + '"' in failures[0].question()


@pytest.mark.parametrize('text,order_type', [
    (LITERAL_MARKET, 'MARKET'),
    (LITERAL_STOP_MARKET, 'STOP_MARKET'),
])
@pytest.mark.asyncio
async def test_single_truth_loop_carries_type_on_reask(text, order_type):
    """First reply drops the labelled type; the re-ask feedback quotes the
    exact selector and the AI carries it on the second call."""
    from capitalguard.application.services import single_truth_extraction as S
    seen_feedback = []

    async def call(_text, feedback):
        seen_feedback.append(feedback)
        if feedback is None:
            return _literal_reply(text)
        assert f'order_type={order_type}' in feedback
        return _literal_reply(text, order_type)

    out = await S.read_single_truth(text, call)
    assert out.status == S.READ and out.attempts == 2
    assert out.reading.order_type == order_type
    assert len(seen_feedback) == 2


@pytest.mark.parametrize('text', [LITERAL_MARKET, LITERAL_STOP_MARKET])
@pytest.mark.asyncio
async def test_single_truth_loop_persistent_drop_stays_held(text):
    """AI drops the type on every call: bounded re-asks, then NEEDS_REVIEW
    with order_type still null — the checker never writes the value."""
    from capitalguard.application.services import single_truth_extraction as S
    calls = 0

    async def call(_text, _feedback):
        nonlocal calls
        calls += 1
        return _literal_reply(text)

    out = await S.read_single_truth(text, call)
    assert out.status == S.NEEDS_REVIEW and calls == 3
    assert out.reading.order_type is None
    assert [f.code for f in out.failures] == ['ORDER_TYPE_DROPPED']


def _ai_first_reply(text, order_type=None):
    ladder = '49200' in text
    data = {'asset': 'BTCUSDT', 'side': 'LONG', 'market': 'FUTURES',
            'entry': '49500', 'stop_loss': '48800',
            'entry_kind': 'LADDER' if ladder else 'LIMIT',
            'targets': [{'price': '50500', 'close_percent': 50},
                        {'price': '51500', 'close_percent': 50}]}
    if ladder:
        data['entry_levels'] = [{'price': '49500', 'weight_pct': 60},
                                {'price': '49200', 'weight_pct': 40}]
    if order_type:
        data['order_type'] = order_type
        data['order_type_evidence'] = f'order_type={order_type}'
    return {'status': 'success', 'data': data}


@pytest.mark.parametrize('text,order_type', [
    (LITERAL_MARKET, 'MARKET'),
    (LITERAL_STOP_MARKET, 'STOP_MARKET'),
])
@pytest.mark.asyncio
async def test_ai_first_path_reasks_dropped_labelled_type(text, order_type):
    """The AI-first reader path (bot creation when SINGLE_TRUTH is off)
    re-asks a dropped labelled selector instead of settling unstated:
    its prompt schema carried no order_type field and its re-ask never
    checked the drop (live 2026-12-31)."""
    from capitalguard.application.services import historical_ai_routing as r
    asks = []

    async def call(ask_text):
        asks.append(ask_text)
        if len(asks) == 1:
            return _ai_first_reply(text)
        assert f"order_type={order_type}" in ask_text
        return _ai_first_reply(text, order_type)

    decision, unread = await r.route_text_ai_first_verified(r.NO_LOCAL, text, call)
    # The re-ask is the second call and quotes the exact selector; a
    # further pre-existing shares re-ask may follow on the STOP sample.
    assert len(asks) >= 2 and f'order_type={order_type}' in asks[1]
    assert decision.data.get('order_type') == order_type
    assert unread == []


@pytest.mark.parametrize('text', [LITERAL_MARKET, LITERAL_STOP_MARKET])
@pytest.mark.asyncio
async def test_ai_first_path_persistent_drop_stays_unstated(text):
    """Persistent drop on the AI-first path: bounded attempts, type stays
    absent (preview hold), never written by the system."""
    from capitalguard.application.services import historical_ai_routing as r
    calls = 0

    async def call(_ask_text):
        nonlocal calls
        calls += 1
        return _ai_first_reply(text)

    decision, _unread = await r.route_text_ai_first_verified(r.NO_LOCAL, text, call)
    assert calls == r.READ_ATTEMPTS
    assert not decision.data.get('order_type')


@pytest.mark.parametrize('text,wrong', [
    (LITERAL_MARKET, 'STOP_MARKET'),       # source MARKET, model STOP_MARKET
    (LITERAL_STOP_MARKET, 'MARKET'),       # source STOP_MARKET, model MARKET
])
@pytest.mark.asyncio
async def test_ai_first_conflicting_order_type_never_enters_reading(text, wrong):
    """Reviewer HOLD 19722: a well-formed but conflicting order_type whose
    quoted evidence is absent from / names a different type than the source
    is re-asked within the bound and, on persistence, withheld held — it
    never enters a valid reading (hence no historical stage), and the
    system never writes the source value in its place."""
    from capitalguard.application.services import historical_ai_routing as r
    asks = []

    async def call(ask_text):
        asks.append(ask_text)
        return _ai_first_reply(text, wrong)

    decision, _unread = await r.route_text_ai_first_verified(r.NO_LOCAL, text, call)
    assert len(asks) == r.READ_ATTEMPTS  # bounded re-asks happened
    assert 'order_type_evidence' in asks[1]
    assert not decision.data.get('order_type')
    assert 'ORDER_TYPE_NOT_STATED' in (decision.data.get('review_flags') or [])


@pytest.mark.parametrize('text,right,wrong', [
    (LITERAL_MARKET, 'MARKET', 'STOP_MARKET'),
    (LITERAL_STOP_MARKET, 'STOP_MARKET', 'MARKET'),
])
@pytest.mark.asyncio
async def test_ai_first_conflicting_order_type_corrected_only_by_reread(text, right, wrong):
    """First reply names the other type; only the AI's own evidence-bound
    re-read on re-ask carries the stated type into the reading."""
    from capitalguard.application.services import historical_ai_routing as r
    asks = []

    async def call(ask_text):
        asks.append(ask_text)
        return _ai_first_reply(text, wrong if len(asks) == 1 else right)

    decision, unread = await r.route_text_ai_first_verified(r.NO_LOCAL, text, call)
    assert len(asks) >= 2 and 'order_type_evidence' in asks[1]
    assert decision.data.get('order_type') == right
    assert decision.data.get('order_type_evidence') == f'order_type={right}'
    assert unread == []


# The third literal live sample (owner/reviewer 2026-12-31, queue update
# 18:53 Aden): it arrived after head c5feb443 was cut, so it never entered
# that head's committed tests; committed here as a regression in the first
# following batch on this tree. Text and values exactly as written.
LITERAL_LIMIT = 'BTCUSDT Futures LONG order_type=LIMIT | Entry: 50200 | Stop: 50050 | TP1: 50320 @50% | TP2: 50450 @50%'


def _literal_limit_reply(order_type=None):
    return {
        'message_kind': 'SIGNAL',
        'asset': {'value': 'BTCUSDT', 'evidence': 'BTCUSDT'},
        'side': {'value': 'LONG', 'source': 'STATED', 'evidence': 'LONG'},
        'entry_kind': 'SINGLE',
        'entries': [{'price': '50200', 'evidence': 'Entry: 50200'}],
        'stop_loss': {'value': '50050', 'evidence': 'Stop: 50050'},
        'targets': [{'price': '50320', 'pct': 50, 'evidence': 'TP1: 50320 @50%'},
                    {'price': '50450', 'pct': 50, 'evidence': 'TP2: 50450 @50%'}],
        'market': {'value': 'FUTURES', 'evidence': 'Futures'},
        'order_type': ({'value': order_type, 'evidence': f'order_type={order_type}'}
                       if order_type else {'value': None, 'evidence': ''}),
    }


def test_literal_limit_dropped_by_reading_is_reasked_with_exact_selector():
    from capitalguard.application.services import single_truth_extraction as S
    failures = S.verify(LITERAL_LIMIT, S.parse_reading(_literal_limit_reply()))
    assert [f.code for f in failures] == ['ORDER_TYPE_DROPPED']
    assert 'order_type=LIMIT' in failures[0].question()
    assert '"evidence": "order_type=LIMIT"' in failures[0].question()


@pytest.mark.asyncio
async def test_literal_limit_single_truth_loop_carries_limit_and_values_as_written():
    """First reply drops the labelled LIMIT; the re-ask quotes the exact
    selector and the AI carries order_type=LIMIT with the entry, stop and
    targets exactly as written in the literal text."""
    from decimal import Decimal

    from capitalguard.application.services import single_truth_extraction as S
    seen_feedback = []

    async def call(_text, feedback):
        seen_feedback.append(feedback)
        if feedback is None:
            return _literal_limit_reply()
        assert 'order_type=LIMIT' in feedback
        return _literal_limit_reply('LIMIT')

    out = await S.read_single_truth(LITERAL_LIMIT, call)
    assert out.status == S.READ and out.attempts == 2
    assert out.reading.order_type == 'LIMIT'
    assert out.reading.order_type_evidence == 'order_type=LIMIT'
    assert [e['price'] for e in out.reading.entries] == [Decimal('50200')]
    assert out.reading.stop_loss == Decimal('50050')
    assert [(t['price'], t['pct']) for t in out.reading.targets] == [
        (Decimal('50320'), 50), (Decimal('50450'), 50)]
    assert len(seen_feedback) == 2


def _ai_first_limit_reply(order_type=None):
    data = {'asset': 'BTCUSDT', 'side': 'LONG', 'market': 'FUTURES',
            'entry': '50200', 'stop_loss': '50050', 'entry_kind': 'LIMIT',
            'targets': [{'price': '50320', 'close_percent': 50},
                        {'price': '50450', 'close_percent': 50}]}
    if order_type:
        data['order_type'] = order_type
        data['order_type_evidence'] = f'order_type={order_type}'
    return {'status': 'success', 'data': data}


@pytest.mark.asyncio
async def test_literal_limit_ai_first_path_reasks_dropped_and_carries_limit():
    """AI-first reader path: a dropped labelled order_type=LIMIT is
    re-asked quoting the exact selector, then carried with its evidence
    and the values as written; nothing unread remains."""
    from capitalguard.application.services import historical_ai_routing as r
    asks = []

    async def call(ask_text):
        asks.append(ask_text)
        if len(asks) == 1:
            return _ai_first_limit_reply()
        assert 'order_type=LIMIT' in ask_text
        return _ai_first_limit_reply('LIMIT')

    decision, unread = await r.route_text_ai_first_verified(
        r.NO_LOCAL, LITERAL_LIMIT, call)
    assert len(asks) >= 2 and 'order_type=LIMIT' in asks[1]
    assert decision.data.get('order_type') == 'LIMIT'
    assert decision.data.get('order_type_evidence') == 'order_type=LIMIT'
    assert str(decision.data.get('entry')) == '50200'
    assert str(decision.data.get('stop_loss')) == '50050'
    assert [(str(t['price']), t['close_percent'])
            for t in decision.data.get('targets') or []] == [
        ('50320', 50), ('50450', 50)]
    assert unread == []
