"""Reconcile technical model/migration drift found by `alembic check` on PostgreSQL.

- watched_channels.created_at/updated_at: backfill NULL with now() then enforce NOT NULL (model says NOT NULL).
- FK channel_catalog_id -> channel_catalog(id) ON DELETE SET NULL on channels and watched_channels (model has it, DB did not).
  Orphan references (no catalog row) are recorded row-by-row in migration_audit_orphan_channel_refs, then set to NULL so the constraint can be added; downgrade restores them.
- 34 model-declared single-column indexes that no existing index covers (performance only).
No product-policy semantics. Fully reversible; downgrade drops only what upgrade created (marked by name).
"""
from alembic import op
import sqlalchemy as sa

revision = "20260910_reconcile_model_drift"
down_revision = "20260909_add_replay_lineage"
branch_labels = None
depends_on = None

INDEXES = [('historical_canonical_messages', 'ix_historical_canonical_messages_first_observed_at', ['first_observed_at']), ('historical_canonical_messages', 'ix_historical_canonical_messages_source_kind', ['source_kind']), ('historical_canonical_messages', 'ix_historical_canonical_messages_external_message_id', ['external_message_id']), ('historical_canonical_messages', 'ix_historical_canonical_messages_ingestion_mode', ['ingestion_mode']), ('historical_message_relationships', 'ix_historical_message_relationships_target_message_id', ['target_message_id']), ('historical_message_relationships', 'ix_historical_message_relationships_review_status', ['review_status']), ('historical_message_relationships', 'ix_historical_message_relationships_reviewed_by_user_id', ['reviewed_by_user_id']), ('historical_message_relationships', 'ix_historical_message_relationships_relationship_type', ['relationship_type']), ('historical_message_relationships', 'ix_historical_message_relationships_source_message_id', ['source_message_id']), ('parsing_templates', 'ix_parsing_templates_is_public', ['is_public']), ('parsing_templates', 'ix_parsing_templates_analyst_id', ['analyst_id']), ('parsing_attempts', 'ix_parsing_attempts_user_id', ['user_id']), ('parsing_attempts', 'ix_parsing_attempts_was_corrected', ['was_corrected']), ('parsing_attempts', 'ix_parsing_attempts_was_successful', ['was_successful']), ('recommendations', 'ix_recommendations_is_shadow', ['is_shadow']), ('recommendations', 'ix_recommendations_analyst_sequence', ['analyst_sequence']), ('user_trades', 'ix_user_trades_trader_sequence', ['trader_sequence']), ('historical_message_revisions', 'ix_historical_message_revisions_observed_at', ['observed_at']), ('historical_message_revisions', 'ix_historical_message_revisions_message_id', ['message_id']), ('historical_message_revisions', 'ix_historical_message_revisions_receipt_id', ['receipt_id']), ('historical_message_revisions', 'ix_historical_message_revisions_source_reply_to_message_id', ['source_reply_to_message_id']), ('historical_message_revisions', 'ix_historical_message_revisions_source_timestamp', ['source_timestamp']), ('historical_message_revisions', 'ix_historical_message_revisions_safe_classification', ['safe_classification']), ('historical_message_revisions', 'ix_historical_message_revisions_evidence_id', ['evidence_id']), ('historical_message_revisions', 'ix_historical_message_revisions_content_hash', ['content_hash']), ('historical_recommendation_drafts', 'ix_historical_recommendation_drafts_status', ['status']), ('historical_recommendation_drafts', 'ix_historical_recommendation_drafts_draft_kind', ['draft_kind']), ('historical_recommendation_drafts', 'ix_historical_recommendation_drafts_revision_id', ['revision_id']), ('historical_recommendation_drafts', 'ix_historical_recommendation_drafts_related_draft_id', ['related_draft_id']), ('historical_financial_candidates', 'ix_historical_financial_candidates_status', ['status']), ('historical_financial_candidates', 'ix_historical_financial_candidates_field_type', ['field_type']), ('historical_financial_candidates', 'ix_historical_financial_candidates_interpretation_id', ['interpretation_id']), ('historical_financial_candidates', 'ix_historical_financial_candidates_normalized_value', ['normalized_value']), ('historical_financial_candidates', 'ix_historical_financial_candidates_review_status', ['review_status'])]
FKS = [('channels', 'channel_catalog_id', 'channel_catalog', 'SET NULL'), ('watched_channels', 'channel_catalog_id', 'channel_catalog', 'SET NULL')]


AUDIT_TABLE = "migration_audit_orphan_channel_refs"


def _ensure_audit(bind):
    op.execute(
        f"CREATE TABLE IF NOT EXISTS {AUDIT_TABLE} ("
        "id SERIAL PRIMARY KEY, revision VARCHAR(64) NOT NULL, source_table VARCHAR(64) NOT NULL, "
        "source_row_id INTEGER NOT NULL, old_channel_catalog_id INTEGER NOT NULL, "
        "nulled_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )


LOG_TABLE = "migration_audit_reconcile_log"


def _ensure_log():
    # One row per object/row this revision created or changed, so downgrade undoes ONLY its own work.
    op.execute(
        f"CREATE TABLE IF NOT EXISTS {LOG_TABLE} ("
        "id SERIAL PRIMARY KEY, revision VARCHAR(64) NOT NULL, kind VARCHAR(32) NOT NULL, "
        "object_name VARCHAR(128) NOT NULL, row_id INTEGER, note TEXT, synthetic_value TIMESTAMPTZ, created_at TIMESTAMPTZ NOT NULL DEFAULT now())"
    )


def _fk_name(table):
    return f"fk_{table}_channel_catalog_id_reconcile"


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())

    if "watched_channels" in tables:
        _ensure_log()
        # now() below is a SYNTHETIC placeholder (migration time), not the true creation/update time.
        # Every affected row is logged so the backfill is auditable and reversible (downgrade restores NULL).
        for col_name in ("created_at", "updated_at"):
            res = bind.execute(sa.text(
                f"INSERT INTO {LOG_TABLE} (revision, kind, object_name, row_id, note, synthetic_value) "
                f"SELECT :rev, 'TS_BACKFILL', 'watched_channels.{col_name}', id, 'synthetic now() placeholder', now() "
                f"FROM watched_channels WHERE {col_name} IS NULL"
            ), {"rev": revision})
            print(f"[migration] {revision}: watched_channels.{col_name} NULL rows backfilled with synthetic now(): {res.rowcount}")
            op.execute(f"UPDATE watched_channels SET {col_name} = now() WHERE {col_name} IS NULL")
        op.alter_column("watched_channels", "created_at", nullable=False, existing_type=sa.DateTime(timezone=True))
        op.alter_column("watched_channels", "updated_at", nullable=False, existing_type=sa.DateTime(timezone=True))

    for table, col, ref, ondelete in FKS:
        if table not in tables or "channel_catalog" not in tables:
            continue
        existing = [fk for fk in insp.get_foreign_keys(table) if fk["constrained_columns"] == [col]]
        if existing:
            continue
        _ensure_audit(bind)
        orphan_where = (
            f"{col} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM channel_catalog c WHERE c.id = {table}.{col})"
        )
        # Auditable: record every affected row and its old value before clearing it (restored on downgrade).
        res = bind.execute(sa.text(
            f"INSERT INTO {AUDIT_TABLE} (revision, source_table, source_row_id, old_channel_catalog_id) "
            f"SELECT :rev, :tbl, id, {col} FROM {table} WHERE {orphan_where}"
        ), {"rev": revision, "tbl": table})
        print(f"[migration] {revision}: {table}.{col} orphan references recorded in {AUDIT_TABLE}: {res.rowcount}")
        op.execute(f"UPDATE {table} SET {col} = NULL WHERE {orphan_where}")
        op.create_foreign_key(_fk_name(table), table, ref, [col], ["id"], ondelete=ondelete)

    for table, name, cols in INDEXES:
        if table not in tables:
            continue
        if bind.execute(sa.text("SELECT 1 FROM pg_class WHERE relkind = 'i' AND relname = :n AND relnamespace = current_schema()::regnamespace"), {"n": name}).first():
            continue  # a same-named index already exists: it is not ours, never touch it on downgrade
        _ensure_log()
        op.execute(f'CREATE INDEX "{name}" ON "{table}" ({", ".join(cols)})')
        bind.execute(sa.text(f"INSERT INTO {LOG_TABLE} (revision, kind, object_name) VALUES (:rev, 'INDEX_CREATED', :n)"), {"rev": revision, "n": name})


def downgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    have_log = LOG_TABLE in tables
    if have_log:
        owned = {r[0] for r in bind.execute(sa.text(f"SELECT object_name FROM {LOG_TABLE} WHERE revision = :r AND kind = 'INDEX_CREATED'"), {"r": revision})}
        for table, name, cols in reversed(INDEXES):
            if name in owned:
                op.execute(f'DROP INDEX IF EXISTS "{name}"')
        op.execute(f"DELETE FROM {LOG_TABLE} WHERE revision = '{revision}' AND kind = 'INDEX_CREATED'")
    for table, col, ref, ondelete in FKS:
        if table in tables and any(fk.get("name") == _fk_name(table) for fk in insp.get_foreign_keys(table)):
            op.drop_constraint(_fk_name(table), table, type_="foreignkey")
        if table in tables and AUDIT_TABLE in tables:
            # Restore only rows still NULL; delete only audit rows that were restored. Rows whose column was
            # changed after the upgrade are left untouched and their audit rows are retained as evidence.
            # DEV-ONLY semantics: a NULL cleared deliberately after the upgrade is indistinguishable from the
            # untouched NULL we wrote, so it is restored to the old orphan id. Do not reuse in a shared database
            # without an impact review.
            op.execute(
                f"WITH r AS (UPDATE {table} t SET {col} = a.old_channel_catalog_id FROM {AUDIT_TABLE} a "
                f"WHERE a.revision = '{revision}' AND a.source_table = '{table}' AND a.source_row_id = t.id AND t.{col} IS NULL "
                f"RETURNING a.id) DELETE FROM {AUDIT_TABLE} WHERE id IN (SELECT id FROM r)"
            )
    if AUDIT_TABLE in tables:
        n = bind.execute(sa.text(f"SELECT count(*) FROM {AUDIT_TABLE}")).scalar()
        if n == 0:
            op.execute(f"DROP TABLE {AUDIT_TABLE}")
    if "watched_channels" in tables:
        op.alter_column("watched_channels", "updated_at", nullable=True, existing_type=sa.DateTime(timezone=True))
        op.alter_column("watched_channels", "created_at", nullable=True, existing_type=sa.DateTime(timezone=True))
    if have_log:
        for col_name in ("created_at", "updated_at"):
            # Restore NULL ONLY where the value still equals the exact synthetic value we wrote. A row whose
            # value was changed after the upgrade keeps its real value, and its log row is retained as evidence.
            op.execute(
                f"WITH r AS (UPDATE watched_channels w SET {col_name} = NULL FROM {LOG_TABLE} l "
                f"WHERE l.revision = '{revision}' AND l.kind = 'TS_BACKFILL' AND l.object_name = 'watched_channels.{col_name}' "
                f"AND l.row_id = w.id AND w.{col_name} = l.synthetic_value RETURNING l.id) "
                f"DELETE FROM {LOG_TABLE} WHERE id IN (SELECT id FROM r)"
            )
        if bind.execute(sa.text(f"SELECT count(*) FROM {LOG_TABLE}")).scalar() == 0:
            op.execute(f"DROP TABLE {LOG_TABLE}")
