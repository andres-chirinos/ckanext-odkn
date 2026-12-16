"""Jinja2 template helpers for `<link rel="alternate">` discovery on CKAN dataset pages."""

from __future__ import annotations

import html
from typing import Any

from ckanext.odkn.domain.provenance import is_tracked_mirrored_package


def odkn_dataset_alternate_link(pkg_dict: dict[str, Any] | None) -> Any:
    """Return safe `<link rel="alternate" type="text/markdown" ...>` markup for a dataset."""
    if not isinstance(pkg_dict, dict):
        return ""
    if is_tracked_mirrored_package(pkg_dict):
        return ""
    pkg_id = str(pkg_dict.get("id") or "").strip()
    if not pkg_id:
        return ""
    href = html.escape(f"/odkn/v1/datasets/{pkg_id}/concept", quote=True)
    markup = f'<link rel="alternate" type="text/markdown" href="{href}" title="ODKN v0.3 Concept">'
    try:
        from markupsafe import Markup

        return Markup(markup)
    except ImportError:
        return markup


def get_helpers() -> dict[str, Any]:
    return {
        "odkn_dataset_alternate_link": odkn_dataset_alternate_link,
    }
