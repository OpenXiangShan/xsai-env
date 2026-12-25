---
name: xsai-performance
description: Run matched xsai-blas, ggml-xsai and llama-bench-am performance iterations in xsai-env. Use when comparing weight formats, kernel routes, PP256 layers or full-graph simulated prefill.
---

# XSAI Performance Iteration

Use the pinned `xsai-env` workspace as the integration boundary. Keep operator,
layer and full-graph measurements distinct. A simulator trap proves execution;
the checked route and numerical comparison prove that the intended work ran.

## Prepare a pinned workspace

From the repository root:

```bash
source env.sh
make xsai-software-init
```

Set `LLVM_HOME` to the AME-capable LLVM installation and `RISCV` to the GNU
toolchain containing `sysroot/` if the environment did not detect them.
Record the parent revision and every submodule pin with each experiment:

```bash
git rev-parse HEAD
git submodule status --recursive
```

Do not use `git submodule update --remote` for a benchmark. The gitlinks and
`VERSIONS` identify the tested software stack.

## Compare weight formats on one layer

Use the same PP256 workload and simulator preset for each format:

```bash
set -o pipefail
mkdir -p build/perf
for format in channel tensor group; do
    make -j8 llama-bench-am WEIGHTS="$format" \
        2>&1 | tee "build/perf/layer-$format.log"
done
```

The parent target selects PP256, TG0, XSAI attention, KV on XSAI,
`DefaultMatrixConfig`, no warmup and one repetition. Its default software
tile is 128 rows; `ROWS=64` changes the BLAS tile, not the simulator PE count.
The default hardware preset has 128 matrix rows and 8×8 PE.

The formats are different algorithms: `channel` has per-output-channel scales,
`tensor` has one scale for the tensor, and `group` is Q8_0 with groups of 32.
Do not describe them as a common quantization with a tuning parameter.

Validate the logs and compare two runs while allowing only the intended format
to vary:

```bash
app=nexus-am/apps/llama-bench-am
python3 -B "$app/host/test_replay.py" --rtl-config DefaultMatrixConfig \
    build/perf/layer-channel.log build/perf/layer-tensor.log build/perf/layer-group.log
python3 -B scripts/xsai-performance-compare.py --vary weights \
    build/perf/layer-channel.log build/perf/layer-tensor.log
```

The comparison tool validates both input logs, checks that the workload,
geometry and dispatch match except for fields named with `--vary`, and reports
cycles, route counters, numerical error and artifact hashes. Add
`--max-regression-percent N` to make a candidate slowdown beyond `N` fail.
There is no default performance threshold; choose one appropriate to the
experiment.

## Compare a kernel change

Keep baseline and candidate worktrees separate. Build and run the same layer
command in each worktree, saving logs outside the worktrees so identical
`build/` paths cannot overwrite each other. Record each checkout's parent and
submodule revisions alongside the logs, then pass the parent revisions to the
comparison report:

```bash
BASELINE_REV=$(git -C /path/to/baseline rev-parse HEAD)
CANDIDATE_REV=$(git -C /path/to/candidate rev-parse HEAD)
python3 -B scripts/xsai-performance-compare.py \
    --baseline-revision "$BASELINE_REV" --candidate-revision "$CANDIDATE_REV" \
    baseline-layer.log candidate-layer.log
```

Do not vary multiple inputs in one comparison. For example, use
`--vary fused_q8` only to isolate the fused path, or `--vary weights` only to
compare formats. The checker rejects a geometry, graph, fixture, routing or
dispatch mismatch.

For a broader run, use the 28-layer zero-weight graph:

```bash
app=nexus-am/apps/llama-bench-am
make -j8 -C "$app" check PP=256 TG=0 KV=xsai \
    RTL_CONFIG=DefaultMatrixConfig ROWS=128 WEIGHTS=channel \
    SCOPE=model FIXTURE=zero WARMUP=0 REPS=1 \
    2>&1 | tee build/perf/model-channel.log
python3 -B "$app/host/test_replay.py" --rtl-config DefaultMatrixConfig \
    build/perf/model-channel.log
```

Use the `MEASURE part=model` cycles for the complete synthetic graph. Report
tokens/s only with the assumed `TPS_MHZ`; this zero-weight replay is not a run
with trained weights and is not a board measurement. Never multiply the
single-layer cycles by 28 and call that a full-model result.

## BLAS operator runs and configuration matching

BLAS operator examples are useful for kernel correctness and local screening.
The pinned QKV `benchmarks/targets/cmodel/run.sh` selects
`--rtl-config DefaultMatrix2TopsConfig` (128 rows, 4×4 PE) and its documented
QKV build enables ZVFEXP. The default AM replay above uses
`DefaultMatrixConfig` (128 rows, 8×8 PE) and disables ZVFEXP. For a 2T
comparison, use the same simulator executable and preset for both runs:

```bash
set -o pipefail
mkdir -p build/perf
make -j8 -C tools/xsai-perf-sim
export XSAI_PERF_SIM="$PWD/tools/xsai-perf-sim/build/xsai-perf-sim"
make -j8 llama-bench-am RTL_CONFIG=DefaultMatrix2TopsConfig WEIGHTS=channel \
    2>&1 | tee build/perf/layer-channel-2t.log
python3 -B nexus-am/apps/llama-bench-am/host/test_replay.py \
    --rtl-config DefaultMatrix2TopsConfig build/perf/layer-channel-2t.log
```

When checking QKV against the integrated stack, link the QKV workload against
the `xsai-blas.a` artifact emitted by the AM log and run the same
`xsai-perf-sim` binary with `--rtl-config DefaultMatrix2TopsConfig`. Check
`XSAI_QKV PASS` in the UART output and `rows=128`, `pe=4`, `GOOD trap` and
`CMODEL PASS` in the trace. Compare the library and simulator hashes with the
AM log. QKV and a full layer execute different workloads; report their cycles
separately.

For the pinned `qkv` example, build its workload objects first using the BLAS
testing guide. Then relink those objects against the provider archive emitted
in the AM replay log:

```bash
(cd software/xsai-blas
 cmake --preset am-xsai -B build/qkv-am -DXSAI_BLAS_AME_TENSOR_MN=128 \
     -DXSAI_BLAS_RVV_MARCH=rv64gcv_zvl128b_zba_zbb_zbc_zbs_zvfhmin \
     -DXSAI_BLAS_ENABLE_ZVFEXP=ON
 cmake --build build/qkv-am -j8
 QWEN_ARCHIVE="$PWD/build/qkv-am/xsai-blas-riscv64-xs.a" \
     OUT=build/qkv-sim bash benchmarks/targets/cmodel/run.sh qkv)
prior=software/xsai-blas/build/qkv-sim
out=build/perf/qkv-2t
mkdir -p "$out"
archive=$(awk '/^ARTIFACT path=.*xsai-blas\.a /{sub("path=","",$2); print $2}' \
    build/perf/layer-channel-2t.log)
"$LLVM_HOME/bin/ld.lld" --gc-sections -T software/xsai-blas/tests/nemu-cpp/linker.ld \
    "$prior/start.o" "$prior/qkv.o" "$prior/ops.o" "$prior/arena.o" "$archive" \
    "$RISCV/sysroot/usr/lib/libm.a" "$RISCV/sysroot/usr/lib/libc.a" -o "$out/qkv.elf"
"$LLVM_HOME/bin/llvm-objcopy" -O binary "$out/qkv.elf" "$out/qkv.bin"
"$XSAI_PERF_SIM" --rtl-config DefaultMatrix2TopsConfig --dump-config > "$out/config.txt"
"$XSAI_PERF_SIM" --rtl-config DefaultMatrix2TopsConfig --limit 5000000000 \
    --verify --trace --live "$out/qkv.bin" > "$out/qkv.txt" 2> "$out/qkv.trace"
grep 'XSAI_QKV PASS' "$out/qkv.txt"
grep -E 'MATRIX |GOOD trap|CMODEL PASS' "$out/qkv.trace"
sha256sum "$XSAI_PERF_SIM" "$archive" "$out/qkv.bin" > "$out/hashes"
```

## Read the evidence

- `MATRIX`: hardware geometry and executed instruction counts.
- `SCHEDULE`: graph range, split count and scheduled XSAI GEMMs.
- `ROUTE`: scalar, RVV, AME and fused dispatch counts.
- `COMPUTE`: BLAS calls, GEMM cycles, scratch and failures.
- `DIFF`: checked element count and numerical error.
- `MEASURE`: cycles for the named operator, layer or graph scope.
- `ARTIFACT`: hashes for the simulator, executable, graph, fixture and BLAS.
- Final `llama-bench-am PASS`: the app-level workload contract completed.

Host wall time measures compilation and simulator runtime, not accelerator
throughput. For a candidate performance claim, retain correctness checks,
matched configuration, route evidence, source revisions and artifact hashes.
