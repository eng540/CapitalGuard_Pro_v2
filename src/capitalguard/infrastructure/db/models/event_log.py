"""Durable market event log tables (architecture phase 1, shadow writer)."""
from datetime import datetime, timezone

from sqlalchemy import (BigInteger, Column, DateTime, Index, Integer,
                        String, Text, UniqueConstraint, event)
from sqlalchemy.schema import DDL

from .base import Base


class MarketEventLog(Base):
    __tablename__ = "market_event_log"
    __table_args__ = (
        UniqueConstraint("venue", "market", "symbol", "agg_id",
                         name="uq_market_event_log_key"),
        # Boot verification / recovery reads one batch in position
        # order; without this composite the planner can only use a
        # single-column index and sort/filter the growing log.
        Index("ix_market_event_log_scope_batch_position",
              "venue", "market", "symbol", "batch_seq", "position"),
    )

    id = Column(Integer, primary_key=True)
    venue = Column(String(32), nullable=False, index=True)
    market = Column(String(16), nullable=False)
    symbol = Column(String(32), nullable=False, index=True)
    agg_id = Column(BigInteger, nullable=False)
    price = Column(String(64), nullable=False)
    qty = Column(String(64), nullable=True)
    event_time_ms = Column(BigInteger, nullable=False)
    receive_time_ms = Column(BigInteger, nullable=False)
    sources = Column(String(32), nullable=False)  # live / backfill / live+backfill
    sequence_state = Column(String(16), nullable=False, default="point",
                            server_default="point")
    window_n = Column(Integer, nullable=False, default=1,
                      server_default="1")
    low = Column(String(64), nullable=True)
    high = Column(String(64), nullable=True)
    event_time_end_ms = Column(BigInteger, nullable=True)
    legs_json = Column(Text, nullable=True)
    fingerprint = Column(String(64), nullable=False)
    batch_seq = Column(BigInteger, nullable=False, index=True)
    position = Column(Integer, nullable=False)


class MarketEventBatchHead(Base):
    __tablename__ = "market_event_batch_head"
    __table_args__ = (
        UniqueConstraint("venue", "market", "symbol", "batch_seq",
                         name="uq_market_event_batch_seq"),
    )

    id = Column(Integer, primary_key=True)
    venue = Column(String(32), nullable=False, index=True)
    market = Column(String(16), nullable=False)
    symbol = Column(String(32), nullable=False, index=True)
    batch_seq = Column(BigInteger, nullable=False)
    id_min = Column(BigInteger, nullable=False)
    id_max = Column(BigInteger, nullable=False)
    event_count = Column(Integer, nullable=False)
    fingerprint = Column(String(64), nullable=False)
    prev_fingerprint = Column(String(64), nullable=False, default="",
                              server_default="")
    created_at = Column(DateTime(timezone=True), nullable=False,
                        default=lambda: datetime.now(timezone.utc))


class MarketEventLogAnchor(Base):
    """Tail anchor for one scope, outside the log tables themselves.

    Updated in the same transaction as every batch write, so deleting
    the tail batch (head + events) leaves the anchor naming a batch
    that no longer exists -- detectable, where the chain alone would
    simply look shorter.  The anchor fingerprint chains each anchor
    state to its predecessor.  Declared limit: an actor who can write
    the whole database can delete/rewrite the anchor too; publishing
    the anchor fingerprint outside the database is the external-anchor
    step the blueprint leaves to an owner decision.
    """
    __tablename__ = "market_event_log_anchor"
    __table_args__ = (
        UniqueConstraint("venue", "market", "symbol",
                         name="uq_market_event_log_anchor_scope"),
    )

    id = Column(Integer, primary_key=True)
    venue = Column(String(32), nullable=False, index=True)
    market = Column(String(16), nullable=False)
    symbol = Column(String(32), nullable=False, index=True)
    anchored_batch_seq = Column(BigInteger, nullable=False)
    anchored_head_fingerprint = Column(String(64), nullable=False)
    anchored_id_max = Column(BigInteger, nullable=False)
    anchored_event_total = Column(BigInteger, nullable=False)
    anchor_fingerprint = Column(String(64), nullable=False)
    prev_anchor_fingerprint = Column(String(64), nullable=False,
                                     default="", server_default="")
    updated_at = Column(DateTime(timezone=True), nullable=False,
                        default=lambda: datetime.now(timezone.utc))


# Append-only payload guarantee (PostgreSQL): the trusted boot
# horizon does not re-read settled payloads, so the database
# itself forbids rewriting/deleting them.  Only ``sources`` may
# merge (duplicate delivery from a second source).
event.listen(
    MarketEventLog.__table__, "after_create",
    DDL("\nCREATE OR REPLACE FUNCTION cg_market_event_log_immutable()\nRETURNS trigger AS $$\nBEGIN\n    IF TG_OP = 'DELETE' THEN\n        RAISE EXCEPTION 'market_event_log_append_only'\n            USING ERRCODE = '55000';\n    END IF;\n    IF NEW.id IS DISTINCT FROM OLD.id\n       OR NEW.venue IS DISTINCT FROM OLD.venue\n       OR NEW.market IS DISTINCT FROM OLD.market\n       OR NEW.symbol IS DISTINCT FROM OLD.symbol\n       OR NEW.agg_id IS DISTINCT FROM OLD.agg_id\n       OR NEW.price IS DISTINCT FROM OLD.price\n       OR NEW.qty IS DISTINCT FROM OLD.qty\n       OR NEW.event_time_ms IS DISTINCT FROM OLD.event_time_ms\n       OR NEW.receive_time_ms IS DISTINCT FROM OLD.receive_time_ms\n       OR NEW.sequence_state IS DISTINCT FROM OLD.sequence_state\n       OR NEW.window_n IS DISTINCT FROM OLD.window_n\n       OR NEW.low IS DISTINCT FROM OLD.low\n       OR NEW.high IS DISTINCT FROM OLD.high\n       OR NEW.event_time_end_ms IS DISTINCT FROM OLD.event_time_end_ms\n       OR NEW.legs_json IS DISTINCT FROM OLD.legs_json\n       OR NEW.fingerprint IS DISTINCT FROM OLD.fingerprint\n       OR NEW.batch_seq IS DISTINCT FROM OLD.batch_seq\n       OR NEW.position IS DISTINCT FROM OLD.position THEN\n        RAISE EXCEPTION 'market_event_log_payload_immutable'\n            USING ERRCODE = '55000';\n    END IF;\n    IF NEW.sources IS DISTINCT FROM OLD.sources AND NOT (string_to_array(OLD.sources, '+') <@ string_to_array(NEW.sources, '+') AND string_to_array(NEW.sources, '+') <@ ARRAY['live','backfill']) THEN RAISE EXCEPTION 'market_event_log_sources_not_monotonic' USING ERRCODE = '55000'; END IF;\n    RETURN NEW;\nEND;\n$$ LANGUAGE plpgsql;\nDROP TRIGGER IF EXISTS trg_market_event_log_immutable\n    ON market_event_log;\nCREATE TRIGGER trg_market_event_log_immutable\n    BEFORE UPDATE OR DELETE ON market_event_log\n    FOR EACH ROW EXECUTE FUNCTION cg_market_event_log_immutable();\nCREATE OR REPLACE FUNCTION cg_market_event_log_no_truncate() RETURNS trigger AS $$ BEGIN RAISE EXCEPTION 'market_event_log_append_only' USING ERRCODE = '55000'; END; $$ LANGUAGE plpgsql;\nDROP TRIGGER IF EXISTS trg_market_event_log_no_truncate ON market_event_log;\nCREATE TRIGGER trg_market_event_log_no_truncate BEFORE TRUNCATE ON market_event_log FOR EACH STATEMENT EXECUTE FUNCTION cg_market_event_log_no_truncate();\n").execute_if(dialect="postgresql"))

event.listen(
    MarketEventBatchHead.__table__, "after_create",
    DDL("\nCREATE OR REPLACE FUNCTION cg_market_event_head_immutable()\nRETURNS trigger AS $$\nBEGIN\n    RAISE EXCEPTION 'market_event_batch_head_append_only'\n        USING ERRCODE = '55000';\nEND;\n$$ LANGUAGE plpgsql;\nDROP TRIGGER IF EXISTS trg_market_event_head_immutable\n    ON market_event_batch_head;\nCREATE TRIGGER trg_market_event_head_immutable\n    BEFORE UPDATE OR DELETE ON market_event_batch_head\n    FOR EACH ROW EXECUTE FUNCTION cg_market_event_head_immutable();\nDROP TRIGGER IF EXISTS trg_market_event_head_no_truncate\n    ON market_event_batch_head;\nCREATE TRIGGER trg_market_event_head_no_truncate\n    BEFORE TRUNCATE ON market_event_batch_head\n    FOR EACH STATEMENT\n    EXECUTE FUNCTION cg_market_event_head_immutable();\n").execute_if(dialect="postgresql"))
# Insert guard: events may only land in a batch whose head was
# created in the same top-level transaction (the writer commits
# events+head+anchor together at top level).  Savepoint/subtx
# writers are explicitly unsupported: a head created inside a
# savepoint carries a subxid and is rejected; no production
# writer uses savepoints for the event log.
event.listen(
    MarketEventLogAnchor.__table__, "after_create",
    DDL("\nCREATE OR REPLACE FUNCTION cg_market_event_anchor_guard()\nRETURNS trigger AS $$\nBEGIN\n    IF TG_OP = 'DELETE' THEN\n        RAISE EXCEPTION 'market_event_log_anchor_append_only'\n            USING ERRCODE = '55000';\n    END IF;\n    IF NEW.venue IS DISTINCT FROM OLD.venue\n       OR NEW.market IS DISTINCT FROM OLD.market\n       OR NEW.symbol IS DISTINCT FROM OLD.symbol\n       OR NEW.anchored_batch_seq < OLD.anchored_batch_seq\n       OR NEW.anchored_id_max < OLD.anchored_id_max\n       OR NEW.anchored_event_total < OLD.anchored_event_total\n       OR (NEW.anchored_batch_seq = OLD.anchored_batch_seq AND (NEW.anchored_head_fingerprint IS DISTINCT FROM OLD.anchored_head_fingerprint OR NEW.anchored_id_max IS DISTINCT FROM OLD.anchored_id_max OR NEW.anchored_event_total IS DISTINCT FROM OLD.anchored_event_total OR NEW.anchor_fingerprint IS DISTINCT FROM OLD.anchor_fingerprint OR NEW.prev_anchor_fingerprint IS DISTINCT FROM OLD.prev_anchor_fingerprint)) OR (NEW.anchored_batch_seq > OLD.anchored_batch_seq\n           AND NEW.prev_anchor_fingerprint\n               IS DISTINCT FROM OLD.anchor_fingerprint) THEN\n        RAISE EXCEPTION 'market_event_log_anchor_not_monotonic'\n            USING ERRCODE = '55000';\n    END IF;\n    RETURN NEW;\nEND;\n$$ LANGUAGE plpgsql;\nDROP TRIGGER IF EXISTS trg_market_event_anchor_guard\n    ON market_event_log_anchor;\nCREATE TRIGGER trg_market_event_anchor_guard\n    BEFORE UPDATE OR DELETE ON market_event_log_anchor\n    FOR EACH ROW EXECUTE FUNCTION cg_market_event_anchor_guard();\nDROP TRIGGER IF EXISTS trg_market_event_anchor_no_truncate\n    ON market_event_log_anchor;\nCREATE TRIGGER trg_market_event_anchor_no_truncate\n    BEFORE TRUNCATE ON market_event_log_anchor\n    FOR EACH STATEMENT EXECUTE FUNCTION cg_market_event_anchor_guard();\n").execute_if(dialect="postgresql"))

# Insert guard: events may only land in a batch whose head was
# created in the same top-level transaction (the writer commits
# events+head+anchor together at top level).  Savepoint/subtx
# writers are explicitly unsupported: a head created inside a
# savepoint carries a subxid and is rejected; no production
# writer uses savepoints for the event log.
event.listen(
    MarketEventLogAnchor.__table__, "after_create",
    DDL("\nCREATE OR REPLACE FUNCTION cg_market_event_log_insert_guard()\nRETURNS trigger AS $$\nBEGIN\n    IF EXISTS (SELECT 1 FROM market_event_batch_head\n               WHERE venue = NEW.venue AND market = NEW.market\n                 AND symbol = NEW.symbol\n                 AND batch_seq = NEW.batch_seq AND xmin::text <> (txid_current() & 4294967295)::text) THEN\n        RAISE EXCEPTION 'market_event_log_insert_into_sealed_batch'\n            USING ERRCODE = '55000';\n    END IF;\n    RETURN NEW;\nEND;\n$$ LANGUAGE plpgsql;\nDROP TRIGGER IF EXISTS trg_market_event_log_insert_guard\n    ON market_event_log;\nCREATE TRIGGER trg_market_event_log_insert_guard\n    BEFORE INSERT ON market_event_log\n    FOR EACH ROW EXECUTE FUNCTION cg_market_event_log_insert_guard();\nCREATE OR REPLACE FUNCTION cg_market_event_head_insert_guard()\nRETURNS trigger AS $$\nBEGIN\n    IF EXISTS (SELECT 1 FROM market_event_log_anchor\n               WHERE venue = NEW.venue AND market = NEW.market\n                 AND symbol = NEW.symbol\n                 AND anchored_batch_seq >= NEW.batch_seq) THEN\n        RAISE EXCEPTION 'market_event_batch_head_insert_sealed'\n            USING ERRCODE = '55000';\n    END IF;\n    RETURN NEW;\nEND;\n$$ LANGUAGE plpgsql;\nDROP TRIGGER IF EXISTS trg_market_event_head_insert_guard\n    ON market_event_batch_head;\nCREATE TRIGGER trg_market_event_head_insert_guard\n    BEFORE INSERT ON market_event_batch_head\n    FOR EACH ROW EXECUTE FUNCTION cg_market_event_head_insert_guard();\n").execute_if(dialect="postgresql"))
