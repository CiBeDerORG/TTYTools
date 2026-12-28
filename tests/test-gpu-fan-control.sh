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
[ "${#TTYTOOLS_FAN_RPM_OVERRIDES[@]}" -eq 9 ]
check ttytools_fan_validate_curve 6200

[ "$(ttytools_fan_percent_to_rpm 0 4900)" = "1000" ]
[ "$(ttytools_fan_percent_to_rpm 100 4900)" = "4900" ]
[ "$(ttytools_fan_percent_to_rpm 50 4900)" = "2950" ]
[ "$(ttytools_fan_rpm_to_percent 2950 4900)" = "50" ]
[ "$(ttytools_fan_rpm_to_percent 1000 4900)" = "0" ]
[ "$(ttytools_fan_rpm_to_percent 4900 4900)" = "100" ]

TTYTOOLS_FAN_PCTS=(0 10 20 30 40 50 60 70 80)
TTYTOOLS_FAN_RPM_OVERRIDES=("" "" "" "" 2600 "" "" "" "")
[ "$(ttytools_fan_curve_value_to_rpm 4 4900)" = "2600" ]
check ttytools_fan_validate_curve 4900

ttytools_fan_save_curve
TTYTOOLS_FAN_PCTS=(0 0 0 0 0 0 0 0 0)
TTYTOOLS_FAN_RPM_OVERRIDES=()
ttytools_fan_load_curve
[ "${TTYTOOLS_FAN_PCTS[1]}" = "10" ]
[ "${TTYTOOLS_FAN_PCTS[8]}" = "80" ]
[ "${TTYTOOLS_FAN_RPM_OVERRIDES[4]}" = "2600" ]
[ "$(ttytools_fan_curve_value_to_rpm 4 4900)" = "2600" ]

# Legacy files without a unit suffix are still read as percentages.
printf "20=0\n30=0\n40=10\n50=20\n60=35\n70=50\n80=70\n90=85\n100=100\n" > "$TTYTOOLS_FAN_CURVE_FILE"
ttytools_fan_load_curve
[ "${TTYTOOLS_FAN_PCTS[4]}" = "35" ]
[ -z "${TTYTOOLS_FAN_RPM_OVERRIDES[4]}" ]

TTYTOOLS_FAN_PCTS=(0 20 10 30 40 50 60 70 80)
TTYTOOLS_FAN_RPM_OVERRIDES=()
if ttytools_fan_validate_curve 4900 >/dev/null 2>&1; then
  printf "FAIL decreasing percentage curve was accepted\n" >&2
  exit 1
fi

TTYTOOLS_FAN_PCTS=("${TTYTOOLS_FAN_DEFAULT_PCTS[@]}")
TTYTOOLS_FAN_RPM_OVERRIDES=("" "" "1500" "1800" "2300" "3000" "3700" "4300" "4900")
check ttytools_fan_validate_curve 4900

TTYTOOLS_FAN_RPM_OVERRIDES[5]="2200"
if ttytools_fan_validate_curve 4900 >/dev/null 2>&1; then
  printf "FAIL decreasing RPM curve was accepted\n" >&2
  exit 1
fi

TTYTOOLS_FAN_RPM_OVERRIDES[5]="3000"
TTYTOOLS_FAN_RPM_OVERRIDES[8]="5000"
if ttytools_fan_validate_curve 4900 >/dev/null 2>&1; then
  printf "FAIL RPM above hardware maximum was accepted\n" >&2
  exit 1
fi

# Preparing the editor and failing the hardware check must not enable autostart.
TTYTOOLS_FAN_CONF="$tmp/curve.tsv"
ttytools_fan_require_macos() { :; }
ttytools_fan_build_binary() { :; }
ttytools_fan_check_conflicts() { :; }
ttytools_fan_install_plist() { touch "$tmp/plist"; }
ttytools_fan_read_hw_max() { return 1; }
sudo() { printf '%s\n' '{"have_temp":true,"temp":60,"rpm":2170,"fans":[{"rpm":2170}],"curve":[{"rpm":5000}]}'; }
sleep() { :; }

ttytools_fan_ensure_installed >/dev/null
[ ! -e "$tmp/plist" ]
if ttytools_fan_start >/dev/null; then exit 1; fi
[ ! -e "$tmp/plist" ]
ttytools_fan_read_hw_max() { echo 5000; }
ttytools_fan_start >/dev/null
[ -f "$tmp/plist" ]
[[ "$(ttytools_fan_refresh_status_panel 5000 RPM)" == *"2170 RPM"* ]]

printf "GPU fan control tests passed.\n"
