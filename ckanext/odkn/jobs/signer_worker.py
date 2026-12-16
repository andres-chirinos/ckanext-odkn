"""Isolated RQ background jobs for ODKN slice signing and high-priority TLP:CLEAR purging."""

from __future__ import annotations

import logging
import time
import uuid
from pathlib import Path
from typing import Any

from ckanext.odkn.adapters.registry import StandardAdapterRegistry
from ckanext.odkn.adapters.scheming import get_odkn_scalar_fields, set_odkn_scalar_fields
from ckanext.odkn.config import ODKNConfig, load_odkn_config
from ckanext.odkn.domain.contract import (
    build_access_sidecar,
    build_origin_sidecar,
    build_policy_sidecar,
    merge_contract_claims,
    render_concept_markdown,
    sanitize_cross_dataset_refs,
)
from ckanext.odkn.domain.models import CrossDatasetRef
from ckanext.odkn.domain.provenance import (
    ORIGIN_MODE_MIRRORED,
    fork_lineage_to_cross_ref,
    is_tracked_mirrored_package,
)
from ckanext.odkn.domain.tlp import RuntimeTLPDecision, resolve_runtime_tlp
from ckanext.odkn.logging_utils import get_logger, log_event
from ckanext.odkn.sdk import (
    TLPLevel,
    format_utc_now,
    load_ed25519_private_key,
    sha256_bytes,
)
from ckanext.odkn.storage.filestore import (
    SliceStore,
    is_managed_upload_resource,
    read_uploaded_resource_bytes,
)
from ckanext.odkn.storage.generation import (
    FileGenerationCounter,
    GenerationCounterPort,
    PostgresGenerationCounter,
)
from ckanext.odkn.storage.static_publisher import (
    publish_static_clear_release,
    purge_dataset_from_static,
)

log = get_logger("jobs.signer_worker")

PURGE_QUEUE = "odkn_purge"
SIGNER_QUEUE = "odkn_signer"


def _resolve_generation_counter(cfg: ODKNConfig) -> GenerationCounterPort:
    try:
        import ckan.model as model

        engine = model.meta.engine
        if engine is not None:
            return PostgresGenerationCounter(engine)
    except Exception:
        pass
    return FileGenerationCounter(cfg.storage_dir / "state" / "generation.counter")


def _extract_raw_cross_refs(pkg_dict: dict[str, Any]) -> list[CrossDatasetRef]:
    refs: list[CrossDatasetRef] = []
    fork_ref = fork_lineage_to_cross_ref(pkg_dict)
    if fork_ref is not None:
        refs.append(fork_ref)

    extras_map: dict[str, str] = {}
    for item in pkg_dict.get("extras") or []:
        if isinstance(item, dict) and item.get("key") and not item.get("deleted"):
            extras_map[str(item["key"])] = str(item.get("value") or "")

    raw_lineage = pkg_dict.get("odkn_lineage") or extras_map.get("odkn_lineage") or ""
    for token in str(raw_lineage).split(","):
        t = token.strip()
        if t:
            refs.append(
                CrossDatasetRef(
                    kind="lineage",
                    target_ref=t,
                    predicate_or_relation="prov:wasDerivedFrom",
                )
            )

    raw_relations = pkg_dict.get("odkn_relations") or extras_map.get("odkn_relations") or ""
    for token in str(raw_relations).split(","):
        t = token.strip()
        if t:
            refs.append(
                CrossDatasetRef(
                    kind="relation",
                    target_ref=t,
                    predicate_or_relation="skos:related",
                )
            )
    return refs


def _make_ckan_dataset_lookup() -> Any:
    def _lookup(pkg_key: str) -> tuple[TLPLevel, bool, str | None] | None:
        try:
            import ckan.plugins.toolkit as tk

            target = tk.get_action("package_show")({"ignore_auth": True}, {"id": pkg_key})
            if not isinstance(target, dict) or target.get("state") == "deleted":
                return None
            scalars = get_odkn_scalar_fields(target)
            decision = resolve_runtime_tlp(
                bool(target.get("private", False)), scalars.get("odkn_tlp")
            )
            if decision.quarantined:
                return None
            return (
                decision.effective_tlp,
                bool(target.get("private", False)),
                target.get("owner_org"),
            )
        except Exception:
            return None

    return _lookup


def _query_active_clear_ids() -> list[str]:
    try:
        import ckan.model as model

        mirrored_subq = (
            model.Session.query(model.PackageExtra.package_id)
            .filter(model.PackageExtra.key == "odkn_origin_mode")
            .filter(model.PackageExtra.value == ORIGIN_MODE_MIRRORED)
            .filter(model.PackageExtra.state == "active")
        )
        q = (
            model.Session.query(model.Package.id)
            .filter(model.Package.state == "active")
            .filter(model.Package.private.is_(False))
            .filter(model.Package.type == "dataset")
            .filter(~model.Package.id.in_(mirrored_subq))
        )
        return sorted(str(r[0]) for r in q.all())
    except Exception:
        return []


def materialize_dataset_for_pkg(
    pkg_dict: dict[str, Any],
    *,
    cfg: ODKNConfig | None = None,
    counter: GenerationCounterPort | None = None,
    registry: StandardAdapterRegistry | None = None,
    run_id: str = "",
    enforce_mode_0400: bool = True,
    update_ckan_scalars: bool = True,
) -> dict[str, Any]:
    """Core synchronous slice materialization + static publish/purge reusable by RQ and CLI."""
    t0 = time.monotonic()
    rid = run_id or str(uuid.uuid4())
    if is_tracked_mirrored_package(pkg_dict):
        return {
            "dataset_id": str(pkg_dict.get("id") or ""),
            "outcome": "skipped_tracked_mirror",
        }
    resolved_cfg = cfg or load_odkn_config()
    if not resolved_cfg.signing_key_path:
        raise RuntimeError("ckanext.odkn.signing_key_path is not configured")

    _, signing_kid = load_ed25519_private_key(
        resolved_cfg.signing_key_path, enforce_mode_0400=enforce_mode_0400
    )
    gen_counter = counter or _resolve_generation_counter(resolved_cfg)
    store = SliceStore(resolved_cfg.storage_dir)

    # Ensure root templates exist on first run
    if store.read_template_tarball(TLPLevel.CLEAR) is None:
        store.write_root_templates(
            key_path=resolved_cfg.signing_key_path,
            generation=gen_counter.next_generation(),
            title=resolved_cfg.site_title,
            description=resolved_cfg.site_description,
            base_uri=resolved_cfg.base_uri,
            portal_prefix=resolved_cfg.portal_prefix,
            did=resolved_cfg.did,
            enforce_mode_0400=enforce_mode_0400,
        )

    pkg_id = str(pkg_dict["id"])
    pkg_name = str(pkg_dict.get("name") or pkg_id)
    is_private = bool(pkg_dict.get("private", False))
    scalars = get_odkn_scalar_fields(pkg_dict)
    tlp_decision: RuntimeTLPDecision = resolve_runtime_tlp(is_private, scalars.get("odkn_tlp"))

    if tlp_decision.security_alert:
        log_event(
            log,
            logging.ERROR,
            "odkn_tlp_security_alert",
            run_id=rid,
            dataset_id=pkg_id,
            effective_tlp=tlp_decision.effective_tlp.value,
            outcome="security_alert",
            alert=tlp_decision.security_alert,
        )

    if tlp_decision.quarantined or pkg_dict.get("state") == "deleted":
        store.remove_dataset(pkg_id)
        purge_dataset_from_static(
            static_dir=resolved_cfg.static_clear_dir,
            dataset_id=pkg_id,
            slice_store=store,
            key_path=resolved_cfg.signing_key_path,
            generation=gen_counter.next_generation(),
            title=resolved_cfg.site_title,
            description=resolved_cfg.site_description,
            base_uri=resolved_cfg.base_uri,
            portal_prefix=resolved_cfg.portal_prefix,
            did=resolved_cfg.did,
            enforce_mode_0400=enforce_mode_0400,
        )
        return {"dataset_id": pkg_id, "outcome": "quarantined_or_deleted"}

    adapter_reg = registry or StandardAdapterRegistry()
    adapter_ctx: dict[str, Any] = {
        "odkn_site_url": resolved_cfg.site_url,
        "odkn_max_contract_bytes": resolved_cfg.max_contract_bytes,
        "odkn_snapshot_dcat_jsonld": resolved_cfg.snapshot_dcat_jsonld,
        "odkn_managed_url_types": resolved_cfg.managed_url_types,
        "odkn_allow_remote_uploader_fetch": resolved_cfg.allow_remote_uploader_fetch,
    }
    collected = adapter_reg.collect_for_dataset(pkg_dict, adapter_ctx, run_id=rid)
    merged_contract, contract_diags = merge_contract_claims(pkg_id, collected.claims)

    lineage_entries, relation_entries, ref_diags = sanitize_cross_dataset_refs(
        _extract_raw_cross_refs(pkg_dict),
        dataset_tlp=tlp_decision.effective_tlp,
        dataset_org_id=pkg_dict.get("owner_org"),
        portal_prefix=resolved_cfg.portal_prefix,
        base_uri=resolved_cfg.base_uri,
        lookup_dataset=_make_ckan_dataset_lookup(),
    )

    # Collect resource distribution metadata & local FileStore upload SHA-256 digests
    distributions: list[dict[str, Any]] = []
    uploaded_origins: list[dict[str, Any]] = []
    for res in pkg_dict.get("resources") or []:
        if not isinstance(res, dict):
            continue
        res_id = str(res.get("id") or "")
        url_val = str(res.get("url") or "").strip()
        if not url_val:
            continue
        sha_val = str(res.get("sha256") or res.get("hash") or "").strip().lower()
        is_managed = is_managed_upload_resource(res, resolved_cfg.managed_url_types)
        if len(sha_val) != 64 and is_managed:
            raw_up = read_uploaded_resource_bytes(
                res,
                max_bytes=min(resolved_cfg.max_contract_bytes * 16, 104_857_600),
                managed_url_types=resolved_cfg.managed_url_types,
                allow_remote_uploader_fetch=resolved_cfg.allow_remote_uploader_fetch,
            )
            if raw_up is not None:
                sha_val = sha256_bytes(raw_up)
        dist_dict: dict[str, Any] = {
            "id": res_id,
            "download_url": url_val,
            "mimetype": res.get("mimetype") or "application/octet-stream",
            "format": res.get("format") or "BIN",
            "size": res.get("size"),
            "sha256": sha_val if len(sha_val) == 64 else None,
        }
        distributions.append(dist_dict)
        if is_managed and len(sha_val) == 64:
            uploaded_origins.append(dist_dict)

    raw_tags = [
        str(t.get("display_name") or t.get("name"))
        for t in (pkg_dict.get("tags") or [])
        if isinstance(t, dict) and (t.get("display_name") or t.get("name"))
    ]
    org_dict = pkg_dict.get("organization")
    pub_name = (
        str(org_dict.get("title") or org_dict.get("name"))
        if isinstance(org_dict, dict)
        else None
    )
    concept_id = f"datasets/{pkg_id}"
    canonical_uri = f"{resolved_cfg.site_url}/dataset/{pkg_id}"
    modified_iso = str(pkg_dict.get("metadata_modified") or format_utc_now())
    if not modified_iso.endswith("Z") and "+" not in modified_iso:
        modified_iso = modified_iso.split(".")[0] + "Z"

    concept_md, local_assets, ipi_diags = render_concept_markdown(
        pkg_id=pkg_id,
        title=str(pkg_dict.get("title") or pkg_name),
        notes=str(pkg_dict.get("notes") or ""),
        canonical_resource_uri=canonical_uri,
        effective_tlp=tlp_decision.effective_tlp,
        tags=raw_tags,
        resolved_contract=merged_contract,
        distributions=distributions,
        metadata_links=collected.metadata_links,
        snapshots=collected.snapshots,
        lineage_entries=lineage_entries,
        relation_entries=relation_entries,
        generated_at=format_utc_now(),
        license_id=str(pkg_dict.get("license_id") or "CC-BY-4.0"),
        publisher_name=pub_name,
    )

    policy_doc = build_policy_sidecar(
        concept_id,
        tlp_decision.effective_tlp,
        pdp_uri=f"{resolved_cfg.site_url}/odkn/v1",
    )
    access_doc = build_access_sidecar(
        concept_id, collected.metadata_links, fallback_base_uri=resolved_cfg.base_uri
    )
    origin_doc = build_origin_sidecar(
        concept_id, uploaded_origins, fallback_base_uri=resolved_cfg.base_uri
    )
    all_diags = tuple([*contract_diags, *ref_diags, *ipi_diags])

    gen = gen_counter.next_generation()
    meta = store.publish_dataset_slice(
        dataset_id=pkg_id,
        dataset_name=pkg_name,
        generation=gen,
        effective_tlp=tlp_decision.effective_tlp,
        metadata_modified=modified_iso,
        has_odcs=merged_contract.has_odcs,
        concept_markdown=concept_md,
        local_assets=local_assets,
        policy_doc=policy_doc,
        access_doc=access_doc,
        origin_doc=origin_doc,
        drift_diagnostics=all_diags,
        key_path=resolved_cfg.signing_key_path,
        base_uri=resolved_cfg.base_uri,
        portal_prefix=resolved_cfg.portal_prefix,
        enforce_mode_0400=enforce_mode_0400,
    )

    if update_ckan_scalars:
        _persist_scalar_pointers_in_db(
            pkg_id=pkg_id,
            effective_tlp=tlp_decision.effective_tlp.value,
            slice_sha256=meta.slice_sha256,
            has_odcs=merged_contract.has_odcs,
        )

    if tlp_decision.include_in_static_clear:
        db_clear_ids = _query_active_clear_ids() or store.list_latest_Clear_ids()
        if pkg_id not in db_clear_ids:
            db_clear_ids.append(pkg_id)
        publish_static_clear_release(
            static_dir=resolved_cfg.static_clear_dir,
            slice_store=store,
            clear_dataset_ids=db_clear_ids,
            key_path=resolved_cfg.signing_key_path,
            generation=gen_counter.next_generation(),
            title=resolved_cfg.site_title,
            description=resolved_cfg.site_description,
            base_uri=resolved_cfg.base_uri,
            portal_prefix=resolved_cfg.portal_prefix,
            did=resolved_cfg.did,
            enforce_mode_0400=enforce_mode_0400,
        )
    else:
        purge_dataset_from_static(
            static_dir=resolved_cfg.static_clear_dir,
            dataset_id=pkg_id,
            slice_store=store,
            key_path=resolved_cfg.signing_key_path,
            generation=gen_counter.next_generation(),
            title=resolved_cfg.site_title,
            description=resolved_cfg.site_description,
            base_uri=resolved_cfg.base_uri,
            portal_prefix=resolved_cfg.portal_prefix,
            did=resolved_cfg.did,
            enforce_mode_0400=enforce_mode_0400,
        )

    log_event(
        log,
        logging.INFO,
        "odkn_dataset_materialized",
        run_id=rid,
        dataset_id=pkg_id,
        effective_tlp=tlp_decision.effective_tlp.value,
        signing_kid=signing_kid,
        duration_ms=(time.monotonic() - t0) * 1000.0,
        outcome="ok",
        generation=gen,
        slice_sha256=meta.slice_sha256,
    )
    return meta.to_dict()


def _persist_scalar_pointers_in_db(
    *, pkg_id: str, effective_tlp: str, slice_sha256: str, has_odcs: bool
) -> None:
    """Update the 4 scalar ODKN fields directly on Package extras without re-triggering hooks."""
    try:
        import ckan.model as model

        model.Session.expire_all()
        pkg = model.Package.get(pkg_id)
        if pkg is None:
            return
        updates = {
            "odkn_tlp": effective_tlp,
            "odkn_profile": "odkn-v0.3",
            "odkn_slice_sha256": slice_sha256,
            "odkn_has_odcs": "true" if has_odcs else "false",
        }
        for k, v in updates.items():
            pkg.extras[k] = v
        model.Session.commit()
    except Exception:
        pass


def materialize_dataset_job(dataset_id: str, run_id: str = "") -> dict[str, Any]:
    """RQ job handler executed on `odkn_signer` queue."""
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    rid = run_id or str(uuid.uuid4())
    pkg_dict: dict[str, Any] | None = None
    for delay in (0.0, 0.15, 0.3, 0.6, 1.2):
        if delay > 0:
            time.sleep(delay)
        model.Session.remove()
        try:
            res = tk.get_action("package_show")(
                {"ignore_auth": True}, {"id": dataset_id}
            )
            pkg_dict = dict(res)
            break
        except tk.ObjectNotFound:
            continue
    if pkg_dict is None:
        purge_dataset_clear_job(dataset_id, reason="not_found", run_id=rid)
        return {"dataset_id": dataset_id, "outcome": "not_found_purged"}
    return materialize_dataset_for_pkg(pkg_dict, run_id=rid)


def purge_dataset_clear_job(
    dataset_id: str, reason: str = "visibility_change", run_id: str = ""
) -> dict[str, Any]:
    """High-priority RQ job handler executed on `odkn_purge` ahead of `odkn_signer`."""
    t0 = time.monotonic()
    rid = run_id or str(uuid.uuid4())
    cfg = load_odkn_config()
    if not cfg.signing_key_path or not Path(cfg.signing_key_path).is_file():
        return {"dataset_id": dataset_id, "outcome": "skipped_no_signing_key"}
    counter = _resolve_generation_counter(cfg)
    store = SliceStore(cfg.storage_dir)

    # Check if dataset was deleted vs privatized
    try:
        import ckan.plugins.toolkit as tk

        pkg_dict = tk.get_action("package_show")(
            {"ignore_auth": True}, {"id": dataset_id}
        )
        if pkg_dict.get("state") == "deleted":
            store.remove_dataset(dataset_id)
    except Exception:
        store.remove_dataset(dataset_id)

    purged = purge_dataset_from_static(
        static_dir=cfg.static_clear_dir,
        dataset_id=dataset_id,
        slice_store=store,
        key_path=cfg.signing_key_path,
        generation=counter.next_generation(),
        title=cfg.site_title,
        description=cfg.site_description,
        base_uri=cfg.base_uri,
        portal_prefix=cfg.portal_prefix,
        did=cfg.did,
    )
    log_event(
        log,
        logging.INFO,
        "odkn_static_clear_purged",
        run_id=rid,
        dataset_id=dataset_id,
        duration_ms=(time.monotonic() - t0) * 1000.0,
        outcome="purged" if purged else "noop",
        reason=reason,
    )
    return {"dataset_id": dataset_id, "purged": purged, "reason": reason}


_SESSION_HOOK_REGISTERED = False


def _defer_until_after_commit(callback: Any) -> bool:
    """If CKAN's SQLAlchemy Session has uncommitted work, run `callback` strictly after commit."""
    global _SESSION_HOOK_REGISTERED
    try:
        import ckan.model as model
        from sqlalchemy import event  # type: ignore[import-not-found]

        sess = model.Session()
        if not _SESSION_HOOK_REGISTERED:
            cls = sess.__class__

            def _on_commit(session: Any) -> None:
                cbs = list(session.info.pop("_odkn_after_commit", []))
                for cb in cbs:
                    try:
                        cb()
                    except Exception:
                        pass

            def _on_rollback(session: Any) -> None:
                session.info.pop("_odkn_after_commit", None)

            event.listen(cls, "after_commit", _on_commit)
            event.listen(cls, "after_rollback", _on_rollback)
            _SESSION_HOOK_REGISTERED = True

        if sess.new or sess.dirty or sess.deleted:
            sess.info.setdefault("_odkn_after_commit", []).append(callback)
            return True
    except Exception:
        return False
    return False


def enqueue_materialize(dataset_id: str, run_id: str = "") -> None:
    """Enqueue materialization job on `odkn_signer` after DB commit (or run inline in sync tests)."""
    if not dataset_id:
        return
    rid = run_id or str(uuid.uuid4())
    try:
        import ckan.plugins.toolkit as tk

        if str(tk.config.get("ckanext.odkn.sync_inline_jobs", "")).lower() in ("true", "1"):
            materialize_dataset_job(dataset_id, rid)
            return

        def _dispatch() -> None:
            from ckan.lib.jobs import get_queue

            q = get_queue(SIGNER_QUEUE)
            if any(getattr(j, "args", None) and j.args[0] == dataset_id for j in q.jobs):
                return
            tk.enqueue_job(
                materialize_dataset_job,
                [dataset_id, rid],
                queue=SIGNER_QUEUE,
                rq_kwargs={"result_ttl": 0},
            )

        if not _defer_until_after_commit(_dispatch):
            _dispatch()
    except Exception as exc:
        log_event(
            log,
            logging.WARNING,
            "odkn_enqueue_materialize_failed",
            run_id=rid,
            dataset_id=dataset_id,
            outcome="error",
            error=str(exc),
        )


def enqueue_purge(dataset_id: str, reason: str = "visibility_change", run_id: str = "") -> None:
    """Enqueue high-priority static TLP:CLEAR purge job on `odkn_purge` after DB commit."""
    if not dataset_id:
        return
    rid = run_id or str(uuid.uuid4())
    try:
        import ckan.plugins.toolkit as tk

        if str(tk.config.get("ckanext.odkn.sync_inline_jobs", "")).lower() in ("true", "1"):
            purge_dataset_clear_job(dataset_id, reason, rid)
            return

        def _dispatch() -> None:
            tk.enqueue_job(
                purge_dataset_clear_job,
                [dataset_id, reason, rid],
                queue=PURGE_QUEUE,
                rq_kwargs={"result_ttl": 0},
            )

        if not _defer_until_after_commit(_dispatch):
            _dispatch()
    except Exception as exc:
        log_event(
            log,
            logging.ERROR,
            "odkn_enqueue_purge_failed",
            run_id=rid,
            dataset_id=dataset_id,
            outcome="error",
            error=str(exc),
        )


__all__ = [
    "PURGE_QUEUE",
    "SIGNER_QUEUE",
    "enqueue_materialize",
    "enqueue_purge",
    "materialize_dataset_for_pkg",
    "materialize_dataset_job",
    "purge_dataset_clear_job",
    "set_odkn_scalar_fields",
]
