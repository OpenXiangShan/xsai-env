"""Install the GFIFO testbench into a disposable, generated XSAI package."""
import argparse
from pathlib import Path
import re
from shutil import copyfile

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("xsai", type=Path, help="isolated XSAI package, after PLDM postprocessing")
parser.add_argument("--skip-trace-init", action="store_true",
                    help="omit random initialization only in recorder RAM wrappers")
args = parser.parse_args()
src = Path(__file__).resolve().parent.parent / "rtl"
rtl = args.xsai / "build/rtl"
tb = args.xsai / "difftest/src/test/vsrc/vcs/top.v"
stream = rtl / "SnapshotStream.sv"
text = tb.read_text()
if (stream.exists() or "pldmTrace_capture" in text or
        "pldmTrace_capture" not in (rtl / "SimTop.sv").read_text() or
        not (rtl.parent / "pldm-trace.tsv").is_file()):
    parser.error("expected a fresh trace package with manifest")
# Upstream contract: difftest/src/test/vsrc/vcs/top.v instantiates `SimTop sim(`
# and drives `  assign sim_clock = clock;`. Fail loudly if the template drifts.
marker = "SimTop sim("
if text.count(marker) != 1:
    parser.error(f"expected one {marker} in {tb}")
window = (src / "Window.sv.inc").read_text().rstrip()
ports = (src / "ports.inc").read_text().rstrip()
text = text.replace(marker, f"{window}\n\n{marker}\n{ports}", 1)

# Gate sim_clock (not core_clock) with trace_dut_en so both DUT and Difftest
# (GatewayEndpoint / DifftestEndpoint / DifftestClockGate) freeze together during
# Pause-and-Drain, while PldmTrace and SnapshotStream stay on ungated root clock.
clock_assign = "  assign sim_clock = clock;"
if text.count(clock_assign) != 1:
    parser.error(f"expected one {clock_assign!r} in {tb}")
text = text.replace(
    clock_assign,
    "  wire trace_dut_en;\n"
    "  reg trace_clk_en_latched;\n"
    "  always_latch if (!clock) trace_clk_en_latched = trace_dut_en;\n"
    "  assign sim_clock = clock & trace_clk_en_latched;",
)

# Upstream contract: firtool + vlsi_mem_gen emits two RANDOMIZE_MEM_INIT guards
# per pldmTrace_responses_mem*ext.v wrapper.
updates = {}
if args.skip_trace_init:
    for path in rtl.glob("pldmTrace_responses_mem*ext.v"):
        body, n = re.subn(r"^ *`ifdef RANDOMIZE_MEM_INIT\n(?:(?!^ *`) .+\n|^ *\n)*^ *`endif\n",
                          "", path.read_text(), flags=re.MULTILINE)
        if n != 2 or "RANDOMIZE_MEM_INIT" in body or "ram[" not in body:
            parser.error(f"unexpected recorder RAM template in {path}")
        updates[path] = body
    if not updates:
        parser.error("no recorder RAM wrappers found")
for path, body in updates.items():
    path.write_text(body)
copyfile(src / stream.name, stream)
tb.write_text(text)
