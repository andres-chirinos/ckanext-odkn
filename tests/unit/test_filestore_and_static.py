"""Phase 2 unit tests for SliceStore, FileGenerationCounter, O_NOFOLLOW, and StaticPublisher."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from ckanext.odkn.domain.contract import merge_contract_claims, render_concept_markdown
from ckanext.odkn.domain.models import ContractClaim
from ckanext.odkn.sdk import (
    ContractField,
    Severity,
    TLPLevel,
    generate_ed25519_keypair,
    validate_bundle_dir,
    write_localpubkey_trust_config,
)
from ckanext.odkn.storage.filestore import (
    SliceStore,
    extract_safe_tar_gz,
    read_uploaded_resource_bytes,
)
from ckanext.odkn.storage.generation import FileGenerationCounter
from ckanext.odkn.storage.static_publisher import (
    gc_static_releases,
    publish_static_clear_release,
    purge_dataset_from_static,
    reconcile_static_clear,
)


def _make_key_and_trust(tmp_path: Path) -> tuple[Path, Path, str]:
    priv_pem, _pub_pem, kid = generate_ed25519_keypair()
    key_file = tmp_path / "ed25519.pem"
    key_file.write_bytes(priv_pem)
    os.chmod(key_file, 0o400)
    trust_yaml = tmp_path / "trust_providers.yaml"
    write_localpubkey_trust_config(trust_yaml, [kid])
    return key_file, trust_yaml, kid


def _build_sample_concept(pkg_id: str, title: str, tlp: TLPLevel) -> tuple[bytes, dict[str, bytes]]:
    claims = [
        ContractClaim(
            source_id="datastore",
            precedence=4,
            standard="tableschema/1.0",
            resource_id="res-1",
            fields=(
                ContractField(
                    contract_path="",
                    resource="res-1",
                    field="id",
                    raw_type="integer",
                    required=True,
                    description="Primary key",
                ),
            ),
        )
    ]
    resolved, _ = merge_contract_claims(pkg_id, claims)
    md, assets, _ = render_concept_markdown(
        pkg_id=pkg_id,
        title=title,
        notes=f"Notes for {title}",
        canonical_resource_uri=f"https://datos.example.bo/dataset/{pkg_id}",
        effective_tlp=tlp,
        tags=["economia"],
        resolved_contract=resolved,
        distributions=[],
        metadata_links=[],
        snapshots=[],
        lineage_entries=[],
        relation_entries=[],
    )
    return md, assets


def test_file_generation_counter_is_strictly_monotonic(tmp_path: Path) -> None:
    counter = FileGenerationCounter(tmp_path / "state" / "gen.counter")
    assert counter.next_generation() == 1
    assert counter.next_generation() == 2
    assert counter.next_generation() == 3


def test_read_uploaded_resource_bytes_enforces_upload_type_symlink_and_size(tmp_path: Path) -> None:
    real_file = tmp_path / "data.json"
    real_file.write_bytes(b'{"fields": []}')
    sym_file = tmp_path / "symlink.json"
    sym_file.symlink_to(real_file)

    # Non-upload url_type -> None (anti-SSRF)
    assert (
        read_uploaded_resource_bytes(
            {"id": "r1", "url_type": "remote", "url": "http://169.254.169.254/"},
            uploader_path_resolver=lambda _: real_file,
        )
        is None
    )

    # Valid upload -> exact bytes
    assert (
        read_uploaded_resource_bytes(
            {"id": "r1", "url_type": "upload"},
            uploader_path_resolver=lambda _: real_file,
        )
        == b'{"fields": []}'
    )

    # Symlink rejected via O_NOFOLLOW
    with pytest.raises(PermissionError):
        read_uploaded_resource_bytes(
            {"id": "r1", "url_type": "upload"},
            uploader_path_resolver=lambda _: sym_file,
        )

    # Oversized rejected
    with pytest.raises(ValueError):
        read_uploaded_resource_bytes(
            {"id": "r1", "url_type": "upload"},
            max_bytes=4,
            uploader_path_resolver=lambda _: real_file,
        )


def test_slice_store_templates_static_publish_purge_and_gc(tmp_path: Path) -> None:
    key_file, trust_yaml, _ = _make_key_and_trust(tmp_path)
    counter = FileGenerationCounter(tmp_path / "gen.counter")
    store = SliceStore(tmp_path / "odkn_store")
    static_dir = tmp_path / "odkn_static"

    templates = store.write_root_templates(
        key_path=key_file,
        generation=counter.next_generation(),
        title="Portal La Paz",
        description="Catálogo Abierto",
        base_uri="https://datos.example.bo/odkn/",
    )
    assert set(templates) == {
        TLPLevel.CLEAR,
        TLPLevel.GREEN,
        TLPLevel.AMBER,
        TLPLevel.AMBER_STRICT,
    }
    clear_tpl = store.read_template_tarball(TLPLevel.CLEAR)
    assert clear_tpl is not None
    extracted = extract_safe_tar_gz(clear_tpl, tmp_path / "tpl_check")
    assert "index.md" in extracted
    assert ".gitattributes" in extracted

    # Publish two TLP:CLEAR dataset slices (and update ds1 twice to test GC)
    ds1 = "aaaa1111-1111-1111-1111-111111111111"
    ds2 = "bbbb2222-2222-2222-2222-222222222222"

    for ver in (1, 2):
        md1, assets1 = _build_sample_concept(ds1, f"Presupuesto v{ver}", TLPLevel.CLEAR)
        store.publish_dataset_slice(
            dataset_id=ds1,
            dataset_name="presupuesto",
            generation=counter.next_generation(),
            effective_tlp=TLPLevel.CLEAR,
            metadata_modified=f"2026-12-06T12:0{ver}:00Z",
            has_odcs=False,
            concept_markdown=md1,
            local_assets=assets1,
            policy_doc=None,
            access_doc=None,
            origin_doc=None,
            drift_diagnostics=(),
            key_path=key_file,
            base_uri="https://datos.example.bo/odkn/",
        )

    md2, assets2 = _build_sample_concept(ds2, "Transporte Urbano", TLPLevel.CLEAR)
    store.publish_dataset_slice(
        dataset_id=ds2,
        dataset_name="transporte",
        generation=counter.next_generation(),
        effective_tlp=TLPLevel.CLEAR,
        metadata_modified="2026-12-06T12:05:00Z",
        has_odcs=False,
        concept_markdown=md2,
        local_assets=assets2,
        policy_doc=None,
        access_doc=None,
        origin_doc=None,
        drift_diagnostics=(),
        key_path=key_file,
        base_uri="https://datos.example.bo/odkn/",
    )

    # Publish static TLP:CLEAR release
    pub_gen = counter.next_generation()
    publish_static_clear_release(
        static_dir=static_dir,
        slice_store=store,
        clear_dataset_ids=[ds1, ds2],
        key_path=key_file,
        generation=pub_gen,
        base_uri="https://datos.example.bo/odkn/",
    )

    current_dir = static_dir / "current"
    assert current_dir.is_symlink()
    assert (current_dir / "datasets" / f"{ds1}.md").is_file()
    assert (current_dir / "datasets" / f"{ds2}.md").is_file()
    assert (current_dir / ".well-known" / "odkn.json").is_file()

    findings = validate_bundle_dir(
        current_dir,
        trust_config_path=trust_yaml,
        require_signed=True,
        check_crosswalk=True,
        state_dir=tmp_path / "verify_state",
    )
    assert [f for f in findings if f.severity == Severity.ERROR] == []

    # Immediate purge when ds1 becomes private=True!
    purged = purge_dataset_from_static(
        static_dir=static_dir,
        dataset_id=ds1,
        slice_store=store,
        key_path=key_file,
        generation=counter.next_generation(),
        base_uri="https://datos.example.bo/odkn/",
    )
    assert purged is True
    assert not (current_dir / "datasets" / f"{ds1}.md").exists()
    assert (current_dir / "datasets" / f"{ds2}.md").is_file()

    # Re-validate static bundle + monotonic snapshot.sig.json after purge!
    findings_after_purge = validate_bundle_dir(
        current_dir,
        trust_config_path=trust_yaml,
        require_signed=True,
        check_crosswalk=True,
        state_dir=tmp_path / "verify_state",
    )
    assert [f for f in findings_after_purge if f.severity == Severity.ERROR] == []

    # Reconcile is a no-op when expected matches current
    rec = reconcile_static_clear(
        static_dir=static_dir,
        slice_store=store,
        expected_clear_ids=[ds2],
        key_path=key_file,
        generation_fn=counter,
    )
    assert rec["rebuilt"] is False

    # GC prunes older ds1 release/slice and older static release
    gc_stats = store.gc_storage(keep_generations=1)
    assert gc_stats["pruned_releases"] == 1
    assert gc_stats["pruned_slices"] == 1
    assert gc_static_releases(static_dir, keep_generations=1) == 1


def test_postgres_generation_counter_and_tar_security_guards(tmp_path: Path) -> None:
    import io
    import tarfile

    from ckanext.odkn.storage.generation import PostgresGenerationCounter

    executed: list[str] = []

    class _FakeScalar:
        def scalar(self) -> int:
            return 42

    class _FakeConn:
        def execute(self, stmt: object, params: object = None) -> _FakeScalar:
            _ = params
            executed.append(str(stmt))
            return _FakeScalar()

        def __enter__(self) -> _FakeConn:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    class _FakeEngine:
        def begin(self) -> _FakeConn:
            return _FakeConn()

    with pytest.raises(ValueError):
        PostgresGenerationCounter(_FakeEngine(), sequence_name="bad-seq;DROP")

    pg_counter = PostgresGenerationCounter(_FakeEngine())
    assert pg_counter.next_generation() == 42
    assert any("pg_advisory_xact_lock" in s for s in executed)

    # Path traversal tar archive rejected
    evil_buf = io.BytesIO()
    with tarfile.open(fileobj=evil_buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="../escape.txt")
        info.size = 4
        tf.addfile(info, io.BytesIO(b"boom"))
    with pytest.raises(ValueError, match="Unsafe tar path"):
        extract_safe_tar_gz(evil_buf.getvalue(), tmp_path / "dest")

    # Symlink member inside tar archive rejected
    sym_buf = io.BytesIO()
    with tarfile.open(fileobj=sym_buf, mode="w:gz") as tf:
        sinfo = tarfile.TarInfo(name="badlink")
        sinfo.type = tarfile.SYMTYPE
        sinfo.linkname = "/etc/passwd"
        tf.addfile(sinfo)
    with pytest.raises(ValueError, match="Refusing non-regular tar member"):
        extract_safe_tar_gz(sym_buf.getvalue(), tmp_path / "dest2")


def test_slice_store_readers_remove_and_reconcile_rebuild(tmp_path: Path) -> None:
    key_file, _trust_yaml, _ = _make_key_and_trust(tmp_path)
    counter = FileGenerationCounter(tmp_path / "gen2.counter")
    store = SliceStore(tmp_path / "store2")
    static_dir = tmp_path / "static2"

    ds_id = "cccc3333-3333-3333-3333-333333333333"
    assert store.read_concept_bytes(ds_id) is None
    assert store.read_slice_tarball(ds_id) is None
    assert store.remove_dataset(ds_id) is False

    md, assets = _build_sample_concept(ds_id, "Educación", TLPLevel.CLEAR)
    store.publish_dataset_slice(
        dataset_id=ds_id,
        dataset_name="educacion",
        generation=counter.next_generation(),
        effective_tlp=TLPLevel.CLEAR,
        metadata_modified="2026-12-06T12:00:00Z",
        has_odcs=False,
        concept_markdown=md,
        local_assets=assets,
        policy_doc=None,
        access_doc=None,
        origin_doc=None,
        drift_diagnostics=(),
        key_path=key_file,
        base_uri="https://datos.example.bo/odkn/",
    )
    assert store.read_concept_bytes(ds_id) == md
    tar_res = store.read_slice_tarball(ds_id)
    assert tar_res is not None
    assert store.list_latest_Clear_ids() == [ds_id]

    # Reconcile initializes missing static tree
    rec = reconcile_static_clear(
        static_dir=static_dir,
        slice_store=store,
        expected_clear_ids=[ds_id],
        key_path=key_file,
        generation_fn=counter,
    )
    assert rec["rebuilt"] is True
    assert (static_dir / "current" / "datasets" / f"{ds_id}.md").is_file()

    assert store.remove_dataset(ds_id) is True
    assert store.read_latest(ds_id) is None
