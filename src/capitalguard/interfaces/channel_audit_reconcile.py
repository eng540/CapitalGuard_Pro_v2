"""Operator-only dry-run or exact reservation reconciliation. No worker liveness is inferred from SQL."""
import argparse
import json
import re

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from capitalguard.application.services.channel_audit_service import (
    ChannelAuditBusy, ChannelAuditReconciliationRefused, inspect_public_audit_reconciliation,
    reconcile_stopped_public_audit,
)
from capitalguard.infrastructure.db.uow import independent_read_session, independent_write_session


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("batch_id", type=int, help="One exact public-preview batch ID")
    parser.add_argument("--apply-token", help="Row-version token from this command's read-only plan")
    parser.add_argument("--workers-verified-stopped", action="store_true",
                        help="Attest verified stop of every runtime that could own the job; see the runbook")
    parser.add_argument("--stop-evidence", help="Private operations record ID, without links, names or secrets")
    args = parser.parse_args(argv)
    if args.batch_id < 1:
        parser.error("batch_id must be positive")
    if args.apply_token is None and (args.workers_verified_stopped or args.stop_evidence is not None):
        parser.error("stop evidence is only accepted with --apply-token")
    if args.apply_token is not None:
        if not re.fullmatch(r"[0-9a-f]{64}", args.apply_token):
            parser.error("invalid apply token; use the current dry-run token")
        if not args.workers_verified_stopped or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{2,79}", args.stop_evidence or ""):
            parser.error("apply requires --workers-verified-stopped and a private --stop-evidence record ID")
    try:
        if args.apply_token is None:
            with independent_read_session() as session:
                if session.get_bind().dialect.name != "postgresql":
                    raise ChannelAuditReconciliationRefused("POSTGRESQL_REQUIRED")
                session.execute(text("SET TRANSACTION READ ONLY"))
                _, result = inspect_public_audit_reconciliation(session, batch_id=args.batch_id)
            result = {"mode": "PLAN_ONLY", "worker_stop_verified": False, **result}
        else:
            with independent_write_session() as session:
                result = reconcile_stopped_public_audit(session, batch_id=args.batch_id, token=args.apply_token,
                    workers_verified_stopped=args.workers_verified_stopped, stop_evidence=args.stop_evidence)
            result = {"mode": "APPLIED", **result}
    except (ChannelAuditBusy, ChannelAuditReconciliationRefused) as exc:
        raise SystemExit(str(exc)) from None
    except SQLAlchemyError:
        raise SystemExit("DATABASE_ERROR_OR_LOCK_BUSY: recheck the read-only inventory before retrying") from None
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
