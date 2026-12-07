"""Unit tests for all 5 built-in IODKNStandard adapters, registry override, and fault isolation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ckanext.odkn.adapters.datastore import DataStoreODKNAdapter, map_postgres_type_to_tableschema
from ckanext.odkn.adapters.openapi import OpenAPIODKNAdapter
from ckanext.odkn.adapters.registry import StandardAdapterRegistry
from ckanext.odkn.adapters.scheming import (
    SchemingODKNAdapter,
    get_odkn_scalar_fields,
    set_odkn_scalar_fields,
)
from ckanext.odkn.adapters.validation import ValidationODKNAdapter
from ckanext.odkn.cli import _check_plugin_order
from ckanext.odkn.domain.models import MetadataLink
from ckanext.odkn.logic.validators import odkn_preserve_system_field, odkn_tlp_validator


class _BrokenThirdPartyPlugin:
    def odkn_standard_id(self) -> str:
        return "broken_ext"

    def odkn_is_available(self) -> bool:
        return True

    def odkn_extract_contract_claims(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[Any]:
        raise RuntimeError("boom inside third-party plugin")


class _CustomDCATOverridePlugin:
    def odkn_standard_id(self) -> str:
        return "dcat"

    def odkn_is_available(self) -> bool:
        return True

    def odkn_extract_contract_claims(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[Any]:
        return []

    def odkn_extract_metadata_links(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[MetadataLink]:
        return [
            MetadataLink(
                standard="dcat/3.0",
                href="https://custom.example/catalog.jsonld",
                source_adapter="custom_dcat",
            )
        ]

    def odkn_snapshot_artifacts(
        self, pkg_dict: dict[str, Any], context: dict[str, Any]
    ) -> list[Any]:
        return []


def test_scheming_scalar_getter_setter_parity() -> None:
    pkg_extras: dict[str, Any] = {"id": "p1", "extras": []}
    set_odkn_scalar_fields(
        pkg_extras,
        {"odkn_tlp": "TLP:AMBER", "odkn_has_odcs": "true"},
        scheming_active=False,
    )
    read_back = get_odkn_scalar_fields(pkg_extras)
    assert read_back["odkn_tlp"] == "TLP:AMBER"
    assert read_back["odkn_has_odcs"] == "true"

    # Switching to scheming moves keys to top-level and cleans duplicate extras
    set_odkn_scalar_fields(
        pkg_extras,
        {"odkn_tlp": "TLP:AMBER+STRICT", "odkn_slice_sha256": "a" * 64},
        scheming_active=True,
    )
    assert pkg_extras["odkn_tlp"] == "TLP:AMBER+STRICT"
    assert get_odkn_scalar_fields(pkg_extras)["odkn_slice_sha256"] == "a" * 64


def test_datastore_validation_openapi_and_scheming_adapters(tmp_path: Path) -> None:
    odcs_file = tmp_path / "odcs.yaml"
    odcs_file.write_bytes(
        b"apiVersion: v3.0.0\nkind: DataContract\nid: c1\nversion: 1.0.0\n"
        b"schema:\n  - name: t1\n    properties:\n      - name: col_a\n        logicalType: integer\n"
    )
    openapi_file = tmp_path / "openapi.json"
    openapi_file.write_bytes(
        b'{"openapi": "3.1.0", "info": {"title": "API", "version": "1.0"}, "paths": {}}\n'
    )

    pkg = {
        "id": "pkg-1",
        "name": "pkg-one",
        "resources": [
            {
                "id": "r-odcs",
                "name": "odcs.yaml",
                "format": "ODCS",
                "url_type": "upload",
                "_path": odcs_file,
            },
            {
                "id": "r-ds",
                "name": "trips.csv",
                "format": "CSV",
                "datastore_active": True,
                "schema": {
                    "fields": [
                        {"name": "col_a", "type": "integer"},
                        {"name": "col_val", "type": "string"},
                    ]
                },
            },
            {
                "id": "r-api",
                "name": "spec.json",
                "format": "JSON",
                "url_type": "upload",
                "url": "https://portal.example/spec.json",
                "_path": openapi_file,
            },
        ],
    }

    ctx: dict[str, Any] = {
        "odkn_site_url": "https://portal.example",
        "odkn_uploader_path_resolver": lambda r: r.get("_path"),
        "odkn_datastore_info_fn": lambda _rid: {
            "fields": [
                {"id": "_id", "type": "int4"},
                {"id": "_full_text", "type": "tsvector"},
                {
                    "id": "col_ds",
                    "type": "numeric",
                    "info": {"notes": "Revenue", "type_override": ""},
                },
            ]
        },
        "odkn_validation_show_fn": lambda _rid: {"status": "success"},
        "odkn_openapi_plugins": (True, True),
        "odkn_resource_view_list_fn": lambda rid: (
            [{"view_type": "openapi_view"}] if rid == "r-api" else []
        ),
    }

    assert map_postgres_type_to_tableschema("int8") == "integer"
    assert map_postgres_type_to_tableschema("text", "boolean") == "boolean"

    sch_claims = SchemingODKNAdapter().odkn_extract_contract_claims(pkg, ctx)
    assert len(sch_claims) == 1 and sch_claims[0].precedence == 1

    ds_adapter = DataStoreODKNAdapter()
    ds_claims = ds_adapter.odkn_extract_contract_claims(pkg, ctx)
    assert len(ds_claims) == 1
    assert [f.field for f in ds_claims[0].fields] == ["col_ds"]  # _id and _full_text stripped!
    ds_links = ds_adapter.odkn_extract_metadata_links(pkg, ctx)
    assert len(ds_links) == 1 and ds_links[0].is_data_service is True

    val_claims = ValidationODKNAdapter().odkn_extract_contract_claims(pkg, ctx)
    assert len(val_claims) == 1 and val_claims[0].precedence == 3

    # Remote URL string in resource['schema'] must be ignored (anti-SSRF)
    pkg_remote_schema = {
        "id": "pkg-2",
        "resources": [{"id": "r-url", "schema": "https://evil.example/schema.json"}],
    }
    assert ValidationODKNAdapter().odkn_extract_contract_claims(pkg_remote_schema, ctx) == []

    oa_links = OpenAPIODKNAdapter().odkn_extract_metadata_links(pkg, ctx)
    assert len(oa_links) == 2


def test_registry_third_party_override_and_fault_isolation() -> None:
    reg = StandardAdapterRegistry(
        extra_providers=[_CustomDCATOverridePlugin(), _BrokenThirdPartyPlugin()]
    )
    collected = reg.collect_for_dataset({"id": "ds-1", "resources": []}, {})
    assert "dcat" in collected.active_standard_ids
    assert "broken_ext" in collected.failed_standard_ids
    assert any(m.source_adapter == "custom_dcat" for m in collected.metadata_links)


def test_validators_and_doctor_plugin_order() -> None:
    data: dict[tuple[Any, ...], Any] = {("private",): False, ("odkn_tlp",): "TLP:AMBER"}
    errors: dict[tuple[Any, ...], list[str]] = {("odkn_tlp",): []}
    odkn_tlp_validator(("odkn_tlp",), data, errors, {})
    assert len(errors[("odkn_tlp",)]) == 1

    # System field preservation blocks form spoofing unless _odkn_system_write is set
    class _FakePkg:
        extras = {"odkn_slice_sha256": "b" * 64}

    sys_data: dict[tuple[Any, ...], Any] = {("odkn_slice_sha256",): "spoofed"}
    odkn_preserve_system_field(
        ("odkn_slice_sha256",), sys_data, {}, {"package": _FakePkg()}
    )
    assert sys_data[("odkn_slice_sha256",)] == "b" * 64

    assert _check_plugin_order(["datastore", "xloader", "dcat", "scheming_datasets", "odkn"]) == []
    assert _check_plugin_order(["scheming_datasets", "dcat", "odkn"]) != []
    assert _check_plugin_order(["odkn", "datastore"]) != []
