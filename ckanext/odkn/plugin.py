"""Main CKAN 2.11 SingletonPlugin (`odkn`) wiring interfaces, hooks, and HTTP Link headers."""

from __future__ import annotations

import re
from typing import Any

import ckan.plugins as plugins
import ckan.plugins.toolkit as tk

from ckanext.odkn.adapters.scheming import get_odkn_scalar_fields
from ckanext.odkn.blueprints.odkn_api import create_odkn_blueprints
from ckanext.odkn.cli import get_commands
from ckanext.odkn.domain.provenance import get_origin_mode, is_tracked_mirrored_package
from ckanext.odkn.domain.tlp import resolve_runtime_tlp
from ckanext.odkn.helpers import get_helpers
from ckanext.odkn.jobs.signer_worker import enqueue_materialize, enqueue_purge
from ckanext.odkn.logic.action import get_actions
from ckanext.odkn.logic.auth import get_auth_functions
from ckanext.odkn.logic.validators import get_validators
from ckanext.odkn.sdk import TLPLevel

_DATASET_HTML_ROUTE_RE = re.compile(r"^/dataset/([^/?#]+)$")


def _is_pkg_id_tracked_mirrored(pkg_id: str) -> bool:
    if not pkg_id:
        return False
    try:
        import ckan.model as model

        pkg = model.Package.get(pkg_id)
        if pkg is not None and hasattr(pkg, "extras") and isinstance(pkg.extras, dict):
            return str(pkg.extras.get("odkn_origin_mode") or "").strip().lower() == "mirrored"
    except Exception:
        pass
    return False


def _resolve_resource_pkg_id(resource: dict[str, Any]) -> str:
    pkg_id = str(resource.get("package_id") or "").strip()
    if pkg_id:
        return pkg_id
    res_id = str(resource.get("id") or "").strip()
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
        r = tk.get_action("resource_show")({"ignore_auth": True}, {"id": res_id})
        return str(r.get("package_id") or "").strip()
    except Exception:
        return ""


class ODKNPlugin(plugins.SingletonPlugin):
    """CKAN 2.11 plugin publishing verified ODKN v0.3 bundles and routing domain standards."""

    plugins.implements(plugins.IConfigurer, inherit=True)
    plugins.implements(plugins.IConfigDeclaration, inherit=True)
    plugins.implements(plugins.IBlueprint, inherit=True)
    plugins.implements(plugins.IActions, inherit=True)
    plugins.implements(plugins.IAuthFunctions, inherit=True)
    plugins.implements(plugins.IValidators, inherit=True)
    plugins.implements(plugins.IClick, inherit=True)
    plugins.implements(plugins.ITemplateHelpers, inherit=True)
    plugins.implements(plugins.IMiddleware, inherit=True)
    plugins.implements(plugins.IPackageController, inherit=True)
    plugins.implements(plugins.IResourceController, inherit=True)

    # --- IConfigurer ---
    def update_config(self, config_: Any) -> None:
        tk.add_template_directory(config_, "templates")

    # --- IConfigDeclaration ---
    def declare_config_options(self, declaration: Any, key: Any) -> None:
        declaration.declare(key.ckanext.odkn.base_uri, "").set_description(
            "Root x-odkn.base_uri emitted in ODKN index.md templates."
        )
        declaration.declare(key.ckanext.odkn.portal_prefix, "portal").set_description(
            "Compact CURIE prefix mapped to base_uri in root index.md."
        )
        declaration.declare(key.ckanext.odkn.did, "").set_description(
            "Optional did:webvh identifier declared in root index.md."
        )
        declaration.declare(key.ckanext.odkn.storage_dir, "").set_description(
            "Shared POSIX directory for immutable dataset slices and root templates."
        )
        declaration.declare(key.ckanext.odkn.static_clear_dir, "").set_description(
            "Shared POSIX directory for static TLP:CLEAR releases."
        )
        declaration.declare(key.ckanext.odkn.static_base_url, "").set_description(
            "Public URL for static TLP:CLEAR bundle advertised in /.well-known/odkn.json."
        )
        declaration.declare(key.ckanext.odkn.signing_key_path, "").set_description(
            "Path to 0400 Ed25519 PEM private key (worker container only)."
        )
        declaration.declare(key.ckanext.odkn.public_keys_json, "").set_description(
            "Path to JSON file listing active and grace-period Ed25519 public keys."
        )
        declaration.declare_int(key.ckanext.odkn.max_contract_bytes, 4_194_304).set_description(
            "Maximum byte size for local FileStore contract files read during synthesis."
        )
        declaration.declare_bool(key.ckanext.odkn.snapshot_dcat_jsonld, True).set_description(
            "Snapshot in-process ckanext-dcat JSON-LD into dataset slices when dcat is loaded."
        )
        declaration.declare_bool(key.ckanext.odkn.sync_inline_jobs, False).set_description(
            "Execute RQ jobs inline synchronously (strictly for integration test suites)."
        )
        declaration.declare(key.ckanext.odkn.managed_url_types, "upload s3 cloudstorage").set_description(
            "Space-separated resource url_type values treated as portal-managed uploads (FileStore, S3, CloudStorage)."
        )
        declaration.declare_bool(key.ckanext.odkn.allow_remote_uploader_fetch, True).set_description(
            "Allow bounded streaming reads via remote CKAN IUploader backends (S3/CloudStorage) when no local path exists."
        )
        declaration.declare(key.ckanext.odkn.opa_url, "").set_description(
            "Optional Open Policy Agent (OPA) base URL for reading declarative RLS/CLS policy descriptors."
        )
        declaration.declare(key.ckanext.odkn.opa_timeout_s, "5.0").set_description(
            "HTTP timeout in seconds when querying OPA for ODKN policy descriptors."
        )

    # --- IBlueprint ---
    def get_blueprint(self) -> list[Any]:
        return create_odkn_blueprints()

    # --- IActions ---
    def get_actions(self) -> dict[str, Any]:
        return get_actions()

    # --- IAuthFunctions ---
    def get_auth_functions(self) -> dict[str, Any]:
        return get_auth_functions()

    # --- IValidators ---
    def get_validators(self) -> dict[str, Any]:
        return get_validators()

    # --- IClick ---
    def get_commands(self) -> list[Any]:
        return get_commands()

    # --- ITemplateHelpers ---
    def get_helpers(self) -> dict[str, Any]:
        return get_helpers()

    # --- IMiddleware ---
    def make_middleware(self, app: Any, config: Any) -> Any:
        flask_app = getattr(app, "flask_app", app)
        if hasattr(flask_app, "after_request") and not getattr(
            flask_app, "_odkn_link_hook_registered", False
        ):
            from flask import g, request

            @flask_app.after_request
            def _inject_odkn_link_header(response: Any) -> Any:
                if request.method in ("GET", "HEAD") and response.status_code == 200:
                    m = _DATASET_HTML_ROUTE_RE.match(request.path or "")
                    if m:
                        slug_or_id = m.group(1)
                        if "." not in slug_or_id and slug_or_id not in ("new", "edit", "activity"):
                            view_target = getattr(g, "odkn_alternate_link_target", None)
                            if view_target is not None:
                                href = str(getattr(g, "odkn_alternate_link", "") or "").strip()
                            else:
                                href = f"/odkn/v1/datasets/{slug_or_id}/concept"
                            if href:
                                link_val = (
                                    f'<{href}>; '
                                    'rel="alternate"; type="text/markdown"'
                                )
                                existing = response.headers.get("Link")
                                response.headers["Link"] = (
                                    f"{existing}, {link_val}" if existing else link_val
                                )
                return response

            flask_app._odkn_link_hook_registered = True
        return app

    # --- IPackageController ---
    def before_dataset_index(self, pkg_dict: dict[str, Any]) -> dict[str, Any]:
        pkg_dict["extras_odkn_origin_mode"] = get_origin_mode(pkg_dict)
        return pkg_dict

    def before_dataset_view(self, pkg_dict: dict[str, Any]) -> dict[str, Any]:
        try:
            import flask

            if flask.has_request_context():
                pkg_id = str(pkg_dict.get("id") or pkg_dict.get("name") or "").strip()
                flask.g.odkn_alternate_link_target = pkg_id
                if is_tracked_mirrored_package(pkg_dict) or not pkg_id:
                    flask.g.odkn_alternate_link = ""
                else:
                    flask.g.odkn_alternate_link = f"/odkn/v1/datasets/{pkg_id}/concept"
        except Exception:
            pass
        return pkg_dict

    def after_dataset_create(self, context: dict[str, Any], pkg_dict: dict[str, Any]) -> None:
        if context.get("_odkn_system_write") or context.get("_odkn_ingest_internal"):
            return
        if is_tracked_mirrored_package(pkg_dict):
            return
        pkg_id = str(pkg_dict.get("id") or "")
        if pkg_id:
            enqueue_materialize(pkg_id)

    def after_dataset_update(self, context: dict[str, Any], pkg_dict: dict[str, Any]) -> None:
        if context.get("_odkn_system_write") or context.get("_odkn_ingest_internal"):
            return
        if is_tracked_mirrored_package(pkg_dict):
            return
        pkg_id = str(pkg_dict.get("id") or "")
        if not pkg_id:
            return
        if pkg_dict.get("state") == "deleted":
            enqueue_purge(pkg_id, reason="dataset_soft_deleted")
            return
        scalars = get_odkn_scalar_fields(pkg_dict)
        decision = resolve_runtime_tlp(
            bool(pkg_dict.get("private", False)), scalars.get("odkn_tlp")
        )
        if decision.effective_tlp != TLPLevel.CLEAR or decision.quarantined:
            enqueue_purge(pkg_id, reason="dataset_left_clear")
        enqueue_materialize(pkg_id)

    def after_dataset_delete(self, context: dict[str, Any], pkg_dict: dict[str, Any]) -> None:
        if context.get("_odkn_system_write") or context.get("_odkn_ingest_internal"):
            return
        if is_tracked_mirrored_package(pkg_dict):
            return
        pkg_id = str(pkg_dict.get("id") or "")
        if pkg_id:
            enqueue_purge(pkg_id, reason="after_dataset_delete")

    # --- IResourceController ---
    def after_resource_create(self, context: dict[str, Any], resource: dict[str, Any]) -> None:
        if context.get("_odkn_system_write") or context.get("_odkn_ingest_internal"):
            return
        pkg_id = _resolve_resource_pkg_id(resource)
        if pkg_id and not _is_pkg_id_tracked_mirrored(pkg_id):
            enqueue_materialize(pkg_id)

    def after_resource_update(self, context: dict[str, Any], resource: dict[str, Any]) -> None:
        if context.get("_odkn_system_write") or context.get("_odkn_ingest_internal"):
            return
        pkg_id = _resolve_resource_pkg_id(resource)
        if pkg_id and not _is_pkg_id_tracked_mirrored(pkg_id):
            enqueue_materialize(pkg_id)

    def before_resource_delete(
        self,
        context: dict[str, Any],
        resource: dict[str, Any],
        resources: list[dict[str, Any]],
    ) -> None:
        pkg_id = _resolve_resource_pkg_id(resource)
        if pkg_id:
            context["_odkn_deleted_pkg_id"] = pkg_id

    def after_resource_delete(
        self, context: dict[str, Any], resources: list[dict[str, Any]]
    ) -> None:
        if context.get("_odkn_system_write") or context.get("_odkn_ingest_internal"):
            return
        pkg_id = str(context.get("_odkn_deleted_pkg_id") or "")
        if not pkg_id and resources:
            pkg_id = _resolve_resource_pkg_id(resources[0])
        if pkg_id and not _is_pkg_id_tracked_mirrored(pkg_id):
            enqueue_materialize(pkg_id)
