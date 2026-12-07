"""Command-line entrypoint for `odkn-ckan-mirror` (zero CKAN server dependencies)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import click

from ckanext.odkn.mirror.sync import MirrorSyncConfig, MirrorSyncError, run_mirror_sync


@click.group(name="odkn-ckan-mirror")
def main() -> None:
    """Stateless HTTP mirror client for CKAN Open Data Knowledge Network (ODKN v0.3) portals."""


@main.command(name="sync")
@click.option("--ckan-url", required=True, help="Base URL of the CKAN portal (HTTPS by default).")
@click.option(
    "--token-env",
    default="",
    help="Environment variable name holding the CKAN API token for restricted tiers.",
)
@click.option(
    "--trusted-pubkey",
    "trusted_pubkeys",
    multiple=True,
    help="Pinned portal Ed25519 key ID (`ed25519:<64-hex>`), repeatable.",
)
@click.option(
    "--trust-config",
    "trust_config_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Existing node trust_providers.yaml file.",
)
@click.option(
    "--out",
    "out_dir",
    required=True,
    type=click.Path(path_type=Path),
    help="Output mirror directory (`releases/<gen> -> current`).",
)
@click.option(
    "--include-data",
    is_flag=True,
    default=False,
    help="Stream authorized CKAN FileStore uploads into .odkn/cache/ and profile CSVs into .odkn/drift/.",
)
@click.option(
    "--max-file-bytes",
    type=int,
    default=104_857_600,
    show_default=True,
    help="Maximum byte size per downloaded resource file when --include-data is enabled.",
)
@click.option(
    "--allow-insecure-http",
    is_flag=True,
    default=False,
    help="Allow plain http:// --ckan-url ( strictly for local development/testing).",
)
def sync_cmd(
    ckan_url: str,
    token_env: str,
    trusted_pubkeys: tuple[str, ...],
    trust_config_path: Path | None,
    out_dir: Path,
    include_data: bool,
    max_file_bytes: int,
    allow_insecure_http: bool,
) -> None:
    """Synchronize and cryptographically verify an authorized ODKN mirror from CKAN."""
    api_token = ""
    if token_env.strip():
        api_token = os.environ.get(token_env.strip(), "").strip()
        if not api_token:
            click.echo(
                json.dumps(
                    {
                        "status": "failed",
                        "errors": [f"Environment variable {token_env!r} is empty or unset"],
                    }
                ),
                err=True,
            )
            sys.exit(2)

    cfg = MirrorSyncConfig(
        ckan_url=ckan_url,
        out_dir=out_dir,
        api_token=api_token,
        trusted_pubkeys=trusted_pubkeys,
        trust_config_path=trust_config_path,
        include_data=include_data,
        max_file_bytes=max_file_bytes,
        allow_insecure_http=allow_insecure_http,
    )
    try:
        summary = run_mirror_sync(cfg)
        click.echo(json.dumps(summary, indent=2, sort_keys=True))
    except MirrorSyncError as exc:
        click.echo(json.dumps({"status": "failed", "errors": [str(exc)]}), err=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
