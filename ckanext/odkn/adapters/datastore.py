"""Built-in IODKNStandard adapter for `ckanext-datastore` (Level 4 synthesis + Layer 2 service)."""

from __future__ import annotations

from typing import Any

from ckanext.odkn.domain.models import ContractClaim, MetadataLink, SnapshotArtifact
from ckanext.odkn.sdk import ContractField

_INTERNAL_DATASTORE_COLS = {"_id", "_full_text"}

_PG_TO_TABLESCHEMA_TYPE: dict[str, str] = {
    "int": "integer",
    "int2": "integer",
    "int4": "integer",
    "int8": "integer",
    "integer": "integer",
    "bigint": "integer",
    "smallint": "integer",
    "numeric": "number",
    "decimal": "number",
    "float": "number",
    "float4": "number",
    "float8": "number",
    "double precision": "number",
    "real": "number",
    "bool": "boolean",
    "boolean": "boolean",
    "date": "date",
    "timestamp": "datetime",
    "timestamptz": "datetime",
    "timestamp without time zone": "datetime",
    "timestamp with time zone": "datetime",
    "json": "object",
    "jsonb": "object",
    "text": "string",
    "varchar": "string",
}


def map_postgres_type_to_tableschema(pg_type: str, type_override: str = "") -> str:
    """Normalize PostgreSQL / DataStore column types to Frictionless Table Schema types."""
    candidate = (type_override or pg_type or "text").strip().lower()
    if candidate in ("string", "integer", "number", "boolean", "date", "datetime", "object", "array"):
        return candidate
    return _PG_TO_TABLESCHEMA_TYPE.get(candidate, "string")


class DataStoreODKNAdapter:
    """Synthesizes Level 4 column claims from `datastore_info` and emits Layer 2 DataStore links."""

    def odkn_standard_id(self) -> str:
        return "datastore"

    def odkn_is_available(self) -> bool:
        try:
            import ckan.plugins as p

            return bool(p.plugin_loaded("datastore"))
        except Exception:
            return False

    def _fetch_datastore_info(
        self, res_id: str, context: dict[str, Any]
    ) -> dict[str, Any] | None:
        override_fn = context.get("odkn_datastore_info_fn")
        if callable(override_fn):
            res = override_fn(res_id)
            return dict(res) if isinstance(res, dict) else None
        try:
            import ckan.plugins.toolkit as tk

            action = tk.get_action("datastore_info")
            info = action({"ignore_auth": True}, {"id": res_id})
            return dict(info) if isinstance(info, dict) else None
        except Exception:
            return None

    def _detect_loader_label(self) -> str:
        try:
            import ckan.plugins as p

            if p.plugin_loaded("xloader"):
                return "datastore+xloader"
            if p.plugin_loaded("datapusher"):
                return "datastore+datapusher"
            return "datastore"
        except Exception:
            return "datastore"

    def odkn_extract_contract_claims(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[ContractClaim]:
        claims: list[ContractClaim] = []
        source_label = self._detect_loader_label()

        for res in pkg_dict.get("resources") or []:
            if not isinstance(res, dict) or not res.get("datastore_active"):
                continue
            res_id = str(res.get("id") or "")
            if not res_id:
                continue
            info = self._fetch_datastore_info(res_id, context)
            if not info:
                continue
            raw_fields = info.get("fields")
            if not isinstance(raw_fields, list):
                schema_obj = info.get("schema")
                raw_fields = schema_obj.get("fields") if isinstance(schema_obj, dict) else []
            if not isinstance(raw_fields, list):
                raw_fields = []
            extracted: list[ContractField] = []
            for f in raw_fields:
                if not isinstance(f, dict):
                    continue
                col_id = str(f.get("id") or f.get("name") or "").strip()
                if not col_id or col_id in _INTERNAL_DATASTORE_COLS:
                    continue
                raw_f_info = f.get("info")
                f_info: dict[str, Any] = raw_f_info if isinstance(raw_f_info, dict) else {}
                notes = str(
                    f_info.get("notes") or f_info.get("label") or f.get("description") or ""
                ).strip()
                type_override = str(f_info.get("type_override") or "").strip()
                norm_type = map_postgres_type_to_tableschema(
                    str(f.get("type") or "text"), type_override
                )
                extracted.append(
                    ContractField(
                        contract_path="",
                        resource=res_id,
                        field=col_id,
                        raw_type=norm_type,
                        required=bool(f.get("schema", {}).get("notnull", False))
                        if isinstance(f.get("schema"), dict)
                        else False,
                        description=notes,
                    )
                )
            if extracted:
                claims.append(
                    ContractClaim(
                        source_id=source_label,
                        precedence=4,
                        standard="tableschema/1.0",
                        resource_id=res_id,
                        fields=tuple(extracted),
                        format_label="JSON",
                    )
                )
        return claims

    def odkn_extract_metadata_links(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[MetadataLink]:
        site_url = str(context.get("odkn_site_url") or "https://portal.odkn.local").rstrip("/")
        links: list[MetadataLink] = []
        for res in pkg_dict.get("resources") or []:
            if not isinstance(res, dict) or not res.get("datastore_active"):
                continue
            res_id = str(res.get("id") or "")
            if not res_id:
                continue
            links.append(
                MetadataLink(
                    standard="ckan/datastore",
                    href=f"{site_url}/api/3/action/datastore_search?resource_id={res_id}",
                    media_type="application/json",
                    rel="service",
                    source_adapter="datastore",
                    is_data_service=True,
                    resource_id=res_id,
                    conforms_to="ckan:action-api-3",
                )
            )
        return links

    def odkn_snapshot_artifacts(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[SnapshotArtifact]:
        return []
