"""Bounded dataset-level ZIP contract & variable path indexer (0 bytes downloaded from ZIPs)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ckanext.odkn.ingest.domain.models import ZipIndexEntry, ZipIndexSummary
from ckanext.odkn.sdk import parse_and_extract_contract

MAX_ZIP_INDEX_CEILING = 500


def _infer_format_from_path(path: str, explicit: str = "") -> str:
    if explicit.strip():
        return explicit.strip().upper()
    lower = path.lower()
    for ext, label in (
        (".csv", "CSV"),
        (".tsv", "TSV"),
        (".parquet", "PARQUET"),
        (".json", "JSON"),
        (".geojson", "GEOJSON"),
        (".xlsx", "XLSX"),
        (".xls", "XLS"),
        (".zip", "ZIP"),
    ):
        if lower.endswith(ext):
            return label
    return ""


def _add_entry(
    collected: dict[str, ZipIndexEntry],
    path: str,
    *,
    source: str,
    format_label: str = "",
    field_names: Sequence[str] = (),
) -> None:
    clean = path.strip().lstrip("/")
    if not clean:
        return
    clean_fields = tuple(dict.fromkeys(str(f).strip() for f in field_names if str(f).strip()))
    fmt = _infer_format_from_path(clean, format_label)
    existing = collected.get(clean)
    if existing is None:
        collected[clean] = ZipIndexEntry(
            path=clean,
            source=source,
            format_label=fmt,
            field_count=len(clean_fields),
            fields_sample=clean_fields[:12],
        )
        return
    merged_fields = tuple(dict.fromkeys([*existing.fields_sample, *clean_fields]))
    collected[clean] = ZipIndexEntry(
        path=clean,
        source=existing.source,
        format_label=existing.format_label or fmt,
        field_count=max(existing.field_count, len(clean_fields), len(merged_fields)),
        fields_sample=merged_fields[:12],
    )


def extract_zip_index(
    pack_item: Mapping[str, Any],
    *,
    node_variables: Sequence[Mapping[str, Any]] = (),
    max_entries: int = 200,
    max_contract_bytes: int = 4_194_304,
) -> ZipIndexSummary:
    """Extract bounded dataset-level internal paths/globs from pack contracts and catalog_variables."""
    cap = max(1, min(int(max_entries), MAX_ZIP_INDEX_CEILING))
    collected: dict[str, ZipIndexEntry] = {}

    # 1. Compiled contracts / schema entries inside pack_item
    raw_contracts = pack_item.get("contracts")
    if isinstance(raw_contracts, list):
        for c_entry in raw_contracts:
            if not isinstance(c_entry, Mapping):
                continue
            c_path = str(c_entry.get("path") or c_entry.get("file") or c_entry.get("target") or "").strip()
            c_fmt = str(c_entry.get("format") or "")
            raw_content = c_entry.get("raw") or c_entry.get("content")
            extracted_fields: list[str] = []

            if isinstance(raw_content, (str, bytes)) and raw_content:
                raw_bytes = raw_content.encode("utf-8") if isinstance(raw_content, str) else raw_content
                rel_name = c_path or "contract.yaml"
                try:
                    _, parsed_fields, parsed_obj = parse_and_extract_contract(
                        raw_bytes,
                        rel_name,
                        standard_hint=str(c_entry.get("standard") or ""),
                        max_bytes=max_contract_bytes,
                    )
                    extracted_fields = [f.field for f in parsed_fields if f.field]
                    # Extract internal resource/table paths inside DataPackage or ODCS contracts
                    if isinstance(parsed_obj, Mapping):
                        for res in parsed_obj.get("resources") or []:
                            if isinstance(res, Mapping) and res.get("path"):
                                r_fields = [
                                    str(f.get("name"))
                                    for f in (res.get("schema", {}) or {}).get("fields", [])
                                    if isinstance(f, Mapping) and f.get("name")
                                ]
                                _add_entry(
                                    collected,
                                    str(res["path"]),
                                    source="contract",
                                    format_label=str(res.get("format") or ""),
                                    field_names=r_fields,
                                )
                        for tbl in parsed_obj.get("schema") or []:
                            if isinstance(tbl, Mapping):
                                p_name = str(tbl.get("physicalName") or tbl.get("name") or "").strip()
                                if p_name:
                                    t_fields = [
                                        str(prop.get("name"))
                                        for prop in (tbl.get("properties") or [])
                                        if isinstance(prop, Mapping) and prop.get("name")
                                    ]
                                    _add_entry(
                                        collected,
                                        p_name,
                                        source="contract",
                                        format_label=c_fmt,
                                        field_names=t_fields,
                                    )
                except Exception:
                    pass

            if not extracted_fields and isinstance(c_entry.get("fields"), list):
                for f in c_entry["fields"]:
                    if isinstance(f, Mapping) and f.get("name"):
                        extracted_fields.append(str(f["name"]))
                    elif isinstance(f, str):
                        extracted_fields.append(f)

            for table_key in ("tables", "files", "resources"):
                sub_items = c_entry.get(table_key)
                if isinstance(sub_items, list):
                    for sub in sub_items:
                        if isinstance(sub, Mapping):
                            sp = str(sub.get("path") or sub.get("physicalName") or sub.get("name") or "").strip()
                            if sp:
                                sf = [
                                    str(f.get("name")) if isinstance(f, Mapping) else str(f)
                                    for f in (sub.get("fields") or sub.get("columns") or [])
                                ]
                                _add_entry(
                                    collected,
                                    sp,
                                    source="contract",
                                    format_label=str(sub.get("format") or c_fmt),
                                    field_names=sf,
                                )
                        elif isinstance(sub, str) and sub.strip():
                            _add_entry(collected, sub, source="contract", format_label=c_fmt)

            if c_path and not c_path.endswith((".yaml", ".yml", "datapackage.json")):
                _add_entry(
                    collected,
                    c_path,
                    source="contract",
                    format_label=c_fmt,
                    field_names=extracted_fields,
                )

    # 2. Relative `path:` distributions inside pack_item (ZIP internal entries or relative data paths)
    raw_dists = pack_item.get("distributions")
    if isinstance(raw_dists, list):
        for dist in raw_dists:
            if not isinstance(dist, Mapping):
                continue
            rel_p = str(dist.get("path") or dist.get("inner_path") or "").strip()
            if rel_p:
                _add_entry(
                    collected,
                    rel_p,
                    source="distribution_path",
                    format_label=str(dist.get("format") or ""),
                )
            inner_files = dist.get("files") or dist.get("entries")
            if isinstance(inner_files, list):
                for entry in inner_files:
                    if isinstance(entry, str) and entry.strip():
                        _add_entry(collected, entry, source="distribution_path")
                    elif isinstance(entry, Mapping) and entry.get("path"):
                        _add_entry(
                            collected,
                            str(entry["path"]),
                            source="distribution_path",
                            format_label=str(entry.get("format") or ""),
                        )

    # 3. Variables table (`tables/catalog_variables.ndjson`) grouping by resource/table/file path
    vars_by_path: dict[str, list[str]] = {}
    for var_row in node_variables:
        if not isinstance(var_row, Mapping):
            continue
        v_path = str(
            var_row.get("file_path")
            or var_row.get("resource_path")
            or var_row.get("table_path")
            or var_row.get("table_name")
            or var_row.get("contract_path")
            or ""
        ).strip()
        v_name = str(
            var_row.get("variable_name")
            or var_row.get("field_name")
            or var_row.get("column_name")
            or var_row.get("name")
            or ""
        ).strip()
        if v_path:
            vars_by_path.setdefault(v_path, [])
            if v_name:
                vars_by_path[v_path].append(v_name)

    for v_path, v_fields in sorted(vars_by_path.items()):
        _add_entry(
            collected,
            v_path,
            source="variables",
            field_names=v_fields,
        )

    ordered = [collected[k] for k in sorted(collected.keys())]
    if len(ordered) > cap:
        return ZipIndexSummary(
            entries=tuple(ordered[:cap]),
            truncated_entries=len(ordered) - cap,
        )
    return ZipIndexSummary(entries=tuple(ordered), truncated_entries=0)
