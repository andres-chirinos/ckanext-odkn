"""CKAN IValidators for symmetric TLP validation and read-only system field preservation."""

from __future__ import annotations

from typing import Any

from ckanext.odkn.domain.tlp import TLPPolicyError, validate_tlp_for_write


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


def odkn_tlp_validator(
    key: tuple[Any, ...],
    data: dict[tuple[Any, ...], Any],
    errors: dict[tuple[Any, ...], list[str]],
    context: dict[str, Any],
) -> None:
    """Validate `odkn_tlp` symmetrically against the dataset's `private` flag."""
    raw_val = data.get(key)
    if raw_val is None or str(raw_val).strip() == "":
        is_priv = _coerce_bool(data.get(("private",), False))
        data[key] = "TLP:AMBER" if is_priv else "TLP:CLEAR"
        return

    is_private = _coerce_bool(data.get(("private",), False))
    try:
        level = validate_tlp_for_write(is_private, str(raw_val))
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
