"""Jinja2 template helpers for rendering `odkn_ingest` provenance panels, cards, and resource badges."""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import or_

from ckanext.odkn.domain.provenance import ORIGIN_MODE_FORKED, ORIGIN_MODE_MIRRORED
from ckanext.odkn.ingest.model.tables import ODKNIngestItem, ODKNIngestSource


def _extract_pkg_extra(pkg: Any, key: str) -> str:
    if not isinstance(pkg, dict):
        return ""
    direct = pkg.get(key)
    if direct not in (None, ""):
        return str(direct).strip()
    extras = pkg.get("extras")
    if isinstance(extras, list):
        for entry in extras:
            if isinstance(entry, dict) and entry.get("key") == key:
                return str(entry.get("value") or "").strip()
    elif isinstance(extras, dict):
        val = extras.get(key)
        if val not in (None, ""):
            return str(val).strip()
    return ""


def odkn_ingest_get_origin_badge(pkg: Any) -> dict[str, str] | None:
    """Fast zero-SQL helper returning a human-friendly badge descriptor for listing cards."""
    mode = _extract_pkg_extra(pkg, "odkn_origin_mode").lower()
    if mode == ORIGIN_MODE_MIRRORED:
        return {
            "mode": "tracked",
            "label": "Copia sincronizada",
            "css_class": "odkn-pill odkn-pill--synced",
            "icon": "fa-refresh",
        }
    if mode == ORIGIN_MODE_FORKED:
        return {
            "mode": "forked",
            "label": "Versión propia (Fork)",
            "css_class": "odkn-pill odkn-pill--forked",
            "icon": "fa-code-fork",
        }
    return None


def odkn_ingest_is_local_copy(res: Any) -> bool:
    """Return True if a CKAN resource is stored in a portal-managed backend (FileStore, S3, CloudStorage)."""
    if not isinstance(res, dict):
        return False
    from ckanext.odkn.storage.filestore import is_managed_upload_resource

    return is_managed_upload_resource(res)


def odkn_ingest_storage_summary(pkg: Any) -> dict[str, int]:
    """Summarize how many dataset resources are stored locally vs external links."""
    local_copies = 0
    external_links = 0
    if isinstance(pkg, dict):
        for res in pkg.get("resources") or []:
            if not isinstance(res, dict):
                continue
            if odkn_ingest_is_local_copy(res):
                local_copies += 1
            else:
                external_links += 1
    return {
        "local_copies": local_copies,
        "external_links": external_links,
        "total": local_copies + external_links,
    }


def odkn_ingest_can_fork() -> bool:
    """Return True when the current logged-in user can trigger a fork from the dataset UI."""
    try:
        import ckan.authz as authz
        import ckan.plugins.toolkit as tk

        username = str(getattr(tk.g, "user", "") or "").strip()
        return bool(username and authz.is_sysadmin(username))
    except Exception:
        return False


def odkn_ingest_format_datetime(raw_iso: str | None) -> str:
    """Format an ISO-8601 timestamp into a concise human-readable UTC string."""
    text = str(raw_iso or "").strip()
    if not text:
        return "Sin sincronizar"
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.UTC)
        parsed = parsed.astimezone(dt.UTC)
        return parsed.strftime("%d/%m/%Y %H:%M UTC")
    except ValueError:
        return text


def odkn_ingest_get_item_for_package(pkg_or_id: dict[str, Any] | str | None) -> dict[str, Any] | None:
    """Return PostgreSQL-backed ingest provenance details for a CKAN package (or None if local)."""
    if not pkg_or_id:
        return None
    if isinstance(pkg_or_id, dict):
        pkg_id = str(pkg_or_id.get("id") or pkg_or_id.get("name") or "").strip()
    else:
        pkg_id = str(pkg_or_id).strip()
    if not pkg_id:
        return None

    try:
        import ckan.model as model

        item = (
            model.Session.query(ODKNIngestItem)
            .filter(
                or_(
                    ODKNIngestItem.ckan_package_id == pkg_id,
                    ODKNIngestItem.ckan_package_name == pkg_id,
                )
            )
            .first()
        )
        if not isinstance(item, ODKNIngestItem):
            return None

        source_slug = ""
        source_title = ""
        source_base_url = ""
        if item.source_id:
            src = (
                model.Session.query(ODKNIngestSource)
                .filter(ODKNIngestSource.id == item.source_id)
                .first()
            )
            if isinstance(src, ODKNIngestSource):
                source_slug = str(src.slug)
                source_title = str(src.title)
                source_base_url = str(src.base_url)

        diverged = bool(
            item.sync_mode == "forked"
            and item.upstream_latest_digest
            and item.upstream_latest_digest != item.upstream_digest
        )
        return {
            "id": str(item.id),
            "source_id": str(item.source_id) if item.source_id else None,
            "source_slug": source_slug,
            "source_title": source_title,
            "source_base_url": source_base_url,
            "upstream_concept_uri": str(item.upstream_concept_uri),
            "upstream_node_key": str(item.upstream_node_key),
            "bundle_slug": str(item.bundle_slug),
            "sync_mode": str(item.sync_mode),
            "sync_status": str(item.sync_status),
            "upstream_digest": str(item.upstream_digest),
            "upstream_latest_digest": item.upstream_latest_digest,
            "upstream_diverged": diverged,
            "upstream_tlp": str(item.upstream_tlp),
            "upstream_trust_status": str(item.upstream_trust_status),
            "local_org_override": item.local_org_override,
            "local_tlp_override": item.local_tlp_override,
            "zip_index": dict(item.zip_index_json or {}),
            "referenced_concepts": list(item.referenced_concepts_json or []),
            "forked_at": item.forked_at.isoformat() if item.forked_at else None,
            "forked_by": item.forked_by,
            "last_synced_at": item.last_synced_at.isoformat() if item.last_synced_at else None,
            "last_error": item.last_error,
        }
    except Exception:
        return None


def get_helpers() -> dict[str, Any]:
    return {
        "odkn_ingest_get_item_for_package": odkn_ingest_get_item_for_package,
        "odkn_ingest_get_origin_badge": odkn_ingest_get_origin_badge,
        "odkn_ingest_is_local_copy": odkn_ingest_is_local_copy,
        "odkn_ingest_storage_summary": odkn_ingest_storage_summary,
        "odkn_ingest_can_fork": odkn_ingest_can_fork,
        "odkn_ingest_format_datetime": odkn_ingest_format_datetime,
    }
