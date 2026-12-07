"""Shared pytest configuration and CKAN 2.11 test key provisioning."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from typing import Any

import pytest

from ckanext.odkn.sdk import generate_ed25519_keypair

if importlib.util.find_spec("ckan") is not None:
    pytest_plugins = [
        "ckan.tests.pytest_ckan.ckan_setup",
        "ckan.tests.pytest_ckan.fixtures",
    ]


def _ensure_test_signing_keys() -> str:
    key_dir = Path("/tmp/ckan_odkn_test_keys")
    key_dir.mkdir(parents=True, exist_ok=True)
    priv_path = key_dir / "ed25519-priv.pem"
    pub_json = key_dir / "public_keys.json"
    if not priv_path.is_file() or not pub_json.is_file():
        priv_pem, pub_pem, kid = generate_ed25519_keypair()
        if priv_path.exists():
            os.chmod(priv_path, 0o600)
        priv_path.write_bytes(priv_pem)
        os.chmod(priv_path, 0o400)
        pub_json.write_text(
            json.dumps(
                {
                    "keys": [
                        {
                            "kid": kid,
                            "public_key_pem": pub_pem.decode("utf-8"),
                            "roles": [
                                "concept_signer",
                                "bundle_maintainer",
                                "ops_signer",
                                "governance_signer",
                            ],
                            "not_after": None,
                        }
                    ]
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        return kid
    data = json.loads(pub_json.read_text(encoding="utf-8"))
    return str(data["keys"][0]["kid"])


@pytest.fixture(scope="session")
def odkn_test_kid() -> str:
    return _ensure_test_signing_keys()


def pytest_configure(config: Any) -> None:
    if config.getoption("--ckan-ini", default=None):
        _ensure_test_signing_keys()
        Path("/tmp/ckan_odkn_test_storage").mkdir(parents=True, exist_ok=True)
