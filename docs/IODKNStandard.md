# Authoring `IODKNStandard` Plugins

`ckanext-odkn` exposes `ckanext.odkn.interfaces.IODKNStandard` so third-party CKAN extensions (such as `ckanext-spatial`, `ckanext-csvtocsvw`, `ckanext-harvest`, or custom institutional plugins) can register domain-specific contracts, metadata links, and declarative snapshots.

## Interface Contract

```python
import ckan.plugins as plugins
from ckanext.odkn.domain.models import ContractClaim, MetadataLink, SnapshotArtifact
from ckanext.odkn.interfaces import IODKNStandard


class CustomSpatialODKNPlugin(plugins.SingletonPlugin):
    plugins.implements(IODKNStandard, inherit=True)

    def odkn_standard_id(self) -> str:
        return "spatial_iso19139"

    def odkn_is_available(self) -> bool:
        return plugins.plugin_loaded("spatial_metadata")

    def odkn_extract_contract_claims(
        self, pkg_dict: dict, context: dict
    ) -> list[ContractClaim]:
        return []

    def odkn_extract_metadata_links(
        self, pkg_dict: dict, context: dict
    ) -> list[MetadataLink]:
        pkg_id = pkg_dict.get("id")
        site_url = context.get("odkn_site_url", "").rstrip("/")
        return [
            MetadataLink(
                standard="iso19139/2007",
                href=f"{site_url}/dataset/{pkg_id}.xml",
                media_type="application/xml",
                rel="describedby",
                source_adapter="spatial_iso19139",
            )
        ]

    def odkn_snapshot_artifacts(
        self, pkg_dict: dict, context: dict
    ) -> list[SnapshotArtifact]:
        return []
```

## Plugin Load Order & Override Precedence

1. Always declare `plugins.implements(IODKNStandard, inherit=True)` so future optional methods on `IODKNStandard` degrade safely.
2. Load your plugin **after** `odkn` in `ckan.plugins`:
   ```ini
   ckan.plugins = envvars image_view text_view datastore xloader dcat scheming_datasets odkn my_spatial_odkn
   ```
3. If your plugin returns an `odkn_standard_id()` matching one of the built-in providers (`dcat`, `scheming`, `datastore`, `validation`, `openapi`), `StandardAdapterRegistry` replaces the built-in provider and emits an `odkn_standard_override` structured log event.
4. Every provider method runs inside an isolated fault boundary in `StandardAdapterRegistry.collect_for_dataset`: unhandled exceptions log `odkn_adapter_failed` (`outcome: "degraded"`) without aborting dataset slice publication.
