"""`ReadOnlyMirrorGuard`: O(1) tracked-mirror mutation guard invoked from `@tk.chained_action`."""

from __future__ import annotations

from typing import Any

from sqlalchemy import or_

from ckanext.odkn.ingest.model.tables import ODKNIngestItem

PROTECTED_CORE_ACTIONS = (
    "package_update",
    "package_patch",
    "package_delete",
    "package_revise",
    "dataset_purge",
    "package_owner_org_update",
    "package_resource_reorder",
    "resource_create",
    "resource_update",
    "resource_patch",
    "resource_delete",
    "odkn_contract_upsert",
    "bulk_update_private",
    "bulk_update_public",
    "bulk_update_delete",
)


def _resolve_resource_package_id(res_id: str) -> str:
    if not res_id:
        return ""
    try:
        import ckan.model as model

        res_obj = model.Resource.get(res_id)
        if res_obj is not None and getattr(res_obj, "package_id", None):
            return str(res_obj.package_id)
    except Exception:
        pass
    try:
        import ckan.plugins.toolkit as tk

        r = tk.get_action("resource_show")({"ignore_auth": True}, {"id": res_id})
        return str(r.get("package_id") or "").strip()
    except Exception:
        return ""


def extract_target_package_refs(action_name: str, data_dict: dict[str, Any]) -> list[str]:
    """Extract target CKAN package IDs or slugs across heterogeneous chained core actions."""
    if not isinstance(data_dict, dict):
        return []

    if action_name in ("bulk_update_private", "bulk_update_public", "bulk_update_delete"):
        raw = data_dict.get("datasets") or []
        return [str(x).strip() for x in raw if str(x or "").strip()] if isinstance(raw, list) else []

    if action_name == "package_revise":
        refs: list[str] = []
        match_obj = data_dict.get("match")
        if isinstance(match_obj, dict):
            for k in ("id", "name"):
                v = str(match_obj.get(k) or "").strip()
                if v and v not in refs:
                    refs.append(v)
        for k in ("id", "name"):
            v = str(data_dict.get(k) or "").strip()
            if v and v not in refs:
                refs.append(v)
        return refs

    if action_name in ("resource_create", "resource_update", "resource_patch", "resource_delete"):
        pkg_id = str(data_dict.get("package_id") or "").strip()
        if pkg_id:
            return [pkg_id]
        res_id = str(data_dict.get("id") or data_dict.get("resource_id") or "").strip()
        resolved = _resolve_resource_package_id(res_id)
        return [resolved] if resolved else []

    if action_name in ("xloader_submit", "datapusher_submit", "datastore_create", "datastore_upsert"):
        res_id = str(data_dict.get("resource_id") or data_dict.get("id") or "").strip()
        pkg_id = str(data_dict.get("package_id") or "").strip()
        if pkg_id:
            return [pkg_id]
        resolved = _resolve_resource_package_id(res_id)
        return [resolved] if resolved else []

    refs = []
    for k in ("package_id", "id", "name"):
        v = str(data_dict.get(k) or "").strip()
        if v and v not in refs:
            refs.append(v)
    return refs


def is_tracked_package_ref(session: Any, pkg_ref: str) -> bool:
    """Return True iff `pkg_ref` (ID or slug) is a `tracked` item (including `soft_deleted`)."""
    cleaned = pkg_ref.strip()
    if not cleaned:
        return False
    row = (
        session.query(ODKNIngestItem.id)
        .filter(ODKNIngestItem.sync_mode == "tracked")
        .filter(
            or_(
                ODKNIngestItem.ckan_package_id == cleaned,
                ODKNIngestItem.ckan_package_name == cleaned,
            )
        )
        .first()
    )
    return row is not None


def assert_not_tracked_mirror(
    action_name: str,
    context: dict[str, Any],
    data_dict: dict[str, Any],
    *,
    session: Any | None = None,
) -> None:
    """Block direct mutations on `tracked` mirrored datasets (even for `sysadmin`).

    Bypassed strictly by `context.get("_odkn_ingest_internal") is True` (never `_odkn_system_write`).
    """
    if context.get("_odkn_ingest_internal") is True:
        return

    refs = extract_target_package_refs(action_name, data_dict)
    if not refs:
        return

    db_session = session
    if db_session is None:
        import ckan.model as model

        db_session = model.Session

    for ref in refs:
        if is_tracked_package_ref(db_session, ref):
            import ckan.plugins.toolkit as tk

            raise tk.NotAuthorized(
                f"Dataset '{ref}' is a read-only tracked ODKN mirror; "
                "use odkn_ingest_item_override_update or odkn_ingest_item_fork instead."
            )
