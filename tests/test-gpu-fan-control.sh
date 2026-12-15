#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SCRIPT_DIR="$ROOT"
. "$ROOT/lib/gpu-fan-control.sh"

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
TTYTOOLS_FAN_STATE_DIR="$tmp"
TTYTOOLS_FAN_CURVE_FILE="$tmp/curve.tsv"

check() {
  if "$@"; then
    printf "ok   %s\n" "$1"
  else
    printf "FAIL %s\n" "$1" >&2
    exit 1
  fi
}

ttytools_fan_load_curve
[ "${#TTYTOOLS_FAN_PCTS[@]}" -eq 9 ]
check ttytools_fan_validate_curve
[ "$(ttytools_fan_percent_to_rpm 0 4900)" = "1000" ]
[ "$(ttytools_fan_percent_to_rpm 100 4900)" = "4900" ]
[ "$(ttytools_fan_percent_to_rpm 50 4900)" = "2950" ]

TTYTOOLS_FAN_PCTS=(0 10 20 30 40 50 60 70 80)
ttytools_fan_save_curve
TTYTOOLS_FAN_PCTS=(0 0 0 0 0 0 0 0 0)
ttytools_fan_load_curve
[ "${TTYTOOLS_FAN_PCTS[1]}" = "10" ]
[ "${TTYTOOLS_FAN_PCTS[8]}" = "80" ]

TTYTOOLS_FAN_PCTS=(0 20 10 30 40 50 60 70 80)
if ttytools_fan_validate_curve >/dev/null 2>&1; then
  printf "FAIL decreasing curve was accepted\n" >&2
  exit 1
fi

printf "GPU fan curve tests passed.\n"
