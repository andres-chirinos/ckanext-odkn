"""Pure selection AST validation, config hashing, cycle checks, and active-retention planner."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from ckanext.odkn.ingest.domain.models import (
    CatalogNodeRecord,
    SelectionFilters,
    SelectionPlan,
    SelectionRules,
)

VALID_SORT_BY = frozenset({"node_key", "bundle_slug", "title"})
VALID_SCHEDULE_PRESETS = frozenset({"manual", "hourly", "daily", "weekly", "interval"})
VALID_TLP_VALUES = frozenset({"TLP:CLEAR", "TLP:GREEN", "TLP:AMBER", "TLP:AMBER+STRICT"})
ALLOWED_TOP_KEYS = frozenset(
    {
        "schema_version",
        "explicit_include_keys",
        "explicit_exclude_keys",
        "filters",
        "sort_by",
    }
)
ALLOWED_FILTER_KEYS = frozenset({"bundle_slugs", "tags_any", "tlp_in", "publishers_any"})

PRESET_INTERVAL_MINUTES: dict[str, int] = {
    "hourly": 60,
    "daily": 1440,
    "weekly": 10080,
}


class RuleValidationError(ValueError):
    """Raised when `selection_rules_json` or schedule settings fail validation."""


def _clean_str_list(raw: Any, field_name: str, *, max_items: int = 500) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise RuleValidationError(f"{field_name} must be a JSON array of strings")
    if len(raw) > max_items:
        raise RuleValidationError(f"{field_name} exceeds maximum length ({max_items})")
    out: list[str] = []
    seen: set[str] = set()
    for elem in raw:
        if not isinstance(elem, str):
            raise RuleValidationError(f"{field_name} entries must be strings")
        val = elem.strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return tuple(out)


def validate_selection_rules(raw: Mapping[str, Any] | None) -> SelectionRules:
    """Validate declarative `selection_rules_json` AST (schema_version=1)."""
    if raw is None or raw == {}:
        return SelectionRules()
    if not isinstance(raw, Mapping):
        raise RuleValidationError("selection_rules_json must be a JSON object")

    unknown_top = set(raw.keys()) - ALLOWED_TOP_KEYS
    if unknown_top:
        raise RuleValidationError(
            f"Unknown keys in selection_rules_json: {sorted(unknown_top)}"
        )

    schema_version = raw.get("schema_version", 1)
    if schema_version != 1 or isinstance(schema_version, bool):
        raise RuleValidationError(f"Unsupported selection_rules schema_version: {schema_version!r}")

    include_keys = _clean_str_list(raw.get("explicit_include_keys"), "explicit_include_keys")
    exclude_keys = _clean_str_list(raw.get("explicit_exclude_keys"), "explicit_exclude_keys")

    raw_filters = raw.get("filters")
    if raw_filters is None:
        filters = SelectionFilters()
    else:
        if not isinstance(raw_filters, Mapping):
            raise RuleValidationError("filters must be a JSON object")
        unknown_f = set(raw_filters.keys()) - ALLOWED_FILTER_KEYS
        if unknown_f:
            raise RuleValidationError(f"Unknown keys in filters: {sorted(unknown_f)}")
        tlp_in_raw = _clean_str_list(raw_filters.get("tlp_in"), "filters.tlp_in", max_items=10)
        tlp_in_clean: list[str] = []
        for t in tlp_in_raw:
            up = t.upper()
            if up not in VALID_TLP_VALUES:
                raise RuleValidationError(
                    f"Unsupported TLP filter value {t!r}; allowed: {sorted(VALID_TLP_VALUES)}"
                )
            if up not in tlp_in_clean:
                tlp_in_clean.append(up)
        filters = SelectionFilters(
            bundle_slugs=_clean_str_list(raw_filters.get("bundle_slugs"), "filters.bundle_slugs"),
            tags_any=_clean_str_list(raw_filters.get("tags_any"), "filters.tags_any"),
            tlp_in=tuple(tlp_in_clean),
            publishers_any=_clean_str_list(
                raw_filters.get("publishers_any"), "filters.publishers_any"
            ),
        )

    sort_by = str(raw.get("sort_by") or "node_key").strip()
    if sort_by not in VALID_SORT_BY:
        raise RuleValidationError(
            f"Invalid sort_by {sort_by!r}; allowed: {sorted(VALID_SORT_BY)}"
        )

    return SelectionRules(
        schema_version=1,
        explicit_include_keys=include_keys,
        explicit_exclude_keys=exclude_keys,
        filters=filters,
        sort_by=sort_by,
    )


def validate_schedule(
    schedule_preset: str,
    poll_interval_minutes: int | None,
    *,
    min_poll_minutes: int = 5,
) -> int | None:
    """Validate schedule preset and return effective poll interval in minutes (or None for manual)."""
    preset = str(schedule_preset or "manual").strip().lower()
    if preset not in VALID_SCHEDULE_PRESETS:
        raise RuleValidationError(
            f"Invalid schedule_preset {schedule_preset!r}; allowed: {sorted(VALID_SCHEDULE_PRESETS)}"
        )
    if preset == "manual":
        return None
    if preset in PRESET_INTERVAL_MINUTES:
        return PRESET_INTERVAL_MINUTES[preset]
    if poll_interval_minutes is None or isinstance(poll_interval_minutes, bool):
        raise RuleValidationError(
            "poll_interval_minutes is required when schedule_preset == 'interval'"
        )
    if int(poll_interval_minutes) < min_poll_minutes:
        raise RuleValidationError(
            f"poll_interval_minutes ({poll_interval_minutes}) must be >= {min_poll_minutes}"
        )
    return int(poll_interval_minutes)


def compute_config_sha256(
    *,
    selection_rules: SelectionRules | Mapping[str, Any],
    limit_count: int,
    trust_mode: str,
    trusted_pubkeys: Sequence[Mapping[str, Any]],
) -> str:
    """Compute deterministic SHA-256 over rules, limit, and trust settings for sync convergence."""
    rules_dict = (
        selection_rules.to_dict()
        if isinstance(selection_rules, SelectionRules)
        else validate_selection_rules(selection_rules).to_dict()
    )
    norm_keys = sorted(
        (
            {
                "kid": str(k.get("kid") or "").strip().lower(),
                "public_key_pem": str(k.get("public_key_pem") or "").strip(),
                "not_after": str(k.get("not_after") or "").strip(),
                "revoked": bool(k.get("revoked", False)),
            }
            for k in trusted_pubkeys
            if isinstance(k, Mapping)
        ),
        key=lambda item: (item["kid"], item["not_after"], item["revoked"]),
    )
    payload = {
        "selection_rules": rules_dict,
        "limit_count": int(limit_count),
        "trust_mode": str(trust_mode).strip().lower(),
        "trusted_pubkeys": norm_keys,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _matches_local_identity(ref: str, *, local_base_uri: str, local_did: str) -> bool:
    cleaned = ref.strip()
    if not cleaned:
        return False
    base = local_base_uri.strip().rstrip("/")
    if base and (cleaned == base or cleaned.startswith(base + "/") or cleaned.startswith(base + "#")):
        return True
    did = local_did.strip()
    if did and (cleaned == did or cleaned.startswith(did + "#") or cleaned.startswith(did + "/")):
        return True
    return False


def is_cycle_reference(
    origin_uri: str,
    lineage_entries: Sequence[Mapping[str, Any]],
    *,
    local_base_uri: str = "",
    local_did: str = "",
) -> bool:
    """Return True if a concept's `origin_uri` or `x-odkn.lineage[]` points back to this portal."""
    if not local_base_uri.strip() and not local_did.strip():
        return False
    if _matches_local_identity(origin_uri, local_base_uri=local_base_uri, local_did=local_did):
        return True
    for entry in lineage_entries:
        if not isinstance(entry, Mapping):
            continue
        ref = str(entry.get("ref") or entry.get("uri") or "")
        if _matches_local_identity(ref, local_base_uri=local_base_uri, local_did=local_did):
            return True
    return False


def _node_matches_filters(node: CatalogNodeRecord, filters: SelectionFilters) -> bool:
    if filters.bundle_slugs:
        allowed_bundles = {b.lower() for b in filters.bundle_slugs}
        if node.bundle_slug.lower() not in allowed_bundles:
            return False
    if filters.tags_any:
        wanted_tags = {t.lower() for t in filters.tags_any}
        node_tags = {t.lower() for t in node.tags}
        if not (wanted_tags & node_tags):
            return False
    if filters.tlp_in:
        allowed_tlps = {t.upper() for t in filters.tlp_in}
        if node.tlp.upper() not in allowed_tlps:
            return False
    if filters.publishers_any:
        wanted_pubs = {p.lower() for p in filters.publishers_any}
        node_pubs = {p.lower() for p in node.publishers}
        if not (wanted_pubs & node_pubs):
            return False
    return True


def _sort_key_for_node(node: CatalogNodeRecord, sort_by: str) -> tuple[str, str]:
    if sort_by == "bundle_slug":
        return (node.bundle_slug.lower(), node.node_key.lower())
    if sort_by == "title":
        return (node.title.lower(), node.node_key.lower())
    return (node.node_key.lower(), node.canonical_uri.lower())


def plan_selection(
    nodes: Sequence[CatalogNodeRecord],
    rules: SelectionRules,
    *,
    limit_count: int,
    portal_remaining_quota: int = 2000,
    existing_active_tracked_uris: set[str] | frozenset[str] = frozenset(),
    forked_uris: set[str] | frozenset[str] = frozenset(),
    churn_threshold: float = 0.25,
) -> SelectionPlan:
    """Plan dataset selection with `exclude > include U filters`, active retention, and churn guard."""
    include_set = {k.lower() for k in rules.explicit_include_keys}
    exclude_set = {k.lower() for k in rules.explicit_exclude_keys}
    safe_limit = max(1, int(limit_count))

    matched_list: list[CatalogNodeRecord] = []
    for node in nodes:
        if node.okf_type.lower() != "dataset":
            continue
        nk_low = node.node_key.lower()
        uri_low = node.canonical_uri.lower()
        if nk_low in exclude_set or uri_low in exclude_set:
            continue

        is_explicit_inc = nk_low in include_set or uri_low in include_set
        if rules.filters.is_empty:
            matches_filter = not include_set
        else:
            matches_filter = _node_matches_filters(node, rules.filters)

        if is_explicit_inc or matches_filter:
            matched_list.append(node)

    matched_sorted = sorted(matched_list, key=lambda n: _sort_key_for_node(n, rules.sort_by))

    # Exclude already-forked items from consuming tracked slots (they remain independent)
    eligible = [n for n in matched_sorted if n.canonical_uri not in forked_uris]

    # Active-retention policy: retain already active tracked datasets first, then fill new slots
    retained = [n for n in eligible if n.canonical_uri in existing_active_tracked_uris][:safe_limit]
    retained_uri_set = {n.canonical_uri for n in retained}

    remaining_source_slots = max(0, safe_limit - len(retained))
    new_slots = min(remaining_source_slots, max(0, int(portal_remaining_quota)))
    non_retained = [n for n in eligible if n.canonical_uri not in retained_uri_set]
    newly_selected = non_retained[:new_slots]
    capped = non_retained[new_slots:]

    selected = sorted(
        [*retained, *newly_selected],
        key=lambda n: _sort_key_for_node(n, rules.sort_by),
    )
    selected_uris = {n.canonical_uri for n in selected}

    active_non_forked = set(existing_active_tracked_uris) - set(forked_uris)
    removed_uris = sorted(active_non_forked - selected_uris)
    drop_ratio = (
        (len(removed_uris) / len(active_non_forked)) if active_non_forked else 0.0
    )
    churn_tripped = len(active_non_forked) >= 4 and drop_ratio > churn_threshold

    notes: list[str] = [
        "La verificación DSSE y la detección de ciclos por x-odkn.lineage[] se ejecutan al sincronizar cada pack.",
    ]
    if capped:
        notes.append(f"{len(capped)} dataset(s) coincidentes quedaron fuera por limit_count={safe_limit} o cuota global.")
    if churn_tripped:
        notes.append(
            f"Cortacircuitos de bajas activo: {len(removed_uris)}/{len(active_non_forked)} "
            f"({drop_ratio:.0%}) supera churn_threshold={churn_threshold:.0%}."
        )

    return SelectionPlan(
        matched=tuple(matched_sorted),
        selected=tuple(selected),
        capped=tuple(capped),
        retained_uris=tuple(sorted(retained_uri_set)),
        removed_uris=tuple(removed_uris),
        drop_ratio=drop_ratio,
        churn_breaker_tripped=churn_tripped,
        notes=tuple(notes),
    )
