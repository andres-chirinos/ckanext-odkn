"""Unit tests for storage-agnostic S3/CloudStorage IUploader reading and DataStore/loader portability."""

from __future__ import annotations

import io
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from ckanext.odkn.adapters.datastore import DataStoreODKNAdapter
from ckanext.odkn.adapters.scheming import SchemingODKNAdapter
from ckanext.odkn.config import load_odkn_config
from ckanext.odkn.storage.filestore import (
    is_managed_upload_resource,
    read_uploaded_resource_bytes,
)


def test_is_managed_upload_resource_supports_s3_cloudstorage_and_local_copy() -> None:
    assert is_managed_upload_resource({"url_type": "upload"}) is True
    assert is_managed_upload_resource({"url_type": "s3"}) is True
    assert is_managed_upload_resource({"url_type": "cloudstorage"}) is True
    assert is_managed_upload_resource({"url_type": "", "odkn_storage_mode": "local_copy"}) is True
    assert is_managed_upload_resource({"url_type": ""}) is False
    assert is_managed_upload_resource({"url_type": "gcs"}, ("upload", "gcs")) is True
    assert is_managed_upload_resource({"url_type": "s3"}, ("upload",)) is False


def test_load_odkn_config_parses_managed_url_types_and_remote_fetch_flag() -> None:
    cfg = load_odkn_config(
        {
            "ckanext.odkn.managed_url_types": "upload, s3, gcs",
            "ckanext.odkn.allow_remote_uploader_fetch": "false",
        }
    )
    assert cfg.managed_url_types == ("upload", "s3", "gcs")
    assert cfg.allow_remote_uploader_fetch is False


def test_read_uploaded_resource_bytes_custom_reader_and_max_bytes_guard() -> None:
    res = {"id": "r1", "url_type": "s3", "url": "https://bucket.s3.amazonaws.com/r1/data.csv"}
    data = read_uploaded_resource_bytes(
        res,
        max_bytes=64,
        uploader_bytes_reader=lambda r, cap: b"a,b\n1,2\n",
    )
    assert data == b"a,b\n1,2\n"

    with pytest.raises(ValueError, match="exceeds max_bytes"):
        read_uploaded_resource_bytes(
            res,
            max_bytes=4,
            uploader_bytes_reader=lambda r, cap: b"123456789",
        )


def test_read_uploaded_resource_bytes_remote_s3_boto_stream_and_disable_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeS3Uploader:
        def get_path(self, res_id: str) -> str:
            raise NotImplementedError("S3 uploader has no local POSIX path")

        def get_s3_object(self) -> dict[str, Any]:
            return {"Body": io.BytesIO(b"col1,col2\n10,20\n")}

    fake_uploader_mod = types.ModuleType("ckan.lib.uploader")
    fake_uploader_mod.get_resource_uploader = lambda res: _FakeS3Uploader()  # type: ignore[attr-defined]
    fake_lib_mod = types.ModuleType("ckan.lib")
    fake_lib_mod.uploader = fake_uploader_mod  # type: ignore[attr-defined]
    fake_ckan_mod = types.ModuleType("ckan")
    fake_ckan_mod.lib = fake_lib_mod  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "ckan", fake_ckan_mod)
    monkeypatch.setitem(sys.modules, "ckan.lib", fake_lib_mod)
    monkeypatch.setitem(sys.modules, "ckan.lib.uploader", fake_uploader_mod)

    res = {"id": "res-s3-1", "url_type": "s3", "url": "https://s3.example/res-s3-1/data.csv"}
    assert read_uploaded_resource_bytes(res, max_bytes=1024) == b"col1,col2\n10,20\n"
    assert read_uploaded_resource_bytes(res, max_bytes=1024, allow_remote_uploader_fetch=False) is None

    with pytest.raises(ValueError, match="exceeds max_bytes"):
        read_uploaded_resource_bytes(res, max_bytes=5)


def test_read_uploaded_resource_bytes_cloudstorage_signed_url_and_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeCloudStorageUploader:
        def get_url_from_filename(self, res_id: str, filename: str) -> str:
            return f"https://storage.example/signed/{res_id}/{filename}"

    class _FakeResp:
        def __init__(self, payload: bytes, status_code: int = 200) -> None:
            self.status_code = status_code
            self._payload = payload

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def iter_content(self, chunk_size: int = 65536) -> list[bytes]:
            return [self._payload]

    fake_uploader_mod = types.ModuleType("ckan.lib.uploader")
    fake_uploader_mod.get_resource_uploader = lambda res: _FakeCloudStorageUploader()  # type: ignore[attr-defined]
    fake_lib_mod = types.ModuleType("ckan.lib")
    fake_lib_mod.uploader = fake_uploader_mod  # type: ignore[attr-defined]
    fake_ckan_mod = types.ModuleType("ckan")
    fake_ckan_mod.lib = fake_lib_mod  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "ckan", fake_ckan_mod)
    monkeypatch.setitem(sys.modules, "ckan.lib", fake_lib_mod)
    monkeypatch.setitem(sys.modules, "ckan.lib.uploader", fake_uploader_mod)

    import requests

    seen_urls: list[str] = []

    def _fake_get(url: str, **kwargs: Any) -> _FakeResp:
        seen_urls.append(url)
        return _FakeResp(b"id,val\n1,ok\n")

    monkeypatch.setattr(requests, "get", _fake_get)
    res = {"id": "cs-1", "url_type": "cloudstorage", "url": "https://portal/cs-1/table.csv"}
    assert read_uploaded_resource_bytes(res, max_bytes=1024) == b"id,val\n1,ok\n"
    assert seen_urls == ["https://storage.example/signed/cs-1/table.csv"]

    with pytest.raises(ValueError, match="exceeds max_bytes"):
        read_uploaded_resource_bytes(res, max_bytes=4)


def test_read_uploaded_resource_bytes_still_blocks_local_symlinks(tmp_path: Path) -> None:
    target = tmp_path / "secret.txt"
    target.write_text("secret", encoding="utf-8")
    link = tmp_path / "evil.csv"
    link.symlink_to(target)
    res = {"id": "r-sym", "url_type": "upload", "url": "evil.csv"}
    with pytest.raises(PermissionError, match="symlinked"):
        read_uploaded_resource_bytes(res, uploader_path_resolver=lambda r: link)


def test_scheming_adapter_reads_odcs_contract_from_s3_uploader() -> None:
    odcs_yaml = (
        b"apiVersion: v3.0.0\nkind: DataContract\nid: s3-demo\nversion: 1.0.0\n"
        b"schema:\n  - name: ventas\n    properties:\n"
        b"      - name: monto\n        logicalType: number\n        required: true\n"
    )
    pkg = {
        "id": "pkg-s3",
        "resources": [
            {
                "id": "res-odcs",
                "name": "contrato.odcs.yaml",
                "format": "ODCS",
                "url_type": "s3",
                "url": "https://bucket.s3.amazonaws.com/res-odcs/contrato.odcs.yaml",
            }
        ],
    }
    adapter = SchemingODKNAdapter()
    claims = adapter.odkn_extract_contract_claims(
        pkg,
        {"odkn_uploader_bytes_reader": lambda res, max_b: odcs_yaml},
    )
    assert len(claims) == 1
    assert claims[0].fields[0].field == "monto"
    assert claims[0].fields[0].raw_type == "number"


def test_datastore_adapter_handles_alternative_schema_shape_and_datapusher_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_plugins = types.ModuleType("ckan.plugins")
    fake_plugins.plugin_loaded = lambda name: name in ("datastore", "datapusher")  # type: ignore[attr-defined]
    fake_ckan = types.ModuleType("ckan")
    fake_ckan.plugins = fake_plugins  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ckan", fake_ckan)
    monkeypatch.setitem(sys.modules, "ckan.plugins", fake_plugins)

    adapter = DataStoreODKNAdapter()
    pkg = {
        "id": "pkg-ds",
        "resources": [{"id": "res-1", "datastore_active": True}],
    }
    claims = adapter.odkn_extract_contract_claims(
        pkg,
        {
            "odkn_datastore_info_fn": lambda rid: {
                "schema": {
                    "fields": [
                        {"name": "_id", "type": "int4"},
                        {"name": "municipio", "type": "varchar", "description": "Nombre del municipio"},
                    ]
                }
            }
        },
    )
    assert len(claims) == 1
    assert claims[0].source_id == "datastore+datapusher"
    assert [f.field for f in claims[0].fields] == ["municipio"]
    assert claims[0].fields[0].description == "Nombre del municipio"


def test_guard_extracts_package_refs_for_datapusher_and_datastore_actions() -> None:
    pytest.importorskip("sqlalchemy")
    from ckanext.odkn.ingest.logic.guard import extract_target_package_refs

    assert extract_target_package_refs("datapusher_submit", {"package_id": "pkg-1"}) == ["pkg-1"]
    assert extract_target_package_refs("xloader_submit", {"package_id": "pkg-2"}) == ["pkg-2"]
    assert extract_target_package_refs("datastore_upsert", {"package_id": "pkg-3"}) == ["pkg-3"]
