"""Optional duck-typed IODKNStandard adapter for `ckanext-openapiview` and `mjanez/ckanext-openapi`."""

from __future__ import annotations

from typing import Any

from ckanext.odkn.domain.models import ContractClaim, MetadataLink, SnapshotArtifact
from ckanext.odkn.sdk import parse_and_extract_contract
from ckanext.odkn.storage.filestore import read_uploaded_resource_bytes


class OpenAPIODKNAdapter:
    """Detects `openapi_view` resource views and `mjanez/ckanext-openapi` catalog endpoints."""

    def odkn_standard_id(self) -> str:
        return "openapi"

    def _plugins_state(self, context: dict[str, Any]) -> tuple[bool, bool]:
        override = context.get("odkn_openapi_plugins")
        if isinstance(override, tuple) and len(override) == 2:
            return bool(override[0]), bool(override[1])
        try:
            import ckan.plugins as p

            return bool(p.plugin_loaded("openapi_view")), bool(p.plugin_loaded("openapi"))
        except Exception:
            return False, False

    def odkn_is_available(self) -> bool:
        has_view, has_catalog = self._plugins_state({})
        return has_view or has_catalog

    def _resource_has_openapi_view(self, res_id: str, context: dict[str, Any]) -> bool:
        override_fn = context.get("odkn_resource_view_list_fn")
        views: list[Any] = []
        if callable(override_fn):
            views = list(override_fn(res_id) or [])
        else:
            try:
                import ckan.plugins.toolkit as tk

                fn = tk.get_action("resource_view_list")
                views = list(fn({"ignore_auth": True}, {"id": res_id}) or [])
            except Exception:
                views = []
        return any(
            isinstance(v, dict) and v.get("view_type") == "openapi_view" for v in views
        )

    def odkn_extract_contract_claims(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[ContractClaim]:
        return []

    def odkn_extract_metadata_links(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[MetadataLink]:
        has_view, has_catalog = self._plugins_state(context)
        max_bytes = int(context.get("odkn_max_contract_bytes") or 4_194_304)
        resolver = context.get("odkn_uploader_path_resolver")
        bytes_reader = context.get("odkn_uploader_bytes_reader")
        managed_types = context.get("odkn_managed_url_types")
        allow_remote = bool(context.get("odkn_allow_remote_uploader_fetch", True))
        site_url = str(context.get("odkn_site_url") or "https://portal.odkn.local").rstrip("/")
        links: list[MetadataLink] = []

        if has_view:
            for res in pkg_dict.get("resources") or []:
                if not isinstance(res, dict):
                    continue
                res_id = str(res.get("id") or "")
                if not res_id or not self._resource_has_openapi_view(res_id, context):
                    continue
                spec_ver = "openapi/3.1.0"
                read_kwargs: dict[str, Any] = {
                    "max_bytes": max_bytes,
                    "uploader_path_resolver": resolver,
                    "uploader_bytes_reader": bytes_reader,
                    "allow_remote_uploader_fetch": allow_remote,
                }
                if managed_types:
                    read_kwargs["managed_url_types"] = tuple(managed_types)
                raw = read_uploaded_resource_bytes(res, **read_kwargs)
                if raw is not None:
                    try:
                        std, _, parsed = parse_and_extract_contract(
                            raw,
                            f"datasets/{pkg_dict.get('id')}/{res_id}-openapi.json",
                            standard_hint="openapi/3.1.0",
                            max_bytes=max_bytes,
                        )
                        if isinstance(parsed, dict) and ("openapi" in parsed or "swagger" in parsed):
                            spec_ver = std
                    except ValueError:
                        pass
                href = str(res.get("url") or "").strip()
                if href:
                    links.append(
                        MetadataLink(
                            standard=spec_ver,
                            href=href,
                            media_type="application/json",
                            rel="service-desc",
                            source_adapter="openapi_view",
                        )
                    )

        if has_catalog:
            links.append(
                MetadataLink(
                    standard="openapi/3.0.0",
                    href=f"{site_url}/openapi/swagger.json",
                    media_type="application/json",
                    rel="service-desc",
                    source_adapter="openapi",
                )
            )
        return links

    def odkn_snapshot_artifacts(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[SnapshotArtifact]:
        return []
