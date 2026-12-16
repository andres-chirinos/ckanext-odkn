"""Flask / CKAN IBlueprint HTTP endpoints for `/.well-known/odkn.json` and `/odkn/v1/*`."""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

from ckanext.odkn.adapters.registry import StandardAdapterRegistry
from ckanext.odkn.adapters.scheming import get_odkn_scalar_fields
from ckanext.odkn.config import load_odkn_config, load_public_keys
from ckanext.odkn.domain.tlp import resolve_runtime_tlp
from ckanext.odkn.logging_utils import get_logger, log_event
from ckanext.odkn.sdk import BundleFS, TLPLevel, generate_manifest, parse_tlp
from ckanext.odkn.storage.filestore import SliceStore, is_managed_upload_resource

log = get_logger("blueprints.odkn_api")

UNIFORM_404_BODY = json.dumps({"error": "not_found"}) + "\n"


def _apply_no_store_headers(resp: Any) -> Any:
    resp.headers["Cache-Control"] = "private, no-store"
    resp.headers["Vary"] = "Accept, Authorization"
    return resp


def _uniform_404(response_cls: Any) -> Any:
    resp = response_cls(UNIFORM_404_BODY, status=404, mimetype="application/json")
    return _apply_no_store_headers(resp)


def _build_request_context() -> dict[str, Any]:
    import ckan.model as model
    import ckan.plugins.toolkit as tk

    user_name = ""
    user_obj = getattr(tk.g, "userobj", None)
    if getattr(tk.g, "user", None):
        user_name = str(tk.g.user)
    return {
        "model": model,
        "session": model.Session,
        "user": user_name,
        "auth_user_obj": user_obj,
    }


def _build_rfc8288_links(pkg_dict: dict[str, Any], site_url: str) -> str:
    reg = StandardAdapterRegistry()
    collected = reg.collect_for_dataset(
        pkg_dict, {"odkn_site_url": site_url, "odkn_snapshot_dcat_jsonld": False}
    )
    parts: list[str] = []
    for link in collected.metadata_links:
        parts.append(f'<{link.href}>; rel="{link.rel}"; type="{link.media_type}"')
    return ", ".join(parts)


def create_odkn_blueprints() -> list[Any]:
    """Create isolated Flask Blueprints for `/.well-known/odkn.json` and `/odkn/v1/*`."""
    import ckan.plugins.toolkit as tk
    from flask import Blueprint, Response, request

    well_known_bp = Blueprint("odkn_well_known", __name__)
    api_bp = Blueprint("odkn_v1", __name__, url_prefix="/odkn/v1")

    @well_known_bp.route("/.well-known/odkn.json", methods=["GET"])
    def well_known_odkn_json() -> Any:
        cfg = load_odkn_config()
        current_static = cfg.static_clear_dir / "current"
        manifest_doc: dict[str, Any]
        if (current_static / "index.md").is_file():
            try:
                raw_manifest = generate_manifest(BundleFS(current_static))
                manifest_doc = json.loads(raw_manifest.decode("utf-8"))
            except Exception:
                manifest_doc = {"schema_version": "0.3"}
        else:
            manifest_doc = {"schema_version": "0.3"}

        manifest_doc["x-ckan-odkn"] = {
            "status_url": f"{cfg.site_url}/odkn/v1/status",
            "keys_url": f"{cfg.site_url}/odkn/v1/keys/public.json",
            "catalog_index_url": f"{cfg.site_url}/odkn/v1/catalog/index",
            "static_clear_url": cfg.static_base_url,
        }
        body = json.dumps(manifest_doc, indent=2, sort_keys=True) + "\n"
        resp = Response(body, status=200, mimetype="application/json")
        resp.headers["Cache-Control"] = "public, max-age=60, must-revalidate"
        return resp

    @api_bp.route("/status", methods=["GET"])
    def status_endpoint() -> Any:
        ctx = _build_request_context()
        payload = tk.get_action("odkn_status_show")(ctx, {})
        resp = Response(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            status=200,
            mimetype="application/json",
        )
        return _apply_no_store_headers(resp)

    @api_bp.route("/keys/public.json", methods=["GET"])
    def public_keys_endpoint() -> Any:
        cfg = load_odkn_config()
        entries = [k.to_dict() for k in load_public_keys(cfg)]
        resp = Response(
            json.dumps({"keys": entries}, indent=2, sort_keys=True) + "\n",
            status=200,
            mimetype="application/json",
        )
        return _apply_no_store_headers(resp)

    @api_bp.route("/bundle-template", methods=["GET"])
    def bundle_template_endpoint() -> Any:
        raw_ceiling = str(request.args.get("ceiling") or "TLP:CLEAR").strip()
        canonical, _rank, ok = parse_tlp(raw_ceiling)
        if not ok or canonical == TLPLevel.RED.value:
            resp = Response(
                json.dumps({"error": "invalid_ceiling"}) + "\n",
                status=422,
                mimetype="application/json",
            )
            return _apply_no_store_headers(resp)

        level = TLPLevel(canonical)
        ctx = _build_request_context()
        if level in (TLPLevel.AMBER, TLPLevel.AMBER_STRICT) and not ctx.get("user"):
            return _uniform_404(Response)

        cfg = load_odkn_config()
        store = SliceStore(cfg.storage_dir)
        tar_bytes = store.read_template_tarball(level)
        if tar_bytes is None:
            return _uniform_404(Response)

        resp = Response(tar_bytes, status=200, mimetype="application/gzip")
        resp.headers["Content-Disposition"] = (
            f'attachment; filename="odkn-template-{level.name.lower()}.tar.gz"'
        )
        return _apply_no_store_headers(resp)

    @api_bp.route("/catalog/index", methods=["GET"])
    def catalog_index_endpoint() -> Any:
        t0 = time.monotonic()
        req_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        ctx = _build_request_context()
        cfg = load_odkn_config()
        store = SliceStore(cfg.storage_dir)

        since_param = str(request.args.get("since") or "").strip()
        try:
            limit = max(1, min(500, int(request.args.get("limit") or "100")))
            offset = max(0, int(request.args.get("cursor") or "0"))
        except ValueError:
            resp = Response(
                json.dumps({"error": "invalid_pagination"}) + "\n",
                status=422,
                mimetype="application/json",
            )
            return _apply_no_store_headers(resp)

        include_auth_ids = str(
            request.args.get("include_authorized_ids", "true" if offset == 0 else "false")
        ).lower() in ("true", "1", "yes")

        # Use CKAN package_search with include_private=True when authenticated so native Solr/RBAC filters apply
        is_authenticated = bool(ctx.get("user"))
        fq_clauses: list[str] = ['-extras_odkn_origin_mode:"mirrored"']
        if since_param:
            safe_since = since_param.replace('"', "")
            fq_clauses.append(f"metadata_modified:[{safe_since} TO *]")
        search_params: dict[str, Any] = {
            "rows": limit,
            "start": offset,
            "sort": "metadata_modified asc, id asc",
            "include_private": is_authenticated,
            "fq": " AND ".join(fq_clauses),
        }

        search_res = tk.get_action("package_search")(dict(ctx), search_params)
        results = search_res.get("results") or []
        total_count = int(search_res.get("count") or 0)

        items: list[dict[str, Any]] = []
        for pkg in results:
            if not isinstance(pkg, dict):
                continue
            pkg_id = str(pkg.get("id") or "")
            if not pkg_id:
                continue
            scalars = get_odkn_scalar_fields(pkg)
            decision = resolve_runtime_tlp(bool(pkg.get("private", False)), scalars.get("odkn_tlp"))
            if decision.quarantined:
                continue
            latest = store.read_latest(pkg_id)
            if latest is None:
                continue
            res_list: list[dict[str, Any]] = []
            for r in pkg.get("resources") or []:
                if not isinstance(r, dict):
                    continue
                sha_val = str(r.get("sha256") or r.get("hash") or "").strip().lower()
                raw_res_url = str(r.get("url") or "")
                if (
                    is_managed_upload_resource(r, cfg.managed_url_types)
                    and cfg.site_url
                    and raw_res_url.startswith(cfg.site_url)
                ):
                    raw_res_url = raw_res_url[len(cfg.site_url) :] or raw_res_url
                res_list.append(
                    {
                        "id": str(r.get("id") or ""),
                        "url_type": str(r.get("url_type") or ""),
                        "download_url": raw_res_url,
                        "sha256": sha_val if len(sha_val) == 64 else None,
                        "size": r.get("size"),
                        "format": str(r.get("format") or ""),
                    }
                )
            items.append(
                {
                    "id": pkg_id,
                    "name": str(pkg.get("name") or pkg_id),
                    "metadata_modified": latest.metadata_modified,
                    "effective_tlp": latest.effective_tlp.value,
                    "slice_sha256": latest.slice_sha256,
                    "resources": res_list,
                }
            )

        next_cursor = str(offset + limit) if (offset + limit) < total_count else None
        authorized_ids: list[str] | None = None
        if include_auth_ids:
            materialized_ids: set[str] | None = None
            try:
                import ckan.model as model

                mat_rows = (
                    model.Session.query(model.PackageExtra.package_id)
                    .filter(model.PackageExtra.key == "odkn_slice_sha256")
                    .filter(model.PackageExtra.value != "")
                    .filter(model.PackageExtra.state == "active")
                    .all()
                )
                materialized_ids = {str(row[0]) for row in mat_rows if row[0]}
            except Exception:
                materialized_ids = None

            auth_set: set[str] = set()
            page_start = 0
            page_size = 1000
            while True:
                page = tk.get_action("package_search")(
                    dict(ctx),
                    {
                        "rows": page_size,
                        "start": page_start,
                        "fl": ["id"],
                        "fq": '-extras_odkn_origin_mode:"mirrored"',
                        "include_private": is_authenticated,
                    },
                )
                page_results = page.get("results") or []
                for p_entry in page_results:
                    pid = str(p_entry.get("id") or "")
                    if not pid:
                        continue
                    if materialized_ids is not None:
                        if pid in materialized_ids:
                            auth_set.add(pid)
                    elif store.read_latest(pid) is not None:
                        auth_set.add(pid)
                page_start += len(page_results)
                page_total = int(page.get("count") or 0)
                if not page_results or page_start >= page_total:
                    break
            authorized_ids = sorted(auth_set)

        log_event(
            log,
            logging.INFO,
            "odkn_catalog_index_served",
            run_id=req_id,
            duration_ms=(time.monotonic() - t0) * 1000.0,
            outcome="ok",
            items_count=len(items),
        )
        body = {
            "items": items,
            "next_cursor": next_cursor,
            "authorized_ids": authorized_ids,
        }
        resp = Response(
            json.dumps(body, indent=2, sort_keys=True) + "\n",
            status=200,
            mimetype="application/json",
        )
        return _apply_no_store_headers(resp)

    def _authorize_and_resolve_dataset(dataset_id_or_name: str) -> dict[str, Any] | None:
        ctx = _build_request_context()
        try:
            tk.check_access("package_show", dict(ctx), {"id": dataset_id_or_name})
            pkg_dict = tk.get_action("package_show")(dict(ctx), {"id": dataset_id_or_name})
        except (tk.NotAuthorized, tk.ObjectNotFound):
            return None
        if not isinstance(pkg_dict, dict) or pkg_dict.get("state") == "deleted":
            return None
        scalars = get_odkn_scalar_fields(pkg_dict)
        decision = resolve_runtime_tlp(
            bool(pkg_dict.get("private", False)), scalars.get("odkn_tlp")
        )
        if decision.quarantined:
            return None
        return dict(pkg_dict)

    @api_bp.route("/datasets/<dataset_id>/concept", methods=["GET"])
    def dataset_concept_endpoint(dataset_id: str) -> Any:
        t0 = time.monotonic()
        req_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        pkg_dict = _authorize_and_resolve_dataset(dataset_id)
        if pkg_dict is None:
            log_event(
                log,
                logging.INFO,
                "odkn_concept_denied_or_missing",
                run_id=req_id,
                dataset_id=dataset_id,
                duration_ms=(time.monotonic() - t0) * 1000.0,
                outcome="masked_404",
            )
            return _uniform_404(Response)

        cfg = load_odkn_config()
        store = SliceStore(cfg.storage_dir)
        real_id = str(pkg_dict["id"])
        md_bytes = store.read_concept_bytes(real_id)
        if md_bytes is None:
            return _uniform_404(Response)

        accept = str(request.headers.get("Accept") or "")
        if "application/json" in accept and "text/markdown" not in accept:
            latest = store.read_latest(real_id)
            payload = {
                "dataset_id": real_id,
                "concept_markdown": md_bytes.decode("utf-8"),
                "slice_sha256": latest.slice_sha256 if latest else "",
                "effective_tlp": latest.effective_tlp.value if latest else "TLP:CLEAR",
            }
            resp = Response(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                status=200,
                mimetype="application/json",
            )
        else:
            resp = Response(md_bytes, status=200, mimetype="text/markdown; charset=utf-8")

        link_hdr = _build_rfc8288_links(pkg_dict, cfg.site_url)
        if link_hdr:
            resp.headers["Link"] = link_hdr
        return _apply_no_store_headers(resp)

    @api_bp.route("/datasets/<dataset_id>/slice.tar.gz", methods=["GET"])
    def dataset_slice_endpoint(dataset_id: str) -> Any:
        t0 = time.monotonic()
        req_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        pkg_dict = _authorize_and_resolve_dataset(dataset_id)
        if pkg_dict is None:
            log_event(
                log,
                logging.INFO,
                "odkn_slice_denied_or_missing",
                run_id=req_id,
                dataset_id=dataset_id,
                duration_ms=(time.monotonic() - t0) * 1000.0,
                outcome="masked_404",
            )
            return _uniform_404(Response)

        cfg = load_odkn_config()
        store = SliceStore(cfg.storage_dir)
        real_id = str(pkg_dict["id"])
        tar_entry = store.read_slice_tarball(real_id)
        if tar_entry is None:
            return _uniform_404(Response)
        tar_bytes, slice_sha = tar_entry

        resp = Response(tar_bytes, status=200, mimetype="application/gzip")
        resp.headers["ETag"] = f'"{slice_sha}"'
        resp.headers["Content-Disposition"] = f'attachment; filename="{real_id}.slice.tar.gz"'
        link_hdr = _build_rfc8288_links(pkg_dict, cfg.site_url)
        if link_hdr:
            resp.headers["Link"] = link_hdr
        return _apply_no_store_headers(resp)

    return [well_known_bp, api_bp]
