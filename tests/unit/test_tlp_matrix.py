"""Unit tests for the symmetric CKAN-to-TLP truth table and graph sanitization."""

from __future__ import annotations

import pytest

from ckanext.odkn.domain.contract import build_policy_sidecar, sanitize_cross_dataset_refs
from ckanext.odkn.domain.models import CrossDatasetRef
from ckanext.odkn.domain.tlp import (
    TLPPolicyError,
    resolve_runtime_tlp,
    tier_hint_for_tlp,
    validate_tlp_for_write,
)
from ckanext.odkn.sdk import TLPLevel


@pytest.mark.parametrize(
    ("is_private", "raw_tlp", "expected"),
    [
        (False, None, TLPLevel.CLEAR),
        (False, "", TLPLevel.CLEAR),
        (False, "TLP:CLEAR", TLPLevel.CLEAR),
        (False, "TLP:GREEN", TLPLevel.GREEN),
        (True, None, TLPLevel.AMBER),
        (True, "", TLPLevel.AMBER),
        (True, "TLP:AMBER", TLPLevel.AMBER),
        (True, "TLP:AMBER+STRICT", TLPLevel.AMBER_STRICT),
    ],
)
def test_validate_tlp_for_write_valid_cases(
    is_private: bool, raw_tlp: str | None, expected: TLPLevel
) -> None:
    assert validate_tlp_for_write(is_private, raw_tlp) == expected


@pytest.mark.parametrize(
    ("is_private", "raw_tlp"),
    [
        (False, "TLP:AMBER"),
        (False, "TLP:AMBER+STRICT"),
        (False, "TLP:RED"),
        (False, "amber"),
        (False, "INVALID"),
        (True, "TLP:CLEAR"),
        (True, "TLP:GREEN"),
        (True, "TLP:RED"),
        (True, "clear"),
        (True, "GARBAGE"),
    ],
)
def test_validate_tlp_for_write_rejects_symmetric_mismatches_and_malformed(
    is_private: bool, raw_tlp: str
) -> None:
    with pytest.raises(TLPPolicyError):
        validate_tlp_for_write(is_private, raw_tlp)


@pytest.mark.parametrize(
    ("is_private", "raw_tlp", "expected_tlp", "expected_tier", "quarantined", "in_static", "has_alert"),
    [
        # Row 1: public + unset/CLEAR
        (False, None, TLPLevel.CLEAR, "L0", False, True, False),
        (False, "TLP:CLEAR", TLPLevel.CLEAR, "L0", False, True, False),
        # Row 2: public + GREEN
        (False, "TLP:GREEN", TLPLevel.GREEN, "L1", False, False, False),
        # Row 3: public + AMBER / AMBER+STRICT / RED / malformed -> Quarantined!
        (False, "TLP:AMBER", TLPLevel.AMBER_STRICT, "L3", True, False, True),
        (False, "TLP:AMBER+STRICT", TLPLevel.AMBER_STRICT, "L3", True, False, True),
        (False, "TLP:RED", TLPLevel.AMBER_STRICT, "L3", True, False, True),
        (False, "corrupt", TLPLevel.AMBER_STRICT, "L3", True, False, True),
        # Row 4: private + unset/AMBER
        (True, None, TLPLevel.AMBER, "L2", False, False, False),
        (True, "TLP:AMBER", TLPLevel.AMBER, "L2", False, False, False),
        # Row 5: private + AMBER+STRICT
        (True, "TLP:AMBER+STRICT", TLPLevel.AMBER_STRICT, "L3", False, False, False),
        # Row 6: private + CLEAR / GREEN / RED / malformed -> Fail-closed AMBER+STRICT!
        (True, "TLP:CLEAR", TLPLevel.AMBER_STRICT, "L3", False, False, True),
        (True, "TLP:GREEN", TLPLevel.AMBER_STRICT, "L3", False, False, True),
        (True, "TLP:RED", TLPLevel.AMBER_STRICT, "L3", False, False, True),
        (True, "bad-tlp", TLPLevel.AMBER_STRICT, "L3", False, False, True),
    ],
)
def test_resolve_runtime_tlp_all_6_rows(
    is_private: bool,
    raw_tlp: str | None,
    expected_tlp: TLPLevel,
    expected_tier: str,
    quarantined: bool,
    in_static: bool,
    has_alert: bool,
) -> None:
    decision = resolve_runtime_tlp(is_private, raw_tlp)
    assert decision.effective_tlp == expected_tlp
    assert decision.access_tier_hint == expected_tier
    assert decision.quarantined is quarantined
    assert decision.include_in_static_clear is in_static
    assert (decision.security_alert is not None) is has_alert
    assert tier_hint_for_tlp(expected_tlp) == expected_tier


def test_cross_tlp_and_cross_org_graph_redaction() -> None:
    catalog = {
        "ds-clear": (TLPLevel.CLEAR, False, "org-a"),
        "ds-amber-same-org": (TLPLevel.AMBER, True, "org-a"),
        "ds-amber-other-org": (TLPLevel.AMBER, True, "org-b"),
        "ds-strict-same-org": (TLPLevel.AMBER_STRICT, True, "org-a"),
    }
    refs = [
        CrossDatasetRef(kind="lineage", target_ref="ds-clear", predicate_or_relation="prov:wasDerivedFrom"),
        CrossDatasetRef(kind="lineage", target_ref="ds-amber-same-org", predicate_or_relation="prov:wasDerivedFrom"),
        CrossDatasetRef(kind="relation", target_ref="ds-amber-other-org", predicate_or_relation="skos:related"),
        CrossDatasetRef(kind="relation", target_ref="ds-strict-same-org", predicate_or_relation="skos:broader"),
        CrossDatasetRef(kind="relation", target_ref="missing-id", predicate_or_relation="skos:related"),
        CrossDatasetRef(kind="relation", target_ref="http://eurovoc.europa.eu/100142", predicate_or_relation="skos:exactMatch"),
    ]

    # Exported for an org-a AMBER dataset:
    # - ds-clear (lower TLP) -> allowed
    # - ds-amber-same-org (same TLP, same org) -> allowed
    # - ds-amber-other-org (private, different org) -> stripped!
    # - ds-strict-same-org (higher TLP) -> stripped!
    # - missing-id -> stripped!
    # - external URI -> preserved (normalized to https://)
    lineage, relations, diags = sanitize_cross_dataset_refs(
        refs,
        dataset_tlp=TLPLevel.AMBER,
        dataset_org_id="org-a",
        portal_prefix="portal",
        base_uri="https://datos.gob.bo/odkn/",
        lookup_dataset=catalog.get,
    )
    assert [x["ref"] for x in lineage] == [
        "portal:datasets/ds-clear",
        "portal:datasets/ds-amber-same-org",
    ]
    assert [x["ref"] for x in relations] == ["https://eurovoc.europa.eu/100142"]
    codes = {d.code for d in diags}
    assert codes == {
        "REF_CROSS_ORG_PRIVATE_STRIPPED",
        "REF_HIGHER_TLP_STRIPPED",
        "REF_TARGET_UNKNOWN_STRIPPED",
    }


def test_policy_sidecar_enforces_odkn_e012_guardrails() -> None:
    assert build_policy_sidecar("datasets/d1", TLPLevel.CLEAR, pdp_uri="https://p.example/odkn") is None
    amber_policy = build_policy_sidecar(
        "datasets/d2", TLPLevel.AMBER, pdp_uri="http://p.example/odkn", has_personal_data=True
    )
    assert amber_policy is not None
    assert amber_policy["authoritative"] is False
    assert amber_policy["access_tier_hint"] == "L2"
    assert amber_policy["client_guardrails"]["allow_external_llm_context"] is False
    assert amber_policy["enforcement"]["pdp_uri"] == "https://p.example/odkn"
