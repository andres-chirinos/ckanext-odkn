"""Lease-fenced synchronization engine for `refresh_index`, `sync`, and `approve_prune`."""

from __future__ import annotations

import datetime as dt
import logging
import time
from typing import Any

from sqlalchemy.exc import IntegrityError

from ckanext.odkn.config import load_odkn_config
from ckanext.odkn.ingest.adapters.catalog_export import (
    CatalogExportAdapter,
    CatalogExportError,
    parse_nodes_from_snapshot,
)
from ckanext.odkn.ingest.adapters.http_client import SafeHTTPClient, SSRFError
from ckanext.odkn.ingest.config import ODKNIngestConfig, load_ingest_config
from ckanext.odkn.ingest.domain.rules import (
    compute_config_sha256,
    plan_selection,
    validate_selection_rules,
)
from ckanext.odkn.ingest.model.tables import (
    ODKNIngestItem,
    ODKNIngestRun,
    ODKNIngestSource,
)
from ckanext.odkn.ingest.services.projector import (
    project_verified_pack,
    soft_delete_tracked_item,
)
from ckanext.odkn.logging_utils import get_logger, log_event

log = get_logger("ingest.sync_engine")

MAX_ERRORS_RECORDED = 100
MAX_ERROR_MSG_BYTES = 512


class LeaseConflictError(RuntimeError):
    """Raised when a source already holds an active (`queued` or `running`) lease."""


def _truncate_err(msg: str) -> str:
    raw = str(msg or "").encode("utf-8")
    if len(raw) <= MAX_ERROR_MSG_BYTES:
        return str(msg or "")
    return raw[: MAX_ERROR_MSG_BYTES - 3].decode("utf-8", errors="ignore") + "..."


def _utcnow(now: dt.datetime | None = None) -> dt.datetime:
    return (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)


def expire_stale_leases(session: Any, *, now: dt.datetime | None = None) -> int:
    """Transition expired `queued` / `running` leases to `expired` transactionally."""
    ts = _utcnow(now)
    stale_rows = (
        session.query(ODKNIngestRun)
        .filter(ODKNIngestRun.status.in_(("queued", "running")))
        .filter(ODKNIngestRun.lease_expires_at < ts)
        .all()
    )
    count = 0
    for row in stale_rows:
        row.status = "expired"
        row.finished_at = ts
        errs = list(row.errors_json or [])
        if len(errs) < MAX_ERRORS_RECORDED:
            errs.append({"code": "LEASE_EXPIRED", "message": "Run lease expired before completion"})
        row.errors_json = errs
        session.add(row)
        count += 1
    if count:
        session.flush()
    return count


def acquire_run_lease(
    session: Any,
    source: ODKNIngestSource,
    *,
    run_kind: str,
    trigger: str,
    dry_run: bool = False,
    cfg: ODKNIngestConfig | None = None,
    now: dt.datetime | None = None,
) -> ODKNIngestRun:
    """Expire stale leases and insert a `queued` run under the partial unique index per source."""
    resolved_cfg = cfg or load_ingest_config()
    ts = _utcnow(now)
    expire_stale_leases(session, now=ts)

    # Portable pre-check (also enforced by PostgreSQL partial unique index uq_odkn_ingest_run_active_lease)
    existing_active = (
        session.query(ODKNIngestRun)
        .filter(ODKNIngestRun.source_id == source.id)
        .filter(ODKNIngestRun.status.in_(("queued", "running")))
        .first()
    )
    if existing_active is not None:
        raise LeaseConflictError(
            f"409 Conflict: source {source.slug!r} already has active run {existing_active.id} ({existing_active.status})"
        )

    run = ODKNIngestRun(
        source_id=source.id,
        run_kind=run_kind,
        trigger=trigger,
        dry_run=dry_run,
        status="queued",
        created_at=ts,
        lease_expires_at=ts + dt.timedelta(seconds=resolved_cfg.queue_wait_timeout_s),
        counts_json={},
        errors_json=[],
        bytes_fetched=0,
    )
    session.add(run)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise LeaseConflictError(
            f"409 Conflict: concurrent lease acquired for source {source.slug!r}"
        ) from exc
    return run


def _claim_run_fenced(
    session: Any,
    run_id: str,
    *,
    cfg: ODKNIngestConfig,
    now: dt.datetime | None = None,
) -> ODKNIngestRun | None:
    ts = _utcnow(now)
    updated = (
        session.query(ODKNIngestRun)
        .filter(ODKNIngestRun.id == run_id)
        .filter(ODKNIngestRun.status == "queued")
        .update(
            {
                "status": "running",
                "started_at": ts,
                "lease_expires_at": ts + dt.timedelta(seconds=cfg.job_timeout_s),
            },
            synchronize_session=False,
        )
    )
    session.commit()
    if updated != 1:
        return None
    claimed = session.query(ODKNIngestRun).filter(ODKNIngestRun.id == run_id).first()
    return claimed if isinstance(claimed, ODKNIngestRun) else None


def _assert_still_running(session: Any, run_id: str) -> bool:
    row = (
        session.query(ODKNIngestRun.id)
        .filter(ODKNIngestRun.id == run_id)
        .filter(ODKNIngestRun.status == "running")
        .first()
    )
    return row is not None


def _finalize_run_fenced(
    session: Any,
    run_id: str,
    *,
    status: str,
    counts: dict[str, int],
    errors: list[dict[str, str]],
    bytes_fetched: int,
    manifest_sha256: str | None,
    t0: float,
    now: dt.datetime | None = None,
) -> None:
    ts = _utcnow(now)
    duration_ms = int((time.monotonic() - t0) * 1000.0)
    session.query(ODKNIngestRun).filter(
        ODKNIngestRun.id == run_id,
        ODKNIngestRun.status == "running",
    ).update(
        {
            "status": status,
            "counts_json": counts,
            "errors_json": errors[:MAX_ERRORS_RECORDED],
            "bytes_fetched": int(bytes_fetched),
            "manifest_sha256": manifest_sha256,
            "duration_ms": duration_ms,
            "finished_at": ts,
        },
        synchronize_session=False,
    )
    session.commit()


def _build_adapter(cfg: ODKNIngestConfig, http_client: SafeHTTPClient | None) -> tuple[CatalogExportAdapter, bool]:
    owns_client = http_client is None
    client = http_client or SafeHTTPClient(
        allow_insecure_http=cfg.allow_insecure_http,
        allow_loopback=cfg.allow_insecure_http,
        connect_timeout_s=cfg.http_connect_timeout_s,
        read_timeout_s=cfg.http_read_timeout_s,
    )
    adapter = CatalogExportAdapter(
        client,
        max_index_bytes=cfg.max_index_bytes,
        max_pack_bytes=cfg.max_pack_bytes,
        max_zip_indexed_entries=cfg.max_zip_indexed_entries,
        max_contract_bytes=cfg.max_contract_bytes,
    )
    return adapter, owns_client


def run_refresh_index(
    session: Any,
    run_id: str,
    *,
    cfg: ODKNIngestConfig | None = None,
    http_client: SafeHTTPClient | None = None,
) -> dict[str, Any]:
    """Execute a `refresh_index` run updating `odkn_ingest_source.index_snapshot_json`."""
    t0 = time.monotonic()
    resolved_cfg = cfg or load_ingest_config()
    run = _claim_run_fenced(session, run_id, cfg=resolved_cfg)
    if run is None:
        return {"run_id": run_id, "status": "skipped_not_queued"}

    source = session.query(ODKNIngestSource).filter(ODKNIngestSource.id == run.source_id).first()
    if source is None:
        _finalize_run_fenced(
            session,
            run_id,
            status="failed",
            counts={},
            errors=[{"code": "SOURCE_NOT_FOUND", "message": "Source deleted before execution"}],
            bytes_fetched=0,
            manifest_sha256=None,
            t0=t0,
        )
        return {"run_id": run_id, "status": "failed"}

    adapter, owns_client = _build_adapter(resolved_cfg, http_client)
    try:
        snap = adapter.fetch_index(
            str(source.base_url),
            etag=source.last_manifest_etag if source.index_snapshot_json else None,
        )
        ts = _utcnow()
        if snap is None:
            # HTTP 304 Not Modified: keep existing snapshot
            source.last_indexed_at = ts
            session.add(source)
            session.commit()
            _finalize_run_fenced(
                session,
                run_id,
                status="succeeded",
                counts={"not_modified": 1},
                errors=[],
                bytes_fetched=0,
                manifest_sha256=source.last_manifest_sha256,
                t0=t0,
            )
            return {"run_id": run_id, "status": "succeeded", "not_modified": True}

        if not _assert_still_running(session, run_id):
            return {"run_id": run_id, "status": "expired"}

        source.index_snapshot_json = snap.to_storage_dict()
        source.last_manifest_sha256 = snap.manifest_sha256
        source.last_indexed_at = ts
        session.add(source)
        session.commit()

        counts = {"nodes": len(snap.nodes), "bundles": len(snap.bundles)}
        _finalize_run_fenced(
            session,
            run_id,
            status="succeeded",
            counts=counts,
            errors=[],
            bytes_fetched=snap.bytes_fetched,
            manifest_sha256=snap.manifest_sha256,
            t0=t0,
        )
        log_event(
            log,
            logging.INFO,
            "odkn_ingest_index_refreshed",
            run_id=run_id,
            source_slug=source.slug,
            outcome="succeeded",
            bytes_fetched=snap.bytes_fetched,
        )
        return {"run_id": run_id, "status": "succeeded", "counts": counts}
    except (CatalogExportError, SSRFError) as exc:
        code = getattr(exc, "code", "SSRF_ERROR")
        final_status = "trust_error" if code in ("TRUST_ERROR", "ODKN-E007") else "fetch_error"
        _finalize_run_fenced(
            session,
            run_id,
            status=final_status,
            counts={},
            errors=[{"code": code, "message": _truncate_err(str(exc))}],
            bytes_fetched=0,
            manifest_sha256=source.last_manifest_sha256,
            t0=t0,
        )
        return {"run_id": run_id, "status": final_status, "error": str(exc)}
    finally:
        if owns_client:
            adapter._http.close()


def run_sync_source(
    session: Any,
    run_id: str,
    *,
    cfg: ODKNIngestConfig | None = None,
    http_client: SafeHTTPClient | None = None,
) -> dict[str, Any]:
    """Execute a full fenced `sync` run with 304/config separation, breakers, and fork drift tracking."""
    t0 = time.monotonic()
    resolved_cfg = cfg or load_ingest_config()
    odkn_cfg = load_odkn_config()

    run = _claim_run_fenced(session, run_id, cfg=resolved_cfg)
    if run is None:
        return {"run_id": run_id, "status": "skipped_not_queued"}

    source = session.query(ODKNIngestSource).filter(ODKNIngestSource.id == run.source_id).first()
    if source is None:
        _finalize_run_fenced(
            session,
            run_id,
            status="failed",
            counts={},
            errors=[{"code": "SOURCE_NOT_FOUND", "message": "Source deleted before sync"}],
            bytes_fetched=0,
            manifest_sha256=None,
            t0=t0,
        )
        return {"run_id": run_id, "status": "failed"}

    rules = validate_selection_rules(source.selection_rules_json or {})
    current_config_sha = compute_config_sha256(
        selection_rules=rules,
        limit_count=int(source.limit_count),
        trust_mode=str(source.trust_mode),
        trusted_pubkeys=list(source.trusted_pubkeys_json or []),
    )

    items = (
        session.query(ODKNIngestItem)
        .filter(ODKNIngestItem.source_id == source.id)
        .all()
    )
    items_by_uri: dict[str, ODKNIngestItem] = {str(it.upstream_concept_uri): it for it in items}
    has_unhealthy_items = any(
        it.sync_mode == "tracked" and it.sync_status in ("stale", "pending_prune")
        for it in items
    )

    adapter, owns_client = _build_adapter(resolved_cfg, http_client)
    bytes_fetched = 0
    errors: list[dict[str, str]] = []
    counts: dict[str, int] = {
        "matched": 0,
        "selected": 0,
        "capped": 0,
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "stale": 0,
        "pending_prune": 0,
        "soft_deleted": 0,
        "failed": 0,
    }

    try:
        snap = adapter.fetch_index(
            str(source.base_url),
            etag=source.last_manifest_etag if source.index_snapshot_json else None,
        )
        new_etag: str | None = source.last_manifest_etag
        manifest_sha: str | None = source.last_manifest_sha256

        if snap is None:
            # HTTP 304 Not Modified: short-circuit O(1) ONLY if config already converged and no stale items
            if (
                source.index_snapshot_json is not None
                and source.last_converged_config_sha256 == current_config_sha
                and not has_unhealthy_items
            ):
                source.last_synced_at = _utcnow()
                session.add(source)
                session.commit()
                _finalize_run_fenced(
                    session,
                    run_id,
                    status="succeeded",
                    counts={**counts, "unchanged": len(items_by_uri)},
                    errors=[],
                    bytes_fetched=0,
                    manifest_sha256=manifest_sha,
                    t0=t0,
                )
                return {"run_id": run_id, "status": "succeeded", "short_circuit_304": True}
            if source.index_snapshot_json is None:
                raise CatalogExportError(
                    "Upstream returned 304 Not Modified without a stored index snapshot",
                    code="FETCH_ERROR",
                )
            snapshot_dict: dict[str, Any] = dict(source.index_snapshot_json)
        else:
            bytes_fetched += snap.bytes_fetched
            snapshot_dict = snap.to_storage_dict()
            new_etag = snap.manifest_etag
            manifest_sha = snap.manifest_sha256
            source.index_snapshot_json = snapshot_dict
            source.last_manifest_sha256 = manifest_sha
            source.last_indexed_at = _utcnow()
            session.add(source)
            session.commit()

        all_nodes = parse_nodes_from_snapshot(snapshot_dict)
        nodes_by_uri = {n.canonical_uri: n for n in all_nodes}

        active_tracked_uris = {
            uri
            for uri, it in items_by_uri.items()
            if it.sync_mode == "tracked" and it.sync_status in ("active", "stale", "pending_prune")
        }
        forked_uris = {
            uri for uri, it in items_by_uri.items() if it.sync_mode == "forked"
        }

        total_portal_tracked = (
            session.query(ODKNIngestItem)
            .filter(ODKNIngestItem.sync_mode == "tracked")
            .filter(ODKNIngestItem.sync_status != "soft_deleted")
            .count()
        )
        portal_remaining_quota = max(0, resolved_cfg.max_portal_items - int(total_portal_tracked))

        plan = plan_selection(
            all_nodes,
            rules,
            limit_count=min(int(source.limit_count), resolved_cfg.max_items_per_source),
            portal_remaining_quota=portal_remaining_quota,
            existing_active_tracked_uris=active_tracked_uris,
            forked_uris=forked_uris,
            churn_threshold=float(source.churn_threshold),
        )
        counts["matched"] = len(plan.matched)
        counts["selected"] = len(plan.selected)
        counts["capped"] = len(plan.capped)

        if run.dry_run:
            _finalize_run_fenced(
                session,
                run_id,
                status="succeeded",
                counts=counts,
                errors=[],
                bytes_fetched=bytes_fetched,
                manifest_sha256=manifest_sha,
                t0=t0,
            )
            return {"run_id": run_id, "status": "succeeded", "dry_run": True, "counts": counts}

        pack_cache: dict[str, tuple[dict[str, Any], str]] = {}
        consecutive_transport_errors = 0
        transport_breaker_tripped = False
        had_trust_error = False

        # 1. Upsert selected tracked items incrementally
        processed_uris: set[str] = set()
        for node in plan.selected:
            if not _assert_still_running(session, run_id):
                return {"run_id": run_id, "status": "expired"}

            existing_item = items_by_uri.get(node.canonical_uri)
            try:
                verified_pack = adapter.fetch_and_verify_concept_pack(
                    snapshot_dict,
                    node,
                    trust_mode=str(source.trust_mode),
                    trusted_pubkeys=list(source.trusted_pubkeys_json or []),
                    local_base_uri=odkn_cfg.base_uri,
                    local_did=odkn_cfg.did,
                    pack_cache=pack_cache,
                )
                bytes_fetched += verified_pack.bytes_fetched
                consecutive_transport_errors = 0

                updated_item, outcome = project_verified_pack(
                    session,
                    source,
                    verified_pack,
                    existing_item=existing_item,
                    http_client=adapter._http,
                    mirror_data_mode=resolved_cfg.mirror_data_mode,
                    max_resource_bytes=resolved_cfg.max_resource_bytes,
                )
                session.commit()
                items_by_uri[node.canonical_uri] = updated_item
                processed_uris.add(node.canonical_uri)
                if outcome == "created":
                    counts["created"] += 1
                elif outcome in ("updated", "resurrected"):
                    counts["updated"] += 1
                else:
                    counts["unchanged"] += 1
            except (CatalogExportError, SSRFError) as exc:
                session.rollback()
                code = getattr(exc, "code", "SSRF_ERROR")
                is_transport = bool(getattr(exc, "is_transport", False))
                counts["failed"] += 1
                if code in ("TRUST_ERROR", "ODKN-E007"):
                    had_trust_error = True
                if len(errors) < MAX_ERRORS_RECORDED:
                    errors.append(
                        {
                            "code": code,
                            "node_key": node.node_key,
                            "message": _truncate_err(str(exc)),
                        }
                    )
                if existing_item is not None:
                    existing_item.last_error = _truncate_err(str(exc))
                    session.add(existing_item)
                    session.commit()

                if is_transport:
                    consecutive_transport_errors += 1
                    if consecutive_transport_errors >= resolved_cfg.consecutive_transport_error_limit:
                        transport_breaker_tripped = True
                        break
                else:
                    consecutive_transport_errors = 0
            except Exception as exc:
                session.rollback()
                counts["failed"] += 1
                if len(errors) < MAX_ERRORS_RECORDED:
                    errors.append(
                        {
                            "code": "PROJECTION_ERROR",
                            "node_key": node.node_key,
                            "message": _truncate_err(str(exc)),
                        }
                    )

        # If transport circuit breaker tripped, mark remaining active tracked items stale (never delete!)
        if transport_breaker_tripped:
            for uri, item in items_by_uri.items():
                if (
                    item.sync_mode == "tracked"
                    and item.sync_status == "active"
                    and uri not in processed_uris
                ):
                    item.sync_status = "stale"
                    session.add(item)
                    counts["stale"] += 1
            session.commit()
            _finalize_run_fenced(
                session,
                run_id,
                status="fetch_error",
                counts=counts,
                errors=errors,
                bytes_fetched=bytes_fetched,
                manifest_sha256=manifest_sha,
                t0=t0,
            )
            return {"run_id": run_id, "status": "fetch_error", "counts": counts}

        # 2. Refresh upstream_latest_digest on forked items WITHOUT overwriting their CKAN packages
        for f_uri in sorted(forked_uris):
            f_node = nodes_by_uri.get(f_uri)
            f_item = items_by_uri.get(f_uri)
            if f_node is None or f_item is None:
                continue
            try:
                f_pack = adapter.fetch_and_verify_concept_pack(
                    snapshot_dict,
                    f_node,
                    trust_mode=str(source.trust_mode),
                    trusted_pubkeys=list(source.trusted_pubkeys_json or []),
                    local_base_uri=odkn_cfg.base_uri,
                    local_did=odkn_cfg.did,
                    pack_cache=pack_cache,
                )
                bytes_fetched += f_pack.bytes_fetched
                f_item.upstream_latest_digest = f_pack.upstream_digest
                session.add(f_item)
                session.commit()
            except Exception:
                session.rollback()

        # 3. Handle removals (churn circuit breaker vs soft-delete)
        pending_prune_triggered = False
        if plan.removed_uris:
            if plan.churn_breaker_tripped:
                pending_prune_triggered = True
                for r_uri in plan.removed_uris:
                    r_item = items_by_uri.get(r_uri)
                    if r_item is not None and r_item.sync_mode == "tracked":
                        r_item.sync_status = "pending_prune"
                        session.add(r_item)
                        counts["pending_prune"] += 1
                session.commit()
            else:
                for r_uri in plan.removed_uris:
                    r_item = items_by_uri.get(r_uri)
                    if r_item is not None and r_item.sync_mode == "tracked":
                        soft_delete_tracked_item(session, r_item)
                        counts["soft_deleted"] += 1
                session.commit()

        # 4. Determine terminal status & commit ETag/config convergence ONLY on full success
        if pending_prune_triggered:
            final_status = "pending_prune_confirmation"
        elif counts["failed"] > 0:
            final_status = (
                "trust_error"
                if had_trust_error and counts["created"] == 0 and counts["updated"] == 0
                else "partial_failure"
            )
        else:
            final_status = "succeeded"
            source.last_manifest_etag = new_etag
            source.last_converged_config_sha256 = current_config_sha
            source.last_synced_at = _utcnow()
            session.add(source)
            session.commit()

        _finalize_run_fenced(
            session,
            run_id,
            status=final_status,
            counts=counts,
            errors=errors,
            bytes_fetched=bytes_fetched,
            manifest_sha256=manifest_sha,
            t0=t0,
        )
        log_event(
            log,
            logging.INFO,
            "odkn_ingest_sync_completed",
            run_id=run_id,
            source_slug=source.slug,
            outcome=final_status,
            bytes_fetched=bytes_fetched,
        )
        return {"run_id": run_id, "status": final_status, "counts": counts}
    except (CatalogExportError, SSRFError) as exc:
        session.rollback()
        code = getattr(exc, "code", "SSRF_ERROR")
        is_transport = bool(getattr(exc, "is_transport", False))
        # On upstream index failure, mark existing active tracked items stale (never delete!)
        if is_transport:
            for item in items_by_uri.values():
                if item.sync_mode == "tracked" and item.sync_status == "active":
                    item.sync_status = "stale"
                    session.add(item)
                    counts["stale"] += 1
            session.commit()
        final_status = "trust_error" if code in ("TRUST_ERROR", "ODKN-E007") else "fetch_error"
        errors.append({"code": code, "message": _truncate_err(str(exc))})
        _finalize_run_fenced(
            session,
            run_id,
            status=final_status,
            counts=counts,
            errors=errors,
            bytes_fetched=bytes_fetched,
            manifest_sha256=source.last_manifest_sha256,
            t0=t0,
        )
        return {"run_id": run_id, "status": final_status, "error": str(exc)}
    finally:
        if owns_client:
            adapter._http.close()


def run_approve_prune(
    session: Any,
    run_id: str,
    *,
    cfg: ODKNIngestConfig | None = None,
) -> dict[str, Any]:
    """Execute an `approve_prune` run soft-deleting all items currently in `pending_prune`."""
    t0 = time.monotonic()
    resolved_cfg = cfg or load_ingest_config()
    run = _claim_run_fenced(session, run_id, cfg=resolved_cfg)
    if run is None:
        return {"run_id": run_id, "status": "skipped_not_queued"}

    pending_items = (
        session.query(ODKNIngestItem)
        .filter(ODKNIngestItem.source_id == run.source_id)
        .filter(ODKNIngestItem.sync_mode == "tracked")
        .filter(ODKNIngestItem.sync_status == "pending_prune")
        .all()
    )
    pruned = 0
    for item in pending_items:
        if not _assert_still_running(session, run_id):
            return {"run_id": run_id, "status": "expired"}
        soft_delete_tracked_item(session, item)
        pruned += 1
    session.commit()

    counts = {"soft_deleted": pruned}
    _finalize_run_fenced(
        session,
        run_id,
        status="succeeded",
        counts=counts,
        errors=[],
        bytes_fetched=0,
        manifest_sha256=None,
        t0=t0,
    )
    return {"run_id": run_id, "status": "succeeded", "counts": counts}
