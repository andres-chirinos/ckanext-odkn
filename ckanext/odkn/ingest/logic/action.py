"""CKAN 2.11 `IActions`: 15 `odkn_ingest_*` actions, 15 `ReadOnlyMirrorGuard` wrappers, and `xloader_submit`."""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from sqlalchemy import desc, or_

from ckanext.odkn.adapters.scheming import set_odkn_scalar_fields
from ckanext.odkn.domain.tlp import TLPPolicyError, resolve_effective_mirrored_tlp
from ckanext.odkn.ingest.adapters.catalog_export import (
    normalize_base_url,
    parse_nodes_from_snapshot,
)
from ckanext.odkn.ingest.adapters.http_client import SSRFError, validate_url_syntax
from ckanext.odkn.ingest.config import load_ingest_config
from ckanext.odkn.ingest.domain.rules import (
    RuleValidationError,
    plan_selection,
    validate_schedule,
    validate_selection_rules,
)
from ckanext.odkn.ingest.jobs.worker import enqueue_ingest_run
from ckanext.odkn.ingest.logic.guard import (
    PROTECTED_CORE_ACTIONS,
    assert_not_tracked_mirror,
    extract_target_package_refs,
    is_tracked_package_ref,
)
from ckanext.odkn.ingest.model.tables import (
    ODKNIngestItem,
    ODKNIngestRun,
    ODKNIngestSource,
)
from ckanext.odkn.ingest.services.fork_service import fork_tracked_item
from ckanext.odkn.ingest.services.sync_engine import LeaseConflictError, acquire_run_lease
from ckanext.odkn.sdk import ed25519_kid_from_public_pem

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_KID_RE = re.compile(r"^ed25519:[0-9a-f]{64}$")
VALID_TRUST_MODES = frozenset({"dsse_verified", "https_manifest_pinned"})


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


def _iso(val: dt.datetime | None) -> str | None:
    return val.astimezone(dt.UTC).isoformat() if val is not None else None


def _validate_trusted_pubkeys(raw: Any) -> list[dict[str, Any]]:
    import ckan.plugins.toolkit as tk

    if raw is None:
        return []
    if not isinstance(raw, list):
        raise tk.ValidationError({"trusted_pubkeys_json": ["Must be a JSON array"]})
    cleaned: list[dict[str, Any]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise tk.ValidationError({"trusted_pubkeys_json": ["Each key entry must be an object"]})
        kid = str(entry.get("kid") or "").strip().lower()
        pub_pem = str(entry.get("public_key_pem") or "").strip()
        if not kid and pub_pem:
            try:
                kid = ed25519_kid_from_public_pem(pub_pem)
            except Exception as exc:
                raise tk.ValidationError({"trusted_pubkeys_json": [f"Invalid PEM key: {exc}"]}) from exc
        if not _KID_RE.match(kid):
            raise tk.ValidationError(
                {"trusted_pubkeys_json": [f"Invalid key ID {kid!r}; expected ed25519:<64-hex>"]}
            )
        if pub_pem:
            try:
                derived = ed25519_kid_from_public_pem(pub_pem)
            except Exception as exc:
                raise tk.ValidationError({"trusted_pubkeys_json": [f"Invalid PEM key: {exc}"]}) from exc
            if derived != kid:
                raise tk.ValidationError(
                    {"trusted_pubkeys_json": [f"public_key_pem does not match kid {kid}"]}
                )
        cleaned.append(
            {
                "kid": kid,
                "public_key_pem": pub_pem,
                "not_after": str(entry.get("not_after") or "").strip() or None,
                "revoked": bool(entry.get("revoked", False)),
            }
        )
    return cleaned


def _find_source(session: Any, data_dict: dict[str, Any]) -> ODKNIngestSource:
    import ckan.plugins.toolkit as tk

    key = str(data_dict.get("id") or data_dict.get("slug") or "").strip()
    if not key:
        raise tk.ValidationError({"id": ["Missing source id or slug"]})
    src = (
        session.query(ODKNIngestSource)
        .filter(or_(ODKNIngestSource.id == key, ODKNIngestSource.slug == key))
        .first()
    )
    if not isinstance(src, ODKNIngestSource):
        raise tk.ObjectNotFound(f"Ingest source '{key}' not found")
    return src


def _find_item(session: Any, data_dict: dict[str, Any]) -> ODKNIngestItem:
    import ckan.plugins.toolkit as tk

    key = str(data_dict.get("id") or data_dict.get("package_id") or "").strip()
    if not key:
        raise tk.ValidationError({"id": ["Missing item id or package_id"]})
    item = (
        session.query(ODKNIngestItem)
        .filter(
            or_(
                ODKNIngestItem.id == key,
                ODKNIngestItem.ckan_package_id == key,
                ODKNIngestItem.ckan_package_name == key,
            )
        )
        .first()
    )
    if not isinstance(item, ODKNIngestItem):
        raise tk.ObjectNotFound(f"Ingest item '{key}' not found")
    return item


def _serialize_source(session: Any, src: ODKNIngestSource) -> dict[str, Any]:
    """Serialize `ODKNIngestSource` excluding the 16 MiB `index_snapshot_json` blob."""
    items = session.query(ODKNIngestItem).filter(ODKNIngestItem.source_id == src.id).all()
    tracked_active = sum(1 for it in items if it.sync_mode == "tracked" and it.sync_status == "active")
    tracked_stale = sum(1 for it in items if it.sync_mode == "tracked" and it.sync_status == "stale")
    pending_prune = sum(1 for it in items if it.sync_mode == "tracked" and it.sync_status == "pending_prune")
    soft_deleted = sum(1 for it in items if it.sync_mode == "tracked" and it.sync_status == "soft_deleted")
    forked_count = sum(1 for it in items if it.sync_mode == "forked")
    dsse_count = sum(1 for it in items if it.upstream_trust_status == "dsse_verified")
    unsigned_count = sum(1 for it in items if it.upstream_trust_status == "unsigned_https")

    return {
        "id": str(src.id),
        "slug": str(src.slug),
        "title": str(src.title),
        "base_url": str(src.base_url),
        "trust_mode": str(src.trust_mode),
        "trusted_pubkeys_json": list(src.trusted_pubkeys_json or []),
        "target_org_id": str(src.target_org_id),
        "default_tlp_override": src.default_tlp_override,
        "selection_rules_json": dict(src.selection_rules_json or {}),
        "limit_count": int(src.limit_count),
        "schedule_preset": str(src.schedule_preset),
        "poll_interval_minutes": src.poll_interval_minutes,
        "churn_threshold": float(src.churn_threshold),
        "last_manifest_etag": src.last_manifest_etag,
        "last_manifest_sha256": src.last_manifest_sha256,
        "last_converged_config_sha256": src.last_converged_config_sha256,
        "has_index_snapshot": src.index_snapshot_json is not None,
        "last_indexed_at": _iso(src.last_indexed_at),
        "last_synced_at": _iso(src.last_synced_at),
        "next_run_at": _iso(src.next_run_at),
        "enabled": bool(src.enabled),
        "created_at": _iso(src.created_at),
        "updated_at": _iso(src.updated_at),
        "counts": {
            "tracked_active": tracked_active,
            "tracked_stale": tracked_stale,
            "pending_prune": pending_prune,
            "soft_deleted": soft_deleted,
            "forked": forked_count,
            "dsse_verified": dsse_count,
            "unsigned_https": unsigned_count,
        },
    }


def _serialize_item(item: ODKNIngestItem, *, include_raw_pack: bool = False) -> dict[str, Any]:
    diverged = bool(
        item.sync_mode == "forked"
        and item.upstream_latest_digest
        and item.upstream_latest_digest != item.upstream_digest
    )
    out: dict[str, Any] = {
        "id": str(item.id),
        "source_id": str(item.source_id) if item.source_id else None,
        "upstream_concept_uri": str(item.upstream_concept_uri),
        "upstream_node_key": str(item.upstream_node_key),
        "bundle_slug": str(item.bundle_slug),
        "ckan_package_id": str(item.ckan_package_id),
        "ckan_package_name": str(item.ckan_package_name),
        "sync_mode": str(item.sync_mode),
        "upstream_digest": str(item.upstream_digest),
        "upstream_latest_digest": item.upstream_latest_digest,
        "upstream_diverged": diverged,
        "upstream_tlp": str(item.upstream_tlp),
        "upstream_trust_status": str(item.upstream_trust_status),
        "forked_at": _iso(item.forked_at),
        "forked_by": item.forked_by,
        "fork_process_json": item.fork_process_json,
        "zip_index_json": dict(item.zip_index_json or {}),
        "referenced_concepts_json": list(item.referenced_concepts_json or []),
        "local_org_override": item.local_org_override,
        "local_tlp_override": item.local_tlp_override,
        "sync_status": str(item.sync_status),
        "last_synced_at": _iso(item.last_synced_at),
        "last_error": item.last_error,
    }
    if include_raw_pack:
        out["raw_pack_json"] = item.raw_pack_json
    return out


def _serialize_run(run: ODKNIngestRun) -> dict[str, Any]:
    return {
        "id": str(run.id),
        "source_id": str(run.source_id),
        "run_kind": str(run.run_kind),
        "trigger": str(run.trigger),
        "dry_run": bool(run.dry_run),
        "status": str(run.status),
        "lease_expires_at": _iso(run.lease_expires_at),
        "manifest_sha256": run.manifest_sha256,
        "counts_json": dict(run.counts_json or {}),
        "errors_json": list(run.errors_json or []),
        "bytes_fetched": int(run.bytes_fetched or 0),
        "duration_ms": run.duration_ms,
        "created_at": _iso(run.created_at),
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
    }


def odkn_ingest_source_create(context: dict[str, Any], data_dict: dict[str, Any]) -> dict[str, Any]:
    """Register a new external ODKN catalog source."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    tk.check_access("odkn_ingest_source_create", context, data_dict)
    cfg = load_ingest_config()
    session = model.Session

    if session.query(ODKNIngestSource).count() >= cfg.max_sources:
        raise tk.ValidationError(
            {"source": [f"Maximum number of ingest sources ({cfg.max_sources}) reached"]}
        )

    slug = str(data_dict.get("slug") or "").strip().lower()
    if not _SLUG_RE.match(slug):
        raise tk.ValidationError({"slug": ["Must match ^[a-z0-9][a-z0-9-]{0,63}$"]})
    if session.query(ODKNIngestSource).filter(ODKNIngestSource.slug == slug).first() is not None:
        raise tk.ValidationError({"slug": [f"Source slug {slug!r} already exists"]})

    title = str(data_dict.get("title") or "").strip()
    if not title:
        raise tk.ValidationError({"title": ["Missing value"]})

    raw_url = str(data_dict.get("base_url") or "").strip()
    try:
        validate_url_syntax(
            raw_url,
            allow_insecure_http=cfg.allow_insecure_http,
            allow_loopback=cfg.allow_insecure_http,
        )
        base_url = normalize_base_url(raw_url)
    except SSRFError as exc:
        raise tk.ValidationError({"base_url": [str(exc)]}) from exc

    target_org_id = str(data_dict.get("target_org_id") or "").strip()
    if not target_org_id:
        raise tk.ValidationError({"target_org_id": ["Missing value"]})

    trust_mode = str(data_dict.get("trust_mode") or "dsse_verified").strip().lower()
    if trust_mode not in VALID_TRUST_MODES:
        raise tk.ValidationError({"trust_mode": [f"Unsupported trust_mode {trust_mode!r}"]})

    pubkeys = _validate_trusted_pubkeys(data_dict.get("trusted_pubkeys_json"))

    try:
        rules = validate_selection_rules(data_dict.get("selection_rules_json"))
    except RuleValidationError as exc:
        raise tk.ValidationError({"selection_rules_json": [str(exc)]}) from exc

    limit_count = int(data_dict.get("limit_count") or 50)
    if limit_count < 1 or limit_count > cfg.max_items_per_source:
        raise tk.ValidationError(
            {"limit_count": [f"Must be between 1 and {cfg.max_items_per_source}"]}
        )

    schedule_preset = str(data_dict.get("schedule_preset") or "manual").strip().lower()
    poll_interval = data_dict.get("poll_interval_minutes")
    parsed_poll: int | None = None
    try:
        if poll_interval is not None and str(poll_interval).strip() != "":
            parsed_poll = int(str(poll_interval).strip())
        effective_interval = validate_schedule(
            schedule_preset,
            parsed_poll,
            min_poll_minutes=cfg.min_poll_minutes,
        )
    except (RuleValidationError, ValueError, TypeError) as exc:
        raise tk.ValidationError({"schedule_preset": [str(exc)]}) from exc

    default_tlp = str(data_dict.get("default_tlp_override") or "").strip() or None
    if default_tlp is not None:
        try:
            resolve_effective_mirrored_tlp("TLP:CLEAR", default_tlp)
        except TLPPolicyError as exc:
            raise tk.ValidationError({"default_tlp_override": [str(exc)]}) from exc

    raw_churn = data_dict.get("churn_threshold")
    churn_threshold = (
        float(str(raw_churn).strip())
        if raw_churn is not None and str(raw_churn).strip() != ""
        else cfg.churn_threshold_default
    )
    if churn_threshold <= 0.0 or churn_threshold > 1.0:
        raise tk.ValidationError({"churn_threshold": ["Must be in (0.0, 1.0]"]})

    now = dt.datetime.now(dt.UTC)
    src = ODKNIngestSource(
        slug=slug,
        title=title,
        base_url=base_url,
        trust_mode=trust_mode,
        trusted_pubkeys_json=pubkeys,
        target_org_id=target_org_id,
        default_tlp_override=default_tlp,
        selection_rules_json=rules.to_dict(),
        limit_count=limit_count,
        schedule_preset=schedule_preset,
        poll_interval_minutes=effective_interval,
        churn_threshold=churn_threshold,
        next_run_at=now if schedule_preset != "manual" else None,
        enabled=bool(data_dict.get("enabled", True)),
        created_at=now,
        updated_at=now,
    )
    session.add(src)
    session.commit()
    return _serialize_source(session, src)


def odkn_ingest_source_update(context: dict[str, Any], data_dict: dict[str, Any]) -> dict[str, Any]:
    """Update an existing ODKN ingest source (base_url immutable once items exist; selective cache invalidation)."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    tk.check_access("odkn_ingest_source_update", context, data_dict)
    cfg = load_ingest_config()
    session = model.Session
    src = _find_source(session, data_dict)

    trust_changed = False
    rules_or_limit_changed = False

    if "base_url" in data_dict and str(data_dict["base_url"]).strip():
        try:
            validate_url_syntax(
                str(data_dict["base_url"]),
                allow_insecure_http=cfg.allow_insecure_http,
                allow_loopback=cfg.allow_insecure_http,
            )
            new_url = normalize_base_url(str(data_dict["base_url"]))
        except SSRFError as exc:
            raise tk.ValidationError({"base_url": [str(exc)]}) from exc
        if new_url != src.base_url:
            has_items = (
                session.query(ODKNIngestItem.id)
                .filter(ODKNIngestItem.source_id == src.id)
                .first()
                is not None
            )
            if has_items:
                raise tk.ValidationError(
                    {"base_url": ["base_url is immutable once odkn_ingest_item rows exist"]}
                )
            src.base_url = new_url
            trust_changed = True

    if "title" in data_dict and str(data_dict["title"]).strip():
        src.title = str(data_dict["title"]).strip()
    if "target_org_id" in data_dict and str(data_dict["target_org_id"]).strip():
        src.target_org_id = str(data_dict["target_org_id"]).strip()
    if "enabled" in data_dict:
        src.enabled = bool(data_dict["enabled"])

    if "trust_mode" in data_dict:
        tm = str(data_dict["trust_mode"] or "").strip().lower()
        if tm not in VALID_TRUST_MODES:
            raise tk.ValidationError({"trust_mode": [f"Unsupported trust_mode {tm!r}"]})
        if tm != src.trust_mode:
            src.trust_mode = tm
            trust_changed = True

    if "trusted_pubkeys_json" in data_dict:
        new_keys = _validate_trusted_pubkeys(data_dict["trusted_pubkeys_json"])
        if new_keys != (src.trusted_pubkeys_json or []):
            src.trusted_pubkeys_json = new_keys
            trust_changed = True

    if "selection_rules_json" in data_dict:
        try:
            new_rules = validate_selection_rules(data_dict["selection_rules_json"]).to_dict()
        except RuleValidationError as exc:
            raise tk.ValidationError({"selection_rules_json": [str(exc)]}) from exc
        if new_rules != (src.selection_rules_json or {}):
            src.selection_rules_json = new_rules
            rules_or_limit_changed = True

    if "limit_count" in data_dict:
        new_limit = int(data_dict["limit_count"])
        if new_limit < 1 or new_limit > cfg.max_items_per_source:
            raise tk.ValidationError(
                {"limit_count": [f"Must be between 1 and {cfg.max_items_per_source}"]}
            )
        if new_limit != int(src.limit_count):
            src.limit_count = new_limit
            rules_or_limit_changed = True

    if "default_tlp_override" in data_dict:
        raw_tlp = str(data_dict.get("default_tlp_override") or "").strip() or None
        if raw_tlp is not None:
            try:
                resolve_effective_mirrored_tlp("TLP:CLEAR", raw_tlp)
            except TLPPolicyError as exc:
                raise tk.ValidationError({"default_tlp_override": [str(exc)]}) from exc
        src.default_tlp_override = raw_tlp

    if "schedule_preset" in data_dict or "poll_interval_minutes" in data_dict:
        preset = str(data_dict.get("schedule_preset", src.schedule_preset)).strip().lower()
        raw_int = data_dict.get("poll_interval_minutes", src.poll_interval_minutes)
        try:
            eff_int = validate_schedule(
                preset,
                int(raw_int) if raw_int not in (None, "") else None,
                min_poll_minutes=cfg.min_poll_minutes,
            )
        except (RuleValidationError, ValueError, TypeError) as exc:
            raise tk.ValidationError({"schedule_preset": [str(exc)]}) from exc
        src.schedule_preset = preset
        src.poll_interval_minutes = eff_int
        if preset == "manual":
            src.next_run_at = None
        elif src.next_run_at is None:
            src.next_run_at = dt.datetime.now(dt.UTC)

    if "churn_threshold" in data_dict:
        ct = float(data_dict["churn_threshold"])
        if ct <= 0.0 or ct > 1.0:
            raise tk.ValidationError({"churn_threshold": ["Must be in (0.0, 1.0]"]})
        src.churn_threshold = ct

    # §5 cache invalidation contract:
    # - Trust edits clear BOTH last_manifest_etag and last_converged_config_sha256
    # - Rule / limit_count edits clear ONLY last_converged_config_sha256 (keeping last_manifest_etag)
    if trust_changed:
        src.last_manifest_etag = None
        src.last_converged_config_sha256 = None
    elif rules_or_limit_changed:
        src.last_converged_config_sha256 = None

    src.updated_at = dt.datetime.now(dt.UTC)
    session.add(src)
    session.commit()
    return _serialize_source(session, src)


def odkn_ingest_source_delete(context: dict[str, Any], data_dict: dict[str, Any]) -> dict[str, Any]:
    """Delete an ingest source (requires `purge=True` if active tracked items exist; preserves forks)."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    tk.check_access("odkn_ingest_source_delete", context, data_dict)
    session = model.Session
    src = _find_source(session, data_dict)
    purge = bool(data_dict.get("purge", False))

    items = session.query(ODKNIngestItem).filter(ODKNIngestItem.source_id == src.id).all()
    tracked_items = [it for it in items if it.sync_mode == "tracked"]
    active_tracked = [it for it in tracked_items if it.sync_status != "soft_deleted"]
    forked_items = [it for it in items if it.sync_mode == "forked"]

    if active_tracked and not purge:
        raise tk.ValidationError(
            {
                "purge": [
                    f"Source {src.slug!r} has {len(active_tracked)} active tracked item(s); pass purge=True to purge tracked packages"
                ]
            }
        )

    internal_ctx = {"ignore_auth": True, "_odkn_ingest_internal": True}
    purged_tracked = 0
    for it in tracked_items:
        try:
            tk.get_action("package_delete")(internal_ctx, {"id": it.ckan_package_id})
        except tk.ObjectNotFound:
            pass
        session.delete(it)
        purged_tracked += 1

    # Preserve forked items with source_id = NULL (also enforced by ON DELETE SET NULL)
    for fit in forked_items:
        fit.source_id = None
        session.add(fit)
    session.flush()

    session.delete(src)
    session.commit()
    return {
        "deleted": True,
        "purged_tracked": purged_tracked,
        "preserved_forked": len(forked_items),
    }


@_side_effect_free
def odkn_ingest_source_list(
    context: dict[str, Any], data_dict: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """List ingest sources with summary counts (excluding 16 MiB `index_snapshot_json`)."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    data = data_dict or {}
    tk.check_access("odkn_ingest_source_list", context, data)
    session = model.Session
    q = session.query(ODKNIngestSource)
    if not bool(data.get("include_disabled", True)):
        q = q.filter(ODKNIngestSource.enabled.is_(True))
    sources = q.order_by(ODKNIngestSource.slug.asc()).all()
    return [_serialize_source(session, s) for s in sources]


@_side_effect_free
def odkn_ingest_source_show(context: dict[str, Any], data_dict: dict[str, Any]) -> dict[str, Any]:
    """Return source configuration and counts (excluding 16 MiB `index_snapshot_json`)."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    tk.check_access("odkn_ingest_source_show", context, data_dict)
    session = model.Session
    src = _find_source(session, data_dict)
    return _serialize_source(session, src)


def odkn_ingest_source_refresh_index(
    context: dict[str, Any], data_dict: dict[str, Any]
) -> dict[str, Any]:
    """Acquire per-source lease and enqueue `refresh_index` job."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    tk.check_access("odkn_ingest_source_refresh_index", context, data_dict)
    cfg = load_ingest_config()
    session = model.Session
    src = _find_source(session, data_dict)
    try:
        run = acquire_run_lease(
            session,
            src,
            run_kind="refresh_index",
            trigger=str(data_dict.get("trigger") or "manual"),
            cfg=cfg,
        )
    except LeaseConflictError as exc:
        raise tk.ValidationError({"lease": [str(exc)]}) from exc

    res = enqueue_ingest_run(session, run, cfg=cfg)
    return {"run_id": str(run.id), "status": str(res.get("status") or "queued"), **res}


@_side_effect_free
def odkn_ingest_source_preview(
    context: dict[str, Any], data_dict: dict[str, Any]
) -> dict[str, Any]:
    """Dry-run selection preview evaluated strictly against PostgreSQL `index_snapshot_json` (0 HTTP)."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    tk.check_access("odkn_ingest_source_preview", context, data_dict)
    cfg = load_ingest_config()
    session = model.Session
    src = _find_source(session, data_dict)
    if not src.index_snapshot_json:
        raise tk.ValidationError(
            {"index_snapshot_json": ["Index not fetched yet; run odkn_ingest_source_refresh_index first"]}
        )

    raw_rules = (
        data_dict["selection_rules_json"]
        if "selection_rules_json" in data_dict
        else (src.selection_rules_json or {})
    )
    try:
        rules = validate_selection_rules(raw_rules)
    except RuleValidationError as exc:
        raise tk.ValidationError({"selection_rules_json": [str(exc)]}) from exc

    limit_count = int(data_dict.get("limit_count") or src.limit_count)
    all_nodes = parse_nodes_from_snapshot(src.index_snapshot_json)
    items = session.query(ODKNIngestItem).filter(ODKNIngestItem.source_id == src.id).all()
    active_uris = {
        str(it.upstream_concept_uri)
        for it in items
        if it.sync_mode == "tracked" and it.sync_status in ("active", "stale", "pending_prune")
    }
    forked_uris = {str(it.upstream_concept_uri) for it in items if it.sync_mode == "forked"}
    total_tracked = (
        session.query(ODKNIngestItem)
        .filter(ODKNIngestItem.sync_mode == "tracked")
        .filter(ODKNIngestItem.sync_status != "soft_deleted")
        .count()
    )
    remaining_quota = max(0, cfg.max_portal_items - int(total_tracked))

    plan = plan_selection(
        all_nodes,
        rules,
        limit_count=min(limit_count, cfg.max_items_per_source),
        portal_remaining_quota=remaining_quota,
        existing_active_tracked_uris=active_uris,
        forked_uris=forked_uris,
        churn_threshold=float(src.churn_threshold),
    )
    return {
        "source_slug": str(src.slug),
        "matched": len(plan.matched),
        "selected": len(plan.selected),
        "capped": len(plan.capped),
        "removed_count": len(plan.removed_uris),
        "drop_ratio": plan.drop_ratio,
        "churn_breaker_tripped": plan.churn_breaker_tripped,
        "notes": list(plan.notes),
        "items": [
            {
                "node_key": n.node_key,
                "bundle_slug": n.bundle_slug,
                "title": n.title,
                "canonical_uri": n.canonical_uri,
                "tlp": n.tlp,
                "publishers": list(n.publishers),
                "tags": list(n.tags),
                "already_active": n.canonical_uri in active_uris,
            }
            for n in plan.selected
        ],
    }


def odkn_ingest_source_sync(context: dict[str, Any], data_dict: dict[str, Any]) -> dict[str, Any]:
    """Acquire per-source lease and enqueue `sync` job."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    tk.check_access("odkn_ingest_source_sync", context, data_dict)
    cfg = load_ingest_config()
    session = model.Session
    src = _find_source(session, data_dict)
    try:
        run = acquire_run_lease(
            session,
            src,
            run_kind="sync",
            trigger=str(data_dict.get("trigger") or "manual"),
            dry_run=bool(data_dict.get("dry_run", False)),
            cfg=cfg,
        )
    except LeaseConflictError as exc:
        raise tk.ValidationError({"lease": [str(exc)]}) from exc

    res = enqueue_ingest_run(session, run, cfg=cfg)
    return {"run_id": str(run.id), "status": str(res.get("status") or "queued"), **res}


def odkn_ingest_source_approve_prune(
    context: dict[str, Any], data_dict: dict[str, Any]
) -> dict[str, Any]:
    """Approve a `pending_prune_confirmation` run and enqueue `approve_prune`."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    tk.check_access("odkn_ingest_source_approve_prune", context, data_dict)
    cfg = load_ingest_config()
    session = model.Session
    src = _find_source(session, data_dict)
    ref_run_id = str(data_dict.get("run_id") or "").strip()
    if ref_run_id:
        ref_run = (
            session.query(ODKNIngestRun)
            .filter(ODKNIngestRun.id == ref_run_id, ODKNIngestRun.source_id == src.id)
            .first()
        )
        if ref_run is None or ref_run.status != "pending_prune_confirmation":
            raise tk.ValidationError(
                {"run_id": ["Referenced run is not in pending_prune_confirmation state"]}
            )

    try:
        run = acquire_run_lease(
            session,
            src,
            run_kind="approve_prune",
            trigger=str(data_dict.get("trigger") or "manual"),
            cfg=cfg,
        )
    except LeaseConflictError as exc:
        raise tk.ValidationError({"lease": [str(exc)]}) from exc

    res = enqueue_ingest_run(session, run, cfg=cfg)
    return {"run_id": str(run.id), "status": str(res.get("status") or "queued"), **res}


@_side_effect_free
def odkn_ingest_item_list(
    context: dict[str, Any], data_dict: dict[str, Any] | None = None
) -> dict[str, Any]:
    """List ingest items (excluding `raw_pack_json`), filtered via `package_show` for non-sysadmins."""
    import ckan.authz as authz
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    data = data_dict or {}
    tk.check_access("odkn_ingest_item_list", context, data)
    session = model.Session
    q = session.query(ODKNIngestItem)
    if data.get("source_id"):
        q = q.filter(ODKNIngestItem.source_id == str(data["source_id"]))
    if data.get("sync_mode"):
        q = q.filter(ODKNIngestItem.sync_mode == str(data["sync_mode"]))
    if data.get("sync_status"):
        q = q.filter(ODKNIngestItem.sync_status == str(data["sync_status"]))

    limit = max(1, min(500, int(data.get("limit") or 100)))
    offset = max(0, int(data.get("offset") or 0))
    rows = q.order_by(ODKNIngestItem.upstream_node_key.asc()).all()

    username = str(context.get("user") or "")
    is_sysadmin = bool(context.get("ignore_auth")) or authz.is_sysadmin(username)

    visible: list[dict[str, Any]] = []
    for it in rows:
        if not is_sysadmin:
            try:
                tk.check_access("package_show", dict(context), {"id": it.ckan_package_id})
            except tk.NotAuthorized:
                continue
        visible.append(_serialize_item(it, include_raw_pack=False))

    return {
        "count": len(visible),
        "results": visible[offset : offset + limit],
    }


@_side_effect_free
def odkn_ingest_item_show(context: dict[str, Any], data_dict: dict[str, Any]) -> dict[str, Any]:
    """Show full ingest item metadata (including `zip_index_json` and `referenced_concepts_json`)."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    tk.check_access("odkn_ingest_item_show", context, data_dict)
    session = model.Session
    item = _find_item(session, data_dict)
    return _serialize_item(item, include_raw_pack=bool(data_dict.get("include_raw_pack", False)))


def odkn_ingest_item_override_update(
    context: dict[str, Any], data_dict: dict[str, Any]
) -> dict[str, Any]:
    """Update `local_org_override` and/or `local_tlp_override` on a `tracked` item with monotonic TLP."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    tk.check_access("odkn_ingest_item_override_update", context, data_dict)
    session = model.Session
    item = _find_item(session, data_dict)
    if item.sync_mode != "tracked":
        raise tk.ValidationError({"item": ["Overrides only apply to tracked items; edit forked datasets directly"]})

    new_org = (
        str(data_dict["local_org_override"]).strip() or None
        if "local_org_override" in data_dict
        else item.local_org_override
    )
    new_tlp_override = (
        str(data_dict["local_tlp_override"]).strip() or None
        if "local_tlp_override" in data_dict
        else item.local_tlp_override
    )

    try:
        effective_tlp, is_private = resolve_effective_mirrored_tlp(
            str(item.upstream_tlp),
            new_tlp_override,
        )
    except TLPPolicyError as exc:
        raise tk.ValidationError({"local_tlp_override": [str(exc)]}) from exc

    internal_ctx = {"ignore_auth": True, "_odkn_ingest_internal": True}
    pkg = dict(tk.get_action("package_show")(internal_ctx, {"id": item.ckan_package_id}))
    if new_org:
        pkg["owner_org"] = new_org
    pkg["private"] = is_private
    set_odkn_scalar_fields(pkg, {"odkn_tlp": effective_tlp.value})
    tk.get_action("package_update")(internal_ctx, pkg)

    item.local_org_override = new_org
    item.local_tlp_override = new_tlp_override
    session.add(item)
    session.commit()
    return _serialize_item(item, include_raw_pack=False)


def odkn_ingest_item_fork(context: dict[str, Any], data_dict: dict[str, Any]) -> dict[str, Any]:
    """Fork a `tracked` dataset into an independently editable & signable `forked` dataset."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    tk.check_access("odkn_ingest_item_fork", context, data_dict)
    session = model.Session
    item = _find_item(session, data_dict)
    actor = str(context.get("user") or "sysadmin")
    process_meta = data_dict.get("process") if isinstance(data_dict.get("process"), dict) else None
    return fork_tracked_item(session, item, actor_username=actor, process_metadata=process_meta)


@_side_effect_free
def odkn_ingest_run_list(
    context: dict[str, Any], data_dict: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """List ingest runs ordered newest first."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    data = data_dict or {}
    tk.check_access("odkn_ingest_run_list", context, data)
    session = model.Session
    q = session.query(ODKNIngestRun)
    if data.get("source_id"):
        q = q.filter(ODKNIngestRun.source_id == str(data["source_id"]))
    limit = max(1, min(200, int(data.get("limit") or 50)))
    rows = q.order_by(desc(ODKNIngestRun.created_at)).limit(limit).all()
    return [_serialize_run(r) for r in rows]


@_side_effect_free
def odkn_ingest_run_show(context: dict[str, Any], data_dict: dict[str, Any]) -> dict[str, Any]:
    """Show full audit detail of a single `ODKNIngestRun`."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    tk.check_access("odkn_ingest_run_show", context, data_dict)
    run_id = str(data_dict.get("id") or "").strip()
    if not run_id:
        raise tk.ValidationError({"id": ["Missing run id"]})
    run = model.Session.query(ODKNIngestRun).filter(ODKNIngestRun.id == run_id).first()
    if not isinstance(run, ODKNIngestRun):
        raise tk.ObjectNotFound(f"Ingest run '{run_id}' not found")
    return _serialize_run(run)


def _make_readonly_guard_wrapper(action_name: str) -> Any:
    @_chained_action
    def _guarded(next_action: Any, context: dict[str, Any], data_dict: dict[str, Any]) -> Any:
        assert_not_tracked_mirror(action_name, context, data_dict)
        return next_action(context, data_dict)

    _guarded.__name__ = f"odkn_ingest_guard_{action_name}"
    return _guarded


def _make_loader_submit_guard(action_name: str) -> Any:
    @_chained_action
    def _loader_guard(
        next_action: Any, context: dict[str, Any], data_dict: dict[str, Any]
    ) -> Any:
        """Suppress async DataStore loader submissions (`xloader`/`datapusher`) on `tracked` mirrors."""
        import ckan.model as model

        refs = extract_target_package_refs(action_name, data_dict)
        for ref in refs:
            if is_tracked_package_ref(model.Session, ref):
                return {"status": "skipped_tracked_mirror", "package_ref": ref}
        return next_action(context, data_dict)

    _loader_guard.__name__ = f"odkn_ingest_guard_{action_name}"
    return _loader_guard


_xloader_submit_guard = _make_loader_submit_guard("xloader_submit")
_datapusher_submit_guard = _make_loader_submit_guard("datapusher_submit")


def get_actions() -> dict[str, Any]:
    actions: dict[str, Any] = {
        "odkn_ingest_source_create": odkn_ingest_source_create,
        "odkn_ingest_source_update": odkn_ingest_source_update,
        "odkn_ingest_source_delete": odkn_ingest_source_delete,
        "odkn_ingest_source_list": odkn_ingest_source_list,
        "odkn_ingest_source_show": odkn_ingest_source_show,
        "odkn_ingest_source_refresh_index": odkn_ingest_source_refresh_index,
        "odkn_ingest_source_preview": odkn_ingest_source_preview,
        "odkn_ingest_source_sync": odkn_ingest_source_sync,
        "odkn_ingest_source_approve_prune": odkn_ingest_source_approve_prune,
        "odkn_ingest_item_list": odkn_ingest_item_list,
        "odkn_ingest_item_show": odkn_ingest_item_show,
        "odkn_ingest_item_override_update": odkn_ingest_item_override_update,
        "odkn_ingest_item_fork": odkn_ingest_item_fork,
        "odkn_ingest_run_list": odkn_ingest_run_list,
        "odkn_ingest_run_show": odkn_ingest_run_show,
    }
    for core_name in PROTECTED_CORE_ACTIONS:
        actions[core_name] = _make_readonly_guard_wrapper(core_name)

    try:
        import ckan.plugins as p

        if p.plugin_loaded("xloader"):
            actions["xloader_submit"] = _xloader_submit_guard
        if p.plugin_loaded("datapusher"):
            actions["datapusher_submit"] = _datapusher_submit_guard
    except Exception:
        pass
    return actions
