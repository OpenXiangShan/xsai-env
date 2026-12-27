# ChiselDB Palladium Snapshot Backend

Synthesizable, no-DPI hardware event capture for single-core, synchronous-clock Palladium emulation (`--fpga-platform` / `SYNTHESIS=1`). Standard `ChiselDB` tables (`createTable` / `log`) work out of the box, and `LifeTimeCommitTrace` reuses existing `PerfCCT` (`TaggedTrace`) hooks via `XSAIPldmTrace.scala`. Disabled by default with zero impact on existing Verilator/GSIM/Palladium flows.

## Architecture & Files

```text
ChiselDB.log / PerfCCT.* (XSAI + Utility)
  -> PldmTrace SyncReadMem banks (SimTop.pldmTrace_*)
  -> SnapshotStream.sv + Window.sv.inc (512-bit/cycle pipelined readback)
  -> Binary GFIFO DPI-C (pldm_trace_dpi.c) or text fallback (gfifo.py)
  -> PLDM1 trace.bin (+ chunks.tsv)
  -> slice.py / decode.py / lifetime.py -> SQLite trace.db
```

| File | Purpose |
|---|---|
| `elaborate.mk` | Isolated `SimTop` elaboration with `PLDM_TRACE_TABLES` and `budget.py` report |
| `package.sh` | Packages isolated RTL, `difftest` copy, and host tools; invokes `install.py` |
| `install.py` | Injects `SnapshotStream.sv`, `Window.sv.inc`, `ports.inc`, and hierarchical `sim_clock` latch gate into a disposable `top.v` copy |
| `SnapshotStream.sv` | Synthesizable 512-bit/cycle pipelined `PLDM1` reader |
| `Window.sv.inc`, `ports.inc` | Window & Pause-and-Drain controller (`+snapshot-*` plusargs) and `SimTop` port connections |
| `pldm_trace_dpi.c` | Async binary GFIFO DPI-C host sink writing `trace.bin` and `chunks.tsv` with live validation |
| `gfifo.py` | Text-mode `palladium.log` (`SNAP_WORD`) fallback extractor to `trace.bin` |
| `decode.py`, `lifetime.py` | Decodes `PLDM1` binary snapshots to SQLite `trace.db` and reconstructs `LifeTimeCommitTrace` |
| `slice.py` | O(1) cycle-range slicer over multi-chunk `trace.bin` + `chunks.tsv`, plus fast CUTE event summary |
| `budget.py`, `occupancy.py` | Estimates logical on-chip RAM from `pldm-trace.tsv` and reports per-table occupancy/dedup stats |

## 1. Build an Isolated Trace Package

Run from the repository root after `source env.sh`:

```bash
source env.sh
export PLDM_TRACE_TABLES=LifeTimeCommitTrace,CUTELoadEvent,CUTEComputeEvent,CUTEStoreEvent,CUTEReleaseEvent
export PLDM_TRACE_DEPTH=1024
export PLDM_TRACE_STAGES=xsai-prof   # all | xsai-prof (AtIssueQue,AtFU) | comma-separated InstPos names/IDs
export PLDM_TRACE_COMPACT=1          # 1: 16B Fetch / 8B Commit / 8B Position (32b stamp); 0: 48b stamp full width
export PLDM_TRACE_DEDUP=1            # 1: per-bank adjacent dedup for PldmPosition; 0: keep all
make pldm-trace-rtl PLDM_TRACE_DIR=build/pldm-trace
make pldm-trace-package PLDM_TRACE_DIR=build/pldm-trace PLDM_TRACE_SKIP_INIT=1
```

Notes:
- `PLDM_TRACE_DEPTH` and optional `PLDM_TRACE_DEPTHS=TableA=2048,TableB=512` accept powers of two from `4` to `2^24`.
- `PLDM_TRACE_SKIP_INIT=1` (default) strips `RANDOMIZE_MEM_INIT` only from recorder RAM wrappers in the packaged copy.
- Always keep the generated `pldm-trace.tsv` manifest paired with the build; `PLDM1` streams rely on it for decoding.
- Estimate RAM and worst-case dump size at any time with:
  ```bash
  python3 -B tools/pldm-trace/budget.py build/pldm-trace/soc/build/pldm-trace.tsv
  ```

### Adding Any Standard `ChiselDB` Table

1. Construct `ChiselDB.createTable("MyTable", new MyBundle)` and call `table.log(data, en, "site", clock, reset)` at module scope (pass conditions via `en` rather than wrapping in Chisel `when`, so `BoringUtils.bore` stays in scope).
2. Add `MyTable` to `PLDM_TRACE_TABLES` before running `make pldm-trace-rtl`.
3. Decode with `decode.py` (omit `--lifetime` for plain tables).

## 2. Compile & Capture on Palladium

Copy `build/pldm-trace/package/` to the Palladium host.

### Recommended: Binary GFIFO DPI-C + Pause-and-Drain (Continuous Long Windows)

1. Compile the Palladium build with `+define+PLDM_TRACE_BINARY_DPI`:
   ```bash
   make -C XSAI/difftest pldm-build NUM_CORES=1 SYNTHESIS=1 WITH_CHISELDB=0 WITH_CONSTANTIN=0 \
     DISABLE_DIFFTEST_RAM_DPIC=1 PLDM_EXTRA_MACRO="+define+PLDM_TRACE_BINARY_DPI"
   ```
2. Build the host DPI-C sink inside the package directory:
   ```bash
   gcc -O3 -fPIC -shared -Wall -Wextra -I"$(cds_root xrun)/tools/include" \
     -o libpldm_trace_dpi.so pldm_trace_dpi.c
   ```
3. Run `xeDebug` with `PLDM_TRACE_MANIFEST`, `PLDM_TRACE_BIN`, `PLDM_TRACE_CHUNKS`, `-sv_lib libpldm_trace_dpi.so`, and `+snapshot-*` plusargs:
   - `+snapshot-begin=N`: DUT cycle to clear counters and start capturing
   - `+snapshot-length=N`: active DUT cycles to capture (`0` disables capture)
   - `+snapshot-count=N`: number of windows (default `1`; `0` = unlimited)
   - `+snapshot-stride=N`: DUT cycles between window starts (default `0` = back-to-back)
   - `+snapshot-export`: stream frozen snapshots over GFIFO
   - `+snapshot-pause-drain`: pause `sim_clock` (freezing both DUT and Difftest together) whenever any bank nears full (`almostFull`), drain on ungated root `clock`, clear, and resume with zero drops

### Clocking & Difftest Compatibility

- `install.py` gates `sim_clock` from the ungated root `clock` using `trace_dut_en`, while `SimTop.pldmTraceClock`, `SnapshotStream`, and `Window.sv.inc` stay on root `clock`. During Pause-and-Drain, `DifftestEndpoint`, `GatewayEndpoint`, and `DifftestClockGate` freeze synchronously with the core.
- When `CONFIG_DIFFTEST_CLOCKGATE` is enabled and Difftest pauses `core_clock`, `PldmTrace` suppresses duplicate writes in hardware via its producer-clock 1-bit `tick` toggle, and `Window.sv.inc` tracks active DUT cycles with `clock_enable & trace_dut_en`.

### Text Fallback (Without Binary DPI-C)

Omit `+define+PLDM_TRACE_BINARY_DPI` and `-sv_lib`; `Window.sv.inc` falls back to `$display("SNAP_WORD ...")` over `+gfifoDisp`. Extract the binary stream offline with:

```bash
python3 -B gfifo.py palladium.log trace.bin
```

## 3. Slice, Inspect & Decode Offline

Inspect bank occupancy and deduplication savings:

```bash
python3 -B tools/pldm-trace/occupancy.py pldm-trace.tsv trace.bin
```

Slice a cycle range from a multi-chunk `trace.bin` (O(1) via `chunks.tsv`) and decode directly to SQLite:

```bash
python3 -B tools/pldm-trace/slice.py slice pldm-trace.tsv trace.bin chunks.tsv \
  4030000 4230000 out-slice --clean-log palladium.log --decode --lifetime
```

Summarize all `CUTE*` events across a full-layer `trace.bin`:

```bash
python3 -B tools/pldm-trace/slice.py cute-summary pldm-trace.tsv trace.bin --out-db cute-all.db
```

Decode an entire `trace.bin` directly (omit `--lifetime` for generic tables only):

```bash
python3 -B tools/pldm-trace/decode.py --lifetime pldm-trace.tsv trace.bin trace.db
```

## `PLDM1` Binary & Manifest Notes

- `PldmTraceIO` exposes `banks`, per-bank `count` / `dropped` / `parts` / `pack`, `almostFull` (`count >= depth - 2`), and 512-bit readback (`read -> valid/data` 1-cycle latency while frozen, 1 cycle after `capture` drops).
- Each `PLDM1` chunk begins with the 8-byte magic `PLDM1\0\0\0`, followed by per-bank 12-byte headers `(bank, count, dropped)` (little-endian `uint32`) and `count` records.
- Compact 64-bit records (`STAMP:32` and total width `<= 64` bits) occupy 8 bytes (`parts == 0`); all other records are zero-padded to 128-bit multiples. Any non-zero `dropped` count causes `decode.py` to reject publishing the SQLite database.
- `LifeTimeCommitTrace` uses `IFU` `PerfCCT.createInstMetaAtFetch` tags (`{cpuTime[47:0], rank[7:0]}`) and reconstructs per-uop stage timestamps via `lifetime.py`. Commit blocks fetched before the capture window are skipped and reported.
