"""Unit tests for Phase 3/4 ingest config, deterministic projector, leases, guard, and key check."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from ckanext.odkn.config import ODKNConfig
from ckanext.odkn.ingest.config import ODKNIngestConfig, load_ingest_config


def test_ingest_config_loader_and_bounds() -> None:
    cfg = load_ingest_config(
        {
            "ckanext.odkn.max_contract_bytes": "2097152",
            "ckanext.odkn.ingest.allow_insecure_http": "true",
            "ckanext.odkn.ingest.max_zip_indexed_entries": "9999",
            "ckanext.odkn.ingest.job_timeout_s": "9999",
            "ckanext.odkn.ingest.min_poll_minutes": "1",
        }
    )
    assert cfg.allow_insecure_http is True
    assert cfg.max_contract_bytes == 2_097_152
    assert cfg.max_zip_indexed_entries == 500
    assert cfg.job_timeout_s == 900
    assert cfg.min_poll_minutes == 5


@pytest.fixture()
def sqlite_session() -> Any:
    sa = pytest.importorskip("sqlalchemy")
    orm = pytest.importorskip("sqlalchemy.orm")
    from ckanext.odkn.ingest.model.tables import (
        ODKNIngestItem,
        ODKNIngestRun,
        ODKNIngestSource,
    )

    engine = sa.create_engine("sqlite:///:memory:")
    ODKNIngestSource.__table__.create(bind=engine)
    ODKNIngestItem.__table__.create(bind=engine)
    ODKNIngestRun.__table__.create(bind=engine)
    return orm.sessionmaker(bind=engine)


def test_deterministic_projector_id_and_slug() -> None:
    pytest.importorskip("sqlalchemy")
    from ckanext.odkn.ingest.services.projector import (
        deterministic_package_id,
        deterministic_package_slug,
    )

    pid1 = deterministic_package_id(
        "src-1", "https://www.andreschirinos.com/datos-bo#censo-2024:dataset"
    )
    pid2 = deterministic_package_id(
        "src-1", "https://www.andreschirinos.com/datos-bo#censo-2024:dataset"
    )
    assert pid1 == pid2
    assert len(pid1) == 36

    slug = deterministic_package_slug("datos-bo", "censo-2024:dataset", pid1)
    assert slug == "datos-bo-censo-2024-dataset"

    long_slug = deterministic_package_slug("datos-bo", "a" * 150, pid1)
    assert len(long_slug) <= 100
    assert long_slug.endswith(pid1.replace("-", "")[:8])

    collided = deterministic_package_slug("datos-bo", "censo", pid1, force_suffix=True)
    assert collided.endswith(pid1.replace("-", "")[:8])


def test_lease_acquisition_conflict_and_expiry(sqlite_session: Any) -> None:
    from ckanext.odkn.ingest.model.tables import ODKNIngestSource
    from ckanext.odkn.ingest.services.sync_engine import (
        LeaseConflictError,
        acquire_run_lease,
        expire_stale_leases,
    )

    session = sqlite_session()
    try:
        src = ODKNIngestSource(
            slug="datos-bo",
            title="Datos Bolivia",
            base_url="https://www.andreschirinos.com/datos-bo",
            target_org_id="org-1",
            selection_rules_json={"schema_version": 1},
        )
        session.add(src)
        session.commit()

        t0 = dt.datetime(2026, 6, 1, 12, 0, tzinfo=dt.UTC)
        cfg = ODKNIngestConfig(queue_wait_timeout_s=300)
        run1 = acquire_run_lease(session, src, run_kind="sync", trigger="manual", cfg=cfg, now=t0)
        assert run1.status == "queued"

        with pytest.raises(LeaseConflictError, match="409 Conflict"):
            acquire_run_lease(
                session, src, run_kind="refresh_index", trigger="manual", cfg=cfg, now=t0
            )

        t_later = t0 + dt.timedelta(seconds=301)
        run2 = acquire_run_lease(
            session, src, run_kind="sync", trigger="manual", cfg=cfg, now=t_later
        )
        assert run2.id != run1.id
        session.refresh(run1)
        assert run1.status == "expired"
        assert expire_stale_leases(session, now=t_later) == 0
    finally:
        session.close()


def test_guard_target_extraction_and_tracked_lookup(sqlite_session: Any) -> None:
    from ckanext.odkn.ingest.logic.guard import (
        extract_target_package_refs,
        is_tracked_package_ref,
    )
    from ckanext.odkn.ingest.model.tables import ODKNIngestItem

    session = sqlite_session()
    try:
        item = ODKNIngestItem(
            source_id=None,
            upstream_concept_uri="https://www.andreschirinos.com/datos-bo#censo-2024:dataset",
            upstream_node_key="censo-2024:dataset",
            bundle_slug="censo-2024",
            ckan_package_id="pkg-uuid-1",
            ckan_package_name="datos-bo-censo-2024",
            sync_mode="tracked",
            sync_status="soft_deleted",
            upstream_digest="a" * 64,
            upstream_tlp="TLP:CLEAR",
            upstream_trust_status="unsigned_https",
        )
        session.add(item)
        session.commit()

        assert is_tracked_package_ref(session, "pkg-uuid-1") is True
        assert is_tracked_package_ref(session, "datos-bo-censo-2024") is True
        assert is_tracked_package_ref(session, "other-pkg") is False

        assert extract_target_package_refs("package_revise", {"match": {"id": "p1"}}) == ["p1"]
        assert extract_target_package_refs("bulk_update_public", {"datasets": ["p1", "p2"]}) == [
            "p1",
            "p2",
        ]
        assert extract_target_package_refs("package_owner_org_update", {"id": "p3"}) == ["p3"]
        assert extract_target_package_refs("resource_create", {"package_id": "p4"}) == ["p4"]
    finally:
        session.close()


def test_assert_no_private_key_file_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("sqlalchemy")
    from ckanext.odkn.ingest.jobs.worker import assert_no_private_key_file_on_disk

    empty_secrets = tmp_path / "empty_secrets"
    empty_secrets.mkdir()
    monkeypatch.setattr("ckanext.odkn.ingest.jobs.worker.SECRETS_DIR_PATH", empty_secrets)

    cfg_clean = ODKNConfig(
        base_uri="https://portal.example/odkn/",
        portal_prefix="portal",
        did="",
        site_url="https://portal.example",
        site_title="Portal",
        site_description="Desc",
        storage_dir=tmp_path / "s",
        static_clear_dir=tmp_path / "st",
        static_base_url="https://portal.example/static",
        signing_key_path="",
        public_keys_json="",
        max_contract_bytes=4_194_304,
        snapshot_dcat_jsonld=True,
    )
    assert_no_private_key_file_on_disk(cfg_clean)

    (empty_secrets / "ed25519-priv.pem").write_text("SECRET", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Security violation"):
        assert_no_private_key_file_on_disk(cfg_clean)

    (empty_secrets / "ed25519-priv.pem").unlink()
    key_file = tmp_path / "priv.pem"
    key_file.write_text("SECRET", encoding="utf-8")
    cfg_dirty = ODKNConfig(**{**cfg_clean.__dict__, "signing_key_path": str(key_file)})
    with pytest.raises(RuntimeError, match="Security violation"):
        assert_no_private_key_file_on_disk(cfg_dirty)
