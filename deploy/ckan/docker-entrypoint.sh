#!/usr/bin/env bash
set -euo pipefail

ROLE="${ODKN_ROLE:-web}"
INI_PATH="${CKAN_INI:-/srv/app/ckan.ini}"

envsubst < /srv/app/ckan.ini.template > "$INI_PATH"

if [ "$ROLE" = "worker" ]; then
  if [ -n "${ODKN_SIGNING_KEY_PATH:-}" ] && [ ! -f "$ODKN_SIGNING_KEY_PATH" ]; then
    python3 -c "
import json, os, pathlib
from ckanext.odkn.sdk import generate_ed25519_keypair
priv_pem, pub_pem, kid = generate_ed25519_keypair()
priv_path = pathlib.Path(os.environ['ODKN_SIGNING_KEY_PATH'])
priv_path.parent.mkdir(parents=True, exist_ok=True)
priv_path.write_bytes(priv_pem)
os.chmod(priv_path, 0o400)
pub_json = pathlib.Path(os.environ['ODKN_PUBLIC_KEYS_JSON'])
pub_json.parent.mkdir(parents=True, exist_ok=True)
pub_json.write_text(json.dumps({'keys': [{'kid': kid, 'public_key_pem': pub_pem.decode(), 'roles': ['concept_signer', 'bundle_maintainer', 'ops_signer', 'governance_signer'], 'not_after': None}]}, indent=2) + '\n')
"
  fi
  ckan -c "$INI_PATH" odkn doctor --role worker
  ckan -c "$INI_PATH" odkn reconcile-static || true
  exec ckan -c "$INI_PATH" odkn worker
elif [ "$ROLE" = "xloader" ]; then
  exec ckan -c "$INI_PATH" jobs worker xloader
else
  ckan -c "$INI_PATH" db init
  ckan -c "$INI_PATH" datastore set-permissions | psql "$CKAN_DATASTORE_WRITE_URL"
  if [ -n "${ODKN_PUBLIC_KEYS_JSON:-}" ]; then
    for _ in $(seq 1 30); do
      [ -s "$ODKN_PUBLIC_KEYS_JSON" ] && break
      sleep 1
    done
  fi
  ckan -c "$INI_PATH" odkn doctor --role web
  exec "$@"
fi
