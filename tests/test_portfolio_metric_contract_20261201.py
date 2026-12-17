import asyncio
from decimal import Decimal
from types import SimpleNamespace
from capitalguard.application.services.performance_service import PerformanceService
from capitalguard.interfaces.telegram.ui_texts import PortfolioViews


def report():
    class Repo:
        def __init__(self,session):pass
        def get_activated_portfolio_summary(self,uid,watched_channel_id=None):
            assert uid==42
            return {'total_trades':2,'winning_trades':2,'aggregate_score':Decimal('4.90'),'total_profit':Decimal('4.90'),'total_loss':Decimal(0)}
    return PerformanceService(Repo).get_trader_performance_report(None,42)


def render(data,**kwargs):
    sent=[]
    class Msg:
        async def reply_text(self,text,**kw):sent.append((text,kw))
    asyncio.run(PortfolioViews.render_hub(SimpleNamespace(callback_query=None,effective_message=Msg()),'User',data,0,3,False,**kwargs))
    return sent[0]


def test_nonzero_aggregate_is_accurate_not_fabricated_portfolio_pnl():
    r=report()
    assert r['aggregate_score']=='4.90%' and r['win_rate_pct']=='100.00%'
    assert 'total_pnl_pct' not in r
    text,_=render(r)
    assert '4.90%' in text and '100.00%' in text and 'Total PnL:' not in text
    assert 'Closed activated personal trades: <b>2</b>' in text
    assert 'Not portfolio PnL.' in text


def test_missing_metric_is_unavailable_not_zero_and_logs_count_only_open_direct():
    text,kw=render({},direct_active_count=0,direct_watchlist_count=0,tracked_watchlist_count=3)
    assert 'Sum of closed-trade price returns: <b>Unavailable</b>' in text
    labels=[b.text for row in kw['reply_markup'].inline_keyboard for b in row]
    assert any('My Logs (0)' in x for x in labels)
    assert any('Tracked Signals (3)' in x for x in labels)


def test_summary_query_is_personal_closed_activated_not_channel_recommendations():
    from capitalguard.infrastructure.db.performance_repository import PerformanceRepository
    seen=[]
    class Result:
        def first(self):return None
        def scalar_one(self):return 0  # PR A: the summary also counts result-less rows excluded from denominators
    class Session:
        def execute(self,stmt):seen.append(str(stmt.compile(compile_kwargs={'literal_binds':True})));return Result()
    out=PerformanceRepository(Session()).get_activated_portfolio_summary(42)
    q=seen[0]
    assert 'user_trades.user_id = 42' in q
    assert 'user_trades.activated_at IS NOT NULL' in q
    assert 'user_trades.pnl_percentage IS NOT NULL' in q
    assert 'CLOSED' in q and 'FROM user_trades' in q
    # A linked recommendation is an eligibility exclusion (PLAN, paper, shadow). Never use the
    # channel recommendation as the source of portfolio PnL or counts.
    assert 'NOT (EXISTS' in q and 'recommendations.id = user_trades.source_recommendation_id' in q
    assert 'recommendations.pnl_percentage' not in q and 'recommendations.exit_price' not in q
    assert out['total_trades']==0


def test_combined_navigation_counts_are_not_presented_as_personal_trades():
    text, kw = render(report(), personal_pending_count=0, personal_active_count=0)
    assert 'Personal trades — pending: <b>0</b> · active: <b>0</b>' in text
    assert 'your own recommendations if you are an analyst' in text
    buttons = [b for row in kw['reply_markup'].inline_keyboard for b in row]
    assert buttons[0].text == '🚀 All active items (0)'
    assert buttons[1].text == '👁️ All watchlist items (3)'
    assert buttons[0].callback_data.endswith(':activated:1')
    assert buttons[1].callback_data.endswith(':watchlist:1')
