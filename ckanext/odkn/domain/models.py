"""Immutable domain dataclasses for ckanext-odkn (zero CKAN or I/O dependencies)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ckanext.odkn.sdk import ContractField, TLPLevel


@dataclass(frozen=True)
class ContractClaim:
    """A typed contract contribution from one precedence level / provider."""

    source_id: str
    precedence: int  # 1 = highest (explicit_odcs), 2 = datapackage, 3 = validation, 4 = datastore
    standard: str  # e.g. 'odcs/3.0.0', 'tableschema/1.0', 'openapi/3.1.0'
    resource_id: str
    fields: tuple[ContractField, ...] = ()
    local_asset_name: str | None = None
    local_asset_bytes: bytes | None = None
    remote_ref: str | None = None
    format_label: str = "JSON"


@dataclass(frozen=True)
class DriftDiagnostic:
    """Machine-readable schema conflict or scrubbing record."""

    code: str
    resource_id: str
    field_name: str | None
    winning_source: str
    conflicting_source: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "resource_id": self.resource_id,
            "field_name": self.field_name,
            "winning_source": self.winning_source,
            "conflicting_source": self.conflicting_source,
            "message": self.message,
        }


@dataclass(frozen=True)
class MetadataLink:
    """Standard metadata link or live query service endpoint."""

    standard: str
    href: str
    media_type: str = "application/json"
    rel: str = "describedby"
    source_adapter: str = ""
    is_data_service: bool = False
    resource_id: str = ""
    conforms_to: str = "ckan:action-api-3"


@dataclass(frozen=True)
class SnapshotArtifact:
    """Declarative standard artifact snapshotted into a dataset slice."""

    asset_name: str
    standard: str
    media_type: str
    raw_bytes: bytes
    source_adapter: str


@dataclass(frozen=True)
class CrossDatasetRef:
    """Typed lineage or SKOS relation reference prior to sanitization."""

    kind: str  # 'lineage' | 'relation'
    target_ref: str  # dataset UUID, slug, CURIE, or https:// IRI
    predicate_or_relation: str  # e.g. 'prov:wasDerivedFrom' or 'skos:related'
    standard: str | None = None
    engine: str | None = None
    job: str | None = None
    repository: str | None = None
    sha256: str | None = None


@dataclass(frozen=True)
class ResolvedDatasetContract:
    """Merged canonical contract result across all precedence levels."""

    fields_by_resource: dict[str, tuple[ContractField, ...]]
    contract_entries: tuple[dict[str, Any], ...]
    local_assets: dict[str, bytes]
    has_odcs: bool


@dataclass(frozen=True)
class DatasetSliceMetadata:
    """Metadata stored in datasets/<pkg_id>/latest.json."""

    dataset_id: str
    dataset_name: str
    generation: int
    effective_tlp: TLPLevel
    slice_sha256: str
    metadata_modified: str
    has_odcs: bool
    drift_diagnostics: tuple[DriftDiagnostic, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dataset_id": self.dataset_id,
            "dataset_name": self.dataset_name,
            "generation": self.generation,
            "effective_tlp": self.effective_tlp.value,
            "slice_sha256": self.slice_sha256,
            "metadata_modified": self.metadata_modified,
            "has_odcs": self.has_odcs,
            "drift_diagnostics": [d.to_dict() for d in self.drift_diagnostics],
        }


@dataclass(frozen=True)
class PublicKeyEntry:
    """Ed25519 public key published on /odkn/v1/keys/public.json."""

    kid: str
    public_key_pem: str
    roles: tuple[str, ...] = (
        "concept_signer",
        "bundle_maintainer",
        "ops_signer",
        "governance_signer",
    )
    not_after: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kid": self.kid,
            "public_key_pem": self.public_key_pem,
            "roles": list(self.roles),
            "not_after": self.not_after,
        }
