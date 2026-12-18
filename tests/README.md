# Tests Workstream

`tests/` is the top-level namespace for repository-level validation, integration tests, and future consolidated regression entrypoints.

There are already many component-local tests elsewhere:

- `nexus-am/tests/`
- `XSAI` component-local flows
- `NEMU` configs and example flows
- top-level smoke and environment checks under `scripts/`

## Scope

- `test-setup.py`: host-only smoke coverage for required versus optional source
  initialization, non-interactive optional failures, full-log retention, force
  propagation, user mode, and missing LLVM source guidance. Runs through
  `make test-smoke` with stubbed Git/nested Make commands; no network or build.
- `test-nutshell-dependency.py`: host-only coverage for the `make test`
  on-demand NutShell initializer, including idempotence and clear failure
  handling. It uses a stubbed Git command and does not access the network.
- `test-ame-devmem.c`: Linux firmware regression for the first AME store
  to newly mapped output pages. See the guest-only procedure below.
- End-to-end or cross-subsystem validation
- Regression coverage for repository integration points
- Documentation of what should be tested for each workstream

## Rules

- Tests should validate subsystem contracts, not become the only place where those contracts are defined.
- Keep production logic in the owning subsystem and keep test harness logic in test code.
- When adding tests, document which workstream they cover and what validation level they provide: smoke, subsystem, or end-to-end.

See `../docs/workstreams.md` for the workstream boundaries and validation matrix.

## Linux AME first store

Kernel patch `0004` sets the dirty bit when `/dev/mem` creates writable
mappings. It does not grant write permission, change caching, or cover a
later upgrade from read-only via `mprotect`. Rebuild and boot the new
kernel; refreshing only the rootfs or restoring an old checkpoint is not
sufficient. Bare-metal programs do not use this mapping path.

Build with the AME LLVM toolchain and the Linux cross GCC installation:

```sh
"$LLVM_HOME/bin/clang" --target=riscv64-linux-gnu --gcc-toolchain="$RISCV" \
  -march=rv64gcv_zames_zmasync -mabi=lp64d -O2 -static \
  -isystem firmware/riscv-rootfs/apps/hello_xsai \
  tests/test-ame-devmem.c -o test-ame-devmem
```

Run `./test-ame-devmem --exclusive-clab` as root **only on an isolated
XSAI Linux guest with the application pool reserved exclusively for this
test**. It overwrites 16 KiB at `0x110000000`. The device-tree check verifies
the region, not ownership. Do not run concurrently with BLAS or other pool
users. The test remaps the output for two different patterns; `msc` must
write each fresh mapping before any scalar access. Both comparisons must
pass. BLAS pool initialization touches every page and would mask this bug.

`--anonymous` tests the instruction sequence under QEMU-user only. It does
not test `/dev/mem` or establish that the guest kernel fix works.
