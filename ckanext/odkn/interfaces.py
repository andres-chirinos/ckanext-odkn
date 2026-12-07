"""CKAN plugin interface `IODKNStandard` for built-in and third-party standard providers."""

from __future__ import annotations

from typing import Any

from ckanext.odkn.domain.models import ContractClaim, MetadataLink, SnapshotArtifact

try:
    import ckan.plugins.interfaces as _ckan_interfaces

    _BaseInterface: type = _ckan_interfaces.Interface
except ImportError:

    class _FallbackInterface:
        """Fallback base class when imported outside a CKAN environment (e.g. unit tests)."""

    _BaseInterface = _FallbackInterface


class IODKNStandard(_BaseInterface):  # type: ignore[misc]
    """Unified interface implemented by built-in adapters and third-party CKAN extensions.

    Third-party CKAN plugins should declare:
        plugins.implements(IODKNStandard, inherit=True)
    """

    def odkn_standard_id(self) -> str:
        """Return unique lowercase identifier for this standard provider (e.g. 'dcat', 'spatial')."""
        return ""

    def odkn_is_available(self) -> bool:
        """Return True when the underlying CKAN extension/capability is loaded at runtime."""
        return False

    def odkn_extract_contract_claims(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[ContractClaim]:
        """Extract typed contract claims for dataset/resources."""
        return []

    def odkn_extract_metadata_links(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[MetadataLink]:
        """Extract standard metadata links or live data-service descriptors."""
        return []

    def odkn_snapshot_artifacts(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[SnapshotArtifact]:
        """Produce optional in-process declarative snapshots (e.g. DCAT JSON-LD) for offline bundles."""
        return []
