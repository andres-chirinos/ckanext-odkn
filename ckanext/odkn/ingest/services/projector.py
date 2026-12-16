"""Idempotent CKAN package projection for verified upstream ODKN Dataset packs."""

from __future__ import annotations

import datetime as dt
import io
import re
import uuid
from typing import Any

from ckanext.odkn.adapters.scheming import (
    set_odkn_provenance_fields,
    set_odkn_scalar_fields,
)
from ckanext.odkn.domain.provenance import ORIGIN_MODE_MIRRORED
from ckanext.odkn.domain.tlp import resolve_effective_mirrored_tlp
from ckanext.odkn.ingest.adapters.http_client import SafeHTTPClient
from ckanext.odkn.ingest.domain.models import UpstreamDistribution, VerifiedConceptPack
from ckanext.odkn.ingest.model.tables import ODKNIngestItem, ODKNIngestSource
from ckanext.odkn.ingest.services.data_mirror import (
    STORAGE_MODE_LOCAL_COPY,
    MirroredDistribution,
    build_pointer_resource_dict,
    fetch_distribution_for_mirror,
    infer_distribution_name_and_format,
)
from ckanext.odkn.storage.filestore import is_managed_upload_resource

ODKN_INGEST_UUID_NAMESPACE = uuid.uuid5(
    uuid.NAMESPACE_URL,
    "https://odkn.org/ckanext-odkn/ingest/v1",
)
_SLUG_SAFE_RE = re.compile(r"[^a-z0-9_-]+")
_TAG_SAFE_RE = re.compile(r"[^a-zA-Z0-9 _.-]+")


def deterministic_package_id(source_id: str, upstream_concept_uri: str) -> str:
    """Return frozen deterministic UUIDv5 for `(source_id, upstream_concept_uri)`."""
    return str(uuid.uuid5(ODKN_INGEST_UUID_NAMESPACE, f"{source_id}:{upstream_concept_uri}"))


def deterministic_package_slug(
    source_slug: str,
    node_key: str,
    package_id: str,
    *,
    force_suffix: bool = False,
) -> str:
    """Generate a valid CKAN slug (`[a-z0-9_-]`, <= 100 chars) with deterministic collision suffix."""
    raw = f"{source_slug}-{node_key}".lower()
    cleaned = _SLUG_SAFE_RE.sub("-", raw).strip("-_")
    if len(cleaned) < 2:
        cleaned = f"odkn-{cleaned or 'ds'}"
    suffix = f"-{package_id.replace('-', '')[:8]}"
    if force_suffix or len(cleaned) > 100:
        prefix = cleaned[: 100 - len(suffix)].rstrip("-_")
        if len(prefix) < 2:
            prefix = "odkn"
        return f"{prefix}{suffix}"
    return cleaned


def _sanitize_ckan_tags(raw_tags: tuple[str, ...]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for tag in raw_tags:
        cleaned = _TAG_SAFE_RE.sub("-", tag.strip()).strip("- .")[:100]
        low = cleaned.lower()
        if len(cleaned) >= 2 and low not in seen and not low.startswith("tlp:"):
            seen.add(low)
            out.append({"name": cleaned})
    return out


def _build_ckan_resources(distributions: tuple[UpstreamDistribution, ...]) -> list[dict[str, Any]]:
    """Build CKAN external resources (`url_type=''`), omitting relative-`path:` entries without URLs."""
    resources: list[dict[str, Any]] = []
    for idx, dist in enumerate(distributions, 1):
        if not dist.is_external_url or not dist.ref:
            continue
        display_name, _, fmt, mimetype = infer_distribution_name_and_format(dist, idx)
        res_dict: dict[str, Any] = {
            "url": dist.ref,
            "url_type": "",
            "name": display_name,
            "format": fmt,
            "mimetype": mimetype,
            "odkn_storage_mode": "external_pointer",
            "odkn_upstream_url": dist.ref,
        }
        if dist.byte_size is not None:
            res_dict["size"] = dist.byte_size
        if dist.sha256:
            res_dict["hash"] = dist.sha256
            res_dict["sha256"] = dist.sha256
        resources.append(res_dict)
    return resources


def _internal_ctx() -> dict[str, Any]:
    return {
        "ignore_auth": True,
        "_odkn_ingest_internal": True,
    }


def _find_existing_ckan_package(pkg_id: str) -> dict[str, Any] | None:
    import ckan.plugins.toolkit as tk

    try:
        pkg = tk.get_action("package_show")(_internal_ctx(), {"id": pkg_id})
        return dict(pkg) if isinstance(pkg, dict) else None
    except tk.ObjectNotFound:
        return None


def _needs_data_mirror_upgrade(
    existing_pkg: dict[str, Any] | None,
    *,
    mirror_data_mode: str,
    http_client: SafeHTTPClient | None,
) -> bool:
    """Return True when an already-synced package still has unmirrored legacy pointer resources."""
    if mirror_data_mode == "pointer_only" or http_client is None or existing_pkg is None:
        return False
    for res in existing_pkg.get("resources") or []:
        if not isinstance(res, dict):
            continue
        if not res.get("odkn_storage_mode") and not is_managed_upload_resource(res):
            return True
    return False


def _prepare_mirrored_resources(
    pack: VerifiedConceptPack,
    existing_pkg: dict[str, Any] | None,
    *,
    http_client: SafeHTTPClient | None,
    mirror_data_mode: str,
    max_resource_bytes: int,
    digest_unchanged: bool,
) -> tuple[list[dict[str, Any]], list[tuple[str | None, MirroredDistribution]]]:
    """Partition resources into inline package payload dicts and pending CKAN FileStore/S3 uploads."""
    if mirror_data_mode == "pointer_only" or http_client is None:
        return _build_ckan_resources(pack.distributions), []

    existing_by_upstream: dict[str, dict[str, Any]] = {}
    if existing_pkg is not None:
        for res in existing_pkg.get("resources") or []:
            if not isinstance(res, dict):
                continue
            key = str(res.get("odkn_upstream_url") or res.get("url") or "").strip()
            if key and key not in existing_by_upstream:
                existing_by_upstream[key] = dict(res)

    inline_resources: list[dict[str, Any]] = []
    pending_uploads: list[tuple[str | None, MirroredDistribution]] = []

    for idx, dist in enumerate(pack.distributions, 1):
        if not dist.is_external_url or not dist.ref:
            continue

        existing_res = existing_by_upstream.get(dist.ref)
        if existing_res is not None and is_managed_upload_resource(existing_res):
            existing_sha = str(existing_res.get("sha256") or existing_res.get("hash") or "").strip().lower()
            if digest_unchanged or (dist.sha256 and existing_sha == dist.sha256):
                inline_resources.append(existing_res)
                continue

        mirrored = fetch_distribution_for_mirror(
            dist,
            idx,
            http_client=http_client,
            mirror_data_mode=mirror_data_mode,
            max_resource_bytes=max_resource_bytes,
        )
        if mirrored.storage_mode == STORAGE_MODE_LOCAL_COPY and mirrored.raw_bytes is not None:
            existing_id = str(existing_res["id"]) if existing_res and existing_res.get("id") else None
            if existing_res is not None:
                inline_resources.append(existing_res)
            pending_uploads.append((existing_id, mirrored))
        else:
            ptr = build_pointer_resource_dict(mirrored)
            if (
                existing_res is not None
                and existing_res.get("id")
                and not is_managed_upload_resource(existing_res)
            ):
                ptr["id"] = str(existing_res["id"])
            inline_resources.append(ptr)

    return inline_resources, pending_uploads


def _upload_mirrored_resources(
    pkg_id: str,
    pending_uploads: list[tuple[str | None, MirroredDistribution]],
) -> None:
    """Persist downloaded distribution bytes directly into CKAN FileStore (`url_type='upload'`)."""
    if not pending_uploads:
        return

    import ckan.plugins.toolkit as tk
    from werkzeug.datastructures import FileStorage

    for existing_id, mirrored in pending_uploads:
        if mirrored.raw_bytes is None:
            continue
        upload_obj = FileStorage(
            stream=io.BytesIO(mirrored.raw_bytes),
            filename=mirrored.filename,
            content_type=mirrored.mimetype,
        )
        payload: dict[str, Any] = {
            "package_id": pkg_id,
            "name": mirrored.display_name,
            "format": mirrored.format_label,
            "mimetype": mirrored.mimetype,
            "odkn_storage_mode": STORAGE_MODE_LOCAL_COPY,
            "odkn_upstream_url": mirrored.distribution.ref or "",
            "odkn_mirror_note": mirrored.mirror_note,
            "upload": upload_obj,
        }
        if mirrored.byte_size is not None:
            payload["size"] = mirrored.byte_size
        if mirrored.sha256:
            payload["hash"] = mirrored.sha256
            payload["sha256"] = mirrored.sha256

        if existing_id:
            payload["id"] = existing_id
            tk.get_action("resource_update")(_internal_ctx(), payload)
        else:
            tk.get_action("resource_create")(_internal_ctx(), payload)


def project_verified_pack(
    session: Any,
    source: ODKNIngestSource,
    pack: VerifiedConceptPack,
    *,
    existing_item: ODKNIngestItem | None = None,
    now: dt.datetime | None = None,
    http_client: SafeHTTPClient | None = None,
    mirror_data_mode: str = "pointer_only",
    max_resource_bytes: int = 26_214_400,
) -> tuple[ODKNIngestItem, str]:
    """Upsert a verified concept pack into CKAN + `odkn_ingest_item`, preserving local overrides.

    Returns `(item, outcome)` where `outcome` is `'created' | 'updated' | 'unchanged' | 'resurrected'`.
    """
    import ckan.plugins.toolkit as tk

    ts = now or dt.datetime.now(dt.UTC)
    pkg_id = (
        existing_item.ckan_package_id
        if existing_item is not None
        else deterministic_package_id(str(source.id), pack.node.canonical_uri)
    )

    was_soft_deleted = existing_item is not None and existing_item.sync_status == "soft_deleted"
    digest_unchanged = (
        existing_item is not None
        and existing_item.sync_status == "active"
        and existing_item.upstream_digest == pack.upstream_digest
        and existing_item.upstream_trust_status == pack.upstream_trust_status
        and existing_item.upstream_tlp == pack.upstream_tlp
    )
    existing_pkg: dict[str, Any] | None = None
    if digest_unchanged:
        if mirror_data_mode == "pointer_only" or http_client is None:
            assert existing_item is not None
            existing_item.last_synced_at = ts
            existing_item.last_error = None
            session.add(existing_item)
            session.flush()
            return existing_item, "unchanged"
        existing_pkg = _find_existing_ckan_package(pkg_id)
        if not _needs_data_mirror_upgrade(
            existing_pkg,
            mirror_data_mode=mirror_data_mode,
            http_client=http_client,
        ):
            assert existing_item is not None
            existing_item.last_synced_at = ts
            existing_item.last_error = None
            session.add(existing_item)
            session.flush()
            return existing_item, "unchanged"
    else:
        existing_pkg = _find_existing_ckan_package(pkg_id)

    effective_org = (
        (existing_item.local_org_override if existing_item is not None else None)
        or source.target_org_id
    )
    effective_override = (
        existing_item.local_tlp_override if existing_item is not None else None
    ) or source.default_tlp_override
    effective_tlp, is_private = resolve_effective_mirrored_tlp(
        pack.upstream_tlp,
        effective_override,
    )

    if existing_item is not None:
        pkg_name = existing_item.ckan_package_name
    elif existing_pkg is not None:
        pkg_name = str(existing_pkg["name"])
    else:
        candidate_slug = deterministic_package_slug(str(source.slug), pack.node.node_key, pkg_id)
        slug_taken = (
            session.query(ODKNIngestItem.id)
            .filter(ODKNIngestItem.ckan_package_name == candidate_slug)
            .first()
            is not None
        )
        if not slug_taken:
            try:
                tk.get_action("package_show")(_internal_ctx(), {"id": candidate_slug})
                slug_taken = True
            except tk.ObjectNotFound:
                slug_taken = False
        if slug_taken:
            pkg_name = deterministic_package_slug(
                str(source.slug), pack.node.node_key, pkg_id, force_suffix=True
            )
        else:
            pkg_name = candidate_slug

    inline_resources, pending_uploads = _prepare_mirrored_resources(
        pack,
        existing_pkg,
        http_client=http_client,
        mirror_data_mode=mirror_data_mode,
        max_resource_bytes=max_resource_bytes,
        digest_unchanged=digest_unchanged,
    )

    pkg_payload: dict[str, Any] = {
        "id": pkg_id,
        "name": pkg_name,
        "title": pack.title,
        "notes": pack.description,
        "owner_org": effective_org,
        "private": is_private,
        "state": "active",
        "license_id": pack.license_id or "CC-BY-4.0",
        "tags": _sanitize_ckan_tags(pack.tags),
        "resources": inline_resources,
        "extras": list(existing_pkg.get("extras") or []) if existing_pkg is not None else [],
    }
    set_odkn_scalar_fields(
        pkg_payload,
        {
            "odkn_tlp": effective_tlp.value,
            "odkn_profile": "odkn-v0.3",
            "odkn_slice_sha256": "",
            "odkn_has_odcs": "false",
        },
    )
    set_odkn_provenance_fields(
        pkg_payload,
        {
            "odkn_origin_mode": ORIGIN_MODE_MIRRORED,
            "odkn_upstream_uri": pack.node.canonical_uri,
        },
    )

    if existing_pkg is None:
        created_pkg = tk.get_action("package_create")(_internal_ctx(), pkg_payload)
        pkg_id = str(created_pkg["id"])
        pkg_name = str(created_pkg["name"])
        outcome = "created"
    else:
        updated_pkg = tk.get_action("package_update")(_internal_ctx(), pkg_payload)
        pkg_id = str(updated_pkg["id"])
        pkg_name = str(updated_pkg["name"])
        outcome = "resurrected" if was_soft_deleted else "updated"

    _upload_mirrored_resources(pkg_id, pending_uploads)

    zip_index_dict = pack.zip_index.to_dict()
    refs_list = [r.to_dict() for r in pack.referenced_concepts]

    if existing_item is None:
        item = ODKNIngestItem(
            source_id=source.id,
            upstream_concept_uri=pack.node.canonical_uri,
            upstream_node_key=pack.node.node_key,
            bundle_slug=pack.node.bundle_slug,
            ckan_package_id=pkg_id,
            ckan_package_name=pkg_name,
            sync_mode="tracked",
            upstream_digest=pack.upstream_digest,
            upstream_latest_digest=pack.upstream_digest,
            upstream_tlp=pack.upstream_tlp,
            upstream_trust_status=pack.upstream_trust_status,
            raw_pack_json=pack.raw_pack,
            zip_index_json=zip_index_dict,
            referenced_concepts_json=refs_list,
            sync_status="active",
            last_synced_at=ts,
            last_error=None,
        )
        session.add(item)
    else:
        item = existing_item
        item.upstream_node_key = pack.node.node_key
        item.bundle_slug = pack.node.bundle_slug
        item.ckan_package_name = pkg_name
        item.upstream_digest = pack.upstream_digest
        item.upstream_latest_digest = pack.upstream_digest
        item.upstream_tlp = pack.upstream_tlp
        item.upstream_trust_status = pack.upstream_trust_status
        item.raw_pack_json = pack.raw_pack
        item.zip_index_json = zip_index_dict
        item.referenced_concepts_json = refs_list
        item.sync_status = "active"
        item.last_synced_at = ts
        item.last_error = None
        session.add(item)

    session.flush()
    return item, outcome


def soft_delete_tracked_item(
    session: Any,
    item: ODKNIngestItem,
    *,
    now: dt.datetime | None = None,
) -> None:
    """Soft-delete a tracked CKAN package (`state='deleted'`) preserving `odkn_ingest_item` overrides."""
    import ckan.plugins.toolkit as tk

    ts = now or dt.datetime.now(dt.UTC)
    try:
        tk.get_action("package_delete")(_internal_ctx(), {"id": item.ckan_package_id})
    except tk.ObjectNotFound:
        pass
    item.sync_status = "soft_deleted"
    item.last_synced_at = ts
    session.add(item)
    session.flush()
