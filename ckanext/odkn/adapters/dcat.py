"""Built-in IODKNStandard adapter for `ckanext-dcat` (links + in-process JSON-LD snapshot)."""

from __future__ import annotations

from typing import Any

from ckanext.odkn.domain.models import ContractClaim, MetadataLink, SnapshotArtifact


class DCATODKNAdapter:
    """Emits DCAT-AP RDF links and optionally snapshots in-process JSON-LD via RDFSerializer."""

    def odkn_standard_id(self) -> str:
        return "dcat"

    def odkn_is_available(self) -> bool:
        try:
            import ckan.plugins as p

            return bool(p.plugin_loaded("dcat"))
        except Exception:
            return False

    def odkn_extract_contract_claims(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[ContractClaim]:
        return []

    def odkn_extract_metadata_links(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[MetadataLink]:
        site_url = str(context.get("odkn_site_url") or "https://portal.odkn.local").rstrip("/")
        pkg_id_or_name = str(pkg_dict.get("name") or pkg_dict.get("id") or "")
        if not pkg_id_or_name:
            return []
        return [
            MetadataLink(
                standard="dcat/3.0",
                href=f"{site_url}/dataset/{pkg_id_or_name}.jsonld",
                media_type="application/ld+json",
                rel="describedby",
                source_adapter="dcat",
            ),
            MetadataLink(
                standard="dcat/3.0",
                href=f"{site_url}/dataset/{pkg_id_or_name}.ttl",
                media_type="text/turtle",
                rel="describedby",
                source_adapter="dcat",
            ),
        ]

    def odkn_snapshot_artifacts(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[SnapshotArtifact]:
        if not bool(context.get("odkn_snapshot_dcat_jsonld", True)):
            return []
        try:
            from ckanext.dcat.processors import RDFSerializer

            serializer = RDFSerializer()
            serialized = serializer.serialize_dataset(pkg_dict, _format="jsonld")
            raw_bytes = (
                serialized.encode("utf-8") if isinstance(serialized, str) else bytes(serialized)
            )
            if not raw_bytes.endswith(b"\n"):
                raw_bytes += b"\n"
            return [
                SnapshotArtifact(
                    asset_name="dcat.jsonld",
                    standard="dcat/3.0",
                    media_type="application/ld+json",
                    raw_bytes=raw_bytes,
                    source_adapter="dcat",
                )
            ]
        except Exception:
            return []
