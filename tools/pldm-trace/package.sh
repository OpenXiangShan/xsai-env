#!/usr/bin/env bash
# Prepare an isolated, no-DPI SimTop package. No hardware access.
set -euo pipefail
src=$(cd "$(dirname "$0")" && pwd)
input=${1:?generated build directory required}
out=${2:?new package directory required}
test -s "$input/pldm-trace.tsv"
test -s "$input/rtl/SimTop.sv"
test ! -e "$input/rtl/MemoryRequestHelper.v"
mkdir "$out"
pkg=$out/XSAI
mkdir -p "$pkg/build" "$pkg/difftest"
# FIRRTL intermediates can be several GiB and are unused by xeCompile.
tar -C "$input" --exclude='*.fir' -cf - rtl generated-src pldm-trace.tsv |
  tar -C "$pkg/build" -xf -
cp -r "${NOOP_HOME:?source env.sh first}"/difftest/{src,scripts,Makefile,*.mk} "$pkg/difftest/"
cp "$src"/{decode.py,gfifo.py,lifetime.py,occupancy.py,slice.py,pldm_trace_dpi.c} "$out/"
# Mirror XSAI/Makefile PLDM postprocessing on the copy only.
sed -i -e 's/\$fatal/\$finish/g' \
  -e '/sed/! { \|`ifndef SYNTHESIS\t// src/main/scala/device/RocketDebugWrapper.scala|, \|`endif // not def SYNTHESIS| { \|`ifndef SYNTHESIS\t// src/main/scala/device/RocketDebugWrapper.scala|d; \|`endif // not def SYNTHESIS|d; } }' \
  -e "s/\$error(/\$fwrite(32'h80000002, /g" "$pkg"/build/rtl/*.sv
options=()
case ${PLDM_TRACE_SKIP_INIT:-1} in
  1) options+=(--skip-trace-init) ;;
  0) ;;
  *) echo "PLDM_TRACE_SKIP_INIT must be 0 or 1" >&2; exit 2 ;;
esac
python3 -B "$src/install.py" "$pkg" "${options[@]}"
