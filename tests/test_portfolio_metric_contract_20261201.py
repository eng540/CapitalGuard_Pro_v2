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
            return {'total_trades':2,'winning_trades':2,'aggregate_score':Decimal('4.90'),'total_profit':Decimal('4.90'),'total_loss':Decimal(0),'weighted_sum':Decimal('4.90'),'weighted_trades':2}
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
    assert '4.90%' in text and '100.00%' not in text and 'Total PnL:' not in text
    assert 'صفقات شخصية مفعّلة ومغلقة بنتيجة: <b>2</b>' in text
    assert 'ليست عائد رأس مال' in text


def test_missing_metric_is_unavailable_not_zero_and_logs_count_only_open_direct():
    text,kw=render({},direct_active_count=0,direct_watchlist_count=0,tracked_watchlist_count=3)
    assert 'صفقات شخصية مفعّلة ومغلقة بنتيجة: <b>غير متاح</b>' in text
    labels=[b.text for row in kw['reply_markup'].inline_keyboard for b in row]
    assert any('سجل صفقاتي (0)' in x for x in labels)
    assert any('التوصيات المتابَعة (3)' in x for x in labels)


def test_summary_query_is_personal_closed_activated_not_channel_recommendations():
    from capitalguard.infrastructure.db.performance_repository import PerformanceRepository
    seen=[]
    class Result:
        def __init__(self,first=None):self._first=first
        def first(self):return self._first
        def scalar_one(self):return 0  # PR A: the summary also counts result-less rows excluded from denominators
    class Session:
        def execute(self,stmt):
            seen.append(str(stmt.compile(compile_kwargs={'literal_binds':True})))
            # main aggregate row is empty; the incomplete-exits count/sum query
            # (third) returns its (count, sum) row even when nothing matches.
            return Result((0,None) if len(seen)==3 else None)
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
    text, kw = render(report(), direct_active_count=0, direct_watchlist_count=0,
                      tracked_active_count=0, tracked_watchlist_count=3)
    assert 'صفقاتي المباشرة: 0 بانتظار التفعيل، 0 مفعّلة' in text
    assert 'توصيات متابَعة: 0 مفعّلة، 3 قيد المتابعة' in text
    assert 'العناصر تشمل الصفقات الشخصية والتوصيات المتابَعة وتوصياتك إن كنت محللاً' in text
    buttons = [b for row in kw['reply_markup'].inline_keyboard for b in row]
    assert buttons[0].text == '🚀 كل العناصر المفعّلة (0)'
    assert buttons[1].text == '👁️ كل عناصر المتابعة (3)'
    assert buttons[0].callback_data.endswith(':activated:1')
    assert buttons[1].callback_data.endswith(':watchlist:1')
