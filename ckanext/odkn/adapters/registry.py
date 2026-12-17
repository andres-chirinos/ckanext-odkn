"""Fault-isolated registry unifying built-in and third-party IODKNStandard providers."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ckanext.odkn.adapters.datastore import DataStoreODKNAdapter
from ckanext.odkn.adapters.dcat import DCATODKNAdapter
from ckanext.odkn.adapters.duckdb_opa import DuckDBOPAODKNAdapter
from ckanext.odkn.adapters.openapi import OpenAPIODKNAdapter
from ckanext.odkn.adapters.scheming import SchemingODKNAdapter
from ckanext.odkn.adapters.validation import ValidationODKNAdapter
from ckanext.odkn.domain.models import ContractClaim, MetadataLink, SnapshotArtifact
from ckanext.odkn.interfaces import IODKNStandard
from ckanext.odkn.logging_utils import get_logger, log_event

log = get_logger("adapters.registry")


@dataclass(frozen=True)
class CollectedStandardContributions:
    """Aggregated outputs across all active IODKNStandard providers for one dataset."""

    claims: list[ContractClaim]
    metadata_links: list[MetadataLink]
    snapshots: list[SnapshotArtifact]
    active_standard_ids: list[str]
    failed_standard_ids: list[str]


def _iter_third_party_plugins() -> list[Any]:
    try:
        from ckan.plugins import PluginImplementations

        return list(PluginImplementations(IODKNStandard))
    except Exception:
        return []


class StandardAdapterRegistry:
    """Discovers built-in adapters and third-party IODKNStandard plugins with collision precedence."""

    def __init__(self, extra_providers: Iterable[Any] | None = None) -> None:
        self._extra_providers = list(extra_providers) if extra_providers is not None else None

    def resolve_providers(self) -> dict[str, Any]:
        """Return ordered map of `standard_id -> provider` (third-party overrides built-in)."""
        builtins: list[Any] = [
            SchemingODKNAdapter(),
            DCATODKNAdapter(),
            DataStoreODKNAdapter(),
            DuckDBOPAODKNAdapter(),
            ValidationODKNAdapter(),
            OpenAPIODKNAdapter(),
        ]
        providers: dict[str, Any] = {}
        for p in builtins:
            sid = str(p.odkn_standard_id()).strip()
            if sid:
                providers[sid] = p

        externals = (
            self._extra_providers
            if self._extra_providers is not None
            else _iter_third_party_plugins()
        )
        for ext in externals:
            try:
                sid = str(ext.odkn_standard_id()).strip()
            except Exception as exc:
                log_event(
                    log,
                    logging.WARNING,
                    "odkn_plugin_id_failed",
                    outcome="error",
                    error=str(exc),
                )
                continue
            if not sid:
                continue
            if sid in providers:
                log_event(
                    log,
                    logging.INFO,
                    "odkn_standard_override",
                    adapter_id=sid,
                    outcome="overridden_by_third_party",
                    plugin_class=type(ext).__name__,
                )
            providers[sid] = ext
        return providers

    def active_standard_ids(self) -> list[str]:
        active: list[str] = []
        for sid, provider in self.resolve_providers().items():
            try:
                if provider.odkn_is_available():
                    active.append(sid)
            except Exception as exc:
                log_event(
                    log,
                    logging.WARNING,
                    "odkn_adapter_availability_error",
                    adapter_id=sid,
                    outcome="error",
                    error=str(exc),
                )
        return active

    def collect_for_dataset(
        self,
        pkg_dict: dict[str, Any],
        context: dict[str, Any],
        *,
        run_id: str = "",
    ) -> CollectedStandardContributions:
        """Invoke all available providers inside isolated fault boundaries."""
        ds_id = str(pkg_dict.get("id") or "")
        claims: list[ContractClaim] = []
        links: list[MetadataLink] = []
        snapshots: list[SnapshotArtifact] = []
        active_ids: list[str] = []
        failed_ids: list[str] = []

        for sid, provider in self.resolve_providers().items():
            t0 = time.monotonic()
            try:
                if not provider.odkn_is_available():
                    continue
                active_ids.append(sid)
                p_claims = provider.odkn_extract_contract_claims(pkg_dict, context) or []
                p_links = provider.odkn_extract_metadata_links(pkg_dict, context) or []
                p_snaps = provider.odkn_snapshot_artifacts(pkg_dict, context) or []
                claims.extend(p_claims)
                links.extend(p_links)
                snapshots.extend(p_snaps)
                log_event(
                    log,
                    logging.DEBUG,
                    "odkn_adapter_executed",
                    run_id=run_id,
                    dataset_id=ds_id,
                    adapter_id=sid,
                    duration_ms=(time.monotonic() - t0) * 1000.0,
                    outcome="ok",
                    claims_count=len(p_claims),
                    links_count=len(p_links),
                    snapshots_count=len(p_snaps),
                )
            except Exception as exc:
                failed_ids.append(sid)
                log_event(
                    log,
                    logging.WARNING,
                    "odkn_adapter_failed",
                    run_id=run_id,
                    dataset_id=ds_id,
                    adapter_id=sid,
                    duration_ms=(time.monotonic() - t0) * 1000.0,
                    outcome="degraded",
                    error=str(exc),
                )

        return CollectedStandardContributions(
            claims=claims,
            metadata_links=links,
            snapshots=snapshots,
            active_standard_ids=active_ids,
            failed_standard_ids=failed_ids,
        )
