"""Unit tests for Phase 2 pure ingest domain: AST rules, schedules, cycles, planner, and ZIP contract index."""

from __future__ import annotations

import json

import pytest

from ckanext.odkn.ingest.domain.models import CatalogNodeRecord
from ckanext.odkn.ingest.domain.rules import (
    RuleValidationError,
    compute_config_sha256,
    is_cycle_reference,
    plan_selection,
    validate_schedule,
    validate_selection_rules,
)
from ckanext.odkn.ingest.domain.zip_contract import extract_zip_index


def _node(
    key: str,
    *,
    bundle: str = "censo-2024",
    okf_type: str = "Dataset",
    title: str | None = None,
    tlp: str = "TLP:CLEAR",
    tags: tuple[str, ...] = ("demografia",),
    publishers: tuple[str, ...] = ("INE",),
) -> CatalogNodeRecord:
    return CatalogNodeRecord(
        node_key=key,
        bundle_slug=bundle,
        okf_type=okf_type,
        title=title or key,
        canonical_uri=f"https://www.andreschirinos.com/datos-bo#{key}",
        tlp=tlp,
        tags=tags,
        publishers=publishers,
        doc_pack="packs/docs-000.json",
    )


def test_validate_selection_rules_valid_and_errors() -> None:
    default_rules = validate_selection_rules(None)
    assert default_rules.schema_version == 1
    assert default_rules.filters.is_empty is True
    assert default_rules.sort_by == "node_key"

    parsed = validate_selection_rules(
        {
            "schema_version": 1,
            "explicit_include_keys": ["censo-2024:dataset", "censo-2024:dataset"],
            "explicit_exclude_keys": ["datos-gob-bo:dataset"],
            "filters": {
                "bundle_slugs": ["censo-2024"],
                "tags_any": ["demografia"],
                "tlp_in": ["tlp:clear", "TLP:GREEN"],
                "publishers_any": ["INE"],
            },
            "sort_by": "title",
        }
    )
    assert parsed.explicit_include_keys == ("censo-2024:dataset",)
    assert parsed.filters.tlp_in == ("TLP:CLEAR", "TLP:GREEN")
    assert parsed.to_dict()["sort_by"] == "title"

    with pytest.raises(RuleValidationError):
        validate_selection_rules({"unknown": True})
    with pytest.raises(RuleValidationError):
        validate_selection_rules({"schema_version": 2})
    with pytest.raises(RuleValidationError):
        validate_selection_rules({"filters": {"unknown_filter": []}})
    with pytest.raises(RuleValidationError):
        validate_selection_rules({"filters": {"tlp_in": ["TLP:RED"]}})
    with pytest.raises(RuleValidationError):
        validate_selection_rules({"sort_by": "invalid"})
    with pytest.raises(RuleValidationError):
        validate_selection_rules({"explicit_include_keys": "not-a-list"})  # type: ignore[dict-item]
    with pytest.raises(RuleValidationError):
        validate_selection_rules({"explicit_include_keys": [123]})  # type: ignore[list-item]


def test_validate_schedule_presets_and_interval_bounds() -> None:
    assert validate_schedule("manual", None) is None
    assert validate_schedule("hourly", None) == 60
    assert validate_schedule("daily", None) == 1440
    assert validate_schedule("weekly", None) == 10080
    assert validate_schedule("interval", 15) == 15

    with pytest.raises(RuleValidationError):
        validate_schedule("interval", 4)
    with pytest.raises(RuleValidationError):
        validate_schedule("interval", None)
    with pytest.raises(RuleValidationError):
        validate_schedule("cron", None)


def test_compute_config_sha256_deterministic() -> None:
    k1 = {"kid": "ed25519:" + "a" * 64, "revoked": False}
    k2 = {"kid": "ed25519:" + "b" * 64, "revoked": False}
    h1 = compute_config_sha256(
        selection_rules={"schema_version": 1},
        limit_count=50,
        trust_mode="dsse_verified",
        trusted_pubkeys=[k1, k2],
    )
    h2 = compute_config_sha256(
        selection_rules={"schema_version": 1},
        limit_count=50,
        trust_mode="dsse_verified",
        trusted_pubkeys=[k2, k1],
    )
    h3 = compute_config_sha256(
        selection_rules={"schema_version": 1},
        limit_count=25,
        trust_mode="dsse_verified",
        trusted_pubkeys=[k1, k2],
    )
    assert h1 == h2
    assert h1 != h3


def test_is_cycle_reference_base_uri_and_did() -> None:
    base = "https://portal.example.bo/odkn/"
    did = "did:webvh:portal.example.bo:odkn"

    assert is_cycle_reference("https://portal.example.bo/odkn/datasets/1", [], local_base_uri=base)
    assert is_cycle_reference(
        "https://external.org/ds",
        [{"ref": "https://portal.example.bo/odkn/datasets/2"}],
        local_base_uri=base,
    )
    assert is_cycle_reference(
        "https://external.org/ds",
        [{"ref": f"{did}#concept"}],
        local_did=did,
    )
    assert not is_cycle_reference(
        "https://www.andreschirinos.com/datos-bo#censo-2024:dataset",
        [{"ref": "https://ine.gob.bo/censo"}],
        local_base_uri=base,
        local_did=did,
    )


def test_plan_selection_precedence_retention_and_churn_breaker() -> None:
    nodes = [
        _node("a:dataset", bundle="a", tags=("demografia",), publishers=("INE",)),
        _node("b:dataset", bundle="b", tags=("economia",), publishers=("BCB",)),
        _node("c:dataset", bundle="c", tags=("demografia",), publishers=("INE",)),
        _node("d:dataset", bundle="d", tags=("demografia",), publishers=("INE",)),
        _node("cls:dpa", bundle="dpa", okf_type="Classification"),
    ]
    # Precedence: exclude > include U filters
    rules = validate_selection_rules(
        {
            "schema_version": 1,
            "explicit_include_keys": ["b:dataset", "a:dataset"],
            "explicit_exclude_keys": ["a:dataset"],
            "filters": {"tags_any": ["demografia"], "publishers_any": ["INE"]},
            "sort_by": "bundle_slug",
        }
    )
    plan = plan_selection(nodes, rules, limit_count=10)
    # a:dataset excluded despite matching both include and filter; cls:dpa ignored (not Dataset)
    assert [n.node_key for n in plan.selected] == ["b:dataset", "c:dataset", "d:dataset"]

    # Active retention under limit=2: retain currently active tracked item 'd:dataset' even though 'b','c' sort earlier
    open_rules = validate_selection_rules({})
    plan_retained = plan_selection(
        nodes,
        open_rules,
        limit_count=2,
        existing_active_tracked_uris={nodes[3].canonical_uri},
    )
    assert [n.node_key for n in plan_retained.selected] == ["a:dataset", "d:dataset"]
    assert len(plan_retained.capped) == 2

    # Churn circuit breaker: 4 active tracked items reduced to 1 -> 75% > 25%
    all_4_uris = {n.canonical_uri for n in nodes[:4]}
    narrow_rules = validate_selection_rules({"explicit_include_keys": ["a:dataset"]})
    plan_churn = plan_selection(
        nodes,
        narrow_rules,
        limit_count=50,
        existing_active_tracked_uris=all_4_uris,
        churn_threshold=0.25,
    )
    assert plan_churn.churn_breaker_tripped is True
    assert plan_churn.drop_ratio == pytest.approx(0.75)
    assert len(plan_churn.removed_uris) == 3

    # Forked items do not consume new tracked quota and are excluded from removed_uris
    plan_forked = plan_selection(
        nodes,
        open_rules,
        limit_count=2,
        forked_uris={nodes[0].canonical_uri},
        existing_active_tracked_uris={nodes[0].canonical_uri, nodes[1].canonical_uri},
    )
    assert nodes[0].canonical_uri not in {n.canonical_uri for n in plan_forked.selected}
    assert nodes[0].canonical_uri not in plan_forked.removed_uris


def test_extract_zip_index_contracts_variables_and_ceiling() -> None:
    datapackage_json = json.dumps(
        {
            "profile": "tabular-data-package",
            "resources": [
                {
                    "name": "persona",
                    "path": "municipio/persona-municipio-*.csv",
                    "format": "csv",
                    "schema": {
                        "fields": [
                            {"name": "cod_mun", "type": "string"},
                            {"name": "edad", "type": "integer"},
                        ]
                    },
                }
            ],
        }
    )
    pack_item = {
        "contracts": [
            {
                "standard": "tableschema/1.0",
                "path": "datapackage.json",
                "raw": datapackage_json,
            }
        ],
        "distributions": [
            {"path": "departamento/vivienda.csv", "format": "CSV"},
        ],
    }
    variables = [
        {"file_path": "municipio/persona-municipio-*.csv", "variable_name": "sexo"},
        {"file_path": "municipio/hogar-municipio-*.csv", "variable_name": "nro_cuartos"},
    ]
    summary = extract_zip_index(pack_item, node_variables=variables, max_entries=200)
    paths = [e.path for e in summary.entries]
    assert "municipio/persona-municipio-*.csv" in paths
    assert "municipio/hogar-municipio-*.csv" in paths
    assert "departamento/vivienda.csv" in paths
    assert summary.truncated_entries == 0

    # Enforce hard ceiling (max_entries=2 -> truncated_entries=1)
    capped = extract_zip_index(pack_item, node_variables=variables, max_entries=2)
    assert len(capped.entries) == 2
    assert capped.truncated_entries == 1
    assert capped.to_dict()["truncated_entries"] == 1


def test_rules_filters_bundle_tlp_title_sort_and_odcs_zip_index() -> None:
    nodes = [
        _node("z:dataset", bundle="b1", title="Zeta", tlp="TLP:GREEN", tags=("t1",), publishers=("P1",)),
        _node("a:dataset", bundle="b2", title="Alpha", tlp="TLP:AMBER", tags=("t2",), publishers=("P2",)),
    ]
    r_bundle = validate_selection_rules(
        {
            "filters": {"bundle_slugs": ["b1"], "tlp_in": ["TLP:GREEN"]},
            "sort_by": "title",
        }
    )
    plan = plan_selection(nodes, r_bundle, limit_count=10)
    assert [n.node_key for n in plan.selected] == ["z:dataset"]

    r_title = validate_selection_rules({"sort_by": "title"})
    plan_t = plan_selection(nodes, r_title, limit_count=10)
    assert [n.node_key for n in plan_t.selected] == ["a:dataset", "z:dataset"]

    # ODCS contract with physicalName + tables + distribution inner files
    odcs_yaml = (
        "apiVersion: v3.0.0\n"
        "kind: DataContract\n"
        "schema:\n"
        "  - name: ventas\n"
        "    physicalName: data/ventas_2025.parquet\n"
        "    properties:\n"
        "      - name: id_venta\n"
        "        logicalType: integer\n"
    )
    pack_item = {
        "contracts": [
            {"standard": "odcs/3.0.0", "path": "odcs.yaml", "raw": odcs_yaml},
            {
                "path": "data/resumen.tsv",
                "fields": [{"name": "col_a"}, "col_b"],
                "tables": [
                    {"path": "data/extra.csv", "fields": [{"name": "x"}]},
                    "data/raw.json",
                ],
            },
        ],
        "distributions": [
            {
                "files": [
                    "archive/part1.csv",
                    {"path": "archive/part2.xlsx", "format": "XLSX"},
                ]
            }
        ],
    }
    z = extract_zip_index(pack_item, max_entries=50)
    paths = {e.path for e in z.entries}
    assert "data/ventas_2025.parquet" in paths
    assert "data/resumen.tsv" in paths
    assert "data/extra.csv" in paths
    assert "data/raw.json" in paths
    assert "archive/part1.csv" in paths
    assert "archive/part2.xlsx" in paths

