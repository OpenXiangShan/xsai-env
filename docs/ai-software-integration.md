# AI software integration

Framework code belongs to the pinned `software/` submodules. Linux wrappers
belong to `firmware/riscv-rootfs/apps/`; bare-metal apps live in `nexus-am/apps/`.
Use the gitlinks and `VERSIONS` for the selected revisions, not branch tips.

For matched operator, layer and graph performance iterations, use the
[XSAI performance guide](../.agents/skills/xsai-performance/SKILL.md). It
defines the shared PP256 `DefaultMatrixConfig` setup, log validation and
baseline/candidate comparison, and records the current standalone QKV config
mismatch.

## ggml-xsai

`software/llama.cpp/ggml/src/ggml-xsai/` registers the XSAI device and
dispatches supported operations to `software/xsai-blas`. GGML schedules
unsupported operations on CPU. The CPU backend has no AME adapter. Selecting
XSAI alone does not prove that a particular operation used matrix instructions.

For BitVLA action prediction, see [BitVLA v1 and v2 on XSAI RTL](bitvla.md).
It covers prebuilt Linux images, the additional sources needed for conversion
and cross-compilation, guest operator settings and RTL result checks.

From the workspace root, with access to the optional repositories:

```sh
source env.sh
make xsai-software-init
make test-ggml-xsai
make llama-bench-linux NPROC=8
make run-user LLAMA_MODEL_PATH=/path/to/real-q8_0.gguf
```

The native test uses a separate reference installation. Linux cross-builds
need `LLVM_HOME` pointing to AME LLVM and `RISCV` to the matching GNU
toolchain with `sysroot/`. The Linux installation is
`build/xsai-blas/linux/install`; binaries are under
`firmware/riscv-rootfs/apps/llama.cpp/build-riscv/bin/`. `run-user` needs
`qemu/build/qemu-riscv64` and `RISCV_SYSROOT`. It runs `llama-bench` with
`-dev XSAI -p 256 -n 0 -t 1 -r 1 --no-warmup` and an anonymous test pool.
Check the backend column and `pp256`. Do not use QEMU-user wall time as
accelerator throughput. `-b XSAI` selects a backend in `test-backend-ops`,
not in `llama-bench`, where `-b` is batch size.

The Linux image defaults to the optimized XSAI build (`GGML_XSAI=ON`). Use
`GGML_XSAI=OFF` for an explicit CPU-only image. To package the accelerator build
with a local, already quantized model, use
`make firmware XSAI_INIT_MODE=shell LLAMA_MODEL_PATH=/path/to/real-q8_0.gguf`.
`XSAI_BLAS_PREFIX` can select an existing target installation. The image
does not force a pool mode. On RISC-V Linux the pinned backend requires
explicit pool selection: `XSAI_ALLOC_MODE=anon` is for QEMU-user only;
`XSAI_ALLOC_MODE=clab` requires
exclusive access to the matching reserved region and `/dev/mem`. The default
board layout does not satisfy this contract. On a compatible guest, boot
with `XSAI_INIT_MODE=shell` and set the mode before running the binary.
Without an available device the XSAI check must fail, not count CPU fallback
as an accelerator pass. See [the separate first-store regression](../tests/README.md#linux-ame-first-store).

For bare-metal replay, use the tracked metadata file as a shape template:

```sh
meta=firmware/riscv-rootfs/apps/llama.cpp/models/qwen3_0.6b_q8.gguf.om
make -j8 llama-bench-am MODEL="$meta"
make -j8 llama-bench-am MODEL="$meta" RTL_CONFIG=DefaultMatrix2TopsConfig
make -j8 -C nexus-am/apps/llama-bench-am check PP=256 TG=0 KV=xsai \
    RTL_CONFIG=DefaultMatrix8TopsConfig ROWS=128 WEIGHTS=channel SCOPE=model FIXTURE=zero
```

`nexus-am/apps/llama-bench-am` links a freestanding build of the same BLAS
sources. It uses `tools/xsai-perf-sim` without a separate ISA patch.
The default simulator preset is `DefaultMatrix8TopsConfig` (128 physical rows,
8×8 PE, detailed timing); `DefaultMatrix2TopsConfig` selects the 128×4 PE
comparison. `ROWS` selects the BLAS software tile, not the physical geometry.
Check `MATRIX` for `rows=128 core=DefaultMatrix8TopsConfig` and `pe=8`.
The top-level check defaults to `PP=256 TG=0 ROWS=128`, `KV=xsai`,
`SCOPE=model FIXTURE=zero`, one iteration and no warmup. Use
`SCOPE=layer FIXTURE=dense` for the nonzero single-layer regression.
`group` means Q8_0 blocks of 32; `channel` and `tensor` use distinct scales.
Check `SCHEDULE`, `ROUTE`, the numerical comparison and final PASS. The
layer window excludes setup; it is not a full-model result. The app's
`SCOPE=model FIXTURE=zero` replays all layers with synthetic zero weights,
not inference on a real model. Neither mode measures board TPS.

## Setup and host gate

From the repository root:

```sh
source env.sh
make software-init
make test-smoke
make test-ai-software
```

`software-init` initializes only the three framework submodules and rootfs,
at their recorded gitlinks. It does not update to branch tips or reset dirty
worktrees. Use the normal `make init-force` workflow before heavy full-stack
builds on a fresh checkout; Nix is not needed for these software entrypoints.

The host gate checks selected revisions, missing-source diagnostics, explicit
source overrides, CPU-only and accelerator configuration, model checksum
checks, additive manifests, workload exit propagation and differential-output
validation. Local dirty sources are reported, not certified by this host gate.

NCNN links the MNN AME kernel and allocator; llama.cpp does not use MNN.
Neither wrapper fetches a hidden
app-local clone or copies code into managed framework source.

## Build gates and profiles

With an AME-aware LLVM/Clang toolchain and a matching GNU RISC-V sysroot:

```sh
make -C firmware/riscv-rootfs/apps/mnn install-binaries NPROC=2
make -C firmware/riscv-rootfs/apps/ncnn install NPROC=2
make -C firmware/riscv-rootfs/apps/llama.cpp riscv NPROC=2
```

The first two commands build and install model-free test binaries. The third
builds the llama tools without model downloads. `ROOTFS_BUILD_DIR`,
`HOST_BUILD_DIR` and `TARGET_BUILD_DIR` can select isolated output directories.
Configure `RISCV`, `RISCV_SYSROOT` and `LLVM_HOME` through the shared environment
or explicit overrides, not a private path embedded in a wrapper.

The default image stays llama-based. MNN and NCNN are opt-in apps with additive
initramfs descriptors; see `firmware/riscv-rootfs/apps/AI-INTEGRATION.md`.
MNN inference additionally requires an explicit ONNX input or fixed URL plus
SHA256 and host conversion tools. SqueezeNet/BF16/NCNN external-model caches
are not implicit dependencies of the minimal installation.

Pass the exact descriptor list to rootfs `verify-manifest` before packaging.
The firmware's common base/library descriptors must be included when validating
the complete image, not just the additive MNN/NCNN descriptors.

## openRuyi/PyTorch userspace recipe

`firmware/ruyi/examples/openruyi-pytorch-current.json` is schema version 2 and
records one OCI rootfs plus 30 RPM inputs with fixed SHA-256 values and public
HTTPS URLs. The recipe verifies every input before staging, uses an atomic
digest-keyed cache, rejects unsafe tar members, supports the RPM fallback
extractor, and applies the tracked overlay. The closure validation passed the
eight recipe unit tests and a complete local assembly produced a
199,329,300-byte initramfs.

This recipe deliberately stops at the userspace/initramfs boundary. Kernel,
DTB, OpenSBI/GCPT and physical initramfs placement remain firmware-owned; use
the firmware external-initramfs flow below rather than treating a local board
payload as a portable recipe input.

## Triton/xscpu AOT contract

`DSL/triton-xscpu` records the fixed precompiled
`triton-xscpu-riscv64-20260918` bundle. Its archive SHA-256 is
`763a86a8dc952462dcec120c29148b1f37d72bfad3e72869cdd64666d9b0beb5`, and the
integration verifies the bundle manifest, compiler tools, runtime libraries,
Triton wheels, bootstrap wheels and metadata before staging. The supported
release claim is the documented int8-to-int32 ZAMES/ZMASYNC proposal-12 AOT
path. BF16, floating-point hardware correctness, generic JIT, and
source-reproducible backend builds are not claimed.

## External initramfs and FPGA boundaries

The default firmware path remains kernel-embedded initramfs. The opt-in path
is:

```sh
make -C firmware build-external INITRAMFS_MODE=external
```

It builds a standalone CPIO from the current complete manifest, checks aligned
guest-RAM/direct-map placement, emits `linux,initrd-start/end` through the
merged `firmware/nemu_board` commit
`12b0322f0edcc19b64c79ca54f1c1494d0966902`, and passes the combined
kernel+initramfs payload to OpenSBI. The firmware `VERSIONS` table records that
fetchable gitlink and the merged rootfs revision.

The maintained FPGA path is the explicit reset/program/run flow documented in
`docs/fpga-workflow.md`; `make test-fpga` is an offline gate. Neither that gate
nor the software closure claims a new bitstream boot, model accuracy,
performance result, or unresolved historical llama-bench timing issue.

## Validation boundary

This integration records host regression and clean fixed-source cross-build
gates. It does not assert a newly boot-tested image, end-to-end model accuracy,
performance, or FPGA compatibility. App-local `run-user*` helpers are local-only
diagnostics requiring a compatible Matrix-enabled QEMU; they are not portable
release acceptance tests. Full runtime acceptance still follows QEMU → NEMU →
checkpoint → RTL where needed. The existing master simulator, toolchain and
platform pins are unchanged; their compatibility with these workloads still
needs a separate runtime gate.

Metadata-only `.gguf.om` / fake-like tests are not real inference. The existing
openRuyi/PyTorch, Triton, firmware packaging, and FPGA evidence remain
separately scoped gates as described above. No simulator, ISA, RTL or FPGA
bitstream source changes, Nix-specific work, large models, binaries or
generated artifacts are included in this integration.
