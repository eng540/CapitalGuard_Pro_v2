"""Five progress checkpoints, received receipts, evidence manifests.

Final architecture audit 2026-12-31 section 5: per-scope Received /
Persisted / Evaluated / Financially committed / Evidence complete
contiguous bounds with named holes, durable intake receipts, and
the section-5.2 archive manifest.  Built on the phase-1 event log
and phase-2 evaluation checkpoints; no existing table changes.
Chained behind the selective-recovery market_gaps migration (merged
to main first): path_leases -> market_gaps -> progress_checkpoints,
one head.

Revision ID: 20261231_progress_checkpoints
Revises: 20261231_market_gaps
"""
from alembic import op
import sqlalchemy as sa

revision = '20261231_progress_checkpoints'
down_revision = '20261231_market_gaps'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'path_progress_checkpoints',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('venue', sa.String(32), nullable=False),
        sa.Column('market', sa.String(16), nullable=False),
        sa.Column('symbol', sa.String(32), nullable=False),
        sa.Column('point', sa.String(32), nullable=False),
        sa.Column('origin_agg_id', sa.BigInteger(), nullable=True),
        sa.Column('contiguous_bound', sa.BigInteger(), nullable=True),
        sa.Column('max_seen_agg_id', sa.BigInteger(), nullable=True),
        sa.Column('coverage_json', sa.Text(), nullable=False,
                  server_default='[]'),
        sa.Column('holes_json', sa.Text(), nullable=False,
                  server_default='[]'),
        sa.Column('last_batch_seq', sa.BigInteger(), nullable=True),
        sa.Column('fingerprint', sa.String(64), nullable=False,
                  server_default=''),
        sa.Column('generation', sa.BigInteger(), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True),
                  nullable=False),
        sa.UniqueConstraint('venue', 'market', 'symbol', 'point',
                            name='uq_path_progress_scope_point'),
    )
    op.create_index('ix_path_progress_checkpoints_venue',
                    'path_progress_checkpoints', ['venue'])
    op.create_index('ix_path_progress_checkpoints_symbol',
                    'path_progress_checkpoints', ['symbol'])
    op.create_table(
        'market_event_receipts',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('venue', sa.String(32), nullable=False),
        sa.Column('market', sa.String(16), nullable=False),
        sa.Column('symbol', sa.String(32), nullable=False),
        sa.Column('agg_id', sa.BigInteger(), nullable=False),
        sa.Column('first_agg_id', sa.BigInteger(), nullable=False),
        sa.Column('fingerprint', sa.String(64), nullable=False),
        sa.Column('source', sa.String(32), nullable=False),
        sa.Column('receive_time_ms', sa.BigInteger(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True),
                  nullable=False),
        sa.UniqueConstraint('venue', 'market', 'symbol', 'agg_id',
                            name='uq_market_event_receipt_key'),
    )
    op.create_index('ix_market_event_receipts_venue',
                    'market_event_receipts', ['venue'])
    op.create_index('ix_market_event_receipts_symbol',
                    'market_event_receipts', ['symbol'])
    op.create_table(
        'evidence_manifests',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('venue', sa.String(32), nullable=False),
        sa.Column('market', sa.String(16), nullable=False),
        sa.Column('symbol', sa.String(32), nullable=False),
        sa.Column('interval_start_agg_id', sa.BigInteger(),
                  nullable=False),
        sa.Column('interval_end_agg_id', sa.BigInteger(), nullable=False),
        sa.Column('object_key', sa.String(256), nullable=False),
        sa.Column('object_fingerprint', sa.String(64), nullable=False),
        sa.Column('object_size', sa.BigInteger(), nullable=False),
        sa.Column('status', sa.String(24), nullable=False,
                  server_default='PENDING'),
        sa.Column('readback_fingerprint', sa.String(64), nullable=True),
        sa.Column('readback_size', sa.BigInteger(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True),
                  nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True),
                  nullable=False),
        sa.Column('committed_at', sa.DateTime(timezone=True),
                  nullable=True),
        sa.UniqueConstraint('object_key',
                            name='uq_evidence_manifest_object'),
    )
    op.create_index('ix_evidence_manifests_venue',
                    'evidence_manifests', ['venue'])
    op.create_index('ix_evidence_manifests_symbol',
                    'evidence_manifests', ['symbol'])


def downgrade() -> None:
    op.drop_table('evidence_manifests')
    op.drop_table('market_event_receipts')
    op.drop_table('path_progress_checkpoints')
