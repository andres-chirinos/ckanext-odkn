"""`CatalogExportAdapter` for `odkn catalog export` v1.x catalogs (including `datos-bo`)."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import urllib.parse
from collections.abc import Mapping, Sequence
from typing import Any

from ckanext.odkn.ingest.adapters.http_client import (
    HTTPTransportError,
    SafeHTTPClient,
    validate_safe_rel_path,
)
from ckanext.odkn.ingest.domain.models import (
    CatalogIndexSnapshot,
    CatalogNodeRecord,
    ReferencedConceptSummary,
    UpstreamDistribution,
    VerifiedConceptPack,
)
from ckanext.odkn.ingest.domain.rules import is_cycle_reference
from ckanext.odkn.ingest.domain.zip_contract import extract_zip_index
from ckanext.odkn.sdk import (
    TLPLevel,
    parse_tlp,
    sanitize_markdown_ipi,
    verify_dsse_concept_envelopes,
)

EXPECTED_CATALOG_MAJOR = "1"
REQUIRED_TABLES = (
    "bundle_summaries",
    "catalog_nodes",
    "catalog_edges",
    "catalog_variables",
)
ALLOWED_NODE_STATUSES = frozenset({"stable", "active"})
MAX_REFERENCED_CONCEPTS = 100
MAX_REFERENCED_CONCEPTS_BYTES = 65_536


class CatalogExportError(RuntimeError):
    """Structured error raised during catalog discovery, parsing, or trust verification."""

    def __init__(self, message: str, *, code: str = "SCHEMA_ERROR", is_transport: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.is_transport = is_transport


def normalize_base_url(base_url: str) -> str:
    """Normalize a catalog `base_url`, preserving subpath prefixes (e.g. `/datos-bo`)."""
    parsed = urllib.parse.urlparse(base_url.strip())
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/")
    return urllib.parse.urlunparse((scheme, netloc, path, "", "", ""))


def _parse_ndjson_bytes(raw: bytes, label: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CatalogExportError(f"Invalid UTF-8 in {label}: {exc}") from exc
    for line_no, line in enumerate(text.splitlines(), 1):
        cleaned = line.strip()
        if not cleaned:
            continue
        try:
            obj = json.loads(cleaned)
        except json.JSONDecodeError as exc:
            raise CatalogExportError(f"Malformed JSON on {label}:{line_no}: {exc}") from exc
        if not isinstance(obj, dict):
            raise CatalogExportError(f"Expected JSON object on {label}:{line_no}")
        rows.append(obj)
    return rows


def _resolve_node_tlp(raw_node: Mapping[str, Any]) -> str | None:
    """Fail-closed TLP extraction: reject TLP:RED; allow missing TLP only when access_tier=='L0'."""
    explicit_candidates: list[str] = []
    if raw_node.get("tlp"):
        explicit_candidates.append(str(raw_node["tlp"]))
    if raw_node.get("odkn_tlp"):
        explicit_candidates.append(str(raw_node["odkn_tlp"]))
    raw_tags = raw_node.get("tags")
    if isinstance(raw_tags, list):
        for tag in raw_tags:
            t_str = str(tag or "").strip()
            if t_str.upper().startswith("TLP:"):
                explicit_candidates.append(t_str)

    if explicit_candidates:
        resolved_levels: list[str] = []
        for cand in explicit_candidates:
            canon, _, ok = parse_tlp(cand)
            if not ok or canon == TLPLevel.RED.value:
                return None
            if canon not in resolved_levels:
                resolved_levels.append(canon)
        if len(resolved_levels) != 1:
            return None
        return resolved_levels[0]

    # No explicit TLP tag: allow TLP:CLEAR strictly if access_tier_hint / access_tier is L0
    tier = str(raw_node.get("access_tier_hint") or raw_node.get("access_tier") or "").strip().upper()
    if tier == "L0":
        return TLPLevel.CLEAR.value
    return None


def _extract_publishers_for_node(
    raw_node: Mapping[str, Any],
    attributions: Mapping[str, Any],
    bundle_by_slug: Mapping[str, Mapping[str, Any]],
) -> tuple[str, ...]:
    pubs: list[str] = []

    def _add(val: Any) -> None:
        if isinstance(val, str):
            s = val.strip()
            if s and s not in pubs:
                pubs.append(s)
        elif isinstance(val, Mapping):
            for k in ("acronym", "short_name", "name", "title", "id"):
                if val.get(k):
                    _add(str(val[k]))

    for key in ("publishers", "publisher", "attribution_names"):
        v = raw_node.get(key)
        if isinstance(v, list):
            for elem in v:
                _add(elem)
        elif v is not None:
            _add(v)

    attr_ids: list[str] = []
    for k in ("attribution_ids", "attributions"):
        v = raw_node.get(k)
        if isinstance(v, list):
            for elem in v:
                if isinstance(elem, str):
                    attr_ids.append(elem)
                elif isinstance(elem, Mapping) and elem.get("attribution_id"):
                    attr_ids.append(str(elem["attribution_id"]))
                elif isinstance(elem, Mapping):
                    _add(elem)

    # Also check bundle summary attributions if node doesn't list them directly
    b_slug = str(raw_node.get("bundle_slug") or "")
    b_row = bundle_by_slug.get(b_slug)
    if b_row is not None:
        for k in ("publishers", "publisher"):
            bv = b_row.get(k)
            if isinstance(bv, list):
                for elem in bv:
                    _add(elem)
            elif bv is not None:
                _add(bv)
        for k in ("attribution_ids",):
            bv = b_row.get(k)
            if isinstance(bv, list):
                attr_ids.extend(str(x) for x in bv if x)

    for aid in attr_ids:
        a_obj = attributions.get(aid)
        if a_obj is not None:
            _add(a_obj)
        else:
            _add(aid)

    return tuple(pubs)


def _extract_tags_for_node(raw_node: Mapping[str, Any]) -> tuple[str, ...]:
    raw_tags = raw_node.get("tags")
    if not isinstance(raw_tags, list):
        return ()
    out: list[str] = []
    for t in raw_tags:
        s = str(t or "").strip()
        if s and not s.upper().startswith("TLP:") and s not in out:
            out.append(s)
    return tuple(out)


def parse_nodes_from_snapshot(snapshot_dict: Mapping[str, Any]) -> list[CatalogNodeRecord]:
    """Normalize `catalog_nodes` rows stored in `index_snapshot_json` into `CatalogNodeRecord`s."""
    norm_base = normalize_base_url(str(snapshot_dict.get("base_url") or ""))
    raw_nodes = snapshot_dict.get("nodes") or []
    raw_bundles = snapshot_dict.get("bundles") or []
    raw_attrs = snapshot_dict.get("attributions") or {}
    attributions: Mapping[str, Any] = raw_attrs if isinstance(raw_attrs, Mapping) else {}
    if isinstance(attributions.get("attributions"), Mapping):
        attributions = attributions["attributions"]

    bundle_by_slug: dict[str, Mapping[str, Any]] = {}
    for b in raw_bundles:
        if isinstance(b, Mapping) and b.get("bundle_slug"):
            bundle_by_slug[str(b["bundle_slug"])] = b

    records: list[CatalogNodeRecord] = []
    for row in raw_nodes:
        if not isinstance(row, Mapping):
            continue
        node_key = str(row.get("node_key") or "").strip()
        if not node_key:
            continue
        okf_type = str(row.get("okf_type") or row.get("type") or "").strip()
        bundle_slug = str(row.get("bundle_slug") or node_key.split(":", 1)[0]).strip()
        title = str(row.get("title") or row.get("pref_label") or node_key).strip()
        status = str(row.get("status") or "stable").strip().lower()
        tier = str(row.get("access_tier_hint") or row.get("access_tier") or "L0").strip().upper()
        resource_uri = str(row.get("resource") or row.get("canonical_uri") or "").strip()
        canonical_uri = resource_uri if resource_uri else f"{norm_base}#{node_key}"

        resolved_tlp = _resolve_node_tlp(row)
        tlp_str = resolved_tlp if resolved_tlp is not None else "INVALID"

        records.append(
            CatalogNodeRecord(
                node_key=node_key,
                bundle_slug=bundle_slug,
                okf_type=okf_type,
                title=title,
                canonical_uri=canonical_uri,
                tlp=tlp_str,
                status=status,
                access_tier_hint=tier,
                tags=_extract_tags_for_node(row),
                publishers=_extract_publishers_for_node(row, attributions, bundle_by_slug),
                doc_pack=str(row.get("doc_pack") or "").strip(),
                raw_node=dict(row),
            )
        )
    return records


def _lookup_doc_pack_sha256(manifest: Mapping[str, Any], pack_rel_path: str) -> str | None:
    packs = manifest.get("packs")
    if not isinstance(packs, Mapping):
        return None
    docs = packs.get("docs")
    if isinstance(docs, Mapping):
        entry = docs.get(pack_rel_path)
        if isinstance(entry, Mapping) and entry.get("sha256"):
            return str(entry["sha256"]).strip().lower()
        if isinstance(entry, str) and len(entry.strip()) == 64:
            return entry.strip().lower()
    elif isinstance(docs, list):
        for entry in docs:
            if not isinstance(entry, Mapping):
                continue
            cand = str(entry.get("path") or entry.get("file") or "").strip().lstrip("/")
            if cand == pack_rel_path and entry.get("sha256"):
                return str(entry["sha256"]).strip().lower()
    return None


def _extract_dsse_envelopes(pack_item: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    envelopes: list[Mapping[str, Any]] = []
    for key in ("attestations", "dsse_envelopes", "signatures"):
        val = pack_item.get(key)
        if isinstance(val, list):
            for entry in val:
                if isinstance(entry, Mapping):
                    envelopes.append(entry)
        elif isinstance(val, Mapping):
            envelopes.append(val)
    single_env = pack_item.get("envelope")
    if isinstance(single_env, Mapping):
        envelopes.append({"envelope": single_env})
    return envelopes


def _extract_raw_concept_bytes(pack_item: Mapping[str, Any]) -> bytes:
    for key in ("raw_markdown", "markdown_raw", "raw_bytes_utf8", "concept_markdown"):
        val = pack_item.get(key)
        if isinstance(val, str) and val:
            return val.encode("utf-8")
        if isinstance(val, (bytes, bytearray)) and val:
            return bytes(val)
    return b""


def _extract_distributions(pack_item: Mapping[str, Any]) -> tuple[UpstreamDistribution, ...]:
    raw_dists = pack_item.get("distributions")
    if not isinstance(raw_dists, list):
        x_odkn = pack_item.get("x-odkn")
        if isinstance(x_odkn, Mapping) and isinstance(x_odkn.get("distributions"), list):
            raw_dists = x_odkn["distributions"]
        else:
            raw_dists = []

    out: list[UpstreamDistribution] = []
    for d in raw_dists:
        if not isinstance(d, Mapping):
            continue
        ref_raw = str(d.get("ref") or d.get("url") or d.get("download_url") or "").strip() or None
        path_raw = str(d.get("path") or "").strip() or None
        media_type = str(d.get("media_type") or d.get("mimetype") or "application/octet-stream").strip()
        fmt = str(d.get("format") or "").strip().upper()
        if not fmt and ref_raw:
            lower_full = ref_raw.lower()
            lower_ref = lower_full.split("?", 1)[0]
            if lower_ref.endswith(".zip"):
                fmt = "ZIP"
            elif lower_ref.endswith(".csv") or "output=csv" in lower_full or "format=csv" in lower_full:
                fmt = "CSV"
            elif lower_ref.endswith(".tsv") or "output=tsv" in lower_full:
                fmt = "TSV"
            elif lower_ref.endswith(".parquet"):
                fmt = "PARQUET"
            elif lower_ref.endswith(".geojson"):
                fmt = "GEOJSON"
            elif lower_ref.endswith((".json", ".ndjson", ".jsonl")) or "output=json" in lower_full:
                fmt = "JSON"
            elif lower_ref.endswith(".xlsx") or "output=xlsx" in lower_full:
                fmt = "XLSX"
            elif lower_ref.endswith(".pdf") or "output=pdf" in lower_full:
                fmt = "PDF"
            elif lower_ref.endswith(".xml"):
                fmt = "XML"
            elif "csv" in media_type.lower():
                fmt = "CSV"
            elif "json" in media_type.lower():
                fmt = "JSON"
            elif "zip" in media_type.lower():
                fmt = "ZIP"
            else:
                fmt = "BIN"
        elif not fmt:
            fmt = "BIN"

        raw_size = d.get("byte_size") if d.get("byte_size") is not None else d.get("size")
        byte_size: int | None = None
        if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size >= 0:
            byte_size = raw_size
        elif isinstance(raw_size, str) and raw_size.isdigit():
            byte_size = int(raw_size)

        sha_raw = str(d.get("sha256") or d.get("hash") or "").strip().lower()
        sha256 = sha_raw if len(sha_raw) == 64 else None
        title = str(d.get("title") or d.get("name") or "").strip()

        out.append(
            UpstreamDistribution(
                ref=ref_raw,
                path=path_raw,
                media_type=media_type,
                format_label=fmt,
                byte_size=byte_size,
                sha256=sha256,
                title=title,
            )
        )
    return tuple(out)


def _extract_referenced_concepts(
    node_key: str,
    snapshot_dict: Mapping[str, Any],
) -> tuple[ReferencedConceptSummary, ...]:
    nodes_by_key: dict[str, CatalogNodeRecord] = {
        n.node_key: n for n in parse_nodes_from_snapshot(snapshot_dict)
    }
    raw_edges = snapshot_dict.get("edges") or []
    refs: list[ReferencedConceptSummary] = []
    seen: set[tuple[str, str]] = set()
    total_bytes = 2  # []

    for edge in raw_edges:
        if not isinstance(edge, Mapping):
            continue
        src = str(edge.get("source_node_key") or edge.get("source") or "").strip()
        tgt = str(edge.get("target_node_key") or edge.get("target") or "").strip()
        pred = str(edge.get("predicate") or edge.get("relation") or "dct:relation").strip()
        if src != node_key or not tgt or tgt == node_key:
            continue
        tgt_node = nodes_by_key.get(tgt)
        if tgt_node is None:
            continue
        if tgt_node.okf_type.lower() not in ("classification", "crosswalk", "view"):
            continue
        dedup_key = (tgt, pred)
        if dedup_key in seen:
            continue
        item = ReferencedConceptSummary(
            node_key=tgt_node.node_key,
            okf_type=tgt_node.okf_type,
            title=tgt_node.title,
            predicate=pred,
            canonical_uri=tgt_node.canonical_uri,
        )
        encoded_size = len(json.dumps(item.to_dict(), sort_keys=True).encode("utf-8")) + 2
        if len(refs) >= MAX_REFERENCED_CONCEPTS or (total_bytes + encoded_size) > MAX_REFERENCED_CONCEPTS_BYTES:
            break
        seen.add(dedup_key)
        refs.append(item)
        total_bytes += encoded_size

    return tuple(refs)


def compute_upstream_digest(
    *,
    manifest_entry_sha256: str,
    node_record: Mapping[str, Any],
    pack_item: Mapping[str, Any],
    attribution: Any,
) -> str:
    """Deterministic SHA-256 over manifest pack digest, node record, pack item, and attribution."""
    payload = {
        "manifest_entry_sha256": manifest_entry_sha256.strip().lower(),
        "node_record": node_record,
        "pack_item": pack_item,
        "attribution": attribution,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class CatalogExportAdapter:
    """Adapter consuming `odkn catalog export` v1.x catalogs over `SafeHTTPClient`."""

    def __init__(
        self,
        http_client: SafeHTTPClient,
        *,
        max_index_bytes: int = 16_777_216,
        max_pack_bytes: int = 4_194_304,
        max_zip_indexed_entries: int = 200,
        max_contract_bytes: int = 4_194_304,
    ) -> None:
        self._http = http_client
        self.max_index_bytes = max_index_bytes
        self.max_pack_bytes = max_pack_bytes
        self.max_zip_indexed_entries = max_zip_indexed_entries
        self.max_contract_bytes = max_contract_bytes

    def fetch_index(
        self,
        base_url: str,
        *,
        etag: str | None = None,
    ) -> CatalogIndexSnapshot | None:
        """Discover and fetch a SHA-256-verified catalog index snapshot (returns None on HTTP 304)."""
        norm_base = normalize_base_url(base_url)
        total_bytes = 0
        manifest_rel = "catalog_manifest.json"

        # Optional subpath-aware .well-known/odkn.json discovery (HTTP 404 falls back cleanly)
        try:
            wk = self._http.fetch_bytes(
                f"{norm_base}/.well-known/odkn.json",
                max_bytes=min(1_048_576, self.max_index_bytes),
                allow_404=True,
            )
            total_bytes += wk.bytes_fetched
            if wk.status_code == 200 and wk.raw_bytes:
                wk_doc = json.loads(wk.raw_bytes.decode("utf-8"))
                if isinstance(wk_doc, Mapping) and wk_doc.get("catalog_manifest"):
                    manifest_rel = validate_safe_rel_path(str(wk_doc["catalog_manifest"]))
        except HTTPTransportError as exc:
            raise CatalogExportError(
                f"Failed probing .well-known/odkn.json: {exc}",
                code="FETCH_ERROR",
                is_transport=exc.is_transport,
            ) from exc
        except (ValueError, json.JSONDecodeError):
            # Ignore non-JSON or unrecognized well-known files and fall back to catalog_manifest.json
            pass

        manifest_url = f"{norm_base}/{manifest_rel}"
        try:
            mf_res = self._http.fetch_bytes(
                manifest_url,
                max_bytes=min(4_194_304, self.max_index_bytes),
                etag=etag,
            )
        except HTTPTransportError as exc:
            raise CatalogExportError(
                f"Failed fetching {manifest_rel}: {exc}",
                code="FETCH_ERROR",
                is_transport=exc.is_transport,
            ) from exc

        if mf_res.status_code == 304:
            return None

        total_bytes += mf_res.bytes_fetched
        try:
            manifest = json.loads(mf_res.raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CatalogExportError(f"Invalid catalog_manifest.json: {exc}") from exc
        if not isinstance(manifest, dict):
            raise CatalogExportError("catalog_manifest.json must be a JSON object")

        fmt_ver = str(manifest.get("catalog_format_version") or "").strip()
        if fmt_ver.split(".", 1)[0] != EXPECTED_CATALOG_MAJOR:
            raise CatalogExportError(
                f"Unsupported catalog_format_version {fmt_ver!r}; expected {EXPECTED_CATALOG_MAJOR}.x"
            )

        tables_cfg = manifest.get("tables")
        if not isinstance(tables_cfg, Mapping):
            raise CatalogExportError("catalog_manifest.json missing 'tables' object")

        loaded_tables: dict[str, list[dict[str, Any]]] = {}
        for tbl_name in REQUIRED_TABLES:
            entry = tables_cfg.get(tbl_name)
            if not isinstance(entry, Mapping) or not entry.get("ndjson"):
                raise CatalogExportError(f"catalog_manifest.json missing table {tbl_name!r}")
            rel_path = validate_safe_rel_path(str(entry["ndjson"]))
            expected_sha = str(entry.get("sha256") or "").strip().lower()
            if len(expected_sha) != 64:
                raise CatalogExportError(
                    f"catalog_manifest.json table {tbl_name!r} missing 64-hex sha256"
                )
            remaining = self.max_index_bytes - total_bytes
            if remaining <= 0:
                raise CatalogExportError(
                    f"Catalog index exceeded max_index_bytes={self.max_index_bytes}"
                )
            try:
                tbl_res = self._http.fetch_bytes(
                    f"{norm_base}/{rel_path}",
                    max_bytes=remaining,
                    expected_sha256=expected_sha,
                )
            except HTTPTransportError as exc:
                raise CatalogExportError(
                    f"Failed fetching table {tbl_name}: {exc}",
                    code="FETCH_ERROR",
                    is_transport=exc.is_transport,
                ) from exc
            total_bytes += tbl_res.bytes_fetched
            loaded_tables[tbl_name] = _parse_ndjson_bytes(tbl_res.raw_bytes, rel_path)

        # Optional attributions_index.json (404 tolerated; verified when listed in manifest)
        attributions: dict[str, Any] = {}
        attr_rel = "attributions_index.json"
        attr_sha: str | None = None
        if isinstance(manifest.get("attributions_index"), Mapping):
            ai_cfg = manifest["attributions_index"]
            if ai_cfg.get("path"):
                attr_rel = validate_safe_rel_path(str(ai_cfg["path"]))
            if ai_cfg.get("sha256"):
                attr_sha = str(ai_cfg["sha256"]).strip().lower()

        remaining = self.max_index_bytes - total_bytes
        if remaining > 0:
            try:
                ai_res = self._http.fetch_bytes(
                    f"{norm_base}/{attr_rel}",
                    max_bytes=remaining,
                    expected_sha256=attr_sha,
                    allow_404=(attr_sha is None),
                )
                total_bytes += ai_res.bytes_fetched
                if ai_res.status_code == 200 and ai_res.raw_bytes:
                    parsed_ai = json.loads(ai_res.raw_bytes.decode("utf-8"))
                    if isinstance(parsed_ai, dict):
                        attributions = parsed_ai
            except HTTPTransportError as exc:
                if attr_sha is not None:
                    raise CatalogExportError(
                        f"Failed fetching pinned {attr_rel}: {exc}",
                        code="FETCH_ERROR",
                        is_transport=exc.is_transport,
                    ) from exc
            except (UnicodeDecodeError, json.JSONDecodeError):
                attributions = {}

        return CatalogIndexSnapshot(
            base_url=norm_base,
            catalog_format_version=fmt_ver,
            manifest_sha256=mf_res.sha256,
            manifest_etag=mf_res.etag,
            manifest=manifest,
            bundles=tuple(loaded_tables["bundle_summaries"]),
            nodes=tuple(loaded_tables["catalog_nodes"]),
            edges=tuple(loaded_tables["catalog_edges"]),
            variables=tuple(loaded_tables["catalog_variables"]),
            attributions=attributions,
            bytes_fetched=total_bytes,
        )

    def fetch_and_verify_concept_pack(
        self,
        snapshot_dict: Mapping[str, Any],
        node: CatalogNodeRecord,
        *,
        trust_mode: str,
        trusted_pubkeys: Sequence[Mapping[str, Any]],
        local_base_uri: str = "",
        local_did: str = "",
        pack_cache: dict[str, tuple[dict[str, Any], str]] | None = None,
        now: dt.datetime | None = None,
    ) -> VerifiedConceptPack:
        """Fetch shard pack via `node.doc_pack`, verify SHA-256 + DSSE (`ODKN-E007`), and normalize."""
        if node.status not in ALLOWED_NODE_STATUSES:
            raise CatalogExportError(
                f"Rejected concept {node.node_key!r} with unsupported status={node.status!r}",
                code="SCHEMA_ERROR",
            )
        if node.tlp == "INVALID" or node.tlp == TLPLevel.RED.value:
            raise CatalogExportError(
                f"Rejected concept {node.node_key!r}: TLP:RED or missing non-L0 TLP (fail-closed)",
                code="TRUST_ERROR",
            )

        norm_base = normalize_base_url(str(snapshot_dict.get("base_url") or ""))
        manifest = snapshot_dict.get("manifest")
        if not isinstance(manifest, Mapping):
            raise CatalogExportError("Index snapshot missing manifest object")
        if not node.doc_pack:
            raise CatalogExportError(f"Node {node.node_key!r} missing doc_pack shard reference")

        pack_rel = validate_safe_rel_path(node.doc_pack)
        expected_pack_sha = _lookup_doc_pack_sha256(manifest, pack_rel)
        if not expected_pack_sha or len(expected_pack_sha) != 64:
            raise CatalogExportError(
                f"doc_pack {pack_rel!r} is missing a pinned 64-hex SHA-256 in catalog_manifest.json",
                code="TRUST_ERROR",
            )

        bytes_fetched = 0
        if pack_cache is not None and pack_rel in pack_cache:
            pack_doc, pack_sha = pack_cache[pack_rel]
        else:
            try:
                p_res = self._http.fetch_bytes(
                    f"{norm_base}/{pack_rel}",
                    max_bytes=self.max_pack_bytes,
                    expected_sha256=expected_pack_sha,
                )
            except HTTPTransportError as exc:
                raise CatalogExportError(
                    f"Failed fetching pack shard {pack_rel}: {exc}",
                    code="FETCH_ERROR",
                    is_transport=exc.is_transport,
                ) from exc
            bytes_fetched = p_res.bytes_fetched
            try:
                parsed_pack = json.loads(p_res.raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise CatalogExportError(f"Invalid pack JSON {pack_rel}: {exc}") from exc
            if not isinstance(parsed_pack, dict):
                raise CatalogExportError(f"Pack shard {pack_rel} must be a JSON object")
            pack_doc = parsed_pack
            pack_sha = p_res.sha256
            if pack_cache is not None:
                pack_cache[pack_rel] = (pack_doc, pack_sha)

        items_map = pack_doc.get("items")
        if not isinstance(items_map, Mapping) or node.node_key not in items_map:
            raise CatalogExportError(
                f"Pack shard {pack_rel} does not contain item {node.node_key!r}"
            )
        pack_item = items_map[node.node_key]
        if not isinstance(pack_item, Mapping):
            raise CatalogExportError(f"Pack item {node.node_key!r} must be a JSON object")

        # Cycle prevention (origin_uri and x-odkn.lineage[])
        raw_lineage = pack_item.get("lineage")
        if not isinstance(raw_lineage, list):
            x_odkn = pack_item.get("x-odkn")
            raw_lineage = x_odkn.get("lineage") if isinstance(x_odkn, Mapping) else []
        lineage_list = [dict(e) for e in (raw_lineage or []) if isinstance(e, Mapping)]

        if is_cycle_reference(
            node.canonical_uri,
            lineage_list,
            local_base_uri=local_base_uri,
            local_did=local_did,
        ):
            raise CatalogExportError(
                f"Self-mirroring cycle detected for concept {node.node_key!r}",
                code="CYCLE_ERROR",
            )

        # Per-concept cryptographic trust verification (ODKN-E007 always fail-closed)
        envelopes = _extract_dsse_envelopes(pack_item)
        verified_kid: str | None = None
        if envelopes:
            raw_concept_bytes = _extract_raw_concept_bytes(pack_item)
            ver = verify_dsse_concept_envelopes(
                envelopes,
                raw_concept_bytes,
                trusted_pubkeys,
                now=now,
            )
            if not ver.verified:
                raise CatalogExportError(
                    f"ODKN-E007 DSSE verification failed for {node.node_key!r}: {ver.reason}",
                    code="ODKN-E007",
                )
            upstream_trust_status = "dsse_verified"
            verified_kid = ver.kid
        else:
            mode_clean = trust_mode.strip().lower()
            if mode_clean == "dsse_verified":
                raise CatalogExportError(
                    f"Concept {node.node_key!r} has no DSSE attestation and trust_mode='dsse_verified'",
                    code="TRUST_ERROR",
                )
            if mode_clean != "https_manifest_pinned":
                raise CatalogExportError(
                    f"Unsupported trust_mode {trust_mode!r}",
                    code="TRUST_ERROR",
                )
            upstream_trust_status = "unsigned_https"

        # Sanitize text fields with sdk.sanitize_markdown_ipi()
        raw_title = str(pack_item.get("title") or node.title or node.node_key)
        raw_desc = str(
            pack_item.get("description")
            or pack_item.get("summary")
            or pack_item.get("body_markdown")
            or pack_item.get("markdown")
            or ""
        )
        try:
            clean_title, _ = sanitize_markdown_ipi(raw_title)
            clean_desc, _ = sanitize_markdown_ipi(raw_desc)
        except ValueError as exc:
            raise CatalogExportError(
                f"IPI sanitization rejected content in {node.node_key!r}: {exc}",
                code="TRUST_ERROR",
            ) from exc

        license_id = str(pack_item.get("license") or node.raw_node.get("license") or "CC-BY-4.0").strip()
        distributions = _extract_distributions(pack_item)

        # Dataset-level ZIP index from pack contracts + catalog_variables (0 ZIP bytes fetched)
        raw_vars = snapshot_dict.get("variables") or []
        node_vars = [
            v
            for v in raw_vars
            if isinstance(v, Mapping)
            and str(v.get("node_key") or v.get("dataset_key") or "").strip() == node.node_key
        ]
        zip_index = extract_zip_index(
            pack_item,
            node_variables=node_vars,
            max_entries=self.max_zip_indexed_entries,
            max_contract_bytes=self.max_contract_bytes,
        )
        referenced_concepts = _extract_referenced_concepts(node.node_key, snapshot_dict)

        raw_attrs = snapshot_dict.get("attributions") or {}
        attr_payload = (
            {
                aid: raw_attrs.get(aid)
                for aid in (node.raw_node.get("attribution_ids") or [])
                if isinstance(raw_attrs, Mapping) and aid in raw_attrs
            }
            if isinstance(raw_attrs, Mapping)
            else {}
        )
        upstream_digest = compute_upstream_digest(
            manifest_entry_sha256=pack_sha,
            node_record=node.raw_node,
            pack_item=pack_item,
            attribution=attr_payload,
        )

        # Enforce max_pack_bytes ceiling on serialized raw_pack stored in PostgreSQL JSONB
        pack_item_dict = dict(pack_item)
        if len(json.dumps(pack_item_dict, sort_keys=True).encode("utf-8")) > self.max_pack_bytes:
            raise CatalogExportError(
                f"Pack item {node.node_key!r} exceeds max_pack_bytes={self.max_pack_bytes}",
                code="SCHEMA_ERROR",
            )

        return VerifiedConceptPack(
            node=node,
            upstream_digest=upstream_digest,
            upstream_tlp=node.tlp,
            upstream_trust_status=upstream_trust_status,
            title=clean_title,
            description=clean_desc,
            license_id=license_id,
            tags=node.tags,
            distributions=distributions,
            lineage=tuple(lineage_list),
            raw_pack=pack_item_dict,
            zip_index=zip_index,
            referenced_concepts=referenced_concepts,
            verified_kid=verified_kid,
            bytes_fetched=bytes_fetched,
        )
