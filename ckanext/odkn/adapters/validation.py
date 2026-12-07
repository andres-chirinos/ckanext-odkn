"""Optional duck-typed IODKNStandard adapter for `ckanext-validation` (Level 3 precedence)."""

from __future__ import annotations

import json
from typing import Any

from ckanext.odkn.domain.models import ContractClaim, MetadataLink, SnapshotArtifact
from ckanext.odkn.sdk import parse_and_extract_contract


class ValidationODKNAdapter:
    """Extracts Frictionless Table Schemas from dict-valued `resource['schema']` and `resource_validation_show`."""

    def odkn_standard_id(self) -> str:
        return "validation"

    def odkn_is_available(self) -> bool:
        try:
            import ckan.plugins as p

            return bool(p.plugin_loaded("validation"))
        except Exception:
            return False

    def _query_validation_report(
        self, res_id: str, context: dict[str, Any]
    ) -> dict[str, Any] | None:
        override_fn = context.get("odkn_validation_show_fn")
        if callable(override_fn):
            out = override_fn(res_id)
            return dict(out) if isinstance(out, dict) else None
        try:
            import ckan.plugins.toolkit as tk

            fn = tk.get_action("resource_validation_show")
            rep = fn({"ignore_auth": True}, {"resource_id": res_id})
            return dict(rep) if isinstance(rep, dict) else None
        except (KeyError, Exception):
            return None

    def odkn_extract_contract_claims(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[ContractClaim]:
        max_bytes = int(context.get("odkn_max_contract_bytes") or 4_194_304)
        claims: list[ContractClaim] = []

        for res in pkg_dict.get("resources") or []:
            if not isinstance(res, dict):
                continue
            res_id = str(res.get("id") or "")
            raw_schema = res.get("schema")
            schema_dict: dict[str, Any] | None = None

            if isinstance(raw_schema, dict):
                schema_dict = raw_schema
            elif isinstance(raw_schema, str):
                stripped = raw_schema.strip()
                # Ignore remote URL strings under the strict no-outbound-HTTP synthesis rule
                if stripped.startswith("{"):
                    try:
                        parsed = json.loads(stripped)
                        if isinstance(parsed, dict):
                            schema_dict = parsed
                    except ValueError:
                        schema_dict = None

            # Probe resource_validation_show for status metadata (without failing if absent)
            if res_id:
                _ = self._query_validation_report(res_id, context)

            if not schema_dict or "fields" not in schema_dict:
                continue

            raw_bytes = (json.dumps(schema_dict, indent=2, sort_keys=True) + "\n").encode("utf-8")
            asset_name = f"{res_id or 'resource'}-validation-schema.json"
            std, fields, _ = parse_and_extract_contract(
                raw_bytes,
                f"datasets/{pkg_dict.get('id')}/{asset_name}",
                standard_hint="tableschema/1.0",
                max_bytes=max_bytes,
            )
            claims.append(
                ContractClaim(
                    source_id="validation",
                    precedence=3,
                    standard=std,
                    resource_id=res_id or "_dataset",
                    fields=tuple(fields),
                    local_asset_name=asset_name,
                    local_asset_bytes=raw_bytes,
                    format_label="JSON",
                )
            )
        return claims

    def odkn_extract_metadata_links(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[MetadataLink]:
        return []

    def odkn_snapshot_artifacts(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[SnapshotArtifact]:
        return []
