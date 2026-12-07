"""CKAN 2.11 IActions and `@tk.chained_action` wrappers for bulk & DataStore mutations."""

from __future__ import annotations

import io
from typing import Any

from ckanext.odkn import __version__
from ckanext.odkn.adapters.registry import StandardAdapterRegistry
from ckanext.odkn.adapters.scheming import get_odkn_scalar_fields, set_odkn_scalar_fields
from ckanext.odkn.config import load_odkn_config, load_public_keys
from ckanext.odkn.domain.tlp import TLPPolicyError, resolve_runtime_tlp, validate_tlp_for_write
from ckanext.odkn.jobs.signer_worker import enqueue_materialize, enqueue_purge
from ckanext.odkn.sdk import get_sdk_info, parse_and_extract_contract
from ckanext.odkn.storage.filestore import SliceStore


def _side_effect_free(fn: Any) -> Any:
    try:
        import ckan.plugins.toolkit as tk

        return tk.side_effect_free(fn)
    except Exception:
        return fn


def _chained_action(fn: Any) -> Any:
    try:
        import ckan.plugins.toolkit as tk

        return tk.chained_action(fn)
    except Exception:
        return fn


def odkn_contract_upsert(context: dict[str, Any], data_dict: dict[str, Any]) -> dict[str, Any]:
    """Validate and store an ODKN contract (`odcs_yaml`) and/or `odkn_tlp` on a CKAN dataset."""
    import ckan.plugins.toolkit as tk

    tk.check_access("odkn_contract_upsert", context, data_dict)
    pkg_id = str(data_dict.get("package_id") or data_dict.get("id") or "").strip()
    if not pkg_id:
        raise tk.ValidationError({"package_id": ["Missing value"]})

    pkg_dict = tk.get_action("package_show")(dict(context), {"id": pkg_id})
    is_private = bool(
        data_dict["private"] if "private" in data_dict else pkg_dict.get("private", False)
    )
    current_scalars = get_odkn_scalar_fields(pkg_dict)
    requested_tlp = (
        str(data_dict["odkn_tlp"])
        if "odkn_tlp" in data_dict
        else (current_scalars.get("odkn_tlp") or None)
    )

    try:
        validated_tlp = validate_tlp_for_write(is_private, requested_tlp)
    except TLPPolicyError as exc:
        raise tk.ValidationError({"odkn_tlp": [str(exc)]}) from exc

    cfg = load_odkn_config()
    raw_odcs = data_dict.get("odcs_yaml")
    has_odcs = current_scalars.get("odkn_has_odcs") == "true"

    if raw_odcs is not None:
        odcs_bytes = (
            raw_odcs.encode("utf-8") if isinstance(raw_odcs, str) else bytes(raw_odcs)
        )
        try:
            parse_and_extract_contract(
                odcs_bytes,
                f"datasets/{pkg_id}/odcs.yaml",
                standard_hint="odcs/3.0.0",
                max_bytes=cfg.max_contract_bytes,
            )
        except Exception as exc:
            raise tk.ValidationError({"odcs_yaml": [str(exc)]}) from exc

        # Attach or update `odcs.yaml` as an uploaded CKAN resource
        existing_odcs_id: str | None = None
        for r in pkg_dict.get("resources") or []:
            if isinstance(r, dict) and str(r.get("name") or "").lower() == "odcs.yaml":
                existing_odcs_id = str(r.get("id") or "")
                break

        from werkzeug.datastructures import FileStorage

        upload_fs = FileStorage(
            stream=io.BytesIO(odcs_bytes),
            filename="odcs.yaml",
            content_type="application/yaml",
        )
        res_ctx = dict(context)
        if existing_odcs_id:
            tk.get_action("resource_update")(
                res_ctx,
                {
                    "id": existing_odcs_id,
                    "package_id": pkg_id,
                    "name": "odcs.yaml",
                    "format": "ODCS",
                    "upload": upload_fs,
                },
            )
        else:
            tk.get_action("resource_create")(
                res_ctx,
                {
                    "package_id": pkg_id,
                    "name": "odcs.yaml",
                    "format": "ODCS",
                    "upload": upload_fs,
                },
            )
        has_odcs = True
        pkg_dict = tk.get_action("package_show")(dict(context), {"id": pkg_id})

    if "private" in data_dict:
        pkg_dict["private"] = is_private
    set_odkn_scalar_fields(
        pkg_dict,
        {
            "odkn_tlp": validated_tlp.value,
            "odkn_profile": "odkn-v0.3",
            "odkn_slice_sha256": current_scalars.get("odkn_slice_sha256") or "",
            "odkn_has_odcs": "true" if has_odcs else "false",
        },
    )
    upd_ctx = dict(context)
    upd_ctx["_odkn_system_write"] = True
    updated_pkg = tk.get_action("package_update")(upd_ctx, pkg_dict)

    if validated_tlp.value != "TLP:CLEAR":
        enqueue_purge(str(updated_pkg["id"]), reason="contract_upsert_non_clear")
    enqueue_materialize(str(updated_pkg["id"]))

    return {
        "package_id": str(updated_pkg["id"]),
        "effective_tlp": validated_tlp.value,
        "odkn_has_odcs": has_odcs,
        "queued": True,
    }


@_side_effect_free
def odkn_contract_show(context: dict[str, Any], data_dict: dict[str, Any]) -> dict[str, Any]:
    """Return latest ODKN slice metadata and contract diagnostics for an authorized dataset."""
    import ckan.plugins.toolkit as tk

    tk.check_access("odkn_contract_show", context, data_dict)
    pkg_id = str(data_dict.get("package_id") or data_dict.get("id") or "").strip()
    if not pkg_id:
        raise tk.ValidationError({"package_id": ["Missing value"]})

    pkg_dict = tk.get_action("package_show")(dict(context), {"id": pkg_id})
    scalars = get_odkn_scalar_fields(pkg_dict)
    decision = resolve_runtime_tlp(bool(pkg_dict.get("private", False)), scalars.get("odkn_tlp"))
    if decision.quarantined:
        raise tk.ObjectNotFound(pkg_id)

    cfg = load_odkn_config()
    store = SliceStore(cfg.storage_dir)
    latest = store.read_latest(str(pkg_dict["id"]))
    return {
        "package_id": str(pkg_dict["id"]),
        "package_name": str(pkg_dict.get("name") or ""),
        "effective_tlp": decision.effective_tlp.value,
        "access_tier_hint": decision.access_tier_hint,
        "odkn_has_odcs": scalars.get("odkn_has_odcs") == "true"
        or (latest.has_odcs if latest else False),
        "latest_slice": latest.to_dict() if latest is not None else None,
    }


@_side_effect_free
def odkn_status_show(
    context: dict[str, Any], data_dict: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Return server `odkn` SDK version, profile version, active providers, and key IDs."""
    import ckan.plugins.toolkit as tk

    tk.check_access("odkn_status_show", context, data_dict or {})
    cfg = load_odkn_config()
    reg = StandardAdapterRegistry()
    pub_keys = load_public_keys(cfg)
    sdk_info = get_sdk_info()
    return {
        "odkn_sdk_version": sdk_info["odkn_sdk_version"],
        "schema_version": sdk_info["schema_version"],
        "extension_version": __version__,
        "standards": reg.active_standard_ids(),
        "active_kids": [k.kid for k in pub_keys],
    }


def _extract_bulk_dataset_ids(data_dict: dict[str, Any]) -> list[str]:
    raw = data_dict.get("datasets") or []
    if isinstance(raw, list):
        return [str(x) for x in raw if x]
    return []


@_chained_action
def bulk_update_private(
    next_action: Any, context: dict[str, Any], data_dict: dict[str, Any]
) -> Any:
    """Intercept CKAN 2.11 `bulk_update_private` (which bypasses `after_dataset_update`)."""
    ds_ids = _extract_bulk_dataset_ids(data_dict)
    res = next_action(context, data_dict)
    try:
        import ckan.model as model

        model.Session.expire_all()
    except Exception:
        pass
    for ds_id in ds_ids:
        enqueue_purge(ds_id, reason="bulk_update_private")
        enqueue_materialize(ds_id)
    return res


@_chained_action
def bulk_update_public(
    next_action: Any, context: dict[str, Any], data_dict: dict[str, Any]
) -> Any:
    """Intercept CKAN 2.11 `bulk_update_public` to trigger static `TLP:CLEAR` materialization."""
    ds_ids = _extract_bulk_dataset_ids(data_dict)
    res = next_action(context, data_dict)
    try:
        import ckan.model as model

        model.Session.expire_all()
        for ds_id in ds_ids:
            pkg = model.Package.get(ds_id)
            if pkg is not None and pkg.extras.get("odkn_tlp") in ("TLP:AMBER", "TLP:AMBER+STRICT"):
                pkg.extras["odkn_tlp"] = "TLP:CLEAR"
        model.Session.commit()
    except Exception:
        pass
    for ds_id in ds_ids:
        enqueue_materialize(ds_id)
    return res


@_chained_action
def bulk_update_delete(
    next_action: Any, context: dict[str, Any], data_dict: dict[str, Any]
) -> Any:
    """Intercept CKAN 2.11 `bulk_update_delete` (which bypasses `after_dataset_delete`)."""
    ds_ids = _extract_bulk_dataset_ids(data_dict)
    res = next_action(context, data_dict)
    for ds_id in ds_ids:
        enqueue_purge(ds_id, reason="bulk_update_delete")
    return res


def _resolve_package_id_from_resource(res_id: str) -> str | None:
    if not res_id:
        return None
    try:
        import ckan.plugins.toolkit as tk

        r = tk.get_action("resource_show")({"ignore_auth": True}, {"id": res_id})
        return str(r.get("package_id") or "") or None
    except Exception:
        return None


@_chained_action
def datastore_create(
    next_action: Any, context: dict[str, Any], data_dict: dict[str, Any]
) -> Any:
    """Intercept `datastore_create` (invoked by async `xloader` without firing `after_resource_update`)."""
    res = next_action(context, data_dict)
    res_id = str(
        (res.get("resource_id") if isinstance(res, dict) else None)
        or data_dict.get("resource_id")
        or (data_dict.get("resource", {}) or {}).get("id")
        or ""
    )
    pkg_id = _resolve_package_id_from_resource(res_id)
    if pkg_id:
        enqueue_materialize(pkg_id)
    return res


@_chained_action
def datastore_delete(
    next_action: Any, context: dict[str, Any], data_dict: dict[str, Any]
) -> Any:
    """Intercept `datastore_delete` to re-synthesize dataset contracts when DataStore table drops."""
    res_id = str(data_dict.get("resource_id") or data_dict.get("id") or "")
    pkg_id = _resolve_package_id_from_resource(res_id)
    res = next_action(context, data_dict)
    if pkg_id:
        enqueue_materialize(pkg_id)
    return res


def get_actions() -> dict[str, Any]:
    actions: dict[str, Any] = {
        "odkn_contract_upsert": odkn_contract_upsert,
        "odkn_contract_show": odkn_contract_show,
        "odkn_status_show": odkn_status_show,
        "bulk_update_private": bulk_update_private,
        "bulk_update_public": bulk_update_public,
        "bulk_update_delete": bulk_update_delete,
    }
    try:
        import ckan.plugins as p

        if p.plugin_loaded("datastore"):
            actions["datastore_create"] = datastore_create
            actions["datastore_delete"] = datastore_delete
    except Exception:
        pass
    return actions
