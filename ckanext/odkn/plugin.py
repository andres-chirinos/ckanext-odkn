"""Main CKAN 2.11 SingletonPlugin (`odkn`) wiring interfaces, hooks, and HTTP Link headers."""

from __future__ import annotations

import re
from typing import Any

import ckan.plugins as plugins
import ckan.plugins.toolkit as tk

from ckanext.odkn.adapters.scheming import get_odkn_scalar_fields
from ckanext.odkn.blueprints.odkn_api import create_odkn_blueprints
from ckanext.odkn.cli import get_commands
from ckanext.odkn.domain.tlp import resolve_runtime_tlp
from ckanext.odkn.helpers import get_helpers
from ckanext.odkn.jobs.signer_worker import enqueue_materialize, enqueue_purge
from ckanext.odkn.logic.action import get_actions
from ckanext.odkn.logic.auth import get_auth_functions
from ckanext.odkn.logic.validators import get_validators
from ckanext.odkn.sdk import TLPLevel

_DATASET_HTML_ROUTE_RE = re.compile(r"^/dataset/([^/?#]+)$")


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
            from flask import request

            @flask_app.after_request
            def _inject_odkn_link_header(response: Any) -> Any:
                if request.method in ("GET", "HEAD") and response.status_code == 200:
                    m = _DATASET_HTML_ROUTE_RE.match(request.path or "")
                    if m:
                        slug_or_id = m.group(1)
                        if "." not in slug_or_id and slug_or_id not in ("new", "edit", "activity"):
                            link_val = (
                                f'</odkn/v1/datasets/{slug_or_id}/concept>; '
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
    def after_dataset_create(self, context: dict[str, Any], pkg_dict: dict[str, Any]) -> None:
        if context.get("_odkn_system_write"):
            return
        pkg_id = str(pkg_dict.get("id") or "")
        if pkg_id:
            enqueue_materialize(pkg_id)

    def after_dataset_update(self, context: dict[str, Any], pkg_dict: dict[str, Any]) -> None:
        if context.get("_odkn_system_write"):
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
        pkg_id = str(pkg_dict.get("id") or "")
        if pkg_id:
            enqueue_purge(pkg_id, reason="after_dataset_delete")

    # --- IResourceController ---
    def after_resource_create(self, context: dict[str, Any], resource: dict[str, Any]) -> None:
        pkg_id = str(resource.get("package_id") or "")
        if pkg_id:
            enqueue_materialize(pkg_id)

    def after_resource_update(self, context: dict[str, Any], resource: dict[str, Any]) -> None:
        pkg_id = str(resource.get("package_id") or "")
        if pkg_id:
            enqueue_materialize(pkg_id)

    def before_resource_delete(
        self,
        context: dict[str, Any],
        resource: dict[str, Any],
        resources: list[dict[str, Any]],
    ) -> None:
        pkg_id = str(resource.get("package_id") or "")
        if not pkg_id and resource.get("id"):
            try:
                r = tk.get_action("resource_show")(
                    {"ignore_auth": True}, {"id": resource["id"]}
                )
                pkg_id = str(r.get("package_id") or "")
            except Exception:
                pkg_id = ""
        if pkg_id:
            context["_odkn_deleted_pkg_id"] = pkg_id

    def after_resource_delete(
        self, context: dict[str, Any], resources: list[dict[str, Any]]
    ) -> None:
        pkg_id = str(context.get("_odkn_deleted_pkg_id") or "")
        if not pkg_id and resources:
            pkg_id = str(resources[0].get("package_id") or "")
        if pkg_id:
            enqueue_materialize(pkg_id)
