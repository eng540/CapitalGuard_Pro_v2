"""Operator-only read of public channel audit reservations, independent of the feature flag."""
import json

from sqlalchemy import text

from capitalguard.application.services.channel_audit_service import list_unreleased_public_audits
from capitalguard.infrastructure.db.uow import independent_read_session


def main():
    with independent_read_session() as session:
        if session.get_bind().dialect.name != "postgresql":
            raise SystemExit("Channel audit reservation inventory requires PostgreSQL")
        session.execute(text("SET TRANSACTION READ ONLY"))
        rows = list_unreleased_public_audits(session)
    print(json.dumps({"count": len(rows), "reservations": rows}, indent=2))


if __name__ == "__main__":
    main()
