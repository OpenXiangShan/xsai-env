"""Validate and compare two llama-bench-am replay logs."""
import argparse
import re
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
VALIDATOR = ROOT / "nexus-am/apps/llama-bench-am/host/test_replay.py"
ALLOWED_VARIATIONS = {"weights", "fused_q8"}


def fail(message):
    raise SystemExit(f"llama-bench-am comparison FAIL: {message}")


def fields(line):
    return dict(re.findall(r"([A-Za-z][A-Za-z0-9_]*)=([^\s]+)", line))


def one(lines, prefix):
    matches = [line for line in lines if line.startswith(prefix)]
    if not matches:
        fail(f"missing {prefix.strip()} record")
    return fields(matches[-1])


def parse(path):
    lines = path.read_text().splitlines()
    passes = [line for line in lines if line.startswith("llama-bench-am PASS:")]
    if len(passes) != 1:
        fail(f"{path}: expected one final PASS record")
    identity = fields(passes[0])
    identity.update(one(lines, "CONFIG "))
    if "pp256" not in passes[0]:
        fail(f"{path}: only PP256 replays can be compared")

    measures = [fields(line) for line in lines if line.startswith("MEASURE ")]
    if not measures:
        fail(f"{path}: missing MEASURE record")
    measured = measures[-1]
    matrix = one(lines, "MATRIX ")
    schedule = one(lines, "SCHEDULE ")
    route = one(lines, "ROUTE ")
    compute = one(lines, "COMPUTE ")
    diff_records = [fields(line) for line in lines if line.startswith("DIFF ")]
    diff = diff_records[-1] if diff_records else {}
    if compute.get("failures") != "0":
        fail(f"{path}: BLAS reported failures")
    if route.get("ame", "0") == "0":
        fail(f"{path}: no AME calls were reported")
    if diff and diff.get("errors") != "0":
        fail(f"{path}: differential check reported errors")

    artifacts = {}
    for line in lines:
        if line.startswith("ARTIFACT path="):
            match = re.fullmatch(r"ARTIFACT path=(\S+) sha256=([0-9a-f]{64})", line)
            if not match:
                fail(f"{path}: malformed artifact record")
            artifacts[Path(match[1]).name] = match[2]
    return {
        "identity": identity,
        "measure": measured,
        "matrix": matrix,
        "schedule": schedule,
        "route": route,
        "compute": compute,
        "diff": diff,
        "artifacts": artifacts,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vary", default="", help="comma-separated workload fields allowed to differ")
    parser.add_argument("--rtl-config", default="DefaultMatrixConfig")
    parser.add_argument("--max-regression-percent", type=float)
    parser.add_argument("--baseline-revision", default="")
    parser.add_argument("--candidate-revision", default="")
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()

    varied = {field.strip() for field in args.vary.split(",") if field.strip()}
    if not varied <= ALLOWED_VARIATIONS:
        fail(f"--vary fields must be from {', '.join(sorted(ALLOWED_VARIATIONS))}")
    if args.max_regression_percent is not None and args.max_regression_percent < 0:
        fail("--max-regression-percent must be nonnegative")

    validation = subprocess.run(
        [sys.executable, "-B", str(VALIDATOR), "--rtl-config", args.rtl_config,
         str(args.baseline), str(args.candidate)],
        check=False,
    )
    if validation.returncode:
        fail("one or both logs failed replay validation")

    baseline = parse(args.baseline)
    candidate = parse(args.candidate)
    for field in sorted(set(baseline["identity"]) | set(candidate["identity"])):
        if field not in varied and baseline["identity"].get(field) != candidate["identity"].get(field):
            fail(f"workload field {field} differs; use --vary only for the intended change")
    for field in ("core", "rows", "pe"):
        if baseline["matrix"].get(field) != candidate["matrix"].get(field):
            fail(f"matrix geometry field {field} differs")
    for field in ("begin", "end", "splits", "xsai_q8"):
        if baseline["schedule"].get(field) != candidate["schedule"].get(field):
            fail(f"schedule field {field} differs")
    for field in ("scalar", "rvv", "ame", "prefill", "direct", "wide", "fused"):
        if baseline["route"].get(field) != candidate["route"].get(field) and not (
                field == "fused" and "fused_q8" in varied):
            fail(f"route field {field} differs")
    for field in ("gemm_calls", "failures"):
        if baseline["compute"].get(field) != candidate["compute"].get(field):
            fail(f"compute field {field} differs")
    if (baseline["measure"].get("stage"), baseline["measure"].get("part")) != (
            candidate["measure"].get("stage"), candidate["measure"].get("part")):
        fail("measurement scopes differ")
    if baseline["diff"].get("elements") != candidate["diff"].get("elements"):
        fail("differential element counts differ")

    before = int(baseline["measure"]["cycles"])
    after = int(candidate["measure"]["cycles"])
    change = (after / before - 1.0) * 100.0
    print(f"scope={candidate['measure'].get('part')} cycles={before}->{after} change={change:+.2f}%")
    if args.baseline_revision or args.candidate_revision:
        print(f"revision baseline={args.baseline_revision or 'unspecified'} "
              f"candidate={args.candidate_revision or 'unspecified'}")
    print(f"geometry={candidate['matrix'].get('core')} rows={candidate['matrix'].get('rows')} "
          f"pe={candidate['matrix'].get('pe')}")
    print(f"matrix_i8={baseline['matrix'].get('i8')}->{candidate['matrix'].get('i8')} "
          f"bf16_eval={baseline['matrix'].get('bf16_eval')}->{candidate['matrix'].get('bf16_eval')}")
    print(f"schedule splits={baseline['schedule'].get('splits')}->{candidate['schedule'].get('splits')} "
          f"ame={baseline['route'].get('ame')}->{candidate['route'].get('ame')} "
          f"fused={baseline['route'].get('fused')}->{candidate['route'].get('fused')}")
    if candidate["diff"]:
        print(f"candidate_diff errors={candidate['diff'].get('errors')} "
              f"relative_l2_ppm={candidate['diff'].get('relative_l2_ppm')}")
    for artifact in sorted(set(baseline["artifacts"]) | set(candidate["artifacts"])):
        print(f"artifact {artifact} baseline={baseline['artifacts'].get(artifact, 'missing')} "
              f"candidate={candidate['artifacts'].get(artifact, 'missing')}")
    if args.max_regression_percent is not None and change > args.max_regression_percent:
        fail(f"regression {change:.2f}% exceeds {args.max_regression_percent:.2f}% limit")


if __name__ == "__main__":
    main()
