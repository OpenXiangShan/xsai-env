#!/usr/bin/env bash
# Prepare an isolated, no-DPI SimTop package. No hardware access.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
input=${1:?generated build directory required}
out=${2:?new package directory required}

die() {
  echo "error: $*" >&2
  exit 1
}

options=()
case ${PLDM_TRACE_SKIP_INIT:-1} in
  1) options+=(--skip-trace-init) ;;
  0) ;;
  *) echo "PLDM_TRACE_SKIP_INIT must be 0 or 1" >&2; exit 2 ;;
esac

: "${NOOP_HOME:?source env.sh first}"
difftest="$NOOP_HOME/difftest"
if [[ ! -f "$difftest/Makefile" || ! -f "$difftest/src/test/vsrc/vcs/top.v" || ! -d "$difftest/scripts" ]]; then
  die "incomplete XSAI/difftest ($difftest); initialize the difftest submodule first"
fi

[[ -s "$input/pldm-trace.tsv" ]] || die "missing or empty manifest: $input/pldm-trace.tsv"
[[ -s "$input/rtl/SimTop.sv" ]] || die "missing or empty SimTop RTL: $input/rtl/SimTop.sv"
[[ -d "$input/generated-src" ]] || die "missing generated-src directory: $input/generated-src"
[[ ! -e "$input/rtl/MemoryRequestHelper.v" ]] || die "incompatible MemoryRequestHelper.v found (elaborate with WITH_DRAMSIM3=0)"

if [[ -e "$out" || -L "$out" ]]; then
  die "package directory already exists: $out (choose a fresh PLDM_TRACE_DIR or remove it explicitly)"
fi

mkdir -p "$(dirname "$out")"
mkdir "$out"
pkg=$out/XSAI
mkdir -p "$pkg/build" "$pkg/difftest"
# FIRRTL intermediates can be several GiB and are unused by xeCompile.
tar -C "$input" --exclude='*.fir' -cf - rtl generated-src pldm-trace.tsv |
  tar -C "$pkg/build" -xf -
cp -r "$difftest"/{src,scripts,Makefile,*.mk} "$pkg/difftest/"
cp "$root/host"/{build-dpi.sh,pldm_trace_dpi.c} "$root/pldm_trace.py" "$out/"
# Mirror XSAI/Makefile PLDM postprocessing (SED_IFNDEF / $fatal / $error) on the copy only.
sed -i -e 's/\$fatal/\$finish/g' \
  -e '/sed/! { \|`ifndef SYNTHESIS\t// src/main/scala/device/RocketDebugWrapper.scala|, \|`endif // not def SYNTHESIS| { \|`ifndef SYNTHESIS\t// src/main/scala/device/RocketDebugWrapper.scala|d; \|`endif // not def SYNTHESIS|d; } }' \
  -e "s/\$error(/\$fwrite(32'h80000002, /g" "$pkg"/build/rtl/*.sv
python3 -B "$root/scripts/install.py" "$pkg" "${options[@]}"
