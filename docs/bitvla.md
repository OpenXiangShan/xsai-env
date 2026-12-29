# Run BitVLA v1 and v2 on XSAI RTL

The payload for `make run-emu` is a **bootable NEMU Linux image** (`gcpt.bin`)
with the CLI, model pair, inputs and guest command inside. A GGUF file, the
Linux executable and the QEMU boot image cannot be passed in its place.

- **Already have an image and matching simulators?** [Run the image](#run-the-image).
- **Need the simulators?** [Prepare the checkout](#prepare-the-checkout) and
  [build NEMU and OpenLLC](#build-nemu-and-openllc).
- **Starting from BF16 weights?** [Build the workload](#build-the-workload),
  [choose the guest settings](#guest-settings) and [package the image](#package-the-image).

> **Source availability.** The default software pins in this repository do
> not yet provide the complete BitVLA converter, CLI and native BitMTE kernels.
> For a source build, obtain the matching BitVLA-enabled `software/llama.cpp`
> and `software/xsai-blas` trees from the workload provider. A prebuilt image
> skips those dependencies. No model data or images are distributed here.

## Run the image

Use Bash at the xsai-env root in a fresh shell. Replace the example path
with the absolute path to the image. A provider may name the same type of
image `nemu.bin`. If you built it below, use `payload="$out/gcpt.bin"`
in the build shell. Verify its checksum against the provider's record.

```bash
source env.sh
set -eo pipefail
test "$XS_PROJECT_ROOT" = "$PWD"
test "$NOOP_HOME" = "$PWD/XSAI"
payload=/absolute/path/to/v2/gcpt.bin
test -s "$payload"
sha256sum "$payload"
test -x "$NEMU_HOME/build/riscv64-nemu-interpreter"
mkdir -p log
run=$(mktemp -d "$PWD/log/bitvla.XXXXXXXX")
make run-nemu PAYLOAD="$payload" 2>&1 | tee "$run/nemu.log"
```

Check [the result](#check-the-result) before spending RTL time. Use the
**same bytes** on both simulators. The NEMU image embeds the device tree.
The simulator must cover the guest's entire memory map, including the
reserved high addresses. Setting `MEMORY` on `make run-emu` does not resize
the RTL memory model.

```bash
export LD_LIBRARY_PATH="$PWD/DRAMsim3:$PWD/DRAMsim3/build${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export EMU_BIN="$NOOP_HOME/build/emu"
test -x "$EMU_BIN"
sha256sum "$EMU_BIN"
make run-emu PAYLOAD="$payload" LOG=1 DIFF=0
```

`LOG=1` prints the log paths under `log/`. Inspect both `.log` and
`.err.log`. The guest console and the final trap can be in different files.
`DIFF=0` runs standalone RTL with no instruction comparison.
For DiffTest, use `DIFF=1` with a matching BitMTE reference at
`XSAI/ready-to-run/riscv64-nemu-interpreter-so`, or specify the reference
explicitly with `./scripts/run-emu.sh --log --diff --diff-so "$ref" "$payload"`.

A full Linux prediction is expensive on RTL. The examples below use
dispatch markers from Linux runs on NEMU. Verify completion separately
on RTL for the image and RTL revision you use. For a short operator test,
pass a compatible bare-metal `.bin` to the same RTL command and check that
test's own numerical result and exit trap. It covers only that operator.

## Check the result

1. Check the simulator exit status and both logs. For the guest below, look
   for `BITVLA_LINUX_BEGIN recipe=v1` or `recipe=v2`, `BitVLA action prediction complete`,
   `BITVLA_LINUX_END rc=0` and `HIT GOOD TRAP`. A timeout, bad trap,
   missing output or early simulator finish leaves the run unverified.
2. Check the JSON `normalized_actions` and `actions`. Each must have eight
   rows of seven finite numbers for this model. Compare them with a trusted
   reference using the same recipe, images, prompt, proprioception, statistics
   and attention settings. A successful exit alone does not check accuracy.
3. With tracing enabled, check the actual layer names and routes. For example,
   `v.blk.0.attn_k.weight` should report `XSAI_BIT path=ame` with `W=2 A=8`
   for v1 or `W=1 A=4` for v2. This is the BitMTE route for packed
   projections. With FA on, check `XSAI_FA path=ame mode=bf16` or
   `mode=a8-w1` as selected. For direct packing, also check `pack=direct`.
   Check `XSAI_POOL` for `physical=1` and a peak within the 1 GiB capacity.
   Investigate fallback or allocation errors before reporting acceleration.
4. For timing, remove the tracing exports from the guest, rebuild the image
   and compare RTL cycles over the same workload interval and hardware
   configuration. Keep the input checksums and the two image hashes.

## Prepare the checkout

Follow the [repository setup](../README.md) for dependencies. Only run
initialization on a **fresh checkout**, before selecting workload revisions.
Force initialization can overwrite local submodule changes.

```bash
source env.sh
make init-force
```

For a source build also run `make xsai-software-init` before installing the
BitVLA changes. This step needs access to the optional software repositories.

## Build NEMU and OpenLLC

Use the component revisions recorded with the payload. The following is a
reference BitMTE configuration for a fresh checkout. The XSAI revision
pins CUTE `6d60b55` and XSAICache `1186ab3`. Skip this section if you
already have matching builds. Use separate build trees for different RTL
configurations to avoid reusing stale generated sources.

```bash
set -eo pipefail
xsai_rev=b6b38e6084975c7ba2e97be529abbf8ab6426de1
nemu_rev=cc38d045f381554db97f11f6584105e6e491b473
git -C XSAI fetch origin "$xsai_rev"
git -C XSAI switch --detach "$xsai_rev"
make -C XSAI init
git -C XSAI/CUTE rev-parse HEAD
git -C NEMU fetch origin "$nemu_rev"
git -C NEMU switch --detach "$nemu_rev"
make nemu

make -C DRAMsim3 -j4 libdramsim3.so
mkdir -p DRAMsim3/build
if [ ! -e DRAMsim3/build/libdramsim3.so ]; then
    ln -s ../libdramsim3.so DRAMsim3/build/
fi
export LD_LIBRARY_PATH="$PWD/DRAMsim3:$PWD/DRAMsim3/build${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
make xsai LLC=OpenLLC
test -x XSAI/build/emu
test -s XSAI/build/rtl/OpenLLC.sv
grep -E 'OpenLLC +[a-zA-Z_0-9]+ *\(' XSAI/build/rtl/XSTop.sv
```

The top-level `xsai` target builds Verilator with `DefaultMatrixConfig`.
If you have a payload, return to [Run the image](#run-the-image).

## Build the workload

### Cross-compile one CLI for both recipes

Use [AME LLVM](../README.md#getting-ame-llvm) with `xbitmte` support and
a matching RISC-V GNU toolchain with a Linux sysroot. Set `LLVM_HOME` and
`RISCV` before sourcing `env.sh`. After installing the adapted sources,
check the interfaces below. Stop if any are missing. Keep the precise
component revisions and any patches with your build record.

```bash
source env.sh
set -eo pipefail
llama=software/llama.cpp
blas=software/xsai-blas
test -x "$LLVM_HOME/bin/clang++"
test -d "$RISCV/sysroot"
test -f "$llama/tools/mtmd/bitvla-cli.cpp"
grep -q 'llama-bitvla-cli' "$llama/tools/mtmd/CMakeLists.txt"
grep -q 'BITVLA_QUANT' "$llama/convert_hf_to_gguf.py"
test -f "$blas/include/xsai/bitmte.hpp"
grep -q 'XSAI_BLAS_ENABLE_BITMTE' "$blas/CMakeLists.txt"
make -C firmware check-external-dtsgen

d="$PWD/build/xsai-blas/linux"
cmake -S "$blas" -B "$d" \
    -DCMAKE_TOOLCHAIN_FILE="$PWD/$blas/cmake/riscv64-linux.cmake" \
    -DXSAI_BLAS_ENABLE_BITMTE=ON -DXSAI_BLAS_BUILD_TESTS=OFF \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_POSITION_INDEPENDENT_CODE=ON \
    -DCMAKE_INSTALL_LIBDIR=lib -DCMAKE_INSTALL_PREFIX="$d/install"
make xsai-blas-linux NPROC=4
grep -Fx 'XSAI_BLAS_ENABLE_BITMTE:BOOL=ON' "$d/CMakeCache.txt"

cmake -S "$llama" -B build/llama-rv -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_TOOLCHAIN_FILE="$PWD/$llama/cmake/riscv64-toolchain.cmake" \
    -DRISCV_ROOT_PATH="$LLVM_HOME" -DRISCV_TRIPLE=riscv64-unknown-linux-gnu \
    -DRISCV_MARCH=rv64gc_zba_zicbop -DRISCV_MABI=lp64d -DRISCV_USE_LLVM=ON \
    -DGGML_CCACHE=OFF -DGGML_OPENMP=OFF -DLLAMA_HTTPLIB=OFF \
    -DLLAMA_OPENSSL=OFF -DBUILD_SHARED_LIBS=OFF -DLLAMA_BUILD_TESTS=ON \
    -DLLAMA_BUILD_SERVER=OFF -DLLAMA_BUILD_TOOLS=ON -DGGML_XSAI=ON \
    -DGGML_RV_ZFH=ON -DGGML_RV_ZVFH=ON -DGGML_RV_ZVFBFWMA=OFF \
    -Dxsai-blas_DIR="$d/install/lib/cmake/xsai-blas"
cmake --build build/llama-rv --parallel 4 --target llama-bitvla-cli test-xsai
cli="$PWD/build/llama-rv/bin/llama-bitvla-cli"
test -x "$cli"
file "$cli"
```

The initial CMake invocation enables native packed kernels in the cache
used by `make xsai-blas-linux`. Check that the executable is RISC-V Linux.
Use a clean build directory if you change toolchains or targets.

### Convert one model pair per recipe

Both recipes use the **same BF16 checkpoint**. Use a trusted local OpenVLA
model directory with the tokenizer, `config.json` (`model_type=openvla`),
weights, one `action_head--*_checkpoint.pt`, one
`proprio_projector--*_checkpoint.pt` and `dataset_statistics.json`.
Use a Python environment with the dependencies in
`software/llama.cpp/requirements/requirements-convert_hf_to_gguf.txt`.

In the same shell, set the two absolute paths below. Keep all paths free of
whitespace for the initramfs manifest. To build both recipes, repeat from
here through packaging with `recipe=v2`. Keep the output pairs separate.

```bash
model=/absolute/path/to/bf16-model
inputs=/absolute/path/to/input-images
recipe=v1
case "$recipe" in v1|v2) ;; *) exit 1 ;; esac
mkdir -p build/bitvla
out=$(mktemp -d "$PWD/build/bitvla/$recipe.XXXXXXXX")
export PYTHONPATH="$PWD/$llama/gguf-py${PYTHONPATH:+:$PYTHONPATH}"
export BITVLA_QUANT="$recipe"
unset BITVLA_WEIGHT_CONTAINER BITVLA_V_QUANT_AXIS
unset BITVLA_VIT_V_QUANT_AXIS BITVLA_LLM_V_QUANT_AXIS
python3 "$llama/convert_hf_to_gguf.py" "$model" --outtype bf16 \
    --outfile "$out/text.gguf"
python3 "$llama/convert_hf_to_gguf.py" "$model" --outtype bf16 \
    --mmproj --outfile "$out/proj.gguf"
```

`--outtype bf16` keeps the floating-point tensors in BF16 where applicable.
The converter packs selected projection weights according to `BITVLA_QUANT`.
Both GGUF files must match the guest recipe.

## Guest settings

Edit the guest `init` before packaging. Exporting a variable on the host
when launching `emu` cannot change a command already embedded in an image.

| Setting | v1 example | v2 example |
| --- | --- | --- |
| `BITVLA_QUANT` | `v1`, ternary I2_S, A8 | `v2`, binary I1_S, A4 or A8 by layer |
| `BITVLA_FA_MODE` with `--flash-attn on` | `bf16` | `a8-w1` |
| `BITVLA_V_QUANT_AXIS` | Leave unset | `sequence` |
| `BITVLA_KV_PACK` | `legacy` | `direct` for sequence-axis binary attention |

- `BITVLA_FA_MODE=auto` selects the modes above. `BITVLA_VIT_FA_MODE`
  and `BITVLA_LLM_FA_MODE` override individual branches. For the v2 BF16
  control, set `BITVLA_FA_MODE=bf16` and `BITVLA_KV_PACK=legacy`. To disable
  FA, change the CLI argument to `--flash-attn off` and use `legacy`.
  Changing FA arithmetic leaves the projection recipe unchanged.
- `BITVLA_KV_PACK=legacy` is the default. Compare it with `direct` using
  the same v2 inputs and attention mode. For old v2 files, a missing V-axis
  field defaults to `head_dim`. Set `sequence` explicitly for this example.
  Start a fresh cache when changing axis or packing.
- `BITVLA_PATCH_ACCUM=split` splits the supported BF16 patch GEMM along K
  in chunks of 192. Look for `XSAI_BF16 path=ame`, `v.patch_embd.weight.k608`
  and `split_k=192`. Unset it for the regular accumulation path.
- On builds with small-M support, `BITVLA_SMALL_M_BF16=ame` requests AME
  for eligible Proprio FC2 (M=1), Action FC1 and two residual projections
  (M=8). Leave it unset for the scalar baseline. Check each tensor's
  `XSAI_BF16` line because unsupported shapes may fall back.
- `BITVLA_LM_HEAD=ame` applies to logits workloads. Action prediction uses
  hidden states and bypasses the language output projection.

The example uses two images and the `libero_object_no_noops` statistics
entry. Match the statistics key, image order, prompt and eight proprioception
values to your sample. The trace flags are for checking dispatch.

```bash
cat >"$out/init" <<'GUEST'
#!/bin/busybox sh
set -eu
. /etc/xsai-init-common.sh
setup_base_mounts
export XSAI_ALLOC_MODE=clab MTMD_BACKEND_DEVICE=XSAI
export GGML_XSAI_BIT_TRACE=1 GGML_SCHED_TRACE=1
export BITVLA_LLM_ATTENTION=causal BITVLA_QUANT=@RECIPE@
if [ "$BITVLA_QUANT" = v2 ]; then
    export BITVLA_FA_MODE=a8-w1 BITVLA_V_QUANT_AXIS=sequence BITVLA_KV_PACK=direct
else
    export BITVLA_FA_MODE=bf16 BITVLA_KV_PACK=legacy
fi
echo "BITVLA_LINUX_BEGIN recipe=$BITVLA_QUANT"
rc=0
/bin/llama-bitvla-cli -m /root/text.gguf --mmproj /root/proj.gguf \
    --image /root/image0.png,/root/image1.png -p 'pick up the object' \
    --proprio 0,0,0,0,0,0,0,0 --stats /root/stats.json \
    --stats-key libero_object_no_noops -c 1024 -b 1024 -ub 1024 \
    --no-warmup --flash-attn on --cache-type-k f32 --cache-type-v f32 \
    -t 1 -tb 1 --seed 42 || rc=$?
echo "BITVLA_LINUX_END rc=$rc"
if [ "$rc" -eq 0 ]; then
    /bin/trap
else
    /bin/after_workload "$rc" || true
fi
/bin/busybox poweroff -f
GUEST
sed -i "s/@RECIPE@/$recipe/" "$out/init"
sh -n "$out/init"
```

## Package the image

Use the same shell and build **one image at a time**. The firmware targets
share output paths even when `FIRMWARE_BUILD_DIR` differs. The external
initramfs adds the manifest entries to the base filesystem and libraries.
The guest needs `/dev/mem` and exclusive use of the 1 GiB CLAB pool at
`0x110000000`. The example reserves a 6 GiB direct map starting at
`0x100000000` within the 12 GiB guest memory layout.

```bash
r="$PWD/firmware/riscv-rootfs"
for f in "$cli" "$out"/{text,proj}.gguf "$inputs"/image{0,1}.png \
         "$model/dataset_statistics.json" "$out/init"; do
    test -s "$f" || { echo "Missing $f" >&2; exit 1; }
done
cp "$cli" "$out/llama-bitvla-cli"
cat >"$out/manifest.txt" <<MANIFEST
file /bin/busybox $r/rootfsimg/build/busybox 755 0 0
file /bin/trap $r/rootfsimg/build/trap 755 0 0
file /bin/after_workload $r/rootfsimg/build/after_workload 755 0 0
file /bin/llama-bitvla-cli $out/llama-bitvla-cli 755 0 0
file /root/text.gguf $out/text.gguf 644 0 0
file /root/proj.gguf $out/proj.gguf 644 0 0
file /root/image0.png $inputs/image0.png 644 0 0
file /root/image1.png $inputs/image1.png 644 0 0
file /root/stats.json $model/dataset_statistics.json 644 0 0
file /etc/xsai-init-common.sh $r/rootfsimg/xsai-init-common.sh 755 0 0
file /etc/init $out/init 755 0 0
slink /bin/sh /bin/busybox 755 0 0
slink /init /etc/init 755 0 0
MANIFEST

(
    set -e
    trap 'make -C firmware build-dtb' EXIT
    make -C firmware build-external APPS='busybox after_workload trap' \
        INITRAMFS_SOURCE="$out/manifest.txt" FIRMWARE_BUILD_DIR="$out/build" \
        FIRMWARE_LOG_DIR="$out/log" XSAI_MEMORY_SIZE_HUMAN=12GB \
        XSAI_DIRECT_MAP_MEM_START=0x100000000 XSAI_DIRECT_MAP_MEM_SIZE=0x180000000 \
        LINUX_MAKE_JOBS=4 ROOTFS_MAKE_JOBS=2
    cp firmware/gcpt_restore/build-nemu/build/gcpt.bin "$out/gcpt.bin"
    cp firmware/nemu_board/dts/build/xiangshan_ai.{dts,dtb} "$out/"
)
grep -A3 'direct_map@100000000' "$out/xiangshan_ai.dts"
(cd "$out" && sha256sum gcpt.bin xiangshan_ai.dtb init > SHA256SUMS)
sha256sum "$out"/{llama-bitvla-cli,text.gguf,proj.gguf,manifest.txt} \
    "$inputs"/image{0,1}.png "$model/dataset_statistics.json" >"$out/inputs.sha256"
echo "$out/gcpt.bin"
```

The subshell copies the NEMU image and device tree before regenerating the
default DTB. Keep `gcpt.bin`, `xiangshan_ai.dtb`, `init` and `SHA256SUMS`
together for verification with `sha256sum -c SHA256SUMS` in that directory.
Record the simulator revisions and selected recipe alongside them.
Return to [Run the image](#run-the-image) with the printed path.
