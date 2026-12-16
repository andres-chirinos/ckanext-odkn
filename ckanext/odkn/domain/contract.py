"""Deterministic 4-level contract precedence, graph redaction, and OKF/ODKN rendering."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import yaml

from ckanext.odkn.domain.models import (
    ContractClaim,
    CrossDatasetRef,
    DriftDiagnostic,
    MetadataLink,
    ResolvedDatasetContract,
    SnapshotArtifact,
)
from ckanext.odkn.domain.tlp import tier_hint_for_tlp
from ckanext.odkn.sdk import (
    ContractField,
    TLPLevel,
    format_utc_now,
    render_schema_markdown,
    sanitize_markdown_ipi,
    sha256_bytes,
    tlp_rank,
)

_DATA_CONTRACT_PREFIXES = (
    "odcs/",
    "tableschema/",
    "jsonschema/",
    "avro/",
    "parquet/",
    "iceberg-rest/",
)
_SAFE_ID_RE = re.compile(r"[^a-z0-9._-]+")


def _normalize_https_uri(uri: str, fallback_base: str = "https://portal.odkn.local/") -> str:
    """Ensure URI uses https:// scheme where ODKN schemas mandate httpsUri."""
    cleaned = uri.strip()
    if cleaned.startswith("https://"):
        return cleaned
    if cleaned.startswith("http://"):
        return "https://" + cleaned[len("http://") :]
    base = fallback_base if fallback_base.startswith("https://") else "https://portal.odkn.local/"
    return base.rstrip("/") + "/" + cleaned.lstrip("/")


def _safe_resource_id(raw_id: str) -> str:
    cleaned = _SAFE_ID_RE.sub("-", raw_id.strip().lower()).strip(".-_")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"r-{cleaned}" if cleaned else "r-default"
    return cleaned[:64]


def build_tableschema_bytes(fields: Sequence[ContractField]) -> bytes:
    """Serialize normalized ContractField items into a Frictionless Table Schema JSON file."""
    schema_fields: list[dict[str, Any]] = []
    for f in fields:
        entry: dict[str, Any] = {
            "name": f.field,
            "type": f.raw_type or "string",
        }
        if f.description:
            clean_desc, _ = sanitize_markdown_ipi(f.description)
            if clean_desc:
                entry["description"] = clean_desc
        if f.field_format:
            entry["format"] = f.field_format
        if f.required:
            entry["constraints"] = {"required": True}
        schema_fields.append(entry)
    doc = {"fields": schema_fields}
    return (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")


def merge_contract_claims(
    pkg_id: str,
    claims: Sequence[ContractClaim],
) -> tuple[ResolvedDatasetContract, list[DriftDiagnostic]]:
    """Merge contract claims using strict 4-level priority (1=explicit_odcs .. 4=datastore).

    Lower-priority sources backfill missing fields or missing column descriptions only,
    never overwriting higher-priority declarations. Disagreements emit DriftDiagnostic items.
    """
    ordered = sorted(claims, key=lambda c: (c.precedence, c.resource_id, c.source_id))
    diagnostics: list[DriftDiagnostic] = []

    by_resource: dict[str, dict[str, tuple[ContractField, str, int]]] = {}
    local_assets: dict[str, bytes] = {}
    contract_entries: list[dict[str, Any]] = []
    seen_assets: set[str] = set()
    has_odcs = False

    for claim in ordered:
        if claim.standard.startswith("odcs/"):
            has_odcs = True

        res_key = claim.resource_id or "_dataset"
        res_fields = by_resource.setdefault(res_key, {})

        for fld in claim.fields:
            existing = res_fields.get(fld.field)
            if existing is None:
                res_fields[fld.field] = (fld, claim.source_id, claim.precedence)
                continue

            win_fld, win_source, win_prec = existing
            # Check for type or nullability disagreement
            norm_win_type = (win_fld.raw_type or "string").lower()
            norm_new_type = (fld.raw_type or "string").lower()
            if norm_win_type != norm_new_type:
                diagnostics.append(
                    DriftDiagnostic(
                        code="CONTRACT_TYPE_DRIFT",
                        resource_id=res_key,
                        field_name=fld.field,
                        winning_source=win_source,
                        conflicting_source=claim.source_id,
                        message=(
                            f"Field '{fld.field}' type '{fld.raw_type}' from {claim.source_id} "
                            f"differs from higher-priority '{win_fld.raw_type}' in {win_source}"
                        ),
                    )
                )
            elif win_fld.required != fld.required:
                diagnostics.append(
                    DriftDiagnostic(
                        code="CONTRACT_REQUIRED_DRIFT",
                        resource_id=res_key,
                        field_name=fld.field,
                        winning_source=win_source,
                        conflicting_source=claim.source_id,
                        message=(
                            f"Field '{fld.field}' required={fld.required} from {claim.source_id} "
                            f"differs from higher-priority required={win_fld.required} in {win_source}"
                        ),
                    )
                )

            # Backfill missing description from lower-priority claim without changing type/required
            if not win_fld.description and fld.description:
                merged_fld = ContractField(
                    contract_path=win_fld.contract_path,
                    resource=win_fld.resource,
                    field=win_fld.field,
                    raw_type=win_fld.raw_type,
                    required=win_fld.required,
                    description=fld.description,
                    field_format=win_fld.field_format or fld.field_format,
                )
                res_fields[fld.field] = (merged_fld, win_source, win_prec)

        # Record local data-category contract assets
        if claim.standard.startswith(_DATA_CONTRACT_PREFIXES):
            if claim.local_asset_name and claim.local_asset_bytes is not None:
                safe_name = _SAFE_ID_RE.sub("-", claim.local_asset_name.lower()).strip("-")
                rel_from_datasets = f"{pkg_id}/{safe_name}"
                bundle_rel = f"datasets/{rel_from_datasets}"
                if bundle_rel not in seen_assets:
                    seen_assets.add(bundle_rel)
                    local_assets[bundle_rel] = claim.local_asset_bytes
                    entry: dict[str, Any] = {
                        "standard": claim.standard,
                        "path": rel_from_datasets,
                        "sha256": sha256_bytes(claim.local_asset_bytes),
                        "format": claim.format_label,
                    }
                    if claim.remote_ref:
                        entry["ref"] = _normalize_https_uri(claim.remote_ref)
                    contract_entries.append(entry)

    fields_by_resource: dict[str, tuple[ContractField, ...]] = {}
    for res_key, fmap in sorted(by_resource.items()):
        merged_tuple = tuple(item[0] for item in fmap.values())
        fields_by_resource[res_key] = merged_tuple
        # Synthesize a local tableschema asset if a resource has merged fields but no local asset yet
        if merged_tuple and not any(res_key in k for k in local_assets) and not contract_entries:
            safe_res = _safe_resource_id(res_key)
            rel_from_datasets = f"{pkg_id}/{safe_res}-tableschema.json"
            bundle_rel = f"datasets/{rel_from_datasets}"
            ts_bytes = build_tableschema_bytes(merged_tuple)
            local_assets[bundle_rel] = ts_bytes
            rebound = tuple(
                ContractField(
                    contract_path=bundle_rel,
                    resource=f.resource,
                    field=f.field,
                    raw_type=f.raw_type,
                    required=f.required,
                    description=f.description,
                    field_format=f.field_format,
                )
                for f in merged_tuple
            )
            fields_by_resource[res_key] = rebound
            contract_entries.append(
                {
                    "standard": "tableschema/1.0",
                    "path": rel_from_datasets,
                    "sha256": sha256_bytes(ts_bytes),
                    "format": "JSON",
                }
            )

    return (
        ResolvedDatasetContract(
            fields_by_resource=fields_by_resource,
            contract_entries=tuple(contract_entries),
            local_assets=local_assets,
            has_odcs=has_odcs,
        ),
        diagnostics,
    )


DatasetLookupResult = tuple[TLPLevel, bool, str | None]


def sanitize_cross_dataset_refs(
    refs: Sequence[CrossDatasetRef],
    *,
    dataset_tlp: TLPLevel,
    dataset_org_id: str | None,
    portal_prefix: str,
    base_uri: str,
    lookup_dataset: Callable[[str], DatasetLookupResult | None] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[DriftDiagnostic]]:
    """Convert cross-dataset refs to URI/CURIEs and strip upward-TLP or cross-org private targets."""
    lineage_out: list[dict[str, Any]] = []
    relations_out: list[dict[str, Any]] = []
    diags: list[DriftDiagnostic] = []
    self_rank = tlp_rank(dataset_tlp.value)
    norm_base = _normalize_https_uri(base_uri)

    for ref in refs:
        raw_target = ref.target_ref.strip()
        if not raw_target:
            continue

        # Extract candidate dataset ID if local path, bare UUID/slug, CURIE, or portal URL
        target_pkg_key: str | None = None
        if raw_target.startswith(f"{portal_prefix}:datasets/"):
            target_pkg_key = raw_target.split("datasets/", 1)[1].split("#")[0]
        elif raw_target.startswith(norm_base.rstrip("/") + "/datasets/"):
            target_pkg_key = raw_target.split("/datasets/", 1)[1].split("#")[0].removesuffix(".md")
        elif "://" not in raw_target and ":" not in raw_target:
            target_pkg_key = raw_target.removeprefix("datasets/").removesuffix(".md")

        if target_pkg_key and lookup_dataset is not None:
            resolved = lookup_dataset(target_pkg_key)
            if resolved is None:
                # Unknown/nonexistent internal target -> strip fail-closed
                diags.append(
                    DriftDiagnostic(
                        code="REF_TARGET_UNKNOWN_STRIPPED",
                        resource_id="_dataset",
                        field_name=ref.kind,
                        winning_source="tlp_sanitizer",
                        conflicting_source=raw_target,
                        message=f"Stripped unresolvable internal dataset reference '{raw_target}'",
                    )
                )
                continue
            target_tlp, target_is_private, target_org_id = resolved
            if tlp_rank(target_tlp.value) > self_rank:
                diags.append(
                    DriftDiagnostic(
                        code="REF_HIGHER_TLP_STRIPPED",
                        resource_id="_dataset",
                        field_name=ref.kind,
                        winning_source="tlp_sanitizer",
                        conflicting_source=target_pkg_key,
                        message=(
                            f"Stripped upward-TLP reference to '{target_pkg_key}' "
                            f"({target_tlp.value} > {dataset_tlp.value})"
                        ),
                    )
                )
                continue
            if target_is_private and target_org_id != dataset_org_id:
                diags.append(
                    DriftDiagnostic(
                        code="REF_CROSS_ORG_PRIVATE_STRIPPED",
                        resource_id="_dataset",
                        field_name=ref.kind,
                        winning_source="tlp_sanitizer",
                        conflicting_source=target_pkg_key,
                        message="Stripped cross-organization private dataset reference",
                    )
                )
                continue
            canonical_ref = f"{portal_prefix}:datasets/{target_pkg_key}"
        elif raw_target.startswith(("https://", "http://")):
            canonical_ref = _normalize_https_uri(raw_target, norm_base)
        elif ":" in raw_target:
            canonical_ref = raw_target
        else:
            canonical_ref = f"{portal_prefix}:datasets/{raw_target.removeprefix('datasets/').removesuffix('.md')}"

        if ref.kind == "lineage":
            entry: dict[str, Any] = {
                "ref": canonical_ref,
                "relation": ref.predicate_or_relation or "prov:wasDerivedFrom",
            }
            if ref.sha256:
                sha_clean = ref.sha256.strip().lower()
                if len(sha_clean) == 64:
                    entry["sha256"] = sha_clean
            if ref.standard:
                entry["standard"] = ref.standard
            if ref.engine:
                entry["engine"] = ref.engine
            if ref.job:
                entry["job"] = ref.job
            if ref.repository:
                entry["repository"] = _normalize_https_uri(ref.repository, norm_base)
            lineage_out.append(entry)
        else:
            relations_out.append(
                {
                    "ref": canonical_ref,
                    "predicate": ref.predicate_or_relation or "skos:related",
                }
            )

    return lineage_out, relations_out, diags


def build_policy_sidecar(
    concept_id: str,
    tlp: TLPLevel,
    *,
    pdp_uri: str,
    has_personal_data: bool = False,
) -> dict[str, Any] | None:
    """Build Layer 3 .odkn/policy/<concept_id>.policy.json conforming to odkn-governance-hint.schema.json."""
    if tlp == TLPLevel.CLEAR and not has_personal_data:
        return None
    tier = tier_hint_for_tlp(tlp)
    doc: dict[str, Any] = {
        "schema_version": "0.3",
        "concept_id": concept_id,
        "authoritative": False,
        "access_tier_hint": tier,
        "client_guardrails": {
            "allow_external_llm_context": (tlp == TLPLevel.CLEAR and not has_personal_data),
            "has_personal_data": has_personal_data,
        },
    }
    if tier in ("L1", "L2", "L3"):
        doc["enforcement"] = {
            "pdp_uri": _normalize_https_uri(pdp_uri),
            "auth_schemes": ["bearer"],
            "challenge_contract": "rfc9110-401-rfc6585-428-rfc9457",
        }
    return doc


def build_access_sidecar(
    concept_id: str,
    metadata_links: Sequence[MetadataLink],
    *,
    fallback_base_uri: str = "https://portal.odkn.local/",
) -> dict[str, Any] | None:
    """Build Layer 2 .odkn/access/<concept_id>.access.json for live DataStore service endpoints."""
    service_links = [m for m in metadata_links if m.is_data_service]
    if not service_links:
        return None
    resources: list[dict[str, Any]] = []
    for idx, link in enumerate(service_links):
        rid = _safe_resource_id(link.resource_id or f"ds-{idx}")
        selector = link.resource_id or rid
        resources.append(
            {
                "id": rid,
                "access_kind": "data-service",
                "endpoint_uri": _normalize_https_uri(link.href, fallback_base_uri),
                "conforms_to": link.conforms_to or "ckan:action-api-3",
                "resource_selector": selector,
                "supported_formats": ["application/json", "text/csv"],
                "read_only": True,
                "connector_id": "ckan-datastore",
                "max_bytes_hint": 52_428_800,
            }
        )
    return {
        "schema_version": "0.4",
        "concept_id": concept_id,
        "resources": resources,
    }


def build_origin_sidecar(
    concept_id: str,
    uploaded_resources: Sequence[Mapping[str, Any]],
    *,
    verified_at: str | None = None,
    fallback_base_uri: str = "https://portal.odkn.local/",
) -> dict[str, Any] | None:
    """Build .odkn/origins/<concept_id>.origin.json for FileStore resources with known SHA-256."""
    ts = verified_at or format_utc_now()
    origins: list[dict[str, Any]] = []
    for res in uploaded_resources:
        sha = str(res.get("sha256") or "").strip().lower()
        href = str(res.get("download_url") or res.get("url") or "").strip()
        if len(sha) == 64 and href:
            origins.append(
                {
                    "origin_type": "rfc9421_http",
                    "target_ref": _normalize_https_uri(href, fallback_base_uri),
                    "subject_digest": sha,
                    "verified_at": ts,
                    "provider_id": "ckan-filestore",
                    "proof": {"resource_id": str(res.get("id") or "")},
                }
            )
    if not origins:
        return None
    return {
        "schema_version": "0.3",
        "concept_id": concept_id,
        "origins": origins,
    }


def render_root_index_markdown(
    *,
    title: str,
    description: str,
    base_uri: str,
    portal_prefix: str = "portal",
    tlp_ceiling: TLPLevel = TLPLevel.CLEAR,
    trust_policy: str = "signed-required",
    license_id: str = "CC-BY-4.0",
    did: str = "",
    dataset_links: Sequence[tuple[str, str]] = (),
) -> bytes:
    """Render root index.md with OKF v0.3 + x-odkn YAML frontmatter and LF line endings."""
    clean_title, _ = sanitize_markdown_ipi(title or "CKAN ODKN Catalog")
    clean_desc, _ = sanitize_markdown_ipi(
        description or "Open Data Knowledge Network bundle exported from CKAN."
    )
    norm_base = _normalize_https_uri(base_uri)
    if not norm_base.endswith("/"):
        norm_base += "/"

    x_odkn: dict[str, Any] = {
        "base_uri": norm_base,
        "prefixes": {
            portal_prefix: norm_base,
            "dcat": "http://www.w3.org/ns/dcat#",
            "skos": "http://www.w3.org/2004/02/skos/core#",
            "prov": "http://www.w3.org/ns/prov#",
        },
        "trust_policy": trust_policy,
        "tlp_ceiling": tlp_ceiling.value,
    }
    if did.strip():
        x_odkn["did"] = did.strip()

    fm = {
        "okf_version": "0.3",
        "title": clean_title,
        "description": clean_desc,
        "license": license_id or "CC-BY-4.0",
        "x-odkn": x_odkn,
    }
    fm_yaml = yaml.safe_dump(fm, sort_keys=False, allow_unicode=True).strip()
    lines = [
        "---",
        fm_yaml,
        "---",
        "",
        f"# {clean_title}",
        "",
        clean_desc,
        "",
    ]
    if dataset_links:
        lines.append("## Datasets")
        lines.append("")
        for ds_id, ds_title in sorted(dataset_links):
            safe_ds_title, _ = sanitize_markdown_ipi(ds_title or ds_id)
            lines.append(f"- [{safe_ds_title}](datasets/{ds_id}.md)")
        lines.append("")
    return "\n".join(lines).encode("utf-8")


def render_subdir_index_markdown(
    heading: str,
    items: Sequence[tuple[str, str]],
) -> bytes:
    """Render a subdirectory index.md WITHOUT YAML frontmatter (OKF v0.3 §8 rule)."""
    clean_heading, _ = sanitize_markdown_ipi(heading)
    lines = [f"# {clean_heading}", ""]
    for rel_link, label in sorted(items):
        clean_label, _ = sanitize_markdown_ipi(label or rel_link)
        lines.append(f"- [{clean_label}]({rel_link})")
    lines.append("")
    return "\n".join(lines).encode("utf-8")


def render_concept_markdown(
    *,
    pkg_id: str,
    title: str,
    notes: str,
    canonical_resource_uri: str,
    effective_tlp: TLPLevel,
    tags: Sequence[str],
    resolved_contract: ResolvedDatasetContract,
    distributions: Sequence[Mapping[str, Any]],
    metadata_links: Sequence[MetadataLink],
    snapshots: Sequence[SnapshotArtifact],
    lineage_entries: Sequence[Mapping[str, Any]],
    relation_entries: Sequence[Mapping[str, Any]],
    generated_at: str | None = None,
    license_id: str | None = None,
    publisher_name: str | None = None,
) -> tuple[bytes, dict[str, bytes], list[DriftDiagnostic]]:
    """Render datasets/<pkg_id>.md and collect all local assets referenced by path:."""
    ipi_diags: list[DriftDiagnostic] = []
    clean_title, scrubbed_title = sanitize_markdown_ipi(title or pkg_id)
    clean_notes, scrubbed_notes = sanitize_markdown_ipi(
        notes or f"Dataset {clean_title} managed in CKAN."
    )
    if scrubbed_title or scrubbed_notes:
        ipi_diags.append(
            DriftDiagnostic(
                code="IPI_MARKDOWN_SCRUBBED",
                resource_id="_dataset",
                field_name="notes" if scrubbed_notes else "title",
                winning_source="ipi_sanitizer",
                conflicting_source="ckan_package",
                message="Scrubbed HTML comments or hidden Unicode control characters before signing",
            )
        )

    # Build tags list with exactly one FIRST TLP 2.0 tag
    merged_tags: list[str] = [effective_tlp.value]
    for t in tags:
        clean_tag, _ = sanitize_markdown_ipi(str(t).strip())
        if clean_tag and not clean_tag.upper().startswith("TLP:") and clean_tag not in merged_tags:
            merged_tags.append(clean_tag)

    local_assets: dict[str, bytes] = dict(resolved_contract.local_assets)
    metadata_entries: list[dict[str, Any]] = []

    for snap in snapshots:
        safe_name = _SAFE_ID_RE.sub("-", snap.asset_name.lower()).strip("-")
        rel_from_datasets = f"{pkg_id}/{safe_name}"
        bundle_rel = f"datasets/{rel_from_datasets}"
        local_assets[bundle_rel] = snap.raw_bytes
        m_entry: dict[str, Any] = {
            "standard": snap.standard,
            "path": rel_from_datasets,
            "sha256": sha256_bytes(snap.raw_bytes),
            "source_adapter": snap.source_adapter,
        }
        if license_id:
            m_entry["license"] = license_id
        if publisher_name:
            m_entry["publisher"] = {"name": publisher_name}
        metadata_entries.append(m_entry)

    for mlink in metadata_links:
        if mlink.is_data_service:
            continue
        metadata_entries.append(
            {
                "standard": mlink.standard,
                "ref": _normalize_https_uri(mlink.href),
                "source_adapter": mlink.source_adapter,
            }
        )

    dist_entries: list[dict[str, Any]] = []
    for dist in distributions:
        href = str(dist.get("download_url") or dist.get("url") or "").strip()
        if not href:
            continue
        d_item: dict[str, Any] = {
            "ref": _normalize_https_uri(href),
            "media_type": str(dist.get("mimetype") or "application/octet-stream"),
            "format": str(dist.get("format") or "BIN").upper(),
        }
        size_val = dist.get("size")
        if isinstance(size_val, int) and size_val >= 0:
            d_item["byte_size"] = size_val
        sha_val = str(dist.get("sha256") or dist.get("hash") or "").strip().lower()
        if len(sha_val) == 64:
            d_item["sha256"] = sha_val
        dist_entries.append(d_item)

    x_odkn: dict[str, Any] = {
        "labels": {"pref_label": clean_title},
    }
    if metadata_entries:
        x_odkn["metadata"] = metadata_entries
    if dist_entries:
        x_odkn["distributions"] = dist_entries
    if resolved_contract.contract_entries:
        x_odkn["contracts"] = list(resolved_contract.contract_entries)
    if lineage_entries:
        x_odkn["lineage"] = list(lineage_entries)
    if relation_entries:
        x_odkn["relations"] = list(relation_entries)

    ts = generated_at or format_utc_now()
    norm_res_uri = _normalize_https_uri(canonical_resource_uri)
    frontmatter: dict[str, Any] = {
        "type": "Dataset",
        "resource": norm_res_uri,
        "status": "stable",
        "tags": merged_tags,
        "generated": {
            "at": ts,
            "by": "agent:ckanext-odkn",
        },
        "sources": [
            {
                "id": "ckan-source",
                "uri": norm_res_uri,
                "title": clean_title,
            }
        ],
        "x-odkn": x_odkn,
    }

    fm_yaml = yaml.safe_dump(frontmatter, sort_keys=False, allow_unicode=True).strip()
    body_parts = [
        "---",
        fm_yaml,
        "---",
        "",
        f"# {clean_title}",
        "",
        f"{clean_notes} [^ckan-source]",
        "",
        f"[^ckan-source]: {norm_res_uri}",
        "",
    ]

    all_fields: list[ContractField] = []
    for res_fields in resolved_contract.fields_by_resource.values():
        all_fields.extend(res_fields)
    if all_fields:
        schema_md = render_schema_markdown(all_fields, derived_notice=True).strip()
        if schema_md:
            body_parts.append(schema_md)
            body_parts.append("")

    raw_md = "\n".join(body_parts).encode("utf-8")
    return raw_md, local_assets, ipi_diags
