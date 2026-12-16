"""Atomic `tracked -> forked` transition freezing `odkn_fork_lineage` directly onto CKAN packages."""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from typing import Any

from ckanext.odkn.adapters.scheming import set_odkn_provenance_fields
from ckanext.odkn.domain.provenance import ORIGIN_MODE_FORKED, ForkLineage
from ckanext.odkn.ingest.model.tables import ODKNIngestItem
from ckanext.odkn.jobs.signer_worker import enqueue_materialize

ALLOWED_PROCESS_KEYS = ("standard", "engine", "job", "repository")


def _clean_process_metadata(raw: Mapping[str, Any] | None) -> dict[str, str]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, str] = {}
    for key in ALLOWED_PROCESS_KEYS:
        val = str(raw.get(key) or "").strip()
        if val:
            out[key] = val
    return out


def fork_tracked_item(
    session: Any,
    item: ODKNIngestItem,
    *,
    actor_username: str,
    process_metadata: Mapping[str, Any] | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Detach a `tracked` item into a local editable `forked` package with frozen ODKN v0.3 lineage."""
    import ckan.plugins.toolkit as tk

    if item.sync_mode == "forked":
        raise tk.ValidationError({"item": ["Item is already forked"]})
    if item.sync_status == "soft_deleted":
        raise tk.ValidationError({"item": ["Cannot fork a soft-deleted tracked item"]})

    ts = now or dt.datetime.now(dt.UTC)
    proc = _clean_process_metadata(process_metadata)
    lineage = ForkLineage(
        ref=str(item.upstream_concept_uri),
        sha256=str(item.upstream_digest),
        upstream_tlp=str(item.upstream_tlp),
        relation="prov:wasDerivedFrom",
        standard=proc.get("standard"),
        engine=proc.get("engine"),
        job=proc.get("job"),
        repository=proc.get("repository"),
    )

    internal_ctx = {
        "ignore_auth": True,
        "_odkn_ingest_internal": True,
        "_odkn_system_write": True,
    }
    pkg_dict = dict(tk.get_action("package_show")(internal_ctx, {"id": item.ckan_package_id}))
    set_odkn_provenance_fields(
        pkg_dict,
        {
            "odkn_origin_mode": ORIGIN_MODE_FORKED,
            "odkn_upstream_uri": str(item.upstream_concept_uri),
            "odkn_fork_lineage": lineage.to_json(),
        },
    )
    tk.get_action("package_update")(internal_ctx, pkg_dict)

    item.sync_mode = "forked"
    item.forked_at = ts
    item.forked_by = actor_username or "sysadmin"
    item.fork_process_json = proc or None
    item.sync_status = "active"
    session.add(item)
    session.commit()

    enqueue_materialize(str(item.ckan_package_id))
    return {
        "item_id": str(item.id),
        "package_id": str(item.ckan_package_id),
        "package_name": str(item.ckan_package_name),
        "sync_mode": "forked",
        "fork_lineage": lineage.to_dict(),
        "forked_at": ts.isoformat(),
        "forked_by": str(item.forked_by),
    }
