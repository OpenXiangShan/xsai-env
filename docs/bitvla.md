# BitVLA v1 and v2 on XSAI RTL

Use one RISC-V Linux executable for both recipes. Each boot image contains
one matching text and vision model pair, the CLI, two input images, statistics
and a guest startup script. The payload for `make run-emu` is the **NEMU
boot image** (`gcpt.bin`). A GGUF file, the CLI executable and the QEMU boot
image cannot be used in its place.

- **Have an image and matching simulators?** [Run the image](#run-the-image).
- **Have an image only?** Select the simulator revisions below, then
  [build NEMU and OpenLLC](#build-nemu-and-openllc).
- **Have the weights?** Follow all sections in order. Source builds require
  access to the private xsai-blas repository. Obtain the model, statistics and
  input images separately.

## Prepare a dedicated checkout

Use Bash from the xsai-env root. Follow the [repository setup](../README.md)
for dependencies. For cross-compilation, install [AME LLVM](../README.md#getting-ame-llvm)
with `xbitmte` and a RISC-V GNU toolchain with a Linux sysroot. Set `LLVM_HOME`
and `RISCV` before sourcing the environment. Use paths without whitespace.

Run force initialization only in a fresh checkout. It may overwrite local
submodule changes. Select the workload revisions **after** initialization.

```bash
source env.sh
make init-force
make bitvla-init
```

When replaying a prebuilt image, replace the last command with
`make bitvla-init BITVLA_SIM_ONLY=1` to skip both software repositories.

The [BitVLA helper](../scripts/bitvla.sh) selects the following commits
in the dedicated checkout. It rejects dirty component worktrees and uses
XSAI's own initialization target for nested dependencies.

| Component | Revision | Role |
| --- | --- | --- |
| xsai-blas | `f3d9404` | Packed GEMM, binary attention and KV packing |
| llama.cpp | `a5c5e879` | GGUF conversion, ggml-xsai and action CLI |
| XSAI | `b6b38e608` | BitMTE RTL with CUTE `6d60b55` and XSAICache `1186ab3` |
| NEMU | `cc38d045` | BitMTE interpreter |

The default repository pins in `VERSIONS` serve the general software
and RTL flow. After selecting BitVLA, `git status` may show submodules at
different commits. Do not stage those changes. Running `make init-force`
or `make xsai-software-init` again can reset the selection. Start with clean
build directories when changing RTL configurations or toolchains.

## Build the workload

Cross-compile once. The helper enables `XSAI_BLAS_ENABLE_BITMTE=ON` for
xsai-blas and `GGML_XSAI=ON` for llama.cpp. Both projects build under
`build/bitvla/`, separately from other workloads.

```bash
make bitvla-linux NPROC=4
file build/bitvla/llama/bin/{llama-bitvla-cli,test-xsai}
```

For conversion, use a Python environment with the dependencies from
`software/llama.cpp/requirements/requirements-convert_hf_to_gguf.txt`.
Supply a trusted local BF16 OpenVLA checkpoint directory containing the
tokenizer, `config.json` (`model_type=openvla`), weights, one
`action_head--*_checkpoint.pt`, one `proprio_projector--*_checkpoint.pt`
and `dataset_statistics.json`. Both recipes use the **same BF16 checkpoint**.
The example expects `image0.png` and `image1.png` in the input directory.

```bash
export BITVLA_MODEL=/absolute/path/to/bf16-model
export BITVLA_INPUTS=/absolute/path/to/input-images
make bitvla-payload BITVLA_RECIPE=v1
make bitvla-payload BITVLA_RECIPE=v2 BITVLA_KV_PACK=direct
```

Run one build at a time because firmware output paths are shared. Each
command converts the text model and the vision projector with the selected
recipe and packages the external initramfs. It prints a unique output
directory and the final `gcpt.bin` path. Keep the v1 and v2 paths separate.

To change a guest setting without repeating conversion, point
`BITVLA_GGUF_DIR` at the corresponding previous output containing
`text.gguf` and `proj.gguf`. Use two files from the same recipe.
The original statistics and images are still required.

```bash
make bitvla-payload BITVLA_RECIPE=v2 \
    BITVLA_GGUF_DIR=/absolute/path/to/previous-v2-output \
    BITVLA_FA_MODE=bf16 BITVLA_KV_PACK=legacy
```

The helper copies the generated DTB and boot image before restoring the
default DTB. Keep `gcpt.bin`, `xiangshan_ai.dtb`, `init` and `SHA256SUMS`
together. Record the source revisions and retain `inputs.sha256` locally.
The example uses a 12 GiB guest with a 6 GiB reserved direct map at
`0x100000000`. CLAB needs `/dev/mem` and exclusive use of 1 GiB at
`0x110000000`. The simulator must cover the full guest memory map.

## Guest settings

Pass these options to `make bitvla-payload`. The helper writes settings
into `init`. Exporting them on the host after packaging cannot change an
existing image.

| Option | Default and supported settings |
| --- | --- |
| `BITVLA_RECIPE` | Required. `v1` selects I2_S ternary weights and A8. `v2` selects I1_S binary weights, A4 or A8 by layer and sequence-axis V quantization. |
| `BITVLA_FA_MODE` | `auto` selects BF16 for v1 and A8 × W1 for v2. Use `off`, `bf16` or `a8-w1` (v2 only) for explicit controls. |
| `BITVLA_KV_PACK` | `legacy` by default. Use `direct` with v2 binary attention to quantize and pack KV directly. |
| `BITVLA_PATCH_ACCUM` | Unset for regular accumulation. `split` requests BF16 patch GEMM with K chunks of 192. |
| `BITVLA_SMALL_M_BF16` | Unset for the scalar baseline. `ame` requests eligible Proprio FC2 (M=1), Action FC1 and two residual projections (M=8). Check the actual route per tensor. |
| `BITVLA_TRACE` | `1` enables backend and scheduler diagnostics. Use `0` for timing after checking dispatch. |

Changing FA arithmetic preserves the projection recipe. To compare v2
attention modes, use `legacy` packing across all three. Then compare
`legacy` and `direct` with the same A8 × W1 attention settings. The v2 guest
sets `BITVLA_V_QUANT_AXIS=sequence` explicitly. A fresh cache is required
when changing the axis or packing. Action prediction uses hidden states,
so the LM Head logits option does not participate.

The guest uses the prompt `pick up the object`, eight zero proprioception
values, `libero_object_no_noops` statistics, causal language attention,
one thread and seed 42. Adapt the guest command in the helper and repackage
if the sample requires different inputs. Inspect the generated `init` before
launching a long simulation.

## Build NEMU and OpenLLC

Skip this section if matching executables are already available. The
top-level `xsai` target builds Verilator with `DefaultMatrixConfig`.

```bash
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

## Run the image

Set `payload` to the printed absolute path or the matching prebuilt image.
Verify `sha256sum -c SHA256SUMS` in the image directory if the accompanying
manifest is available. The NEMU image embeds the device tree.

```bash
source env.sh
set -eo pipefail
test "$XS_PROJECT_ROOT" = "$PWD"
test "$NOOP_HOME" = "$PWD/XSAI"
payload=/absolute/path/to/v2-output/gcpt.bin
test -s "$payload"
sha256sum "$payload"
test -x "$NEMU_HOME/build/riscv64-nemu-interpreter"
mkdir -p log
run=$(mktemp -d "$PWD/log/bitvla.XXXXXXXX")
make run-nemu PAYLOAD="$payload" 2>&1 | tee "$run/nemu.log"
```

Check [the result](#check-the-result) before starting RTL. Use the same
image on both simulators. Setting `MEMORY` on `make run-emu` does not
resize the RTL memory model.

```bash
export LD_LIBRARY_PATH="$PWD/DRAMsim3:$PWD/DRAMsim3/build${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export EMU_BIN="$NOOP_HOME/build/emu"
test -x "$EMU_BIN"
sha256sum "$EMU_BIN"
make run-emu PAYLOAD="$payload" LOG=1 DIFF=0
```

`LOG=1` prints both log paths under `log/`. The guest console and final
trap can be in different files. `DIFF=0` runs standalone RTL without
instruction comparison. For DiffTest, use `DIFF=1` with a compatible
BitMTE reference at `XSAI/ready-to-run/riscv64-nemu-interpreter-so` or
specify the reference explicitly with
`./scripts/run-emu.sh --log --diff --diff-so "$ref" "$payload"`.

Full Linux prediction can take a long time on RTL. For a short operator
test, pass a compatible bare-metal `.bin` to the same RTL command and check
that test's own numerical result and exit trap. It covers only that operator.

## Check the result

1. Check the simulator exit status and both logs. Look for
   `BITVLA_LINUX_BEGIN recipe=v1` or `recipe=v2`, `BitVLA action prediction complete`,
   `BITVLA_LINUX_END rc=0` and `HIT GOOD TRAP`. A timeout, bad trap, missing
   output or early simulator finish leaves the run unverified.
2. Check the JSON `normalized_actions` and `actions`. Each must have eight
   rows of seven finite numbers for this model. Compare against a trusted
   reference with matching recipe, inputs, statistics and attention mode.
3. Check the executed routes. For example, `v.blk.0.attn_k.weight` should
   report `XSAI_BIT path=ame` with `W=2 A=8` for v1 or `W=1 A=4` for v2.
   With FA on, check `XSAI_FA path=ame mode=bf16` or `mode=a8-w1`.
   For direct packing check `pack=direct`. For split patch accumulation
   check `XSAI_BF16 path=ame` and `split_k=192`. Check `XSAI_POOL` for
   `physical=1` and a peak within the 1 GiB capacity. Investigate unexpected
   fallback or allocation errors before reporting acceleration.
4. Compare RTL cycles with tracing off over the same workload interval,
   inputs and hardware configuration. Record each image's hash and check
   completion independently for NEMU and RTL.
