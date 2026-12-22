#!/bin/bash

# Copyright 2024-2026 Lager Data
# SPDX-License-Identifier: Apache-2.0
# ============================================================================
# Bench files, the ID net and the registry, end to end against a real box
# ============================================================================
# Covers, through the CLI:
#   - bench files: `lager nets export`, `diff`, `apply` (a no-op on the box it
#     was exported from) and a file that does not fit being refused
#   - the ID net: `lager id new/add/set/check/export`, on the virtual source
#     always, and on an EEPROM and a USB stick when they are described below
#   - run records: `lager python --json` naming the bench and DUT UIDs, and
#     test/api/utility/test_id_net.py run on the box
#   - the registry: a throwaway git repository with a lager.yaml naming the
#     box's UIDs and a bench file exported from the box
#
# Safe on a working bench:
#   - The box's nets are never changed. The bench-file checks only export and
#     re-apply what is there, and refuse a file that would change anything.
#   - A box has one ID net. If it has one, the suite saves it (and the UIDs it
#     reads), removes it for the run, and puts it back at the end, UIDs too.
#   - Nothing is overwritten with --force unless LAGER_TEST_FORCE=1, so an
#     EEPROM or USB stick holding something else is left alone (and those
#     checks are skipped).
#
# Hardware sections run only when described (each is skipped otherwise):
#   LAGER_TEST_EEPROM   the `lager id add --source eeprom` options for an
#                       EEPROM wired to the box, e.g.
#                       "--adapter LabJack_T7 --sda FIO5 --scl FIO4 --chip-address 0x50"
#   LAGER_TEST_USB      the VID:PID of a FAT32 USB stick plugged into the box,
#                       e.g. 0781:5567. On a Linux box, first run
#                       `lager box-config udev add VID:PID --block` and
#                       `lager box-config apply`.
#   LAGER_TEST_USB_SERIAL  the stick's serial, when the box has several
#   LAGER_TEST_FORCE=1  allow writing over an EEPROM or stick that holds
#                       something other than a Lager ID
#
# The EEPROM and USB checks write test UIDs to the first 20 bytes of the chip
# or to LAGERID.TXT on the stick. If the box's own ID net uses the same chip
# or stick, its UIDs are written back at the end.
#
# USAGE:
#   ./bench_id.sh <BOX>
#   LAGER_TEST_EEPROM="--adapter LabJack_T7 --sda FIO5 --scl FIO4 --chip-address 0x50" \
#   LAGER_TEST_USB=0781:5567 ./bench_id.sh <BOX>
# ============================================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../../.." && pwd)"

source "${SCRIPT_DIR}/../../framework/colors.sh"
source "${SCRIPT_DIR}/../../framework/harness.sh"

set +e  # Don't exit on error - we want to track failures

init_harness

if [ $# -lt 1 ]; then
  echo "Usage: $0 <BOX>"
  exit 1
fi

BOX="$1"
ID_NAME="ci_id_$$"
WORK="$(mktemp -d)"
PY_TEST="${REPO_ROOT}/test/api/utility/test_id_net.py"
UID_RE='^[0-9a-f]{12}$'

# ------------------------------------------------------------
# Helpers
# ------------------------------------------------------------

# Run one check. $1 = description, $2 = detail printed on failure, the rest
# is the condition, run as a command: exit 0 passes.
check() {
  local desc="$1" detail="$2"
  shift 2
  echo -n "Test: $desc... "
  if "$@"; then
    track_test "pass"
  else
    track_test "fail"
    [ -n "$detail" ] && echo "    detail: $(printf '%s' "$detail" | head -4 | tr '\n' ' ')"
  fi
}

is_zero() { [ "$1" -eq 0 ]; }
not_zero() { [ "$1" -ne 0 ]; }
equals() { [ "$1" = "$2" ]; }
contains() { printf '%s' "$1" | grep -qi -- "$2"; }
# $1 = exit status, $2 = output, $3 = text the output must contain.
refused() { [ "$1" -ne 0 ] && contains "$2" "$3"; }
# $1 = exit status, $2 = the status expected, $3 = output, $4 = text it must contain.
exits_with() { [ "$1" -eq "$2" ] && contains "$3" "$4"; }

# Print field $1 (a dotted path, e.g. nets.match) of the JSON on stdin; prints
# "null" for null and nothing when missing or not JSON.
json_get() {
  python3 -c '
import json, sys
try:
    data = json.loads(sys.stdin.read())
except ValueError:
    sys.exit(0)
for part in sys.argv[1].split("."):
    if isinstance(data, dict) and part in data:
        data = data[part]
    elif isinstance(data, list) and part.isdigit() and int(part) < len(data):
        data = data[int(part)]
    else:
        sys.exit(0)
print("null" if data is None else (json.dumps(data) if isinstance(data, (dict, list)) else data))
' "$1"
}

# `lager id --json`, run outside any repository so no registry is involved.
id_json() { (cd "$WORK" && lager id --box "$BOX" --no-nets --json 2>/dev/null); }

# The box's saved nets as sorted "name role" lines: what must not change.
nets_snapshot() {
  lager nets --box "$BOX" --json 2>/dev/null | python3 -c '
import json, sys
try:
    nets = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
if isinstance(nets, dict):
    nets = nets.get("nets", [])
for n in sorted(nets, key=lambda n: (str(n.get("name")), str(n.get("role")))):
    print(n.get("name"), n.get("role"), n.get("address"), n.get("pin"))
'
}

# The saved records of every ID net on the box, as a JSON list.
id_records() {
  lager nets --box "$BOX" --json 2>/dev/null | python3 -c '
import json, sys
try:
    nets = json.load(sys.stdin)
except ValueError:
    nets = []
if isinstance(nets, dict):
    nets = nets.get("nets", [])
print(json.dumps([n for n in nets if n.get("role") == "id"]))
'
}

delete_id_net() { lager nets delete "$1" id --box "$BOX" --yes >/dev/null 2>&1; }

# `lager id add` options that recreate the ID net saved in record JSON $1.
add_options_for() {
  python3 -c '
import json, shlex, sys
rec = json.loads(sys.argv[1])
p = rec.get("params") or {}
src = p.get("source", "virtual")
out = ["--source", src, "--name", rec["name"]]
if src == "eeprom":
    out += ["--adapter", p["adapter"], "--chip-address", hex(int(p["chip_address"]))]
    if p.get("sda_pin") is not None:
        out += ["--sda", str(p["sda_pin"]), "--scl", str(p["scl_pin"])]
    if p.get("interface"):
        out += ["--interface", str(p["interface"])]
    if rec.get("address"):
        out += ["--adapter-address", rec["address"]]
elif src == "usb":
    out += ["--vid-pid", p["vid"] + ":" + p["pid"]]
    if p.get("serial"):
        out += ["--serial", p["serial"]]
print(" ".join(shlex.quote(x) for x in out))
' "$1"
}

ORIGINAL_ID=""      # the box's own ID net record, if it had one
ORIGINAL_BENCH=""   # and the UIDs it read
ORIGINAL_DUT=""

restore_original_id() {
  # Remove whatever this run created.
  for name in $(id_records | python3 -c 'import json,sys; print(" ".join(n["name"] for n in json.load(sys.stdin)))'); do
    delete_id_net "$name"
  done
  if [ -n "$ORIGINAL_ID" ]; then
    echo "Restoring the box's ID net..."
    eval "lager id add $(add_options_for "$ORIGINAL_ID") --box \"$BOX\"" >/dev/null 2>&1
    local args=()
    [ -n "$ORIGINAL_BENCH" ] && args+=(--bench "$ORIGINAL_BENCH")
    [ -n "$ORIGINAL_DUT" ] && args+=(--dut "$ORIGINAL_DUT")
    if [ ${#args[@]} -gt 0 ]; then
      lager id set "${args[@]}" --box "$BOX" >/dev/null 2>&1 \
        || echo "  could not write the original UIDs back: run lager id set ${args[*]} --box $BOX"
    fi
  fi
  rm -rf "$WORK"
}
harness_add_cleanup restore_original_id

echo "========================================================================"
echo "BENCH FILES, ID NET AND REGISTRY SUITE"
echo "========================================================================"
echo "Box:     $BOX"
echo "EEPROM:  ${LAGER_TEST_EEPROM:-(not described: skipped)}"
echo "USB:     ${LAGER_TEST_USB:-(not described: skipped)}"
echo ""

# ============================================================
# SECTION 1: PREFLIGHT AND COMMAND SURFACE
# ============================================================
start_section "Preflight and Command Surface"

OUT=$(lager nets --box "$BOX" 2>&1); RC=$?
check "1.1 the box answers lager nets" "$OUT" is_zero "$RC"

OUT=$(lager id --help 2>&1)
for sub in new set add check export; do
  check "1.2 lager id offers '$sub'" "$OUT" contains "$OUT" "  $sub "
done
OUT=$(lager nets --help 2>&1)
for sub in apply diff export; do
  check "1.3 lager nets offers '$sub'" "$OUT" contains "$OUT" "  $sub "
done

# Save the box's own ID net, if any, and take it off for the run.
RECORDS=$(id_records)
COUNT=$(printf '%s' "$RECORDS" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))' 2>/dev/null)
if [ "${COUNT:-0}" -gt 1 ]; then
  echo "The box has $COUNT ID nets; leave one before running this suite."
  exit 1
fi
if [ "${COUNT:-0}" -eq 1 ]; then
  ORIGINAL_ID=$(printf '%s' "$RECORDS" | python3 -c 'import json,sys; print(json.dumps(json.load(sys.stdin)[0]))')
  CURRENT=$(id_json)
  ORIGINAL_BENCH=$(printf '%s' "$CURRENT" | json_get bench | grep -E "$UID_RE")
  ORIGINAL_DUT=$(printf '%s' "$CURRENT" | json_get dut | grep -E "$UID_RE")
  NAME=$(printf '%s' "$ORIGINAL_ID" | json_get name)
  echo "  the box's ID net '$NAME' (bench=${ORIGINAL_BENCH:-none} dut=${ORIGINAL_DUT:-none}) is put back at the end"
  delete_id_net "$NAME"
fi

OUT=$(cd "$WORK" && lager id --box "$BOX" 2>&1); RC=$?
if contains "$OUT" "does not know about ID nets"; then
  check "1.4 the box serves ID nets (update it with lager update)" "$OUT" false
  print_summary; exit_with_status
fi
check "1.4 with no ID net, lager id says how to add one" "$OUT" \
  contains "$OUT" "lager id add"

# ============================================================
# SECTION 2: UIDS
# ============================================================
start_section "UIDs"

OUT=$(lager id new --count 3 2>&1); RC=$?
check "2.1 lager id new exits 0" "$OUT" is_zero "$RC"
check "2.2 three UIDs of 12 hex characters" "$OUT" \
  [ "$(printf '%s\n' "$OUT" | grep -cE "$UID_RE")" -eq 3 ]
check "2.3 all different" "$OUT" [ "$(printf '%s\n' "$OUT" | sort -u | wc -l | tr -d ' ')" -eq 3 ]

read -r BENCH_UID DUT_UID DUT2_UID <<< "$(printf '%s\n' "$OUT" | tr '\n' ' ')"

# ============================================================
# SECTION 3: BENCH FILES (the box's nets are never changed)
# ============================================================
start_section "Bench Files"

BEFORE=$(nets_snapshot)
mkdir -p "$WORK/bench"
OUT=$(lager nets export -o "$WORK/bench/bench.yaml" --summary "Exported by bench_id.sh" --box "$BOX" 2>&1); RC=$?
check "3.1 nets export writes a bench file" "$OUT" [ "$RC" -eq 0 -a -s "$WORK/bench/bench.yaml" ]
LEFT_OUT=$(printf '%s' "$OUT" | grep -c "Left out")
[ "$LEFT_OUT" -gt 0 ] && echo "  export left out $LEFT_OUT net(s):" && printf '%s\n' "$OUT" | grep "Left out" | sed 's/^/    /'

OUT=$(lager nets diff "$WORK/bench/bench.yaml" --box "$BOX" 2>&1); RC=$?
if [ "$RC" -eq 0 ]; then
  check "3.2 the exported file matches the box" "$OUT" true
  OUT=$(lager nets apply "$WORK/bench/bench.yaml" --box "$BOX" 2>&1); RC=$?
  check "3.3 applying it changes nothing and says the box already matches" "$OUT" \
    exits_with "$RC" 0 "$OUT" "already match"
  EXPORT_COMPLETE=1
else
  # Nets whose instrument is unplugged are left out of an export, and then
  # show as extra on the box: not a fault in the bench-file code.
  skip_test "3.2-3.3 export then apply is a no-op" "the export left nets out (see above); diff: $(printf '%s' "$OUT" | head -3 | tr '\n' ' ')"
  EXPORT_COMPLETE=0
fi

OUT=$(lager nets diff "$WORK/bench/bench.yaml" --box "$BOX" --json 2>/dev/null)
check "3.5 diff --json prints a comparison" "$OUT" [ -n "$(printf '%s' "$OUT" | json_get matches)" ]

cp "$WORK/bench/bench.yaml" "$WORK/bench/bad.yaml"
printf '  - {name: ci_ghost_%s, type: gpio, instrument: NoSuchInstrument_XYZ, channel: 1}\n' "$$" >> "$WORK/bench/bad.yaml"
OUT=$(lager nets apply "$WORK/bench/bad.yaml" --box "$BOX" 2>&1); RC=$?
check "3.6 a net on an instrument the box lacks is refused" "$OUT" \
  refused "$RC" "$OUT" "NoSuchInstrument_XYZ"
check "3.7 the box's nets are unchanged" "" equals "$(nets_snapshot)" "$BEFORE"

# ============================================================
# SECTION 4: VIRTUAL ID NET
# ============================================================
start_section "Virtual ID Net"

OUT=$(lager id add --source virtual --name "$ID_NAME" --bench "$BENCH_UID" --dut "$DUT_UID" --box "$BOX" 2>&1); RC=$?
check "4.1 lager id add --source virtual" "$OUT" is_zero "$RC"
J=$(id_json)
check "4.2 lager id reads the bench UID" "$J" equals "$(printf '%s' "$J" | json_get bench)" "$BENCH_UID"
check "4.3 and the DUT UID" "$J" equals "$(printf '%s' "$J" | json_get dut)" "$DUT_UID"

OUT=$(lager id add --source virtual --name "${ID_NAME}_2" --box "$BOX" 2>&1); RC=$?
check "4.4 a second ID net is refused" "$OUT" refused "$RC" "$OUT" "already has an ID net"

OUT=$(lager id set --dut "$DUT2_UID" --box "$BOX" 2>&1); RC=$?
J=$(id_json)
check "4.5 lager id set --dut changes the DUT" "$OUT$J" equals "$(printf '%s' "$J" | json_get dut)" "$DUT2_UID"
check "4.6 and keeps the bench" "$J" equals "$(printf '%s' "$J" | json_get bench)" "$BENCH_UID"

OUT=$(lager id set --dut nope --box "$BOX" 2>&1); RC=$?
check "4.7 a malformed UID is refused" "$OUT" exits_with "$RC" 2 "$OUT" "not a UID"

OUT=$(lager python "$PY_TEST" --box "$BOX" --env "LAGER_TEST_EXPECT_BENCH=$BENCH_UID" --env "LAGER_TEST_EXPECT_DUT=$DUT2_UID" 2>&1); RC=$?
check "4.8 test_id_net.py passes on the box" "$(printf '%s' "$OUT" | grep FAIL)" is_zero "$RC"

printf 'print("hello")\n' > "$WORK/hello.py"
OUT=$(lager python "$WORK/hello.py" --box "$BOX" --json 2>/dev/null); RC=$?
check "4.9 the run record names the bench UID" "$OUT" equals "$(printf '%s' "$OUT" | json_get bench_uid)" "$BENCH_UID"
check "4.10 and the DUT UID" "$OUT" equals "$(printf '%s' "$OUT" | json_get dut_uid)" "$DUT2_UID"

OUT=$(lager id set --bench none --box "$BOX" 2>&1)
J=$(id_json)
check "4.11 lager id set --bench none clears it" "$J" equals "$(printf '%s' "$J" | json_get bench)" "null"
lager id set --bench "$BENCH_UID" --dut "$DUT_UID" --box "$BOX" >/dev/null 2>&1

if [ "$EXPORT_COMPLETE" -eq 1 ]; then
  OUT=$(lager nets apply "$WORK/bench/bench.yaml" --force --yes --box "$BOX" 2>&1); RC=$?
  J=$(id_json)
  check "4.12 nets apply --force leaves the ID net alone" "$OUT" \
    equals "$(printf '%s' "$J" | json_get net)" "$ID_NAME"
  check "4.13 and changes no net" "" equals "$(nets_snapshot | grep -v " id ")" "$(printf '%s\n' "$BEFORE" | grep -v " id ")"
else
  skip_test "4.12-4.13 apply --force leaves the ID net alone" "the export was incomplete"
fi

# ============================================================
# SECTION 5: REGISTRY (a throwaway git repository)
# ============================================================
start_section "Registry"

if ! command -v git >/dev/null; then
  skip_test "5.x registry" "git is not installed"
else
  REPO="$WORK/project"
  mkdir -p "$REPO/benches/test-bench" "$REPO/hardware/test-board"
  cp -R "$WORK/bench/." "$REPO/benches/test-bench/"
  rm -f "$REPO/benches/test-bench/bad.yaml"
  printf 'Test board for bench_id.sh\n' > "$REPO/hardware/test-board/README.md"
  (cd "$REPO" && git init -q -b main && git config user.email ci@example.com \
     && git config user.name ci && git add -A && git commit -q -m "bench and board")
  REV=$(cd "$REPO" && git rev-parse --short=12 HEAD)
  printf 'benches:\n  %s: {path: benches/test-bench, rev: %s}\nduts:\n  %s: {path: hardware/test-board, rev: %s}\n' \
    "$BENCH_UID" "$REV" "$DUT_UID" "$REV" > "$REPO/lager.yaml"
  (cd "$REPO" && git add -A && git commit -q -m registry)

  OUT=$(cd "$REPO" && lager id check 2>&1); RC=$?
  check "5.1 lager id check passes" "$OUT" is_zero "$RC"

  J=$(cd "$REPO/benches" && lager id --box "$BOX" --json 2>/dev/null)
  check "5.2 lager id finds the bench in lager.yaml" "$J" \
    equals "$(printf '%s' "$J" | json_get bench_entry.path)" "benches/test-bench"
  check "5.3 and the DUT" "$J" equals "$(printf '%s' "$J" | json_get dut_entry.path)" "hardware/test-board"
  check "5.4 and the bench's summary" "$J" \
    equals "$(printf '%s' "$J" | json_get bench_entry.summary)" "Exported by bench_id.sh"
  if [ "$EXPORT_COMPLETE" -eq 1 ]; then
    check "5.5 every net in the pinned bench file matches the box" "$J" \
      equals "$(printf '%s' "$J" | json_get nets.match)" "$(printf '%s' "$J" | json_get nets.defined)"
  else
    skip_test "5.5 nets match" "the export was incomplete"
  fi

  OUT=$(cd "$REPO" && lager id export --box "$BOX" --to "$WORK/exported" 2>&1); RC=$?
  check "5.6 lager id export writes the pinned bench file" "$OUT" \
    [ "$RC" -eq 0 -a -s "$WORK/exported/benches/test-bench/bench.yaml" ]

  lager id set --dut "$DUT2_UID" --box "$BOX" >/dev/null 2>&1
  OUT=$(cd "$REPO" && lager id --box "$BOX" --no-nets 2>&1)
  check "5.7 a UID not in lager.yaml is named" "$OUT" contains "$OUT" "$DUT2_UID is not in lager.yaml"
fi
delete_id_net "$ID_NAME"

# ============================================================
# SECTIONS 6-7: EEPROM AND USB STICK
# ============================================================

# Exercise one hardware-backed ID net. $1 = section number, $2 = label,
# the rest = `lager id add` options.
hardware_id_tests() {
  local n="$1" label="$2"
  shift 2
  local force=()
  [ "${LAGER_TEST_FORCE:-0}" = "1" ] && force=(--force)

  OUT=$(lager id add --name "$ID_NAME" "$@" --box "$BOX" 2>&1); RC=$?
  check "$n.1 lager id add ($label)" "$OUT" is_zero "$RC"
  [ "$RC" -ne 0 ] && return

  OUT=$(cd "$WORK" && lager id --box "$BOX" --no-nets 2>&1); RC=$?
  if [ "$RC" -eq 0 ]; then
    echo "  it already holds an ID: $(printf '%s' "$OUT" | head -2 | tr '\n' ' ')"
  elif contains "$OUT" "blank"; then
    echo "  it is blank (no ID yet)"
  elif contains "$OUT" "Lager ID"; then  # "does not hold a Lager ID", "is not a Lager ID file"
    echo "  it holds something other than a Lager ID"
    if [ ${#force[@]} -eq 0 ]; then
      skip_test "$n.2-$n.8 writing the $label" "it holds other data; set LAGER_TEST_FORCE=1 to overwrite it"
      delete_id_net "$ID_NAME"
      return
    fi
  else
    check "$n.2 the $label can be read" "$OUT" false
    delete_id_net "$ID_NAME"
    return
  fi

  OUT=$(lager id set --bench "$BENCH_UID" --dut "$DUT_UID" "${force[@]}" --box "$BOX" 2>&1); RC=$?
  check "$n.2 lager id set writes both UIDs to the $label" "$OUT" is_zero "$RC"
  J=$(id_json)
  check "$n.3 and reads them back" "$J" \
    [ "$(printf '%s' "$J" | json_get bench)" = "$BENCH_UID" -a "$(printf '%s' "$J" | json_get dut)" = "$DUT_UID" ]

  lager id set --dut "$DUT2_UID" --box "$BOX" >/dev/null 2>&1
  J=$(id_json)
  check "$n.4 changing the DUT keeps the bench" "$J" \
    [ "$(printf '%s' "$J" | json_get bench)" = "$BENCH_UID" -a "$(printf '%s' "$J" | json_get dut)" = "$DUT2_UID" ]

  # The UIDs live in the hardware: a new ID net on the same chip or stick
  # reads the same ones.
  delete_id_net "$ID_NAME"
  lager id add --name "$ID_NAME" "$@" --box "$BOX" >/dev/null 2>&1
  J=$(id_json)
  check "$n.5 a new ID net on the same $label reads the same UIDs" "$J" \
    equals "$(printf '%s' "$J" | json_get dut)" "$DUT2_UID"

  OUT=$(lager python "$PY_TEST" --box "$BOX" --env "LAGER_TEST_EXPECT_BENCH=$BENCH_UID" --env "LAGER_TEST_EXPECT_DUT=$DUT2_UID" 2>&1); RC=$?
  check "$n.6 test_id_net.py passes on the box" "$(printf '%s' "$OUT" | grep FAIL)" is_zero "$RC"

  OUT=$(lager python "$WORK/hello.py" --box "$BOX" --json 2>/dev/null)
  check "$n.7 the run record names the UIDs from the $label" "$OUT" \
    [ "$(printf '%s' "$OUT" | json_get bench_uid)" = "$BENCH_UID" -a "$(printf '%s' "$OUT" | json_get dut_uid)" = "$DUT2_UID" ]

  OUT=$(lager id set --bench none --dut none --box "$BOX" 2>&1); RC=$?
  J=$(id_json)
  check "$n.8 clearing both UIDs" "$OUT" \
    [ "$(printf '%s' "$J" | json_get bench)" = "null" -a "$(printf '%s' "$J" | json_get dut)" = "null" ]
  delete_id_net "$ID_NAME"
}

start_section "EEPROM ID Net"
if [ -n "${LAGER_TEST_EEPROM:-}" ]; then
  # shellcheck disable=SC2086  # the options are meant to split
  hardware_id_tests 6 "EEPROM" --source eeprom $LAGER_TEST_EEPROM
else
  skip_test "6.x EEPROM ID net" "LAGER_TEST_EEPROM is not set"
fi

start_section "USB Stick ID Net"
if [ -n "${LAGER_TEST_USB:-}" ]; then
  USB_OPTS=(--source usb --vid-pid "$LAGER_TEST_USB")
  [ -n "${LAGER_TEST_USB_SERIAL:-}" ] && USB_OPTS+=(--serial "$LAGER_TEST_USB_SERIAL")
  hardware_id_tests 7 "USB stick" "${USB_OPTS[@]}"
else
  skip_test "7.x USB stick ID net" "LAGER_TEST_USB is not set"
fi

print_summary
exit_with_status
