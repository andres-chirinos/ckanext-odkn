"""Built-in IODKNStandard adapter for `ckanext-duckdb-datastore` + Open Policy Agent (OPA).

Reads declarative RLS/CLS policy descriptors directly from OPA and extracts
visible `tableschema/1.0` contract claims via CKAN's `duckdb_info` action
with zero Python import coupling to `ckanext-duckdb-datastore`.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import requests

from ckanext.odkn.domain.models import ContractClaim, MetadataLink, SnapshotArtifact
from ckanext.odkn.logging_utils import get_logger, log_event
from ckanext.odkn.sdk import ContractField

log = get_logger("adapters.duckdb_opa")

_TABULAR_FORMATS = {"parquet", "csv", "tsv", "json", "ndjson", "jsonl"}

_DUCKDB_TO_TABLESCHEMA_TYPE: dict[str, str] = {
    "tinyint": "integer",
    "smallint": "integer",
    "integer": "integer",
    "int": "integer",
    "int4": "integer",
    "bigint": "integer",
    "int8": "integer",
    "hugeint": "integer",
    "utinyint": "integer",
    "usmallint": "integer",
    "uinteger": "integer",
    "ubigint": "integer",
    "float": "number",
    "real": "number",
    "double": "number",
    "decimal": "number",
    "numeric": "number",
    "boolean": "boolean",
    "bool": "boolean",
    "date": "date",
    "timestamp": "datetime",
    "timestamp with time zone": "datetime",
    "timestamptz": "datetime",
    "varchar": "string",
    "text": "string",
    "uuid": "string",
    "json": "object",
    "struct": "object",
    "map": "object",
    "list": "array",
}


def map_duckdb_type_to_tableschema(raw_type: str) -> str:
    """Normalize DuckDB SQL types to Frictionless Table Schema types."""
    base = (raw_type or "varchar").strip().lower().split("(")[0].strip()
    if base.endswith("[]"):
        return "array"
    return _DUCKDB_TO_TABLESCHEMA_TYPE.get(base, "string")


def _detect_tabular_format(res: dict[str, Any]) -> str:
    fmt = str(res.get("format") or "").strip().lower().lstrip(".")
    if fmt in _TABULAR_FORMATS:
        return fmt
    url = str(res.get("url") or "").lower()
    for ext in ("parquet", "csv", "tsv", "ndjson", "jsonl", "json"):
        if url.endswith(f".{ext}"):
            return ext
    return fmt


def _resolve_opa_url(context: dict[str, Any]) -> str:
    ctx_url = str(context.get("odkn_opa_url") or "").strip()
    if ctx_url:
        return ctx_url.rstrip("/")
    try:
        import ckan.plugins.toolkit as tk

        raw = (
            tk.config.get("ckanext.odkn.opa_url")
            or tk.config.get("ckanext.duckdb_datastore.opa_url")
            or ""
        )
        return str(raw).strip().rstrip("/")
    except Exception:
        return ""


def _resolve_opa_timeout(context: dict[str, Any]) -> float:
    if "odkn_opa_timeout_s" in context:
        return float(context["odkn_opa_timeout_s"])
    try:
        import ckan.plugins.toolkit as tk

        return float(tk.config.get("ckanext.odkn.opa_timeout_s", 5.0))
    except Exception:
        return 5.0


class DuckDBOPAODKNAdapter:
    """Built-in adapter recognizing `duckdb_datastore` and reading OPA declarative policies."""

    def odkn_standard_id(self) -> str:
        return "duckdb_opa"

    def odkn_is_available(self) -> bool:
        try:
            import ckan.plugins as p

            if p.plugin_loaded("duckdb_datastore"):
                return True
        except Exception:
            pass
        return bool(_resolve_opa_url({}))

    def _is_duckdb_loaded(self, context: dict[str, Any]) -> bool:
        if callable(context.get("odkn_duckdb_info_fn")):
            return True
        try:
            import ckan.plugins as p

            return bool(p.plugin_loaded("duckdb_datastore"))
        except Exception:
            return False

    def _fetch_duckdb_info(
        self, res_id: str, context: dict[str, Any]
    ) -> dict[str, Any] | None:
        override_fn = context.get("odkn_duckdb_info_fn")
        if callable(override_fn):
            res = override_fn(res_id)
            return dict(res) if isinstance(res, dict) else None
        if not self._is_duckdb_loaded(context):
            return None
        try:
            import ckan.plugins.toolkit as tk

            action = tk.get_action("duckdb_info")
            # Evaluate as anonymous so denied CLS columns never leak into public TLP:CLEAR slices
            info = action({"ignore_auth": True, "user": ""}, {"resource_id": res_id})
            return dict(info) if isinstance(info, dict) else None
        except Exception:
            return None

    def _fetch_opa_descriptor(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, Any] | None:
        override_fn = context.get("odkn_opa_descriptor_fn")
        if callable(override_fn):
            res = override_fn(pkg_dict)
            return dict(res) if isinstance(res, dict) else None

        opa_url = _resolve_opa_url(context)
        if not opa_url:
            return None

        resource_ids = [
            str(r.get("id"))
            for r in (pkg_dict.get("resources") or [])
            if isinstance(r, dict) and r.get("id")
        ]
        payload = {
            "input": {
                "package_id": str(pkg_dict.get("id") or ""),
                "package_name": str(pkg_dict.get("name") or ""),
                "tlp": str(
                    pkg_dict.get("odkn_tlp")
                    or ("TLP:AMBER" if pkg_dict.get("private") else "TLP:CLEAR")
                ),
                "resource_ids": resource_ids,
            }
        }
        try:
            resp = requests.post(
                f"{opa_url}/v1/data/ckan/odkn/policy_descriptor",
                json=payload,
                timeout=_resolve_opa_timeout(context),
            )
            resp.raise_for_status()
            result = resp.json().get("result")
            return result if isinstance(result, dict) else None
        except Exception as exc:
            log_event(
                log,
                logging.WARNING,
                "odkn_opa_descriptor_failed",
                outcome="degraded",
                opa_url=opa_url,
                error=str(exc),
            )
            return None

    def odkn_extract_contract_claims(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[ContractClaim]:
        if not self._is_duckdb_loaded(context):
            return []

        claims: list[ContractClaim] = []
        opa_desc = self._fetch_opa_descriptor(pkg_dict, context) or {}
        raw_opa_resources = opa_desc.get("resources")
        opa_resources: dict[str, Any] = (
            raw_opa_resources if isinstance(raw_opa_resources, dict) else {}
        )

        for res in pkg_dict.get("resources") or []:
            if not isinstance(res, dict):
                continue
            res_id = str(res.get("id") or "").strip()
            if not res_id or _detect_tabular_format(res) not in _TABULAR_FORMATS:
                continue

            info = self._fetch_duckdb_info(res_id, context)
            raw_fields = info.get("fields") if isinstance(info, dict) else None
            if not isinstance(raw_fields, list) or not raw_fields:
                continue

            opa_res_meta = opa_resources.get(res_id)
            raw_col_classes = (
                opa_res_meta.get("column_classifications")
                if isinstance(opa_res_meta, dict)
                else None
            )
            col_classes: dict[str, Any] = (
                raw_col_classes if isinstance(raw_col_classes, dict) else {}
            )

            extracted: list[ContractField] = []
            for f in raw_fields:
                if not isinstance(f, dict):
                    continue
                col_id = str(f.get("id") or "").strip()
                if not col_id:
                    continue
                norm_type = map_duckdb_type_to_tableschema(str(f.get("type") or "varchar"))
                desc_parts: list[str] = []
                if f.get("masked"):
                    desc_parts.append(f"OPA masked ({f.get('mask_strategy', 'redact')})")
                cls_info = col_classes.get(col_id)
                if isinstance(cls_info, dict):
                    desc_parts.append(
                        f"classification={cls_info.get('classification', 'sensitive')}, "
                        f"action={cls_info.get('action', 'mask')}"
                    )
                extracted.append(
                    ContractField(
                        contract_path="",
                        resource=res_id,
                        field=col_id,
                        raw_type=norm_type,
                        required=False,
                        description="; ".join(desc_parts),
                    )
                )

            if extracted:
                claims.append(
                    ContractClaim(
                        source_id="duckdb+opa",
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
        if not self._is_duckdb_loaded(context):
            return []

        site_url = str(context.get("odkn_site_url") or "https://portal.odkn.local").rstrip("/")
        links: list[MetadataLink] = []
        for res in pkg_dict.get("resources") or []:
            if not isinstance(res, dict):
                continue
            res_id = str(res.get("id") or "").strip()
            if not res_id or _detect_tabular_format(res) not in _TABULAR_FORMATS:
                continue
            links.append(
                MetadataLink(
                    standard="ckan/duckdb-opa",
                    href=f"{site_url}/api/3/action/duckdb_search?resource_id={res_id}",
                    media_type="application/json",
                    rel="service",
                    source_adapter="duckdb_opa",
                    is_data_service=True,
                    resource_id=res_id,
                    conforms_to="ckan:duckdb-action-api-1",
                )
            )
        return links

    def odkn_snapshot_artifacts(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[SnapshotArtifact]:
        opa_desc = self._fetch_opa_descriptor(pkg_dict, context)
        if not opa_desc:
            return []
        raw_bytes = (
            json.dumps(opa_desc, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        ).encode("utf-8")
        return [
            SnapshotArtifact(
                asset_name="opa-policy.json",
                standard="opa/rego-v1",
                media_type="application/json",
                raw_bytes=raw_bytes,
                source_adapter="duckdb_opa",
            )
        ]
