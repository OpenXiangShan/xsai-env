#!/usr/bin/env python3
"""Exercise BitVLA packaging without model access or a firmware build."""
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]


class BitVLA(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="xsai-bitvla-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "build/bitvla"
        self.work.mkdir(parents=True)
        (self.root / "scripts").mkdir()
        helper = self.root / "scripts/bitvla.sh"
        shutil.copyfile(REPO / "scripts/bitvla.sh", helper)
        (self.root / "env.sh").write_text(
            'XS_PROJECT_ROOT=$PWD\nNOOP_HOME=$PWD/XSAI\n'
            'NEMU_HOME=$PWD/NEMU\nXSAI_FIRMWARE_HOME=$PWD/firmware\n'
        )
        self.env = dict(PATH=f"{self.root}:{os.environ['PATH']}",
                        BITVLA_INPUTS="data", BITVLA_MODEL="data", BITVLA_GGUF_DIR="data")
        for component, name in (("xsai-blas", "blas"), ("llama.cpp", "llama")):
            path = f"software/{component}"
            rev = re.search(r"\[" + re.escape(path) + r"\]=([0-9a-f]{40})", helper.read_text())
            self.assertIsNotNone(rev)
            (self.root / path).mkdir(parents=True)
            (self.root / path / ".git").write_text(rev[1] + "\n")
            (self.work / f"{name}.rev").write_text(rev[1] + "\n")
        self.executable("git", 'cat "$2/.git"\n')
        self.executable("build/bitvla/llama/bin/llama-bitvla-cli", "exit 1\n")
        self.executable("make", """case "$3" in
    check-external-dtsgen) ;;
    build-external)
        test "$4" = 'APPS=busybox after_workload trap'
        test -s "${5#INITRAMFS_SOURCE=}"
        test "${FAIL_BUILD:-0}" = 0
        mkdir -p firmware/{gcpt_restore/build-nemu/build,nemu_board/dts/build}
        echo fixture > firmware/gcpt_restore/build-nemu/build/gcpt.bin
        echo direct_map@100000000 > firmware/nemu_board/dts/build/xiangshan_ai.dts
        echo fixture > firmware/nemu_board/dts/build/xiangshan_ai.dtb ;;
    build-dtb) touch restored ;;
    *) exit 1 ;;
esac
""")
        (self.root / "data").mkdir()
        for name in ("text.gguf", "proj.gguf", "image0.png", "image1.png", "dataset_statistics.json"):
            (self.root / "data" / name).write_text("fixture")

    def executable(self, name, body):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/bash\nset -eu\n" + body)
        path.chmod(0o755)

    def package(self, recipe, **options):
        return subprocess.run(
            ["bash", "scripts/bitvla.sh", "payload"], cwd=self.root,
            env=dict(self.env, BITVLA_RECIPE=recipe, **options),
            capture_output=True, text=True,
        )

    def test_guest_settings_and_manifest(self):
        for recipe, options in (
            ("v1", {"BITVLA_FA_MODE": "off", "BITVLA_TRACE": "0"}),
            ("v2", {"BITVLA_KV_PACK": "direct", "BITVLA_PATCH_ACCUM": "split"}),
        ):
            result = self.package(recipe, **options)
            self.assertEqual(result.returncode, 0, result.stderr)
            out, = self.work.glob(f"{recipe}.*")
            init = (out / "init").read_text()
            self.assertIn(f"BITVLA_QUANT={recipe}", init)
            self.assertIn("BITVLA_LINUX_END rc=$rc", init)
            if recipe == "v1":
                self.assertIn("flash=off", init)
                self.assertNotIn("GGML_XSAI_BIT_TRACE", init)
            else:
                for option in ("BITVLA_KV_PACK=direct", "BITVLA_V_QUANT_AXIS=sequence",
                               "BITVLA_PATCH_ACCUM=split", "GGML_XSAI_BIT_TRACE=1"):
                    self.assertIn(option, init)
            manifest = (out / "manifest.txt").read_text()
            self.assertIn(f"file /etc/init {out}/init 755", manifest)
            for name in ("text.gguf", "proj.gguf", "image0.png", "image1.png"):
                self.assertIn(f"file /root/{name} {self.root}/data/{name} ", manifest)
            subprocess.run(["sha256sum", "-c", "--status", "SHA256SUMS"], cwd=out, check=True)

    def test_reject_incompatible_modes_and_stale_cli(self):
        self.assertNotEqual(self.package("v1", BITVLA_FA_MODE="a8-w1").returncode, 0)
        self.assertNotEqual(self.package("v2", BITVLA_FA_MODE="bf16", BITVLA_KV_PACK="direct").returncode, 0)
        (self.work / "blas.rev").write_text("stale")
        self.assertIn("outdated CLI", self.package("v2").stderr)
        self.assertFalse(list(self.work.glob("v[12].*")))

    def test_failure_restores_dtb_and_does_not_publish_image(self):
        result = self.package("v2", FAIL_BUILD="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue((self.root / "restored").is_file())
        self.assertNotIn("BitVLA payload:", result.stdout)
        self.assertFalse(list(self.work.glob("*/gcpt.bin")))


if __name__ == "__main__":
    unittest.main()
