"""CKAN 2.11 IAuthFunctions delegating 100% of dataset RBAC to native `tk.check_access`."""

from __future__ import annotations

from typing import Any


def _decorate_anonymous(fn: Any) -> Any:
    try:
        import ckan.plugins.toolkit as tk

        return tk.auth_allow_anonymous_access(fn)
    except Exception:
        return fn


def odkn_contract_upsert(
    context: dict[str, Any], data_dict: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Require `package_update` permission on the target dataset."""
    import ckan.plugins.toolkit as tk

    payload = data_dict or {}
    pkg_id = payload.get("package_id") or payload.get("id")
    if not pkg_id:
        return {"success": False, "msg": "Missing required parameter: package_id"}
    try:
        tk.check_access("package_update", context, {"id": pkg_id})
        return {"success": True}
    except tk.NotAuthorized as exc:
        return {"success": False, "msg": str(exc) or "Not authorized to update dataset contract"}


@_decorate_anonymous
def odkn_contract_show(
    context: dict[str, Any], data_dict: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Delegate read access to CKAN's native `package_show` authorization."""
    import ckan.plugins.toolkit as tk

    payload = data_dict or {}
    pkg_id = payload.get("package_id") or payload.get("id")
    if not pkg_id:
        return {"success": False, "msg": "Missing required parameter: package_id"}
    try:
        tk.check_access("package_show", context, {"id": pkg_id})
        return {"success": True}
    except tk.NotAuthorized as exc:
        return {"success": False, "msg": str(exc) or "Not authorized to view dataset"}


@_decorate_anonymous
def odkn_status_show(
    context: dict[str, Any], data_dict: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Public capability and SDK status check."""
    return {"success": True}


def get_auth_functions() -> dict[str, Any]:
    return {
        "odkn_contract_upsert": odkn_contract_upsert,
        "odkn_contract_show": odkn_contract_show,
        "odkn_status_show": odkn_status_show,
    }
