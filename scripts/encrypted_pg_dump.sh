#!/usr/bin/env bash
# Stream a PostgreSQL logical dump directly to an approved OpenPGP recipient.
# Requires an operator-bound libpq service and an offline-verified public fingerprint.
set -euo pipefail
umask 077
if [[ $# != 3 || ! "$1" =~ ^[a-zA-Z0-9_]+$ || ! "$2" =~ ^[A-Fa-f0-9]{40}$ || "$3" != *.pgdump.gpg ]]; then
  printf 'Usage: %s LIBPQ_SERVICE RECIPIENT_FINGERPRINT NEW_FILE.pgdump.gpg\n' "$0" >&2
  exit 2
fi
service=$1
fingerprint=$2
output=$3
: "${GNUPGHOME:?Select a dedicated public-key-only GNUPGHOME}"
: "${PGSERVICEFILE:?Select an approved libpq service file}"
: "${PGPASSFILE:?Select an owner-provisioned libpq password file, or an empty private file for local peer auth}"
if [[ ! -d "$GNUPGHOME" || ! -r "$PGSERVICEFILE" || ! -r "$PGPASSFILE" || -e "$output" || -L "$output" ]]; then
  printf 'Input files unavailable or output already exists. Nothing exported.\n' >&2
  exit 2
fi
# Keep the restore private key out of the dump worker's keyring.
if ! key_inventory=$(gpg --no-options --batch --with-colons --list-secret-keys 2>/dev/null); then
  echo 'Could not validate the dedicated public-only keyring.' >&2; exit 2
fi
if grep -q '^sec:' <<< "$key_inventory"; then
  echo 'Refusing a dump keyring containing private keys.' >&2; exit 2
fi
unset PGPASSWORD
pg_dump_bin=${CG_PG_BIN:+$CG_PG_BIN/}pg_dump
parent=$(dirname -- "$output")
work=$(mktemp -d "$parent/.cg-encrypted-dump.XXXXXXXX")
trap 'rm -f -- "$work/ciphertext"; rmdir -- "$work"' EXIT
if ! "$pg_dump_bin" --no-password --format=custom --no-owner --no-privileges --dbname="service=$service" 2>/dev/null \
    | gpg --no-options --batch --yes --no-tty --no-auto-key-retrieve --trust-model always --cipher-algo AES256 \
        --compress-algo none --recipient "$fingerprint" --output "$work/ciphertext" --encrypt 2>/dev/null; then
  printf 'Dump/encryption failed. No artifact published. Verify the approved source, client major and recipient.\n' >&2
  exit 1
fi
test -s "$work/ciphertext"
# link publishes atomically without following or overwriting an existing target.
ln -T -- "$work/ciphertext" "$output"
printf 'ciphertext_sha256='
sha256sum < "$output" | cut -d ' ' -f 1
printf 'ciphertext_bytes=%s\n' "$(wc -c < "$output" | tr -d ' ')"
