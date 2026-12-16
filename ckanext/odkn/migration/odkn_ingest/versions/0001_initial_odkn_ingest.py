"""Initial schema for odkn_ingest (odkn_ingest_source, odkn_ingest_item, odkn_ingest_run).

Revision ID: 0001_initial_odkn_ingest
Revises:
Create Date: 2026-12-15 00:00:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_initial_odkn_ingest"
down_revision = None
branch_labels = None
depends_on = None


def _json_type() -> sa.types.TypeEngine[object]:
    return sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    json_t = _json_type()

    op.create_table(
        "odkn_ingest_source",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("slug", sa.String(length=64), nullable=False, unique=True),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("trust_mode", sa.String(length=32), nullable=False, server_default="dsse_verified"),
        sa.Column("trusted_pubkeys_json", json_t, nullable=False, server_default=sa.text("'[]'")),
        sa.Column("target_org_id", sa.String(length=64), nullable=False),
        sa.Column("default_tlp_override", sa.String(length=32), nullable=True),
        sa.Column("selection_rules_json", json_t, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("limit_count", sa.Integer(), nullable=False, server_default="50"),
        sa.Column("schedule_preset", sa.String(length=16), nullable=False, server_default="manual"),
        sa.Column("poll_interval_minutes", sa.Integer(), nullable=True),
        sa.Column("churn_threshold", sa.Float(), nullable=False, server_default="0.25"),
        sa.Column("last_manifest_etag", sa.String(length=255), nullable=True),
        sa.Column("last_manifest_sha256", sa.String(length=64), nullable=True),
        sa.Column("last_converged_config_sha256", sa.String(length=64), nullable=True),
        sa.Column("index_snapshot_json", json_t, nullable=True),
        sa.Column("last_indexed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        "odkn_ingest_item",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "source_id",
            sa.String(length=36),
            sa.ForeignKey("odkn_ingest_source.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("upstream_concept_uri", sa.Text(), nullable=False),
        sa.Column("upstream_node_key", sa.String(length=255), nullable=False),
        sa.Column("bundle_slug", sa.String(length=128), nullable=False),
        sa.Column("ckan_package_id", sa.String(length=64), nullable=False, unique=True),
        sa.Column("ckan_package_name", sa.String(length=100), nullable=False, unique=True),
        sa.Column("sync_mode", sa.String(length=16), nullable=False, server_default="tracked"),
        sa.Column("upstream_digest", sa.String(length=64), nullable=False),
        sa.Column("upstream_latest_digest", sa.String(length=64), nullable=True),
        sa.Column("upstream_tlp", sa.String(length=32), nullable=False),
        sa.Column("upstream_trust_status", sa.String(length=32), nullable=False),
        sa.Column("forked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("forked_by", sa.String(length=128), nullable=True),
        sa.Column("fork_process_json", json_t, nullable=True),
        sa.Column("raw_pack_json", json_t, nullable=True),
        sa.Column("zip_index_json", json_t, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("referenced_concepts_json", json_t, nullable=False, server_default=sa.text("'[]'")),
        sa.Column("local_org_override", sa.String(length=64), nullable=True),
        sa.Column("local_tlp_override", sa.String(length=32), nullable=True),
        sa.Column("sync_status", sa.String(length=24), nullable=False, server_default="active"),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_error", sa.Text(), nullable=True),
    )
    op.create_index(
        "uq_odkn_ingest_item_source_uri",
        "odkn_ingest_item",
        ["source_id", "upstream_concept_uri"],
        unique=True,
        postgresql_where=sa.text("source_id IS NOT NULL"),
    )
    op.create_index(
        "ix_odkn_ingest_item_ckan_pkg_id",
        "odkn_ingest_item",
        ["ckan_package_id"],
        unique=False,
    )

    op.create_table(
        "odkn_ingest_run",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "source_id",
            sa.String(length=36),
            sa.ForeignKey("odkn_ingest_source.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("run_kind", sa.String(length=16), nullable=False),
        sa.Column("trigger", sa.String(length=16), nullable=False),
        sa.Column("dry_run", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="queued"),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("manifest_sha256", sa.String(length=64), nullable=True),
        sa.Column("counts_json", json_t, nullable=False, server_default=sa.text("'{}'")),
        sa.Column("errors_json", json_t, nullable=False, server_default=sa.text("'[]'")),
        sa.Column("bytes_fetched", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "uq_odkn_ingest_run_active_lease",
        "odkn_ingest_run",
        ["source_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )


def downgrade() -> None:
    op.drop_index("uq_odkn_ingest_run_active_lease", table_name="odkn_ingest_run")
    op.drop_table("odkn_ingest_run")
    op.drop_index("ix_odkn_ingest_item_ckan_pkg_id", table_name="odkn_ingest_item")
    op.drop_index("uq_odkn_ingest_item_source_uri", table_name="odkn_ingest_item")
    op.drop_table("odkn_ingest_item")
    op.drop_table("odkn_ingest_source")
