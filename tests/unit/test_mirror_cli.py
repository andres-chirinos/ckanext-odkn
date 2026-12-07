"""Phase 4 unit tests for `odkn-ckan-mirror` (sync, pruning, --include-data, MITM tamper rollback)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
import requests
from click.testing import CliRunner

from ckanext.odkn.domain.contract import (
    build_origin_sidecar,
    build_policy_sidecar,
    merge_contract_claims,
    render_concept_markdown,
)
from ckanext.odkn.domain.models import ContractClaim
from ckanext.odkn.mirror.cli import main as mirror_cli_main
from ckanext.odkn.mirror.sync import MirrorSyncConfig, MirrorSyncError, run_mirror_sync
from ckanext.odkn.sdk import (
    ContractField,
    TLPLevel,
    generate_ed25519_keypair,
    sha256_bytes,
)
from ckanext.odkn.storage.filestore import SliceStore
from ckanext.odkn.storage.generation import FileGenerationCounter


class _MockResponse:
    def __init__(self, status_code: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self.content = body
        self.headers = headers or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")

    def json(self) -> Any:
        return json.loads(self.content.decode("utf-8"))

    def iter_content(self, chunk_size: int = 65536) -> Any:
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i : i + chunk_size]

    def __enter__(self) -> _MockResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


class _FakePortalSession:
    def __init__(self, store: SliceStore, kid: str, csv_bytes: bytes) -> None:
        self.store = store
        self.kid = kid
        self.csv_bytes = csv_bytes
        self.active_items: list[dict[str, Any]] = []
        self.tamper_slice: bool = False

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        stream: bool = False,
        timeout: float = 30.0,
    ) -> _MockResponse:
        _ = (headers, stream, timeout)
        if url.endswith("/odkn/v1/status"):
            return _MockResponse(
                200,
                json.dumps(
                    {
                        "odkn_sdk_version": "0.5.0",
                        "schema_version": "0.3",
                        "extension_version": "0.1.0",
                        "standards": ["dcat", "scheming", "datastore"],
                        "active_kids": [self.kid],
                    }
                ).encode("utf-8"),
            )
        if url.endswith("/odkn/v1/bundle-template"):
            ceiling = TLPLevel((params or {}).get("ceiling", "TLP:CLEAR"))
            tar = self.store.read_template_tarball(ceiling)
            assert tar is not None
            return _MockResponse(200, tar)
        if url.endswith("/odkn/v1/catalog/index"):
            auth_ids = [str(it["id"]) for it in self.active_items]
            return _MockResponse(
                200,
                json.dumps(
                    {
                        "items": self.active_items,
                        "next_cursor": None,
                        "authorized_ids": auth_ids,
                    }
                ).encode("utf-8"),
            )
        if "/odkn/v1/datasets/" in url and url.endswith("/slice.tar.gz"):
            ds_id = url.split("/odkn/v1/datasets/", 1)[1].split("/slice.tar.gz")[0]
            res = self.store.read_slice_tarball(ds_id)
            assert res is not None
            tar_bytes, _ = res
            if self.tamper_slice:
                tar_bytes = b"corrupted-mitm-bytes"
            return _MockResponse(200, tar_bytes)
        if url.endswith("/trips.csv"):
            return _MockResponse(200, self.csv_bytes)
        return _MockResponse(404, b'{"error": "not_found"}')


def _prepare_portal_slices(tmp_path: Path) -> tuple[SliceStore, str, str, str, bytes]:
    priv_pem, _pub_pem, kid = generate_ed25519_keypair()
    key_file = tmp_path / "portal.pem"
    key_file.write_bytes(priv_pem)
    os.chmod(key_file, 0o400)

    counter = FileGenerationCounter(tmp_path / "portal.gen")
    store = SliceStore(tmp_path / "portal_store")
    store.write_root_templates(
        key_path=key_file,
        generation=counter.next_generation(),
        title="Portal Nacional",
        description="Catálogo ODKN",
        base_uri="https://portal.example.bo/odkn/",
    )

    csv_bytes = b"route,passengers\nL1,4500\nL2,3800\n"
    csv_sha = sha256_bytes(csv_bytes)

    ds_a = "10000000-0000-0000-0000-000000000001"
    ds_b = "20000000-0000-0000-0000-000000000002"

    for ds_id, name, tlp in (
        (ds_a, "rutas-amber", TLPLevel.AMBER),
        (ds_b, "paradas-clear", TLPLevel.CLEAR),
    ):
        claims = [
            ContractClaim(
                source_id="datastore",
                precedence=4,
                standard="tableschema/1.0",
                resource_id="res-1",
                fields=(
                    ContractField("", "res-1", "route", "string", True, "Route code"),
                    ContractField("", "res-1", "passengers", "integer", True, "Count"),
                ),
            )
        ]
        resolved, _ = merge_contract_claims(ds_id, claims)
        dl_url = f"https://portal.example.bo/dataset/{ds_id}/resource/res-1/download/trips.csv"
        md, assets, _ = render_concept_markdown(
            pkg_id=ds_id,
            title=name,
            notes=f"Dataset {name}",
            canonical_resource_uri=f"https://portal.example.bo/dataset/{ds_id}",
            effective_tlp=tlp,
            tags=["transporte"],
            resolved_contract=resolved,
            distributions=[
                {
                    "id": "res-1",
                    "download_url": dl_url,
                    "mimetype": "text/csv",
                    "format": "CSV",
                    "size": len(csv_bytes),
                    "sha256": csv_sha,
                }
            ],
            metadata_links=[],
            snapshots=[],
            lineage_entries=[],
            relation_entries=[],
        )
        concept_id = f"datasets/{ds_id}"
        policy_doc = build_policy_sidecar(
            concept_id, tlp, pdp_uri="https://portal.example.bo/odkn/v1"
        )
        origin_doc = build_origin_sidecar(
            concept_id, [{"id": "res-1", "download_url": dl_url, "sha256": csv_sha}]
        )
        store.publish_dataset_slice(
            dataset_id=ds_id,
            dataset_name=name,
            generation=counter.next_generation(),
            effective_tlp=tlp,
            metadata_modified="2026-12-06T15:00:00Z",
            has_odcs=False,
            concept_markdown=md,
            local_assets=assets,
            policy_doc=policy_doc,
            access_doc=None,
            origin_doc=origin_doc,
            drift_diagnostics=(),
            key_path=key_file,
            base_uri="https://portal.example.bo/odkn/",
        )

    return store, kid, ds_a, ds_b, csv_bytes


def test_mirror_sync_include_data_pruning_and_tamper_rollback(tmp_path: Path) -> None:
    store, kid, ds_a, ds_b, csv_bytes = _prepare_portal_slices(tmp_path)
    csv_sha = sha256_bytes(csv_bytes)
    fake_http = _FakePortalSession(store, kid, csv_bytes)

    meta_a = store.read_latest(ds_a)
    meta_b = store.read_latest(ds_b)
    assert meta_a is not None and meta_b is not None

    fake_http.active_items = [
        {
            "id": ds_a,
            "name": "rutas-amber",
            "metadata_modified": meta_a.metadata_modified,
            "effective_tlp": meta_a.effective_tlp.value,
            "slice_sha256": meta_a.slice_sha256,
            "resources": [
                {
                    "id": "res-1",
                    "url_type": "upload",
                    "download_url": f"https://portal.example.bo/dataset/{ds_a}/resource/res-1/download/trips.csv",
                    "sha256": csv_sha,
                    "size": len(csv_bytes),
                    "format": "CSV",
                }
            ],
        },
        {
            "id": ds_b,
            "name": "paradas-clear",
            "metadata_modified": meta_b.metadata_modified,
            "effective_tlp": meta_b.effective_tlp.value,
            "slice_sha256": meta_b.slice_sha256,
            "resources": [],
        },
    ]

    mirror_out = tmp_path / "mirror_out"

    # 1. Refuses plain HTTP without --allow-insecure-http
    with pytest.raises(MirrorSyncError, match="HTTPS is required"):
        run_mirror_sync(
            MirrorSyncConfig(
                ckan_url="http://portal.example.bo",
                out_dir=mirror_out,
                trusted_pubkeys=(kid,),
            ),
            session=fake_http,  # type: ignore[arg-type]
        )

    # 2. Refuses TOFU when no --trusted-pubkey or --trust-config is supplied
    with pytest.raises(MirrorSyncError, match="Refusing unauthenticated TOFU"):
        run_mirror_sync(
            MirrorSyncConfig(ckan_url="https://portal.example.bo", out_dir=mirror_out),
            session=fake_http,  # type: ignore[arg-type]
        )

    # 3. Initial sync WITH --include-data caches CSV & generates .odkn/drift/ profile!
    res1 = run_mirror_sync(
        MirrorSyncConfig(
            ckan_url="https://portal.example.bo",
            out_dir=mirror_out,
            api_token="secret-token",
            trusted_pubkeys=(kid,),
            include_data=True,
        ),
        session=fake_http,  # type: ignore[arg-type]
    )
    assert res1["status"] == "ok"
    assert res1["datasets_synced"] == 2
    assert (mirror_out / "current" / "datasets" / f"{ds_a}.md").is_file()
    assert (mirror_out / "current" / "datasets" / f"{ds_b}.md").is_file()
    assert (mirror_out / "current" / ".odkn" / "drift" / "datasets" / f"{ds_a}.json").is_file()
    assert (mirror_out / "current" / ".odkn" / "drift" / "_run.json").is_file()

    # 4. Revoke access to ds_a -> pruned via authorized_ids diff!
    fake_http.active_items = [fake_http.active_items[1]]
    res2 = run_mirror_sync(
        MirrorSyncConfig(
            ckan_url="https://portal.example.bo",
            out_dir=mirror_out,
            api_token="secret-token",
            trusted_pubkeys=(kid,),
        ),
        session=fake_http,  # type: ignore[arg-type]
    )
    assert res2["datasets_pruned"] == 1
    assert not (mirror_out / "current" / "datasets" / f"{ds_a}.md").exists()
    assert (mirror_out / "current" / "datasets" / f"{ds_b}.md").is_file()

    # 5. Tampered slice on new dataset -> validation/SHA gate rejects & preserves prior `current`!
    prev_target = os.readlink(mirror_out / "current")
    fake_http.active_items.append(
        {
            "id": ds_a,
            "name": "rutas-amber",
            "metadata_modified": "2026-12-06T16:00:00Z",
            "effective_tlp": "TLP:AMBER",
            "slice_sha256": "f" * 64,
            "resources": [],
        }
    )
    fake_http.tamper_slice = True
    with pytest.raises(MirrorSyncError, match="SHA-256 mismatch"):
        run_mirror_sync(
            MirrorSyncConfig(
                ckan_url="https://portal.example.bo",
                out_dir=mirror_out,
                trusted_pubkeys=(kid,),
            ),
            session=fake_http,  # type: ignore[arg-type]
        )
    assert os.readlink(mirror_out / "current") == prev_target
    status_doc = json.loads((mirror_out / "mirror-status.json").read_text(encoding="utf-8"))
    assert status_doc["status"] == "failed"


def test_mirror_cli_missing_token_env_exits_2(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        mirror_cli_main,
        [
            "sync",
            "--ckan-url",
            "https://portal.example.bo",
            "--token-env",
            "UNSET_ODKN_TEST_TOKEN_VAR",
            "--trusted-pubkey",
            "ed25519:" + "a" * 64,
            "--out",
            str(tmp_path / "out"),
        ],
    )
    assert result.exit_code == 2


def test_mirror_cli_invoke_http_and_trust_config_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ckanext.odkn.sdk import write_localpubkey_trust_config

    store, kid, ds_a, _ds_b, csv_bytes = _prepare_portal_slices(tmp_path)
    meta_a = store.read_latest(ds_a)
    assert meta_a is not None
    fake_http = _FakePortalSession(store, kid, csv_bytes)
    fake_http.active_items = [
        {
            "id": ds_a,
            "name": "rutas-amber",
            "metadata_modified": meta_a.metadata_modified,
            "effective_tlp": meta_a.effective_tlp.value,
            "slice_sha256": meta_a.slice_sha256,
            "resources": [
                {
                    "id": "res-oversized",
                    "url_type": "upload",
                    "download_url": f"http://portal.local/dataset/{ds_a}/resource/res-1/download/trips.csv",
                    "sha256": sha256_bytes(csv_bytes),
                    "size": 999_999,
                    "format": "CSV",
                }
            ],
        }
    ]

    trust_file = tmp_path / "custom_trust.yaml"
    write_localpubkey_trust_config(trust_file, [kid])
    monkeypatch.setenv("TEST_MIRROR_TOKEN", "my-token")
    monkeypatch.setattr("ckanext.odkn.mirror.sync.requests.Session", lambda: fake_http)

    runner = CliRunner()
    ok_res = runner.invoke(
        mirror_cli_main,
        [
            "sync",
            "--ckan-url",
            "http://portal.local",
            "--allow-insecure-http",
            "--token-env",
            "TEST_MIRROR_TOKEN",
            "--trust-config",
            str(trust_file),
            "--include-data",
            "--max-file-bytes",
            "100",
            "--out",
            str(tmp_path / "cli_out"),
        ],
    )
    assert ok_res.exit_code == 0, ok_res.output

    # Failing CLI invocation exits 1
    fail_res = runner.invoke(
        mirror_cli_main,
        [
            "sync",
            "--ckan-url",
            "http://portal.local",
            "--trust-config",
            str(trust_file),
            "--out",
            str(tmp_path / "cli_fail"),
        ],
    )
    assert fail_res.exit_code == 1
