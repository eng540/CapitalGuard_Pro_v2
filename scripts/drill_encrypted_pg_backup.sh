#!/usr/bin/env bash
# This drill accepts no DB URL or external archive. It creates its own empty
# Unix-socket PostgreSQL cluster, fixture data, and short-lived test key.
set -Eeuo pipefail
stage=initialization
trap 'printf "Synthetic recovery failed: %s (line %s)\n" "$stage" "$LINENO" >&2' ERR
umask 077
if [[ $# != 0 ]]; then echo 'Synthetic drill accepts no source or target arguments.' >&2; exit 2; fi
root=$(mktemp -d /tmp/cg-backup-drill.XXXXXXXX)
socket="$root/socket"
data="$root/cluster"
port=55481
started=0
repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
export CG_PG_BIN="${CG_PG_BIN:-$(pg_config --bindir)}"
cleanup() {
  if [[ "$started" == 1 ]]; then
    "$CG_PG_BIN/pg_ctl" -D "$data" -m fast -w stop >/dev/null 2>&1 || return 1
  fi
  if command -v gpgconf >/dev/null; then
    for home in "$root/receive" "$root/send" "$root/wrong"; do
      gpgconf --homedir "$home" --kill gpg-agent >/dev/null 2>&1 || true
    done
  fi
  rm -rf -- "$root"
}
trap cleanup EXIT
mkdir -- "$socket" "$root/receive" "$root/send" "$root/wrong"
export GNUPGHOME="$root/send" PGSERVICEFILE="$root/pg_service.conf" PGPASSFILE="$root/pgpass"
: > "$PGPASSFILE"
# Never inherit a connection or credentials from the surrounding environment.
unset PGHOST PGHOSTADDR PGPORT PGDATABASE PGUSER PGPASSWORD PGSERVICE PGOPTIONS PGSSLMODE PGSYSCONFDIR
for name in core web; do
  printf '[%s]\nhost=%s\nport=%s\nuser=postgres\ndbname=cg_synth_%s\n' "$name" "$socket" "$port" "$name" >> "$PGSERVICEFILE"
done
pg() { local cmd=$1; shift; "$CG_PG_BIN/$cmd" "$@"; }
pg initdb -D "$data" -U postgres --auth-local=trust --auth-host=reject --no-locale > "$root/init.log"
pg pg_ctl -D "$data" -l "$root/server.log" -o "-k $socket -p $port -c listen_addresses=''" -w start >/dev/null
started=1
ps() { pg psql --no-password -X -v ON_ERROR_STOP=1 -h "$socket" -p "$port" -U postgres "$@"; }
for name in core web; do
  ps -d postgres -c "CREATE DATABASE cg_synth_$name" >/dev/null
  ps -d postgres -c "CREATE DATABASE cg_restore_$name" >/dev/null
  ps -d "cg_synth_$name" -c "CREATE TABLE restore_probe(id int PRIMARY KEY, label text NOT NULL); INSERT INTO restore_probe SELECT g, md5('$name' || g::text) FROM generate_series(1, 5000) g" >/dev/null
done
recv() { gpg --no-options --homedir "$root/receive" --batch --no-tty "$@"; }
stage=key-generation
recv --pinentry-mode loopback --passphrase '' --quick-generate-key 'CapitalGuard synthetic backup drill' rsa2048 encr 1d > "$root/gpg-create.log" 2>&1
fp=$(recv --with-colons --list-keys | awk -F: '$1=="fpr" && !seen++ {print $10}')
stage=public-key-import
[[ "$fp" =~ ^[A-Fa-f0-9]{40}$ ]]
recv --export "$fp" | gpg --no-options --batch --import > "$root/gpg-import.log" 2>&1
milliseconds() { python3 -c 'import time; print(time.monotonic_ns() // 1_000_000)'; }
query="SELECT count(*) || ':' || md5(string_agg(id::text || label, ',' ORDER BY id)) FROM restore_probe"
for name in core web; do
  stage="$name fixture identity"
  artifact="$root/$name.pgdump.gpg"
  temp="$root/$name.restore.pgdump"
  expected=$(ps -d "cg_synth_$name" -Atc "$query")
  [[ $(ps -d "cg_restore_$name" -Atc "SELECT to_regclass('restore_probe') IS NULL") == t ]]
  then=$(milliseconds)
  stage="$name encrypted dump"
  receipt=$(bash "$repo/scripts/encrypted_pg_dump.sh" "$name" "$fp" "$artifact")
  dump_done=$(milliseconds)
  stage="$name ciphertext checksum and replacement guard"
  expected_sha=$(sed -n 's/^ciphertext_sha256=//p' <<< "$receipt")
  [[ $(sha256sum < "$artifact" | cut -d ' ' -f 1) == "$expected_sha" ]]
  if bash "$repo/scripts/encrypted_pg_dump.sh" "$name" "$fp" "$artifact" > "$root/replaced.log" 2>&1; then
    echo 'Existing ciphertext was not rejected.' >&2; exit 1
  fi
  stage="$name missing key rejection"
  if gpg --no-options --homedir "$root/wrong" --batch --yes --status-fd 1 --output /dev/null --decrypt "$artifact" > "$root/wrong.log" 2>&1; then
    echo 'Absent private key was not rejected.' >&2; exit 1
  fi
  grep -q '\[GNUPG:\] NO_SECKEY' "$root/wrong.log"
  stage="$name dump keyring custody guard"
  if GNUPGHOME="$root/receive" bash "$repo/scripts/encrypted_pg_dump.sh" "$name" "$fp" "$root/unsafe.pgdump.gpg" > "$root/private.log" 2>&1; then
    echo 'Private key in dump keyring was not rejected.' >&2; exit 1
  fi
  grep -q 'keyring containing private keys' "$root/private.log"
  [[ ! -e "$root/unsafe.pgdump.gpg" && $(stat -c %a -- "$artifact") == 600 ]]
  stage="$name ciphertext corruption rejection"
  python3 - "$artifact" "$root/bad.gpg" <<'PY'
from pathlib import Path
import sys
x=bytearray(Path(sys.argv[1]).read_bytes()); x[len(x) * 3 // 4] ^= 1
Path(sys.argv[2]).write_bytes(x)
PY
  # Corruption must change the independently recorded checksum and fail actual
  # decryption with the same key. GnuPG versions need not label the error alike.
  [[ $(sha256sum < "$root/bad.gpg" | cut -d ' ' -f 1) != "$expected_sha" ]]
  if recv --yes --status-fd 1 --output /dev/null --decrypt "$root/bad.gpg" > "$root/tamper.log" 2>&1; then
    echo 'Tampered ciphertext was not rejected.' >&2; exit 1
  fi
  stage="$name decrypt then transactional restore"
  t_restore=$(milliseconds)
  # Authenticate the entire ciphertext before invoking pg_restore.
  recv --yes --output "$temp" --decrypt "$artifact" > "$root/decrypt.log" 2>&1
  pg pg_restore --no-password --exit-on-error --single-transaction --no-owner --no-privileges \
    -h "$socket" -p "$port" -U postgres -d "cg_restore_$name" "$temp"
  stage="$name restored content digest"
  restored=$(ps -d "cg_restore_$name" -Atc "$query")
  [[ "$expected" == "$restored" && "$restored" == 5000:* ]]
  restore_done=$(milliseconds)
  # Receipt declares rows, content digest and the archive fingerprint value
  # itself, so the proof can be re-checked instead of trusted (stage 4.2).
  printf '%s synthetic: rows=5000 content_digest=%s ciphertext_sha256=%s dump_encrypt_ms=%d verified_recovery_ms=%d digest_match=yes rejected_no_key_tamper_overwrite=yes\n' \
    "$name" "$restored" "$expected_sha" "$((dump_done-then))" "$((restore_done-t_restore))"
done
stage=missing-source-guard
if bash "$repo/scripts/encrypted_pg_dump.sh" absent_service "$fp" "$root/failed.pgdump.gpg" > "$root/failed.log" 2>&1; then
  echo 'Invalid source unexpectedly succeeded.' >&2; exit 1
fi
[[ ! -e "$root/failed.pgdump.gpg" ]]
printf '%s\n' 'PASS: two synthetic databases only; no failed-dump artifact published; no production connectivity, key, or data used.'
stage=cleanup
cleanup
trap - EXIT
[[ ! -e "$root" ]]
printf '%s\n' 'Synthetic cluster, decrypted data, ciphertext and key removed.'
