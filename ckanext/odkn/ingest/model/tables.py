"""CKAN 2.11 `toolkit.BaseModel` tables for `odkn_ingest` (3 additive tables, no core FKs)."""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.types import JSON

try:
    import ckan.plugins.toolkit as _tk

    BaseModel: Any = _tk.BaseModel
except Exception:  # pragma: no cover - fallback when imported outside CKAN runtime
    from sqlalchemy.orm import declarative_base

    BaseModel = declarative_base()

JSONType = JSON().with_variant(JSONB(), "postgresql")


def _utcnow() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _new_uuid_str() -> str:
    return str(uuid.uuid4())


class ODKNIngestSource(BaseModel):  # type: ignore[misc]
    """Configured external ODKN catalog source and its verified JSONB index snapshot."""

    __tablename__ = "odkn_ingest_source"

    id = Column(String(36), primary_key=True, default=_new_uuid_str)
    slug = Column(String(64), unique=True, nullable=False)
    title = Column(String(255), nullable=False)
    base_url = Column(Text, nullable=False)
    trust_mode = Column(String(32), nullable=False, default="dsse_verified")
    trusted_pubkeys_json = Column(JSONType, nullable=False, default=list)
    target_org_id = Column(String(64), nullable=False)
    default_tlp_override = Column(String(32), nullable=True)
    selection_rules_json = Column(JSONType, nullable=False, default=dict)
    limit_count = Column(Integer, nullable=False, default=50)
    schedule_preset = Column(String(16), nullable=False, default="manual")
    poll_interval_minutes = Column(Integer, nullable=True)
    churn_threshold = Column(Float, nullable=False, default=0.25)
    last_manifest_etag = Column(String(255), nullable=True)
    last_manifest_sha256 = Column(String(64), nullable=True)
    last_converged_config_sha256 = Column(String(64), nullable=True)
    index_snapshot_json = Column(JSONType, nullable=True)
    last_indexed_at = Column(DateTime(timezone=True), nullable=True)
    last_synced_at = Column(DateTime(timezone=True), nullable=True)
    next_run_at = Column(DateTime(timezone=True), nullable=True)
    enabled = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class ODKNIngestItem(BaseModel):  # type: ignore[misc]
    """Per-concept mirrored or forked item linked to a CKAN package without core FK."""

    __tablename__ = "odkn_ingest_item"
    __table_args__ = (
        Index(
            "uq_odkn_ingest_item_source_uri",
            "source_id",
            "upstream_concept_uri",
            unique=True,
            postgresql_where=text("source_id IS NOT NULL"),
            sqlite_where=text("source_id IS NOT NULL"),
        ),
        Index("ix_odkn_ingest_item_ckan_pkg_id", "ckan_package_id"),
    )

    id = Column(String(36), primary_key=True, default=_new_uuid_str)
    source_id = Column(
        String(36),
        ForeignKey("odkn_ingest_source.id", ondelete="SET NULL"),
        nullable=True,
    )
    upstream_concept_uri = Column(Text, nullable=False)
    upstream_node_key = Column(String(255), nullable=False)
    bundle_slug = Column(String(128), nullable=False)
    ckan_package_id = Column(String(64), unique=True, nullable=False)
    ckan_package_name = Column(String(100), unique=True, nullable=False)
    sync_mode = Column(String(16), nullable=False, default="tracked")
    upstream_digest = Column(String(64), nullable=False)
    upstream_latest_digest = Column(String(64), nullable=True)
    upstream_tlp = Column(String(32), nullable=False)
    upstream_trust_status = Column(String(32), nullable=False)
    forked_at = Column(DateTime(timezone=True), nullable=True)
    forked_by = Column(String(128), nullable=True)
    fork_process_json = Column(JSONType, nullable=True)
    raw_pack_json = Column(JSONType, nullable=True)
    zip_index_json = Column(JSONType, nullable=False, default=dict)
    referenced_concepts_json = Column(JSONType, nullable=False, default=list)
    local_org_override = Column(String(64), nullable=True)
    local_tlp_override = Column(String(32), nullable=True)
    sync_status = Column(String(24), nullable=False, default="active")
    last_synced_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    last_error = Column(Text, nullable=True)


class ODKNIngestRun(BaseModel):  # type: ignore[misc]
    """Audit trail and strict single-active-lease lock per source."""

    __tablename__ = "odkn_ingest_run"
    __table_args__ = (
        Index(
            "uq_odkn_ingest_run_active_lease",
            "source_id",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running')"),
            sqlite_where=text("status IN ('queued', 'running')"),
        ),
    )

    id = Column(String(36), primary_key=True, default=_new_uuid_str)
    source_id = Column(
        String(36),
        ForeignKey("odkn_ingest_source.id", ondelete="CASCADE"),
        nullable=False,
    )
    run_kind = Column(String(16), nullable=False)  # refresh_index | sync | approve_prune
    trigger = Column(String(16), nullable=False)  # manual | tick | cli
    dry_run = Column(Boolean, nullable=False, default=False)
    status = Column(String(32), nullable=False, default="queued")
    lease_expires_at = Column(DateTime(timezone=True), nullable=False)
    manifest_sha256 = Column(String(64), nullable=True)
    counts_json = Column(JSONType, nullable=False, default=dict)
    errors_json = Column(JSONType, nullable=False, default=list)
    bytes_fetched = Column(BigInteger, nullable=False, default=0)
    duration_ms = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
