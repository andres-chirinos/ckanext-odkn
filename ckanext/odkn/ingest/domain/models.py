"""Immutable domain models for `odkn_ingest` (zero CKAN or I/O dependencies)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SelectionFilters:
    """Structured filter predicates inside `selection_rules_json`."""

    bundle_slugs: tuple[str, ...] = ()
    tags_any: tuple[str, ...] = ()
    tlp_in: tuple[str, ...] = ()
    publishers_any: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not (self.bundle_slugs or self.tags_any or self.tlp_in or self.publishers_any)

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "bundle_slugs": list(self.bundle_slugs),
            "tags_any": list(self.tags_any),
            "tlp_in": list(self.tlp_in),
            "publishers_any": list(self.publishers_any),
        }


@dataclass(frozen=True)
class SelectionRules:
    """Validated declarative selection AST (schema_version=1; zero eval/regex)."""

    schema_version: int = 1
    explicit_include_keys: tuple[str, ...] = ()
    explicit_exclude_keys: tuple[str, ...] = ()
    filters: SelectionFilters = field(default_factory=SelectionFilters)
    sort_by: str = "node_key"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "explicit_include_keys": list(self.explicit_include_keys),
            "explicit_exclude_keys": list(self.explicit_exclude_keys),
            "filters": self.filters.to_dict(),
            "sort_by": self.sort_by,
        }


@dataclass(frozen=True)
class CatalogNodeRecord:
    """Normalized concept row from `catalog_nodes.ndjson`."""

    node_key: str
    bundle_slug: str
    okf_type: str
    title: str
    canonical_uri: str
    tlp: str
    status: str = "stable"
    access_tier_hint: str = "L0"
    tags: tuple[str, ...] = ()
    publishers: tuple[str, ...] = ()
    doc_pack: str = ""
    raw_node: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CatalogIndexSnapshot:
    """Verified catalog index snapshot persisted as PostgreSQL JSONB."""

    base_url: str
    catalog_format_version: str
    manifest_sha256: str
    manifest_etag: str | None
    manifest: dict[str, Any]
    bundles: tuple[dict[str, Any], ...]
    nodes: tuple[dict[str, Any], ...]
    edges: tuple[dict[str, Any], ...]
    variables: tuple[dict[str, Any], ...]
    attributions: dict[str, Any] = field(default_factory=dict)
    bytes_fetched: int = 0

    def to_storage_dict(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url,
            "catalog_format_version": self.catalog_format_version,
            "manifest_sha256": self.manifest_sha256,
            "manifest": self.manifest,
            "bundles": list(self.bundles),
            "nodes": list(self.nodes),
            "edges": list(self.edges),
            "variables": list(self.variables),
            "attributions": dict(self.attributions),
        }


@dataclass(frozen=True)
class UpstreamDistribution:
    """Normalized distribution entry extracted from an upstream ODKN concept pack."""

    ref: str | None
    path: str | None
    media_type: str
    format_label: str
    byte_size: int | None = None
    sha256: str | None = None
    title: str = ""

    @property
    def is_external_url(self) -> bool:
        return bool(self.ref and self.ref.startswith(("https://", "http://")))


@dataclass(frozen=True)
class ZipIndexEntry:
    """Single dataset-level internal file/glob entry indexed without downloading ZIP payloads."""

    path: str
    source: str  # 'contract' | 'variables' | 'distribution_path'
    format_label: str = ""
    field_count: int = 0
    fields_sample: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "source": self.source,
            "format": self.format_label,
            "field_count": self.field_count,
            "fields_sample": list(self.fields_sample),
        }


@dataclass(frozen=True)
class ZipIndexSummary:
    """Bounded dataset-level ZIP contract index stored in `odkn_ingest_item.zip_index_json`."""

    entries: tuple[ZipIndexEntry, ...] = ()
    truncated_entries: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "entries": [e.to_dict() for e in self.entries],
            "truncated_entries": self.truncated_entries,
        }


@dataclass(frozen=True)
class ReferencedConceptSummary:
    """Auxiliary concept (`Classification`, `Crosswalk`, `View`) linked to a Dataset."""

    node_key: str
    okf_type: str
    title: str
    predicate: str
    canonical_uri: str

    def to_dict(self) -> dict[str, str]:
        return {
            "node_key": self.node_key,
            "okf_type": self.okf_type,
            "title": self.title,
            "predicate": self.predicate,
            "canonical_uri": self.canonical_uri,
        }


@dataclass(frozen=True)
class VerifiedConceptPack:
    """Verified, normalized Dataset concept ready for CKAN projection."""

    node: CatalogNodeRecord
    upstream_digest: str
    upstream_tlp: str
    upstream_trust_status: str  # 'dsse_verified' | 'unsigned_https'
    title: str
    description: str
    license_id: str
    tags: tuple[str, ...]
    distributions: tuple[UpstreamDistribution, ...]
    lineage: tuple[dict[str, Any], ...]
    raw_pack: dict[str, Any]
    zip_index: ZipIndexSummary
    referenced_concepts: tuple[ReferencedConceptSummary, ...]
    verified_kid: str | None = None
    bytes_fetched: int = 0


@dataclass(frozen=True)
class SelectionPlan:
    """Deterministic output of `plan_selection` used by both `preview` and `sync`."""

    matched: tuple[CatalogNodeRecord, ...]
    selected: tuple[CatalogNodeRecord, ...]
    capped: tuple[CatalogNodeRecord, ...]
    retained_uris: tuple[str, ...]
    removed_uris: tuple[str, ...]
    drop_ratio: float
    churn_breaker_tripped: bool
    notes: tuple[str, ...] = ()
