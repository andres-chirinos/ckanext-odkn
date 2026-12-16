"""Unit tests for Phase 1: DSSE concept verification, provenance domain, monotonic TLP, and contract rendering."""

from __future__ import annotations

import base64
import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest

from ckanext.odkn.adapters.scheming import (
    get_odkn_provenance_fields,
    set_odkn_provenance_fields,
)
from ckanext.odkn.domain.contract import (
    merge_contract_claims,
    render_concept_markdown,
    sanitize_cross_dataset_refs,
)
from ckanext.odkn.domain.models import CrossDatasetRef
from ckanext.odkn.domain.provenance import (
    ORIGIN_MODE_FORKED,
    ORIGIN_MODE_LOCAL,
    ORIGIN_MODE_MIRRORED,
    ForkLineage,
    extract_fork_lineage,
    fork_lineage_to_cross_ref,
    get_origin_mode,
    is_forked_package,
    is_tracked_mirrored_package,
    parse_fork_lineage,
)
from ckanext.odkn.domain.tlp import (
    TLPPolicyError,
    assert_monotonic_tlp,
    resolve_effective_mirrored_tlp,
)
from ckanext.odkn.helpers import odkn_dataset_alternate_link
from ckanext.odkn.logic.validators import odkn_tlp_validator
from ckanext.odkn.sdk import (
    TLPLevel,
    generate_ed25519_keypair,
    load_ed25519_private_key,
    sha256_bytes,
    verify_dsse_concept_envelopes,
)
from ckanext.odkn.storage.filestore import SliceStore
from ckanext.odkn.storage.static_publisher import purge_dataset_from_static


def _make_signed_envelope(
    raw_bytes: bytes,
    priv_pem: bytes,
    kid: str,
    tmp_path: Path,
    *,
    subject_sha_override: str | None = None,
    expires_at: str | None = None,
    wrapped: bool = True,
) -> dict[str, Any]:
    key_file = tmp_path / f"{kid.replace(':', '_')}.pem"
    if not key_file.exists():
        key_file.write_bytes(priv_pem)
        key_file.chmod(0o400)
    priv_key, _ = load_ed25519_private_key(key_file, enforce_mode_0400=True)

    payload_type = "application/vnd.in-toto+json"
    statement: dict[str, Any] = {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [
            {
                "name": "datasets/censo-2024.md",
                "digest": {"sha256": subject_sha_override or sha256_bytes(raw_bytes)},
            }
        ],
        "predicateType": "https://odkn.org/attestation/v0.3",
        "predicate": {"role": "concept_signer"},
    }
    if expires_at is not None:
        statement["predicate"]["expires_at"] = expires_at
    payload_bytes = json.dumps(statement, sort_keys=True).encode("utf-8")
    pae = (
        b"DSSEv1 "
        + str(len(payload_type.encode("utf-8"))).encode("ascii")
        + b" "
        + payload_type.encode("utf-8")
        + b" "
        + str(len(payload_bytes)).encode("ascii")
        + b" "
        + payload_bytes
    )
    sig_b64 = base64.b64encode(priv_key.sign(pae)).decode("ascii")
    env = {
        "payloadType": payload_type,
        "payload": base64.b64encode(payload_bytes).decode("ascii"),
        "signatures": [{"keyid": kid, "sig": sig_b64}],
    }
    return {"mediaType": "application/vnd.dsse.envelope.v1+json", "envelope": env} if wrapped else env


def test_verify_dsse_concept_envelopes_valid_and_failures(tmp_path: Path) -> None:
    priv_pem, pub_pem, kid = generate_ed25519_keypair()
    other_priv, _, other_kid = generate_ed25519_keypair()
    raw = b"---\ntype: Dataset\n---\n# Censo 2024\n"
    now = dt.datetime(2026, 6, 1, 12, 0, tzinfo=dt.UTC)

    env = _make_signed_envelope(raw, priv_pem, kid, tmp_path, wrapped=True)
    trusted = [{"kid": kid, "public_key_pem": pub_pem.decode("utf-8"), "revoked": False}]

    ok = verify_dsse_concept_envelopes([env], raw, trusted, now=now)
    assert ok.verified is True
    assert ok.kid == kid
    assert ok.error_code is None
    assert ok.payload_sha256 == sha256_bytes(raw)

    # Direct unwrapped envelope also accepted
    unwrapped = _make_signed_envelope(raw, priv_pem, kid, tmp_path, wrapped=False)
    ok2 = verify_dsse_concept_envelopes([unwrapped], raw, trusted, now=now)
    assert ok2.verified is True

    # Empty raw_bytes -> fail-closed ODKN-E007
    empty_res = verify_dsse_concept_envelopes([env], b"", trusted, now=now)
    assert empty_res.verified is False
    assert empty_res.error_code == "ODKN-E007"

    # Subject sha256 mismatch -> ODKN-E007
    tampered = verify_dsse_concept_envelopes([env], raw + b"\ntamper", trusted, now=now)
    assert tampered.verified is False
    assert tampered.error_code == "ODKN-E007"

    # Revoked key -> ODKN-E007
    revoked_res = verify_dsse_concept_envelopes(
        [env],
        raw,
        [{"kid": kid, "public_key_pem": pub_pem.decode("utf-8"), "revoked": True}],
        now=now,
    )
    assert revoked_res.verified is False
    assert revoked_res.error_code == "ODKN-E007"

    # Expired key not_after -> ODKN-E007
    expired_res = verify_dsse_concept_envelopes(
        [env],
        raw,
        [{"kid": kid, "not_after": "2026-01-01T00:00:00Z", "revoked": False}],
        now=now,
    )
    assert expired_res.verified is False
    assert expired_res.error_code == "ODKN-E007"

    # Expired statement predicate -> ODKN-E007
    exp_env = _make_signed_envelope(
        raw, priv_pem, kid, tmp_path, expires_at="2026-01-01T00:00:00Z"
    )
    exp_stmt_res = verify_dsse_concept_envelopes([exp_env], raw, trusted, now=now)
    assert exp_stmt_res.verified is False
    assert exp_stmt_res.error_code == "ODKN-E007"

    # Untrusted key -> ODKN-E007
    untrusted_env = _make_signed_envelope(raw, other_priv, other_kid, tmp_path)
    untrusted_res = verify_dsse_concept_envelopes([untrusted_env], raw, trusted, now=now)
    assert untrusted_res.verified is False
    assert untrusted_res.error_code == "ODKN-E007"


@pytest.mark.parametrize(
    ("upstream", "local", "allowed"),
    [
        ("TLP:CLEAR", "TLP:CLEAR", True),
        ("TLP:CLEAR", "TLP:GREEN", True),
        ("TLP:CLEAR", "TLP:AMBER", True),
        ("TLP:CLEAR", "TLP:AMBER+STRICT", True),
        ("TLP:GREEN", "TLP:CLEAR", False),
        ("TLP:GREEN", "TLP:GREEN", True),
        ("TLP:GREEN", "TLP:AMBER", True),
        ("TLP:AMBER", "TLP:CLEAR", False),
        ("TLP:AMBER", "TLP:GREEN", False),
        ("TLP:AMBER", "TLP:AMBER", True),
        ("TLP:AMBER", "TLP:AMBER+STRICT", True),
        ("TLP:AMBER+STRICT", "TLP:AMBER", False),
        ("TLP:AMBER+STRICT", "TLP:AMBER+STRICT", True),
        ("TLP:CLEAR", "TLP:RED", False),
        ("TLP:RED", "TLP:AMBER+STRICT", False),
    ],
)
def test_assert_monotonic_tlp_matrix(upstream: str, local: str, allowed: bool) -> None:
    if allowed:
        res = assert_monotonic_tlp(upstream, local)
        assert res.value == local
    else:
        with pytest.raises(TLPPolicyError):
            assert_monotonic_tlp(upstream, local)


def test_resolve_effective_mirrored_tlp() -> None:
    lvl, priv = resolve_effective_mirrored_tlp("TLP:CLEAR", None)
    assert (lvl, priv) == (TLPLevel.CLEAR, False)

    lvl2, priv2 = resolve_effective_mirrored_tlp("TLP:CLEAR", "TLP:AMBER")
    assert (lvl2, priv2) == (TLPLevel.AMBER, True)

    with pytest.raises(TLPPolicyError):
        resolve_effective_mirrored_tlp("TLP:AMBER", "TLP:CLEAR")


def test_provenance_extras_and_fork_lineage_roundtrip() -> None:
    digest = "a" * 64
    lineage = ForkLineage(
        ref="https://www.andreschirinos.com/datos-bo#bcb-semanal:dataset",
        sha256=digest,
        upstream_tlp="TLP:AMBER",
        standard="dbt/1.8",
        engine="duckdb",
        job="daily_clean",
        repository="https://github.com/org/repo",
    )
    pkg: dict[str, Any] = {"id": "pkg-1", "name": "bcb-fork", "extras": []}
    set_odkn_provenance_fields(
        pkg,
        {
            "odkn_origin_mode": ORIGIN_MODE_FORKED,
            "odkn_upstream_uri": lineage.ref,
            "odkn_fork_lineage": lineage.to_json(),
        },
    )
    # Persisted strictly in extras (never undeclared top-level keys)
    assert "odkn_origin_mode" not in pkg
    assert "odkn_fork_lineage" not in pkg
    assert len(pkg["extras"]) == 3

    read_back = get_odkn_provenance_fields(pkg)
    assert read_back["odkn_origin_mode"] == ORIGIN_MODE_FORKED
    assert get_origin_mode(pkg) == ORIGIN_MODE_FORKED
    assert is_forked_package(pkg) is True
    assert is_tracked_mirrored_package(pkg) is False

    parsed = extract_fork_lineage(pkg)
    assert parsed == lineage
    xref = fork_lineage_to_cross_ref(pkg)
    assert isinstance(xref, CrossDatasetRef)
    assert xref.sha256 == digest

    with pytest.raises(ValueError):
        parse_fork_lineage({"ref": "x", "sha256": "short", "upstream_tlp": "TLP:CLEAR"})

    assert get_origin_mode({"id": "plain"}) == ORIGIN_MODE_LOCAL


def test_odkn_tlp_validator_enforces_forked_floor_even_when_empty() -> None:
    lineage = ForkLineage(
        ref="https://example.org/datos-bo#ds:dataset",
        sha256="b" * 64,
        upstream_tlp="TLP:AMBER",
    )
    pkg = {"id": "p1", "extras": [{"key": "odkn_fork_lineage", "value": lineage.to_json()}]}

    # Empty raw_val on public package defaults to TLP:CLEAR -> must fail against TLP:AMBER floor
    data: dict[tuple[Any, ...], Any] = {("private",): False, ("odkn_tlp",): ""}
    errors: dict[tuple[Any, ...], list[str]] = {}
    odkn_tlp_validator(("odkn_tlp",), data, errors, {"package": pkg})
    assert ("odkn_tlp",) in errors

    # Explicit downgrade -> fails
    data2: dict[tuple[Any, ...], Any] = {("private",): False, ("odkn_tlp",): "TLP:GREEN"}
    errors2: dict[tuple[Any, ...], list[str]] = {}
    odkn_tlp_validator(("odkn_tlp",), data2, errors2, {"package": pkg})
    assert ("odkn_tlp",) in errors2

    # Valid same-or-higher TLP -> passes
    data3: dict[tuple[Any, ...], Any] = {("private",): True, ("odkn_tlp",): "TLP:AMBER+STRICT"}
    errors3: dict[tuple[Any, ...], list[str]] = {}
    odkn_tlp_validator(("odkn_tlp",), data3, errors3, {"package": pkg})
    assert errors3 == {}
    assert data3[("odkn_tlp",)] == "TLP:AMBER+STRICT"


def test_contract_renders_lineage_sha256_and_distribution_sha256() -> None:
    digest = "c" * 64
    dist_sha = "d" * 64
    xref = CrossDatasetRef(
        kind="lineage",
        target_ref="https://www.andreschirinos.com/datos-bo#censo-2024:dataset",
        predicate_or_relation="prov:wasDerivedFrom",
        sha256=digest,
        engine="python",
    )
    lineage_entries, rel_entries, diags = sanitize_cross_dataset_refs(
        [xref],
        dataset_tlp=TLPLevel.CLEAR,
        dataset_org_id="org-1",
        portal_prefix="portal",
        base_uri="https://portal.example.org/odkn/",
    )
    assert diags == []
    assert rel_entries == []
    assert lineage_entries[0]["sha256"] == digest
    assert lineage_entries[0]["engine"] == "python"

    resolved, _ = merge_contract_claims("ds-1", [])
    md_bytes, _, _ = render_concept_markdown(
        pkg_id="ds-1",
        title="Forked Censo",
        notes="Derivado local.",
        canonical_resource_uri="https://portal.example.org/dataset/ds-1",
        effective_tlp=TLPLevel.CLEAR,
        tags=["censo"],
        resolved_contract=resolved,
        distributions=[
            {
                "download_url": "https://cdn.example.org/censo.zip",
                "mimetype": "application/zip",
                "format": "ZIP",
                "size": 12345,
                "sha256": dist_sha,
            }
        ],
        metadata_links=[],
        snapshots=[],
        lineage_entries=lineage_entries,
        relation_entries=[],
    )
    text = md_bytes.decode("utf-8")
    assert f"sha256: {digest}" in text
    assert f"sha256: {dist_sha}" in text
    assert "byte_size: 12345" in text


def test_helpers_alternate_link_and_static_purge_short_circuit(tmp_path: Path) -> None:
    mirrored_pkg = {
        "id": "m-1",
        "extras": [{"key": "odkn_origin_mode", "value": ORIGIN_MODE_MIRRORED}],
    }
    assert odkn_dataset_alternate_link(mirrored_pkg) == ""

    forked_pkg = {
        "id": "f-1",
        "extras": [{"key": "odkn_origin_mode", "value": ORIGIN_MODE_FORKED}],
    }
    assert "/odkn/v1/datasets/f-1/concept" in str(odkn_dataset_alternate_link(forked_pkg))

    # purge_dataset_from_static short-circuits when dataset_id is not published (even if current exists)
    static_dir = tmp_path / "static"
    rel_dir = static_dir / "releases" / "1"
    rel_dir.mkdir(parents=True)
    (static_dir / "current").symlink_to("releases/1")
    store = SliceStore(tmp_path / "slices")
    result = purge_dataset_from_static(
        static_dir=static_dir,
        dataset_id="non-existent-tracked-id",
        slice_store=store,
        key_path=tmp_path / "missing.pem",
        generation=2,
    )
    assert result is False
