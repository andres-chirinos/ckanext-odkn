"""Symmetric CKAN-to-TLP validation and fail-closed runtime resolution."""

from __future__ import annotations

from dataclasses import dataclass

from ckanext.odkn.sdk import TLPLevel, parse_tlp


class TLPPolicyError(ValueError):
    """Raised on write/upsert when CKAN `private` conflicts with `odkn_tlp`."""


@dataclass(frozen=True)
class RuntimeTLPDecision:
    """Fail-closed runtime classification for an existing CKAN dataset."""

    effective_tlp: TLPLevel
    access_tier_hint: str  # 'L0' | 'L1' | 'L2' | 'L3'
    quarantined: bool
    include_in_static_clear: bool
    security_alert: str | None = None


_PUBLIC_ALLOWED = {TLPLevel.CLEAR, TLPLevel.GREEN}
_PRIVATE_ALLOWED = {TLPLevel.AMBER, TLPLevel.AMBER_STRICT}


def tier_hint_for_tlp(tlp: TLPLevel) -> str:
    """Map FIRST TLP 2.0 level to ODKN Layer 3 access_tier_hint."""
    if tlp == TLPLevel.CLEAR:
        return "L0"
    if tlp == TLPLevel.GREEN:
        return "L1"
    if tlp == TLPLevel.AMBER:
        return "L2"
    return "L3"


def validate_tlp_for_write(is_private: bool, raw_odkn_tlp: str | None) -> TLPLevel:
    """Enforce symmetric CKAN `private` <-> `TLP` invariant on write/upsert."""
    cleaned = (raw_odkn_tlp or "").strip()
    if not cleaned:
        return TLPLevel.AMBER if is_private else TLPLevel.CLEAR

    canonical, _rank, ok = parse_tlp(cleaned)
    if not ok:
        raise TLPPolicyError(
            f"Invalid FIRST TLP 2.0 label {raw_odkn_tlp!r}; expected TLP:CLEAR, TLP:GREEN, TLP:AMBER, or TLP:AMBER+STRICT"
        )
    if canonical == TLPLevel.RED.value:
        raise TLPPolicyError("TLP:RED datasets cannot be exported to ODKN bundles")

    level = TLPLevel(canonical)
    if not is_private and level not in _PUBLIC_ALLOWED:
        raise TLPPolicyError(
            f"Public CKAN dataset (private=False) cannot use {level.value}; set private=True first"
        )
    if is_private and level not in _PRIVATE_ALLOWED:
        raise TLPPolicyError(
            f"Private CKAN dataset (private=True) cannot downgrade to {level.value}; allowed: TLP:AMBER, TLP:AMBER+STRICT"
        )
    return level


def resolve_runtime_tlp(is_private: bool, raw_odkn_tlp: str | None) -> RuntimeTLPDecision:
    """Implement the exhaustive 6-row CKAN-to-TLP fail-closed truth table."""
    cleaned = (raw_odkn_tlp or "").strip()

    if not is_private:
        if not cleaned or cleaned == TLPLevel.CLEAR.value:
            return RuntimeTLPDecision(
                effective_tlp=TLPLevel.CLEAR,
                access_tier_hint="L0",
                quarantined=False,
                include_in_static_clear=True,
            )
        if cleaned == TLPLevel.GREEN.value:
            return RuntimeTLPDecision(
                effective_tlp=TLPLevel.GREEN,
                access_tier_hint="L1",
                quarantined=False,
                include_in_static_clear=False,
            )
        # Row 3: private=False with AMBER, AMBER+STRICT, RED, or malformed -> Quarantine!
        return RuntimeTLPDecision(
            effective_tlp=TLPLevel.AMBER_STRICT,
            access_tier_hint="L3",
            quarantined=True,
            include_in_static_clear=False,
            security_alert=(
                f"Quarantined public dataset (private=False) carrying incompatible odkn_tlp={raw_odkn_tlp!r}"
            ),
        )

    # is_private == True
    if not cleaned or cleaned == TLPLevel.AMBER.value:
        return RuntimeTLPDecision(
            effective_tlp=TLPLevel.AMBER,
            access_tier_hint="L2",
            quarantined=False,
            include_in_static_clear=False,
        )
    if cleaned == TLPLevel.AMBER_STRICT.value:
        return RuntimeTLPDecision(
            effective_tlp=TLPLevel.AMBER_STRICT,
            access_tier_hint="L3",
            quarantined=False,
            include_in_static_clear=False,
        )
    # Row 6: private=True with CLEAR, GREEN, RED, or malformed -> Fail-closed AMBER+STRICT!
    return RuntimeTLPDecision(
        effective_tlp=TLPLevel.AMBER_STRICT,
        access_tier_hint="L3",
        quarantined=False,
        include_in_static_clear=False,
        security_alert=(
            f"Private dataset (private=True) had invalid/downgraded odkn_tlp={raw_odkn_tlp!r}; coerced to TLP:AMBER+STRICT"
        ),
    )
