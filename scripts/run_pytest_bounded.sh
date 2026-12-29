#!/usr/bin/env bash
# Bounded local pytest runner (resource rule 2026-12-29).
#
# Why: /tmp here is a 512MB tmpfs that filled to 100% three times with
# pytest leftovers (418MB once), and a basetemp outside /tmp broke the
# socket-path condition for 70 tests (audit 2026-12-28). So: basetemp
# always inside /tmp under a short unique name (socket paths stay short),
# removed on exit whatever the result, /tmp usage printed before/after,
# and a hard refusal to start when /tmp is already >60% full.
#
# Usage: scripts/run_pytest_bounded.sh [pytest args...]
#   no args  -> full suite (tests/)
#   args     -> passed through verbatim (affected tests, -k, ...)
# Env: PYTHON_BIN overrides the interpreter (default: .venv/bin/python
#      when present, else python3).
set -u

tmp_pct() { df -P /tmp | awk 'NR==2 {gsub(/%/,"",$5); print $5}'; }

before=$(tmp_pct)
echo "run_pytest_bounded: /tmp at ${before}% before"
if [ "${before:-0}" -gt 60 ]; then
  echo "::error::/tmp above 60% (${before}%); clean pytest leftovers first" >&2
  df -h /tmp >&2
  exit 2
fi

base=$(mktemp -d /tmp/cg-pt.XXXXXXXX) || exit 2
cleanup() {
  rm -rf "$base"
  echo "run_pytest_bounded: /tmp at $(tmp_pct)% after (basetemp removed)"
}
trap cleanup EXIT INT TERM

py="${PYTHON_BIN:-}"
if [ -z "$py" ]; then
  if [ -x .venv/bin/python ]; then py=.venv/bin/python; else py=python3; fi
fi

if [ "$#" -eq 0 ]; then set -- tests/; fi
"$py" -m pytest -q -p no:cacheprovider --basetemp="$base" "$@"
exit $?
