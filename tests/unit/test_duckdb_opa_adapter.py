"""Unit tests for the built-in DuckDB + OPA IODKNStandard adapter."""

from __future__ import annotations

import json
from typing import Any

from ckanext.odkn.adapters.duckdb_opa import (
    DuckDBOPAODKNAdapter,
    map_duckdb_type_to_tableschema,
)
from ckanext.odkn.adapters.registry import StandardAdapterRegistry
from ckanext.odkn.cli import _check_plugin_order


def test_map_duckdb_type_to_tableschema() -> None:
    assert map_duckdb_type_to_tableschema("BIGINT") == "integer"
    assert map_duckdb_type_to_tableschema("DECIMAL(12, 2)") == "number"
    assert map_duckdb_type_to_tableschema("TIMESTAMP WITH TIME ZONE") == "datetime"
    assert map_duckdb_type_to_tableschema("BOOLEAN") == "boolean"
    assert map_duckdb_type_to_tableschema("VARCHAR[]") == "array"
    assert map_duckdb_type_to_tableschema("STRUCT(a INT)") == "object"
    assert map_duckdb_type_to_tableschema("UNKNOWN_TYPE") == "string"


def test_duckdb_opa_adapter_claims_links_and_snapshot() -> None:
    pkg = {
        "id": "pkg-bo-1",
        "name": "beneficiarios-bolivia-demo",
        "private": False,
        "odkn_tlp": "TLP:CLEAR",
        "resources": [
            {
                "id": "res-csv-1",
                "name": "beneficiarios.csv",
                "format": "CSV",
                "url": "https://portal.example/beneficiarios.csv",
            },
            {
                "id": "res-pdf-1",
                "name": "informe.pdf",
                "format": "PDF",
                "url": "https://portal.example/informe.pdf",
            },
        ],
    }

    opa_descriptor: dict[str, Any] = {
        "package_id": "pkg-bo-1",
        "tlp": "TLP:CLEAR",
        "policy_engine": "opa",
        "resources": {
            "res-csv-1": {
                "policy_id": "bolivia-beneficiarios-rls-cls-v1",
                "rls_enabled": True,
                "cls_enabled": True,
                "column_classifications": {
                    "ci": {"classification": "pii", "action": "mask"},
                    "salario_bs": {"classification": "confidential", "action": "deny"},
                },
            }
        },
    }

    ctx: dict[str, Any] = {
        "odkn_site_url": "https://portal.example",
        # Anonymous duckdb_info omits denied CLS column `salario_bs`
        "odkn_duckdb_info_fn": lambda rid: (
            {
                "resource_id": rid,
                "fields": [
                    {"id": "departamento", "type": "VARCHAR", "masked": False},
                    {
                        "id": "ci",
                        "type": "VARCHAR",
                        "masked": True,
                        "mask_strategy": "hash_sha256",
                    },
                    {"id": "monto_bs", "type": "DOUBLE", "masked": False},
                ],
            }
            if rid == "res-csv-1"
            else None
        ),
        "odkn_opa_descriptor_fn": lambda _pkg: opa_descriptor,
    }

    adapter = DuckDBOPAODKNAdapter()
    assert adapter.odkn_standard_id() == "duckdb_opa"

    claims = adapter.odkn_extract_contract_claims(pkg, ctx)
    assert len(claims) == 1
    claim = claims[0]
    assert claim.source_id == "duckdb+opa"
    assert claim.precedence == 4
    assert claim.standard == "tableschema/1.0"
    assert claim.resource_id == "res-csv-1"
    fields_by_name = {f.field: f for f in claim.fields}
    assert set(fields_by_name.keys()) == {"departamento", "ci", "monto_bs"}
    assert "salario_bs" not in fields_by_name
    assert fields_by_name["monto_bs"].raw_type == "number"
    assert "OPA masked (hash_sha256)" in fields_by_name["ci"].description
    assert "classification=pii" in fields_by_name["ci"].description

    links = adapter.odkn_extract_metadata_links(pkg, ctx)
    assert len(links) == 1
    assert links[0].standard == "ckan/duckdb-opa"
    assert links[0].is_data_service is True
    assert links[0].href == "https://portal.example/api/3/action/duckdb_search?resource_id=res-csv-1"

    snapshots = adapter.odkn_snapshot_artifacts(pkg, ctx)
    assert len(snapshots) == 1
    snap = snapshots[0]
    assert snap.asset_name == "opa-policy.json"
    assert snap.standard == "opa/rego-v1"
    assert snap.media_type == "application/json"
    parsed = json.loads(snap.raw_bytes.decode("utf-8"))
    assert parsed["resources"]["res-csv-1"]["policy_id"] == "bolivia-beneficiarios-rls-cls-v1"


def test_duckdb_opa_registered_in_builtin_registry_and_plugin_order() -> None:
    reg = StandardAdapterRegistry(extra_providers=[])
    providers = reg.resolve_providers()
    assert "duckdb_opa" in providers
    assert isinstance(providers["duckdb_opa"], DuckDBOPAODKNAdapter)

    assert _check_plugin_order(["duckdb_datastore", "dcat", "scheming_datasets", "odkn"]) == []
    issues = _check_plugin_order(["odkn", "duckdb_datastore"])
    assert any("duckdb_datastore" in issue for issue in issues)
