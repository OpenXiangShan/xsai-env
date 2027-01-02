"""Host-only checks of the AM entrypoint and cross-run comparison."""
import os
from pathlib import Path
import runpy
import subprocess
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]
compare = runpy.run_path(str(ROOT / "scripts/xsai-performance-compare.py"))


def recipe(*options):
    env = os.environ.copy()
    for key in ("MAKEFLAGS", "MAKEOVERRIDES", "SCOPE", "FIXTURE", "RTL_CONFIG", "WEIGHTS"):
        env.pop(key, None)
    # Recursive recipes can execute under -n. Replace the child make.
    return subprocess.check_output(
        ["make", "-n", "llama-bench-am", "MAKE=true", *options], cwd=ROOT, env=env, text=True)


def layer(boot="AM_BOOT preload_mib=1024", capacity=67108864):
    log = Mock()
    log.read_text.return_value = f"""\
{boot}
CONFIG scope=layer fixture=dense fused_q8=1
llama-bench-am Qwen3-0.6B warmup=0 reps=1
SCHEDULE begin=72 end=107 splits=1 xsai_q8=7
MEASURE stage=pp256 part=layer cycles=100
DISPATCH capacity={capacity}
ROUTE expose_glu=0 scalar=0 rvv=0 ame=1 prefill=1 direct=1 wide=1 fused=0
COMPUTE gemm_calls=1 failures=0
MATRIX rows=128 pe=4 core=DefaultMatrix2TopsConfig
ARTIFACT path=fixture.bin sha256={'a' * 64}
llama-bench-am PASS: pp256 tg=0 weights=channel
"""
    return compare["parse"](log)


class BenchAM(unittest.TestCase):
    def test_entrypoint(self):
        default = recipe()
        self.assertIn("PP=256 TG=0 WEIGHTS=channel KV=xsai", default)
        self.assertIn("SCOPE=layer FIXTURE=dense RTL_CONFIG=DefaultMatrix2TopsConfig WARMUP=0 REPS=1", default)
        self.assertNotIn("FIRMWARE=", default)
        self.assertIn("SCOPE=kernel FIXTURE=zero", recipe("SCOPE=kernel"))
        self.assertIn("FIXTURE=zero RTL_CONFIG=DefaultMatrix2Tops64Config",
                      recipe("FIXTURE=zero", "RTL_CONFIG=DefaultMatrix2Tops64Config"))

    def test_ram_layout(self):
        with self.assertRaisesRegex(SystemExit, "preload_mib"):
            compare["check_pair"](layer(), layer("AM_BOOT preload_mib=2048", 905969664), None)
        with self.assertRaisesRegex(SystemExit, "capacity"):
            compare["check_pair"](layer("FIRMWARE rows=128"), layer("FIRMWARE rows=128", 905969664), None)

    def test_fusion(self):
        candidate = layer()
        candidate["identity"]["fused_q8"] = "0"
        candidate["route"].update(ame="7", prefill="7", direct="7", wide="7", fused="1")
        candidate["compute"]["gemm_calls"] = "8"
        with self.assertRaisesRegex(SystemExit, "fused_q8"):
            compare["check_pair"](layer(), candidate, None)
        compare["check_pair"](layer(), candidate, "fused_q8")
        candidate["artifacts"]["fixture.bin"] = "b" * 64
        with self.assertRaisesRegex(SystemExit, "fixtures"):
            compare["check_pair"](layer(), candidate, "fused_q8")

    def test_same_path_stays_strict(self):
        for section, field in (("identity", "warmup"), ("matrix", "pe"), ("route", "ame"),
                               ("compute", "gemm_calls"), ("route", "expose_glu")):
            with self.subTest(field=field):
                candidate = layer()
                candidate[section][field] = "2"
                with self.assertRaisesRegex(SystemExit, field):
                    compare["check_pair"](layer(), candidate, "weights")


if __name__ == "__main__":
    unittest.main()
