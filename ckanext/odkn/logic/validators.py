"""CKAN IValidators for symmetric TLP validation and read-only system field preservation."""

from __future__ import annotations

from typing import Any

from ckanext.odkn.domain.provenance import parse_fork_lineage
from ckanext.odkn.domain.tlp import (
    TLPPolicyError,
    assert_monotonic_tlp,
    validate_tlp_for_write,
)


def _raise_invalid(msg: str) -> Any:
    try:
        import ckan.plugins.toolkit as tk

        raise tk.Invalid(msg)
    except ImportError as exc:
        raise ValueError(msg) from exc


def _coerce_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in ("true", "1", "yes", "on")


def _extract_package_upstream_tlp(context: dict[str, Any]) -> str | None:
    pkg = context.get("package")
    if pkg is None:
        return None
    raw_lineage: Any = None
    try:
        if isinstance(pkg, dict):
            raw_lineage = pkg.get("odkn_fork_lineage")
            if not raw_lineage and isinstance(pkg.get("extras"), list):
                for item in pkg["extras"]:
                    if (
                        isinstance(item, dict)
                        and item.get("key") == "odkn_fork_lineage"
                        and not item.get("deleted")
                    ):
                        raw_lineage = item.get("value")
                        break
        elif hasattr(pkg, "extras") and isinstance(pkg.extras, dict):
            raw_lineage = pkg.extras.get("odkn_fork_lineage")
    except Exception:
        raw_lineage = None
    if not raw_lineage:
        return None
    try:
        parsed = parse_fork_lineage(raw_lineage)
    except ValueError:
        return None
    return parsed.upstream_tlp if parsed is not None else None


def odkn_tlp_validator(
    key: tuple[Any, ...],
    data: dict[tuple[Any, ...], Any],
    errors: dict[tuple[Any, ...], list[str]],
    context: dict[str, Any],
) -> None:
    """Validate `odkn_tlp` symmetrically against `private` and any frozen forked `upstream_tlp` floor."""
    raw_val = data.get(key)
    is_private = _coerce_bool(data.get(("private",), False))
    upstream_tlp = _extract_package_upstream_tlp(context)

    if raw_val is None or str(raw_val).strip() == "":
        default_tlp = "TLP:AMBER" if is_private else "TLP:CLEAR"
        if upstream_tlp:
            try:
                assert_monotonic_tlp(upstream_tlp, default_tlp)
            except TLPPolicyError as exc:
                errors.setdefault(key, []).append(str(exc))
                return
        data[key] = default_tlp
        return

    try:
        level = validate_tlp_for_write(is_private, str(raw_val))
        if upstream_tlp:
            assert_monotonic_tlp(upstream_tlp, level)
        data[key] = level.value
    except TLPPolicyError as exc:
        errors.setdefault(key, []).append(str(exc))


def odkn_preserve_system_field(
    key: tuple[Any, ...],
    data: dict[tuple[Any, ...], Any],
    errors: dict[tuple[Any, ...], list[str]],
    context: dict[str, Any],
) -> None:
    """Prevent web-form edits from wiping or spoofing system-managed `odkn_*` pointer fields."""
    if context.get("_odkn_system_write"):
        return

    field_name = str(key[-1]) if key else ""
    pkg = context.get("package")
    existing_val = ""
    if pkg is not None:
        # Check plugin_data / extras on the SQLAlchemy Package model if present
        try:
            if hasattr(pkg, "extras") and isinstance(pkg.extras, dict):
                existing_val = str(pkg.extras.get(field_name) or "")
        except Exception:
            existing_val = ""
    data[key] = existing_val


def get_validators() -> dict[str, Any]:
    return {
        "odkn_tlp_validator": odkn_tlp_validator,
        "odkn_preserve_system_field": odkn_preserve_system_field,
    }
