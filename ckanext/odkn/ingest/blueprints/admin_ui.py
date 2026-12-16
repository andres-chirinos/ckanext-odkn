"""Thin sysadmin Jinja blueprint at `/ckan-admin/odkn-ingest/*` with CSRF and `no-store`."""

from __future__ import annotations

import json
from typing import Any

from flask import Blueprint, redirect, request, url_for

from ckanext.odkn.ingest.jobs.worker import read_last_tick_at


def _build_ctx() -> dict[str, Any]:
    import ckan.plugins.toolkit as tk

    return {
        "user": str(getattr(tk.g, "user", "") or ""),
        "auth_user_obj": getattr(tk.g, "userobj", None),
    }


def _require_sysadmin() -> Any:
    import ckan.authz as authz
    import ckan.plugins.toolkit as tk

    username = str(getattr(tk.g, "user", "") or "")
    if not username or not authz.is_sysadmin(username):
        return tk.abort(403, "Sysadmin privileges required")
    return None


def _parse_json_field(raw: str | None, default: Any) -> Any:
    text = str(raw or "").strip()
    if not text:
        return default
    return json.loads(text)


def create_ingest_admin_blueprint() -> Blueprint:
    bp = Blueprint("odkn_ingest_admin", __name__, url_prefix="/ckan-admin/odkn-ingest")

    @bp.before_request
    def _guard_sysadmin() -> Any:
        return _require_sysadmin()

    @bp.after_request
    def _no_store_headers(response: Any) -> Any:
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Pragma"] = "no-cache"
        response.headers["Vary"] = "Cookie, Authorization"
        return response

    @bp.route("/", methods=["GET"])
    def index() -> Any:
        import ckan.plugins.toolkit as tk

        ctx = _build_ctx()
        sources = tk.get_action("odkn_ingest_source_list")(dict(ctx), {"include_disabled": True})
        return tk.render(
            "odkn_ingest/index.html",
            extra_vars={
                "sources": sources,
                "last_tick_at": read_last_tick_at(),
            },
        )

    @bp.route("/sources/new", methods=["GET"])
    def source_new() -> Any:
        import ckan.plugins.toolkit as tk

        ctx = _build_ctx()
        orgs = tk.get_action("organization_list_for_user")(dict(ctx), {"permission": "create_dataset"})
        return tk.render(
            "odkn_ingest/source_form.html",
            extra_vars={"source": None, "organizations": orgs, "errors": {}},
        )

    @bp.route("/sources", methods=["POST"])
    def source_create() -> Any:
        import ckan.plugins.toolkit as tk

        ctx = _build_ctx()
        form = request.form
        try:
            payload: dict[str, Any] = {
                "slug": form.get("slug", ""),
                "title": form.get("title", ""),
                "base_url": form.get("base_url", ""),
                "target_org_id": form.get("target_org_id", ""),
                "trust_mode": form.get("trust_mode", "dsse_verified"),
                "trusted_pubkeys_json": _parse_json_field(form.get("trusted_pubkeys_json"), []),
                "selection_rules_json": _parse_json_field(form.get("selection_rules_json"), {}),
                "limit_count": int(form.get("limit_count") or 50),
                "schedule_preset": form.get("schedule_preset", "manual"),
                "poll_interval_minutes": form.get("poll_interval_minutes") or None,
                "default_tlp_override": form.get("default_tlp_override") or None,
            }
            created = tk.get_action("odkn_ingest_source_create")(dict(ctx), payload)
            tk.h.flash_success(f"Catálogo '{created['slug']}' registrado.")
            return redirect(url_for("odkn_ingest_admin.source_detail", slug=created["slug"]))
        except (tk.ValidationError, json.JSONDecodeError, ValueError) as exc:
            orgs = tk.get_action("organization_list_for_user")(
                dict(ctx), {"permission": "create_dataset"}
            )
            err_dict = getattr(exc, "error_dict", {"form": [str(exc)]})
            return tk.render(
                "odkn_ingest/source_form.html",
                extra_vars={"source": dict(form), "organizations": orgs, "errors": err_dict},
            )

    @bp.route("/sources/<slug>", methods=["GET"])
    def source_detail(slug: str) -> Any:
        import ckan.plugins.toolkit as tk

        ctx = _build_ctx()
        source = tk.get_action("odkn_ingest_source_show")(dict(ctx), {"slug": slug})
        items_res = tk.get_action("odkn_ingest_item_list")(
            dict(ctx), {"source_id": source["id"], "limit": 200}
        )
        runs = tk.get_action("odkn_ingest_run_list")(
            dict(ctx), {"source_id": source["id"], "limit": 25}
        )
        orgs = tk.get_action("organization_list_for_user")(dict(ctx), {"permission": "create_dataset"})
        return tk.render(
            "odkn_ingest/source_detail.html",
            extra_vars={
                "source": source,
                "items": items_res["results"],
                "runs": runs,
                "organizations": orgs,
                "rules_json_str": json.dumps(source.get("selection_rules_json") or {}, indent=2),
                "pubkeys_json_str": json.dumps(source.get("trusted_pubkeys_json") or [], indent=2),
            },
        )

    @bp.route("/sources/<slug>/edit", methods=["POST"])
    def source_edit(slug: str) -> Any:
        import ckan.plugins.toolkit as tk

        ctx = _build_ctx()
        form = request.form
        try:
            payload: dict[str, Any] = {
                "slug": slug,
                "title": form.get("title", ""),
                "target_org_id": form.get("target_org_id", ""),
                "trust_mode": form.get("trust_mode", "dsse_verified"),
                "trusted_pubkeys_json": _parse_json_field(form.get("trusted_pubkeys_json"), []),
                "selection_rules_json": _parse_json_field(form.get("selection_rules_json"), {}),
                "limit_count": int(form.get("limit_count") or 50),
                "schedule_preset": form.get("schedule_preset", "manual"),
                "poll_interval_minutes": form.get("poll_interval_minutes") or None,
                "default_tlp_override": form.get("default_tlp_override") or None,
                "enabled": form.get("enabled") in ("on", "true", "1", "yes"),
            }
            tk.get_action("odkn_ingest_source_update")(dict(ctx), payload)
            tk.h.flash_success("Configuración actualizada.")
        except (tk.ValidationError, json.JSONDecodeError, ValueError) as exc:
            tk.h.flash_error(str(exc))
        return redirect(url_for("odkn_ingest_admin.source_detail", slug=slug))

    @bp.route("/sources/<slug>/refresh", methods=["POST"])
    def source_refresh(slug: str) -> Any:
        import ckan.plugins.toolkit as tk

        ctx = _build_ctx()
        try:
            res = tk.get_action("odkn_ingest_source_refresh_index")(dict(ctx), {"slug": slug})
            tk.h.flash_success(f"Refresco de índice encolado (run_id={res['run_id']}).")
        except tk.ValidationError as exc:
            tk.h.flash_error(str(exc))
        return redirect(url_for("odkn_ingest_admin.source_detail", slug=slug))

    @bp.route("/sources/<slug>/preview", methods=["POST"])
    def source_preview(slug: str) -> Any:
        import ckan.plugins.toolkit as tk

        ctx = _build_ctx()
        form = request.form
        try:
            payload: dict[str, Any] = {"slug": slug}
            if form.get("selection_rules_json"):
                payload["selection_rules_json"] = _parse_json_field(
                    form.get("selection_rules_json"), {}
                )
            if form.get("limit_count"):
                payload["limit_count"] = int(form["limit_count"])
            preview_data = tk.get_action("odkn_ingest_source_preview")(dict(ctx), payload)
            source = tk.get_action("odkn_ingest_source_show")(dict(ctx), {"slug": slug})
            return tk.render(
                "odkn_ingest/preview.html",
                extra_vars={"source": source, "preview": preview_data},
            )
        except (tk.ValidationError, json.JSONDecodeError, ValueError) as exc:
            tk.h.flash_error(str(exc))
            return redirect(url_for("odkn_ingest_admin.source_detail", slug=slug))

    @bp.route("/sources/<slug>/sync", methods=["POST"])
    def source_sync(slug: str) -> Any:
        import ckan.plugins.toolkit as tk

        ctx = _build_ctx()
        try:
            dry_run = request.form.get("dry_run") in ("true", "1", "on")
            res = tk.get_action("odkn_ingest_source_sync")(
                dict(ctx), {"slug": slug, "dry_run": dry_run}
            )
            tk.h.flash_success(f"Sincronización encolada (run_id={res['run_id']}).")
        except tk.ValidationError as exc:
            tk.h.flash_error(str(exc))
        return redirect(url_for("odkn_ingest_admin.source_detail", slug=slug))

    @bp.route("/sources/<slug>/prune/approve", methods=["POST"])
    def source_approve_prune(slug: str) -> Any:
        import ckan.plugins.toolkit as tk

        ctx = _build_ctx()
        run_id = str(request.form.get("run_id") or "").strip()
        try:
            res = tk.get_action("odkn_ingest_source_approve_prune")(
                dict(ctx), {"slug": slug, "run_id": run_id}
            )
            tk.h.flash_success(f"Poda aprobada (run_id={res['run_id']}).")
        except tk.ValidationError as exc:
            tk.h.flash_error(str(exc))
        return redirect(url_for("odkn_ingest_admin.source_detail", slug=slug))

    @bp.route("/sources/<slug>/delete", methods=["POST"])
    def source_delete(slug: str) -> Any:
        import ckan.plugins.toolkit as tk

        ctx = _build_ctx()
        purge = request.form.get("purge") in ("true", "1", "on")
        try:
            res = tk.get_action("odkn_ingest_source_delete")(
                dict(ctx), {"slug": slug, "purge": purge}
            )
            tk.h.flash_success(
                f"Catálogo '{slug}' eliminado (tracked purgados={res['purged_tracked']}, forks conservados={res['preserved_forked']})."
            )
            return redirect(url_for("odkn_ingest_admin.index"))
        except tk.ValidationError as exc:
            tk.h.flash_error(str(exc))
            return redirect(url_for("odkn_ingest_admin.source_detail", slug=slug))

    @bp.route("/items/<item_id>/override", methods=["POST"])
    def item_override(item_id: str) -> Any:
        import ckan.plugins.toolkit as tk

        ctx = _build_ctx()
        form = request.form
        try:
            payload: dict[str, Any] = {"id": item_id}
            if "local_org_override" in form:
                payload["local_org_override"] = form.get("local_org_override") or None
            if "local_tlp_override" in form:
                payload["local_tlp_override"] = form.get("local_tlp_override") or None
            tk.get_action("odkn_ingest_item_override_update")(dict(ctx), payload)
            tk.h.flash_success("Política local del dataset actualizada.")
        except (tk.ValidationError, tk.NotAuthorized) as exc:
            tk.h.flash_error(str(exc))
        return redirect(request.referrer or url_for("odkn_ingest_admin.index"))

    @bp.route("/items/<item_id>/fork", methods=["POST"])
    def item_fork(item_id: str) -> Any:
        import ckan.plugins.toolkit as tk

        ctx = _build_ctx()
        form = request.form
        process = {
            k: str(form.get(k) or "").strip()
            for k in ("standard", "engine", "job", "repository")
            if str(form.get(k) or "").strip()
        }
        try:
            res = tk.get_action("odkn_ingest_item_fork")(
                dict(ctx), {"id": item_id, "process": process}
            )
            tk.h.flash_success(f"Dataset bifurcado a modo 'forked' ({res['package_name']}).")
        except (tk.ValidationError, tk.NotAuthorized) as exc:
            tk.h.flash_error(str(exc))
        return redirect(request.referrer or url_for("odkn_ingest_admin.index"))

    return bp
