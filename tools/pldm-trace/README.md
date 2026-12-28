# ChiselDB Palladium Snapshot Backend

Synthesizable, no-DPI hardware event capture for single-core, synchronous-clock Palladium emulation (`--fpga-platform` / `SYNTHESIS=1`). Standard `ChiselDB` tables (`createTable` / `log`) work out of the box, and `LifeTimeCommitTrace` reuses existing `PerfCCT` (`TaggedTrace`) hooks via `XSAIPldmTrace.scala`. Disabled by default with zero impact on existing Verilator/GSIM/Palladium flows.

## Quickstart: Capture a Profiling Trace (`xsai-prof` + CUTE)

### Step 1: Build & package locally (in `xsai-env`)

```bash
source env.sh
# Ensure XSAI/difftest submodule is initialized first.
make pldm-trace-prof PLDM_TRACE_DIR=build/pldm-trace
```

This runs `make pldm-trace-elab` + `make pldm-trace-package` with the default profiling preset (`LifeTimeCommitTrace,CUTELoadEvent,CUTEComputeEvent,CUTEStoreEvent,CUTEReleaseEvent`, `DEPTH=1024`, `STAGES=xsai-prof`, `COMPACT=1`, `DEDUP=1`).

### Step 2: Compile RTL & host DPI receiver on the Palladium host

Copy `build/pldm-trace/package/` to the Palladium host, `cd` into it, and build:

```bash
make -C XSAI/difftest pldm-build NUM_CORES=1 SYNTHESIS=1 WITH_CHISELDB=0 WITH_CONSTANTIN=0 \
  DISABLE_DIFFTEST_RAM_DPIC=1 PLDM_EXTRA_MACRO="+define+PLDM_TRACE_BINARY_DPI"

./build-dpi.sh
```

### Step 3: Run Palladium with binary GFIFO + Pause-and-Drain

```bash
export PLDM_TRACE_MANIFEST="$PWD/XSAI/build/pldm-trace.tsv"
export PLDM_TRACE_BIN="$PWD/trace.bin"
export PLDM_TRACE_CHUNKS="$PWD/chunks.tsv"

# Pass -sv_lib and +snapshot-* into your xeDebug / pldm-run command:
xeDebug ... \
  -sv_lib "$PWD/libpldm_trace_dpi.so" \
  +snapshot-begin=4000000 \
  +snapshot-length=500000 \
  +snapshot-export \
  +snapshot-pause-drain
```

### Step 4: Inspect, slice & decode offline

All offline operations share one zero-dependency CLI (`python3 -B pldm_trace.py --help`):

```bash
# Check bank occupancy & dedup savings
python3 -B pldm_trace.py occupancy XSAI/build/pldm-trace.tsv trace.bin

# Slice a cycle window (writes to a fresh directory) and decode to SQLite
python3 -B pldm_trace.py slice XSAI/build/pldm-trace.tsv trace.bin chunks.tsv \
  4030000 4230000 out-slice --clean-log palladium.log --decode --lifetime

# Or summarize all CUTE* events across the full trace
python3 -B pldm_trace.py cute-summary XSAI/build/pldm-trace.tsv trace.bin --out-db cute-all.db
```

---

## Architecture & Directory Layout

```text
ChiselDB.log / PerfCCT.* (XSAI + Utility)
  -> PldmTrace SyncReadMem banks (SimTop.pldmTrace_*)
  -> rtl/SnapshotStream.sv + rtl/Window.sv.inc (512-bit/cycle pipelined readback)
  -> host/pldm_trace_dpi.c (binary GFIFO DPI-C) or text fallback (pldm_trace.py extract)
  -> PLDM1 trace.bin (+ chunks.tsv)
  -> pldm_trace.py (slice / decode / cute-summary / occupancy) -> SQLite trace.db
```

```text
tools/pldm-trace/
├── README.md
├── pldm_trace.py          # Unified offline CLI (budget, extract, occupancy, decode, slice, cute-summary)
├── rtl/
│   ├── SnapshotStream.sv  # Synthesizable 512-bit/cycle pipelined PLDM1 reader
│   ├── Window.sv.inc      # Window & Pause-and-Drain controller (+snapshot-* plusargs)
│   └── ports.inc          # SimTop.pldmTrace_* port connections
├── host/
│   ├── pldm_trace_dpi.c   # Async binary GFIFO DPI-C receiver (trace.bin + chunks.tsv)
│   └── build-dpi.sh       # Host build helper for libpldm_trace_dpi.so
└── scripts/
    ├── elaborate.mk       # Isolated SimTop elaboration with PLDM_TRACE_TABLES
    ├── package.sh         # Packages isolated RTL, difftest copy, host DPI, and pldm_trace.py
    └── install.py         # Injects rtl/* and sim_clock latch gate into a disposable top.v copy
```

## 1. Customizing the Isolated Trace Build

Run from the repository root after `source env.sh`:

```bash
source env.sh
export PLDM_TRACE_TABLES=LifeTimeCommitTrace,CUTELoadEvent,CUTEComputeEvent,CUTEStoreEvent,CUTEReleaseEvent
export PLDM_TRACE_DEPTH=1024
export PLDM_TRACE_STAGES=xsai-prof   # all | xsai-prof (AtIssueQue,AtFU) | comma-separated InstPos names/IDs
export PLDM_TRACE_COMPACT=1          # 1: 16B Fetch / 8B Commit / 8B Position (32b stamp); 0: 48b stamp full width
export PLDM_TRACE_DEDUP=1            # 1: per-bank adjacent dedup for PldmPosition; 0: keep all
make pldm-trace-elab PLDM_TRACE_DIR=build/pldm-trace
make pldm-trace-package PLDM_TRACE_DIR=build/pldm-trace PLDM_TRACE_SKIP_INIT=1
```

Build knobs & constraints:
- `PLDM_TRACE_CONFIG` (default `DefaultMatrixConfig`) and `PLDM_TRACE_SIM_MEM_SIZE` (default `8`) can be overridden on the `make` command line.
- `WITH_DRAMSIM3=0` is fixed by design because DRAMSim3 instantiates `MemoryRequestHelper.v`, which no-DPI Palladium packaging rejects.
- `PLDM_TRACE_DEPTH` and optional `PLDM_TRACE_DEPTHS=TableA=2048,TableB=512` accept powers of two from `4` to `2^24`.
- `PLDM_TRACE_SKIP_INIT=1` (default) strips `RANDOMIZE_MEM_INIT` only from recorder RAM wrappers in the packaged copy.
- `scripts/package.sh` always requires a fresh output directory (it refuses to overwrite an existing package to avoid mixing RTL or deleting experiment artifacts).
- Always keep the generated `pldm-trace.tsv` manifest paired with the build; both `pldm_trace_dpi.c` and `pldm_trace.py` require it.
- Estimate RAM and worst-case dump size at any time with:
  ```bash
  python3 -B tools/pldm-trace/pldm_trace.py budget build/pldm-trace/soc/build/pldm-trace.tsv
  ```

### Adding Any Standard `ChiselDB` Table

1. Construct `ChiselDB.createTable("MyTable", new MyBundle)` and call `table.log(data, en, "site", clock, reset)` at module scope (pass conditions via `en` rather than wrapping in Chisel `when`, so `BoringUtils.bore` stays in scope).
2. Add `MyTable` to `PLDM_TRACE_TABLES` before running `make pldm-trace-elab`.
3. Decode with `python3 -B tools/pldm-trace/pldm_trace.py decode pldm-trace.tsv trace.bin trace.db` (omit `--lifetime` for plain tables).

## 2. Capture Options & Compatibility

### Plusargs (`rtl/Window.sv.inc`)

- `+snapshot-begin=N`: DUT cycle to clear counters and start capturing
- `+snapshot-length=N`: active DUT cycles to capture (`0` disables capture)
- `+snapshot-count=N`: number of windows (default `1`; `0` = unlimited)
- `+snapshot-stride=N`: DUT cycles between window starts (default `0` = start next window as soon as the previous export finishes)
- `+snapshot-export`: stream frozen snapshots over GFIFO
- `+snapshot-pause-drain`: pause `sim_clock` (freezing both DUT and Difftest together) whenever any bank nears full (`almostFull`), drain on ungated root `clock`, clear, and resume with zero drops

### Binary DPI-C Integrity & `.incomplete` Marker

- `PLDM_TRACE_MANIFEST` and `PLDM_TRACE_BIN` are both **required**; `pldm_trace_dpi.c` validates the manifest before creating output files and strictly checks per-bank byte counts, depths, and completion.
- At capture start, `pldm_trace_dpi.c` creates `<PLDM_TRACE_BIN>.incomplete` and removes it only after all chunks finish cleanly and all outputs flush/close without error.
- `pldm_trace.py` (`decode`, `slice`, `cute-summary`, `occupancy`) refuses snapshots that still have an `.incomplete` marker so interrupted or corrupted runs cannot be silently analyzed.

### Clocking & Difftest Compatibility

- `scripts/install.py` gates `sim_clock` from the ungated root `clock` using `trace_dut_en`, while `SimTop.pldmTraceClock`, `SnapshotStream`, and `Window.sv.inc` stay on root `clock`. During Pause-and-Drain, `DifftestEndpoint`, `GatewayEndpoint`, and `DifftestClockGate` freeze synchronously with the core.
- When `CONFIG_DIFFTEST_CLOCKGATE` is enabled and Difftest pauses `core_clock`, `PldmTrace` suppresses duplicate writes in hardware via its producer-clock 1-bit `tick` toggle, and `Window.sv.inc` tracks active DUT cycles with `clock_enable & trace_dut_en`.

### Text Fallback (Without Binary DPI-C)

Omit `+define+PLDM_TRACE_BINARY_DPI` and `-sv_lib`; `Window.sv.inc` falls back to `$display("SNAP_WORD ...")` over `+gfifoDisp`. Extract the binary stream offline with:

```bash
python3 -B pldm_trace.py extract palladium.log trace.bin
```

## 3. Offline Slicing & Decoding Notes

- `pldm_trace.py slice` selects full chunks overlapping `[start, end]` (output may include records slightly outside the exact bounds, preserving continuity for `--lifetime`) and requires a new output directory so input files are never overwritten.
- `pldm_trace.py cute-summary --out-db` refuses to overwrite an existing DB and publishes atomically only after full validation.
- Decode an entire `trace.bin` directly (omit `--lifetime` for generic tables only):
  ```bash
  python3 -B tools/pldm-trace/pldm_trace.py decode --lifetime pldm-trace.tsv trace.bin trace.db
  ```

## `PLDM1` Binary, Compact Mode & Lifetime Constraints

- `PldmTraceIO` exposes `banks`, per-bank `count` / `dropped` / `parts` / `pack`, `almostFull` (`count >= depth - 2`), and 512-bit readback (`read -> valid/data` 1-cycle latency while frozen, 1 cycle after `capture` drops).
- Each `PLDM1` chunk begins with the 8-byte magic `PLDM1\0\0\0`, followed by per-bank 12-byte headers `(bank, count, dropped)` (little-endian `uint32`) and `count` records.
- Compact 64-bit records (`STAMP:32` and total width `<= 64` bits) occupy 8 bytes (`parts == 0`); all other records are zero-padded to 128-bit multiples. Any non-zero `dropped` count causes `decode` to reject publishing the SQLite database.
- **Compact mode limits (`PLDM_TRACE_COMPACT=1`)**:
  - Uses 32-bit timestamps (wraps at `2^32` ≈ 4.29B cycles) and 16-bit `fetchLo` (requires `< 65536` DUT cycles between fetch and position/commit for a single instruction). For ultra-long runs or >65k-cycle stall studies, use `PLDM_TRACE_COMPACT=0`.
- **Lifetime continuity (`--lifetime`)**:
  - `LifeTimeCommitTrace` reconstruction requires a **contiguous** capture window. Use a single long window with `+snapshot-pause-drain`; separate windows (`+snapshot-count > 1`) have an uncaptured drain gap during `WS_END_WAIT` even when `+snapshot-stride=0`.
