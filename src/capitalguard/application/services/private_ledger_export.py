"""Actor-owned Stage E export. Core supplies scope, counts and row values to every renderer."""
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, noload

from capitalguard.application.display_presentation import qualified_display_ref
from capitalguard.application.services.performance_service import PerformanceService
from capitalguard.application.services.summary_contract import summarize_records
from capitalguard.domain.entities import UserType
from capitalguard.domain.native_spot_paper import PAPER_REVISION_PREFIX
from capitalguard.infrastructure.db.models import Recommendation, UserTrade
from capitalguard.infrastructure.db.performance_repository import PerformanceRepository, personal_performance_population
from capitalguard.infrastructure.db.repository import UserRepository

# Fail with a named reason instead of sending a silently cut report. This bound limits work as
# well as delivery size; the test above the old 100-row cap exercises ordinary complete exports.
MAX_EXPORT_ROWS = 5_000


class ExportNotAvailable(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _timestamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat()


def _number(value: Any) -> str | None:
    return format(value, 'f') if isinstance(value, Decimal) and value.is_finite() else None


# The one persisted result precision (UserTrade.pnl_percentage Numeric(10,4), the native
# ledger quantum, follower close fields): a derived legacy/weighted value carries Decimal
# context precision (28 significant digits) and must not leak that into the user's file.
_RESULT_QUANTUM = Decimal('0.0001')


def _result_number(value: Any) -> str | None:
    if not isinstance(value, Decimal) or not value.is_finite():
        return None
    with localcontext() as ctx:
        ctx.prec = max(40, value.adjusted() + 10) if value else 40
        quantized = value.quantize(_RESULT_QUANTUM, rounding=ROUND_HALF_EVEN)
    # A sub-quantum result rounds to unsigned 0.0000; its counted sign is carried
    # explicitly by result_outcome, never by a '-0.0000' artifact.
    return format(abs(quantized) if quantized == 0 else quantized, 'f')


def _result_outcome(value: Any) -> str | None:
    """Win/loss/breakeven from the RAW value - the same sign the summary counts.

    Counting (summary_contract.summarize_records, trader SQL aggregate) reads the
    unrounded value, while the exported price_return_pct is quantized to 0.0001:
    a one-cent move on BTC is a real win/loss that displays as 0.0000. This field
    states that counted outcome per row so the file never contradicts its summary.
    """
    if not isinstance(value, Decimal) or not value.is_finite():
        return None
    return 'WIN' if value > 0 else 'LOSS' if value < 0 else 'BREAKEVEN'


def _basis_denominators(rows: list) -> dict:
    """Each measured basis as its own declared denominator beside the combined one.

    The combined denominator is the A1/D2 contract (basis mix stated, never
    hidden), but basis_mix alone only counts rows per basis: the one presented
    win rate could mask opposite outcomes per basis (e.g. every legacy row a
    win, every weighted row a loss). The trader performance view already
    declares each basis with its own denominator; the export now does the same
    for counts, from the same Core row outcomes it ships, so the per-basis
    denominators reconcile exactly to the combined denominator and counts.
    """
    groups: dict[str, dict] = {}
    for row in rows:
        if row['price_return_pct'] is None:
            continue
        basis = str(row['result_basis'] or 'UNKNOWN')
        group = groups.setdefault(
            basis, {'denominator': 0, 'wins': 0, 'losses': 0, 'breakeven': 0})
        group['denominator'] += 1
        if row['result_outcome'] == 'WIN':
            group['wins'] += 1
        elif row['result_outcome'] == 'LOSS':
            group['losses'] += 1
        elif row['result_outcome'] == 'BREAKEVEN':
            group['breakeven'] += 1
    for group in groups.values():
        # The rate never stands alone: its denominator and wins sit beside it.
        group['win_rate_pct'] = format(
            (Decimal(group['wins']) / Decimal(group['denominator']) * 100).quantize(
                Decimal('0.01')), 'f')
    return {basis: groups[basis] for basis in sorted(groups)}


def _load_complete(session: Session, query) -> list:
    records = list(session.scalars(query.limit(MAX_EXPORT_ROWS + 1)))
    if len(records) > MAX_EXPORT_ROWS:
        raise ExportNotAvailable('SCOPE_TOO_LARGE')
    return records


def _row(record, *, status_bucket, exit_price, value, basis, reason):
    status = record.status.value
    return {
        # One presenter: manufactured stored refs (REC-42/legacy-42) export as null.
        'ref': qualified_display_ref(record.public_ref),
        'asset': record.asset,
        'side': record.side,
        'market': record.market,
        'status': status,
        'status_bucket': status_bucket,
        'recorded_entry': _number(record.entry),
        'recorded_exit': _number(exit_price),
        'remaining_pct': _number(record.open_size_percent) if status in ('ACTIVE', 'ACTIVATED') else None,
        'price_return_pct': _result_number(value),
        'result_outcome': _result_outcome(value),
        'result_basis': basis,
        'result_reason': reason,
        'created_at': _timestamp(record.created_at),
        'closed_at': _timestamp(record.closed_at),
    }


def read_private_ledger(session: Session, actor_telegram_id: int) -> dict[str, Any]:
    """Read only an existing active actor; never look up or accept a second subject."""
    user = UserRepository(session).find_by_telegram_id(actor_telegram_id)
    if user is None or not user.is_active:
        raise ExportNotAvailable('ACTOR_NOT_ACTIVE')
    as_of = _timestamp(datetime.now(timezone.utc))
    if user.user_type == UserType.ANALYST:
        # The actor's own private ledger includes their structured-plan (zone/weighted)
        # recommendations: the shared analyst_record_scope is a scalar projection for
        # generic readers and withholds every PLAN row, which made /export report
        # "denominator zero" after recorded plan closures (item 19, 2026-12-29).
        # Ownership is the entitlement here; shadow and native-paper rows stay out, and
        # the summary contract still measures only recorded results (a closed plan counts
        # through its FINAL_CLOSE weighted result, never a derived substitute).
        query = (
            select(Recommendation)
            .where(
                Recommendation.analyst_id == user.id,
                Recommendation.is_shadow.is_(False),
                (Recommendation.native_acceptance_revision.is_(None)
                 | ~Recommendation.native_acceptance_revision.startswith(PAPER_REVISION_PREFIX)),
            )
            .order_by(Recommendation.created_at.asc(), Recommendation.id.asc())
        )
        scope = {"kind": "analyst", "id": int(user.id), "window_days": None,
                 "window_days_applied": None, "created_from": None}
        records = _load_complete(session, query)
        assessments: list = []
        summary = summarize_records(records, scope=scope, result_rows=assessments)
        measured = summary['outcome']['measurable']
        rows = [
            _row(rec, status_bucket=bucket, exit_price=rec.exit_price, value=value, basis=basis, reason=reason)
            for rec, (bucket, value, basis, reason) in zip(records, assessments, strict=True)
        ]
        scope = {'kind': 'ANALYST_RECOMMENDATIONS', 'period': 'ALL', 'market': 'ALL',
                 'outside_scope': ['SHADOW', 'NATIVE_PAPER']}
        outcome = {
            'method': summary['contract'], 'unit': 'PRICE_RETURN_PCT',
            'denominator': measured['count'], 'wins': measured['win'], 'losses': measured['loss'],
            'breakeven': measured['breakeven'], 'win_rate_pct': measured['win_rate_pct'],
            'basis_mix': measured['basis_mix'], 'not_measurable': summary['outcome']['not_measurable'],
            'lifecycle_counts': summary['inputs']['breakdown'],
        }
    elif user.user_type == UserType.TRADER:
        # Same personal scalar population as the trader workspace's performance report. Export
        # every status in that population, but only its measured closed-activated rows enter PnL.
        query = (select(UserTrade).where(personal_performance_population(user.id))
                 .options(noload(UserTrade.events)).order_by(UserTrade.created_at, UserTrade.id))
        records = _load_complete(session, query)
        report = PerformanceService(PerformanceRepository).get_trader_performance_report(session, user.id)
        if 'error' in report:
            raise ExportNotAvailable('PERFORMANCE_READ_FAILED')
        contract = report['result_contract']
        rows = []
        for record in records:
            status = record.status.value
            eligible = status == 'CLOSED' and record.activated_at is not None
            value = record.pnl_percentage if eligible else None
            reason = (None if value is not None else 'NO_RECORDED_RESULT' if eligible else
                      'NOT_ACTIVATED' if status == 'CLOSED' else status)
            rows.append(_row(record, status_bucket=status, exit_price=record.close_price, value=value,
                             basis=(record.pnl_basis or 'LEGACY_LAST_EXIT') if value is not None else record.pnl_basis,
                             reason=reason))
        scope = {'kind': 'PERSONAL_SCALAR_TRADES', 'period': 'ALL', 'market': 'ALL',
                 'outside_scope': ['AUDIT_WATCH', 'STRUCTURED_PLAN', 'NATIVE_PAPER', 'SHADOW']}
        outcome = {
            'method': contract['scope'], 'unit': 'PRICE_RETURN_PCT',
            'denominator': contract['denominator'], 'wins': report['winning_trades'],
            'losses': report['losing_trades'], 'breakeven': report['breakeven_trades'],
            'win_rate_pct': contract['win_rate_pct']['value'], 'basis_mix': contract['basis_mix'],
            'not_measurable': contract['excluded'], 'lifecycle_counts': dict(Counter(r['status'] for r in rows)),
        }
    else:
        raise ExportNotAvailable('ACTOR_NOT_ACTIVE')
    outcome['basis_denominators'] = _basis_denominators(rows)
    if sum(r['price_return_pct'] is not None for r in rows) != outcome['denominator']:
        # No partial or internally inconsistent artifact, including if the source changed between reads.
        raise ExportNotAvailable('INCONSISTENT_SNAPSHOT')
    per_basis = outcome['basis_denominators'].values()
    if (sum(g['denominator'] for g in per_basis) != outcome['denominator']
            or sum(g['wins'] for g in per_basis) != outcome['wins']
            or sum(g['losses'] for g in per_basis) != outcome['losses']
            or sum(g['breakeven'] for g in per_basis) != outcome['breakeven']):
        # The per-basis denominators must reconcile to the combined counts they
        # sit beside; a mismatch means the snapshot changed between reads.
        raise ExportNotAvailable('INCONSISTENT_SNAPSHOT')
    return {'schema': 'capitalguard_private_ledger_v1', 'as_of_utc': as_of, 'scope': scope,
            'row_count': len(rows), 'outcome': outcome, 'rows': rows}


def read_private_ledger_snapshot(actor_telegram_id: int) -> dict[str, Any]:
    from capitalguard.infrastructure.db.uow import independent_read_session

    with independent_read_session() as session:
        # Trader rows and the existing SQL aggregate must describe the same MVCC snapshot.
        if session.get_bind().dialect.name == 'postgresql':
            session.connection(execution_options={'isolation_level': 'REPEATABLE READ'})
        return read_private_ledger(session, actor_telegram_id)
