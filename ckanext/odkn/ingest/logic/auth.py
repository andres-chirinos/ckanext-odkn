"""CKAN 2.11 `IAuthFunctions` implementing the exact §7 RBAC matrix for `odkn_ingest_*`."""

from __future__ import annotations

from typing import Any

from sqlalchemy import or_

from ckanext.odkn.ingest.model.tables import ODKNIngestItem


def _sysadmin_only(context: dict[str, Any], data_dict: dict[str, Any] | None = None) -> dict[str, Any]:
    # CKAN automatically authorizes sysadmins before calling auth functions lacking @auth_sysadmins_check
    return {"success": False, "msg": "Sysadmin privileges required for odkn_ingest administration"}


def _is_org_admin(context: dict[str, Any], org_id_or_name: str) -> bool:
    import ckan.plugins.toolkit as tk

    if not org_id_or_name:
        return False
    try:
        tk.check_access("organization_update", dict(context), {"id": org_id_or_name})
        return True
    except tk.NotAuthorized:
        return False
    except Exception:
        return False


def _resolve_item_for_auth(data_dict: dict[str, Any] | None) -> ODKNIngestItem | None:
    if not isinstance(data_dict, dict):
        return None
    item_id = str(data_dict.get("id") or "").strip()
    pkg_id = str(data_dict.get("package_id") or "").strip()
    if not item_id and not pkg_id:
        return None
    try:
        import ckan.model as model

        q = model.Session.query(ODKNIngestItem)
        if item_id and pkg_id:
            item = q.filter(
                or_(ODKNIngestItem.id == item_id, ODKNIngestItem.ckan_package_id == pkg_id)
            ).first()
        elif item_id:
            item = q.filter(
                or_(
                    ODKNIngestItem.id == item_id,
                    ODKNIngestItem.ckan_package_id == item_id,
                    ODKNIngestItem.ckan_package_name == item_id,
                )
            ).first()
        else:
            item = q.filter(
                or_(
                    ODKNIngestItem.ckan_package_id == pkg_id,
                    ODKNIngestItem.ckan_package_name == pkg_id,
                )
            ).first()
        return item if isinstance(item, ODKNIngestItem) else None
    except Exception:
        return None


def odkn_ingest_item_list(context: dict[str, Any], data_dict: dict[str, Any] | None = None) -> dict[str, Any]:
    """Allow listing; action filters results strictly through `package_show` for non-sysadmins."""
    return {"success": True}


def odkn_ingest_item_show(context: dict[str, Any], data_dict: dict[str, Any] | None = None) -> dict[str, Any]:
    """Delegate authorization to `package_show` on the linked CKAN dataset."""
    import ckan.plugins.toolkit as tk

    item = _resolve_item_for_auth(data_dict)
    if item is None:
        return {"success": True}
    try:
        tk.check_access("package_show", dict(context), {"id": item.ckan_package_id})
        return {"success": True}
    except tk.NotAuthorized:
        return {"success": False, "msg": "Not authorized to view this mirrored dataset"}


def odkn_ingest_item_override_update(
    context: dict[str, Any], data_dict: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Allow `sysadmin` or `admin` in BOTH current and target organizations when changing org."""
    import ckan.plugins.toolkit as tk

    item = _resolve_item_for_auth(data_dict)
    if item is None:
        return {"success": False, "msg": "Ingest item not found"}
    try:
        pkg = tk.get_action("package_show")({"ignore_auth": True}, {"id": item.ckan_package_id})
    except Exception:
        return {"success": False, "msg": "Linked CKAN dataset not found"}

    current_org = str(pkg.get("owner_org") or "")
    if not _is_org_admin(context, current_org):
        return {"success": False, "msg": "Must be admin of current dataset organization"}

    target_org = str((data_dict or {}).get("local_org_override") or "").strip()
    if target_org and target_org != current_org:
        if not _is_org_admin(context, target_org):
            return {"success": False, "msg": "Must also be admin of destination organization"}

    return {"success": True}


def odkn_ingest_item_fork(
    context: dict[str, Any], data_dict: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Allow `sysadmin` or `admin` of the dataset's current `owner_org`."""
    import ckan.plugins.toolkit as tk

    item = _resolve_item_for_auth(data_dict)
    if item is None:
        return {"success": False, "msg": "Ingest item not found"}
    try:
        pkg = tk.get_action("package_show")({"ignore_auth": True}, {"id": item.ckan_package_id})
    except Exception:
        return {"success": False, "msg": "Linked CKAN dataset not found"}

    current_org = str(pkg.get("owner_org") or "")
    if not _is_org_admin(context, current_org):
        return {"success": False, "msg": "Must be sysadmin or admin of dataset owner_org to fork"}
    return {"success": True}


def get_auth_functions() -> dict[str, Any]:
    return {
        "odkn_ingest_source_create": _sysadmin_only,
        "odkn_ingest_source_update": _sysadmin_only,
        "odkn_ingest_source_delete": _sysadmin_only,
        "odkn_ingest_source_list": _sysadmin_only,
        "odkn_ingest_source_show": _sysadmin_only,
        "odkn_ingest_source_refresh_index": _sysadmin_only,
        "odkn_ingest_source_preview": _sysadmin_only,
        "odkn_ingest_source_sync": _sysadmin_only,
        "odkn_ingest_source_approve_prune": _sysadmin_only,
        "odkn_ingest_run_list": _sysadmin_only,
        "odkn_ingest_run_show": _sysadmin_only,
        "odkn_ingest_item_list": odkn_ingest_item_list,
        "odkn_ingest_item_show": odkn_ingest_item_show,
        "odkn_ingest_item_override_update": odkn_ingest_item_override_update,
        "odkn_ingest_item_fork": odkn_ingest_item_fork,
    }
