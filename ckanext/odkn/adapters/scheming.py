"""Built-in IODKNStandard adapter for `ckanext-scheming` and `extras` scalar fields."""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any

from ckanext.odkn.domain.models import ContractClaim
from ckanext.odkn.sdk import parse_and_extract_contract
from ckanext.odkn.storage.filestore import read_uploaded_resource_bytes

SCALAR_FIELD_KEYS = (
    "odkn_tlp",
    "odkn_profile",
    "odkn_slice_sha256",
    "odkn_has_odcs",
)


def is_scheming_loaded() -> bool:
    try:
        import ckan.plugins as p

        return bool(p.plugin_loaded("scheming_datasets"))
    except Exception:
        return False


def get_odkn_scalar_fields(pkg_dict: MappingLike) -> dict[str, str]:
    """Read the 4 ODKN scalar fields uniformly from top-level scheming keys or `extras`."""
    result: dict[str, str] = {}
    extras_map: dict[str, str] = {}
    raw_extras = pkg_dict.get("extras")
    if isinstance(raw_extras, list):
        for item in raw_extras:
            if isinstance(item, dict) and item.get("key") in SCALAR_FIELD_KEYS and not item.get("deleted"):
                extras_map[str(item["key"])] = str(item.get("value") or "")

    for key in SCALAR_FIELD_KEYS:
        top_val = pkg_dict.get(key)
        if top_val is not None and str(top_val) != "":
            result[key] = str(top_val)
        elif key in extras_map:
            result[key] = extras_map[key]
        else:
            result[key] = ""
    return result


def set_odkn_scalar_fields(
    pkg_dict: MutableMapping[str, Any],
    updates: dict[str, str],
    *,
    scheming_active: bool | None = None,
) -> None:
    """Write the 4 ODKN scalar fields to top-level keys (scheming) or `extras` without duplication."""
    use_scheming = is_scheming_loaded() if scheming_active is None else scheming_active
    filtered = {k: str(v) for k, v in updates.items() if k in SCALAR_FIELD_KEYS}

    if use_scheming:
        for k, v in filtered.items():
            pkg_dict[k] = v
        # Ensure no stale duplicate keys linger in extras
        raw_extras = pkg_dict.get("extras")
        if isinstance(raw_extras, list):
            pkg_dict["extras"] = [
                e for e in raw_extras if not (isinstance(e, dict) and e.get("key") in filtered)
            ]
        return

    extras_list = list(pkg_dict.get("extras") or [])
    by_key = {str(e.get("key")): e for e in extras_list if isinstance(e, dict) and "key" in e}
    for k, v in filtered.items():
        if k in by_key:
            by_key[k]["value"] = v
            by_key[k].pop("deleted", None)
        else:
            new_entry = {"key": k, "value": v}
            extras_list.append(new_entry)
            by_key[k] = new_entry
    pkg_dict["extras"] = extras_list


PROVENANCE_FIELD_KEYS = (
    "odkn_origin_mode",
    "odkn_upstream_uri",
    "odkn_fork_lineage",
)


def get_odkn_provenance_fields(pkg_dict: MappingLike) -> dict[str, str]:
    """Read ODKN provenance fields from `extras` first, falling back to top-level keys."""
    result: dict[str, str] = {}
    extras_map: dict[str, str] = {}
    raw_extras = pkg_dict.get("extras")
    if isinstance(raw_extras, list):
        for item in raw_extras:
            if (
                isinstance(item, dict)
                and item.get("key") in PROVENANCE_FIELD_KEYS
                and not item.get("deleted")
            ):
                extras_map[str(item["key"])] = str(item.get("value") or "")
    elif isinstance(raw_extras, dict):
        for k in PROVENANCE_FIELD_KEYS:
            if k in raw_extras and raw_extras[k] is not None:
                extras_map[k] = str(raw_extras[k])

    for key in PROVENANCE_FIELD_KEYS:
        if key in extras_map and extras_map[key] != "":
            result[key] = extras_map[key]
        else:
            top_val = pkg_dict.get(key)
            result[key] = str(top_val) if top_val is not None and str(top_val) != "" else ""
    return result


def set_odkn_provenance_fields(
    pkg_dict: MutableMapping[str, Any],
    updates: dict[str, str],
) -> None:
    """Persist ODKN provenance keys in `extras` so `ckanext-scheming` never strips undeclared keys."""
    filtered = {k: str(v) for k, v in updates.items() if k in PROVENANCE_FIELD_KEYS}
    if not filtered:
        return
    extras_list = list(pkg_dict.get("extras") or [])
    by_key = {str(e.get("key")): e for e in extras_list if isinstance(e, dict) and "key" in e}
    for k, v in filtered.items():
        if k in by_key:
            by_key[k]["value"] = v
            by_key[k].pop("deleted", None)
        else:
            new_entry = {"key": k, "value": v}
            extras_list.append(new_entry)
            by_key[k] = new_entry
    pkg_dict["extras"] = extras_list


MappingLike = Any


class SchemingODKNAdapter:
    """Extracts explicit FileStore-uploaded ODCS (Level 1) and DataPackage (Level 2) contracts."""

    def odkn_standard_id(self) -> str:
        return "scheming"

    def odkn_is_available(self) -> bool:
        # Always active: reads scheming fields when loaded or extras + FileStore contract uploads
        return True

    def odkn_extract_contract_claims(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[ContractClaim]:
        max_bytes = int(context.get("odkn_max_contract_bytes") or 4_194_304)
        resolver = context.get("odkn_uploader_path_resolver")
        bytes_reader = context.get("odkn_uploader_bytes_reader")
        managed_types = context.get("odkn_managed_url_types")
        allow_remote = bool(context.get("odkn_allow_remote_uploader_fetch", True))
        claims: list[ContractClaim] = []

        for res in pkg_dict.get("resources") or []:
            if not isinstance(res, dict):
                continue
            res_id = str(res.get("id") or "")
            name_lower = str(res.get("name") or res.get("url") or "").lower()
            fmt_lower = str(res.get("format") or "").lower()

            is_odcs = (
                "odcs" in name_lower
                or name_lower.endswith((".odcs.yaml", ".odcs.yml", "odcs.yaml", "odcs.yml"))
                or fmt_lower == "odcs"
            )
            is_datapackage = (
                name_lower.endswith("datapackage.json") or fmt_lower == "datapackage"
            )
            if not (is_odcs or is_datapackage):
                continue

            read_kwargs: dict[str, Any] = {
                "max_bytes": max_bytes,
                "uploader_path_resolver": resolver,
                "uploader_bytes_reader": bytes_reader,
                "allow_remote_uploader_fetch": allow_remote,
            }
            if managed_types:
                read_kwargs["managed_url_types"] = tuple(managed_types)
            raw_bytes = read_uploaded_resource_bytes(res, **read_kwargs)
            if raw_bytes is None:
                continue

            if is_odcs:
                asset_name = f"{res_id or 'dataset'}-odcs.yaml"
                std, fields, _ = parse_and_extract_contract(
                    raw_bytes,
                    f"datasets/{pkg_dict.get('id')}/{asset_name}",
                    standard_hint="odcs/3.0.0",
                    max_bytes=max_bytes,
                )
                claims.append(
                    ContractClaim(
                        source_id="explicit_odcs",
                        precedence=1,
                        standard=std,
                        resource_id=res_id or "_dataset",
                        fields=tuple(fields),
                        local_asset_name=asset_name,
                        local_asset_bytes=raw_bytes,
                        format_label="YAML",
                    )
                )
            elif is_datapackage:
                asset_name = f"{res_id or 'dataset'}-datapackage.json"
                std, fields, _ = parse_and_extract_contract(
                    raw_bytes,
                    f"datasets/{pkg_dict.get('id')}/{asset_name}",
                    standard_hint="tableschema/1.0",
                    max_bytes=max_bytes,
                )
                claims.append(
                    ContractClaim(
                        source_id="datapackage",
                        precedence=2,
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
    ) -> list[Any]:
        return []

    def odkn_snapshot_artifacts(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[Any]:
        return []
