"""Opt-in CKAN 2.11 sibling plugin (`odkn_ingest`), loaded after `odkn` and `xloader`."""

from __future__ import annotations

from typing import Any

import ckan.plugins as plugins
import ckan.plugins.toolkit as tk

from ckanext.odkn.cli import odkn_cli
from ckanext.odkn.ingest.blueprints.admin_ui import create_ingest_admin_blueprint
from ckanext.odkn.ingest.cli import ingest_cli
from ckanext.odkn.ingest.helpers import get_helpers
from ckanext.odkn.ingest.logic.action import get_actions
from ckanext.odkn.ingest.logic.auth import get_auth_functions


class ODKNIngestPlugin(plugins.SingletonPlugin):
    """CKAN 2.11 opt-in plugin for selective ODKN catalog mirroring (`tracked`) and `forked` lineage."""

    plugins.implements(plugins.IConfigurer, inherit=True)
    plugins.implements(plugins.IConfigDeclaration, inherit=True)
    plugins.implements(plugins.IBlueprint, inherit=True)
    plugins.implements(plugins.IActions, inherit=True)
    plugins.implements(plugins.IAuthFunctions, inherit=True)
    plugins.implements(plugins.ITemplateHelpers, inherit=True)
    plugins.implements(plugins.IClick, inherit=True)

    # --- IConfigurer ---
    def update_config(self, config_: Any) -> None:
        tk.add_template_directory(config_, "templates")
        tk.add_public_directory(config_, "public")

    # --- IConfigDeclaration ---
    def declare_config_options(self, declaration: Any, key: Any) -> None:
        declaration.declare_bool(key.ckanext.odkn.ingest.allow_insecure_http, False).set_description(
            "Allow http:// upstream catalog URLs (strictly for local testing)."
        )
        declaration.declare_int(key.ckanext.odkn.ingest.max_sources, 25).set_description(
            "Maximum number of external ODKN catalog sources per portal."
        )
        declaration.declare_int(key.ckanext.odkn.ingest.max_items_per_source, 500).set_description(
            "Upper ceiling on `limit_count` per ingest source."
        )
        declaration.declare_int(key.ckanext.odkn.ingest.max_portal_items, 2000).set_description(
            "Global portal quota for active tracked mirrored datasets."
        )
        declaration.declare_int(key.ckanext.odkn.ingest.min_poll_minutes, 5).set_description(
            "Minimum allowed polling interval in minutes for scheduled sources."
        )
        declaration.declare_int(key.ckanext.odkn.ingest.http_connect_timeout_s, 10).set_description(
            "TCP connect timeout in seconds for upstream catalog requests."
        )
        declaration.declare_int(key.ckanext.odkn.ingest.http_read_timeout_s, 20).set_description(
            "HTTP read timeout in seconds for upstream catalog requests (capped at 30s)."
        )
        declaration.declare_int(key.ckanext.odkn.ingest.queue_wait_timeout_s, 300).set_description(
            "Lease timeout in seconds for queued ingest runs before expiry."
        )
        declaration.declare_int(key.ckanext.odkn.ingest.job_timeout_s, 300).set_description(
            "RQ job and running-lease timeout in seconds (capped at 900s)."
        )
        declaration.declare_bool(key.ckanext.odkn.ingest.sync_inline_jobs, False).set_description(
            "Execute ingest jobs inline synchronously (strictly for integration test suites)."
        )
        declaration.declare_int(key.ckanext.odkn.ingest.max_index_bytes, 16_777_216).set_description(
            "Maximum byte budget for a catalog index snapshot stored in PostgreSQL JSONB."
        )
        declaration.declare_int(key.ckanext.odkn.ingest.max_pack_bytes, 4_194_304).set_description(
            "Maximum byte size per concept pack JSON stored in PostgreSQL JSONB."
        )
        declaration.declare_int(key.ckanext.odkn.ingest.max_zip_indexed_entries, 200).set_description(
            "Default maximum ZIP internal paths/globs indexed per dataset (ceiling 500)."
        )
        declaration.declare(key.ckanext.odkn.ingest.churn_threshold_default, "0.25").set_description(
            "Default churn circuit breaker threshold (fraction of active tracked datasets removed)."
        )
        declaration.declare_int(
            key.ckanext.odkn.ingest.consecutive_transport_error_limit, 5
        ).set_description("Consecutive transport errors before aborting a sync run as stale.")
        declaration.declare(key.ckanext.odkn.ingest.mirror_data_mode, "auto").set_description(
            "Data mirroring mode for distributions: 'auto' (local FileStore copy with pointer fallback), 'local_copy', or 'pointer_only'."
        )
        declaration.declare_int(
            key.ckanext.odkn.ingest.max_resource_bytes, 26_214_400
        ).set_description("Maximum byte size per mirrored data resource stored in CKAN FileStore.")

    # --- IBlueprint ---
    def get_blueprint(self) -> list[Any]:
        return [create_ingest_admin_blueprint()]

    # --- IActions ---
    def get_actions(self) -> dict[str, Any]:
        return get_actions()

    # --- IAuthFunctions ---
    def get_auth_functions(self) -> dict[str, Any]:
        return get_auth_functions()

    # --- ITemplateHelpers ---
    def get_helpers(self) -> dict[str, Any]:
        return get_helpers()

    # --- IClick ---
    def get_commands(self) -> list[Any]:
        # Attach `ingest` idempotently onto root `odkn_cli` without duplicating the root Click group
        if "ingest" not in odkn_cli.commands:
            odkn_cli.add_command(ingest_cli)
        return []
