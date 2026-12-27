"""Estimate logical RAM and worst-case dump size before mapping a trace build."""
import argparse
from collections import Counter
from pathlib import Path

from decode import schema_ex


def report(path):
    depths, banks = schema_ex(path)
    counts = Counter()
    bits = Counter()
    wire = Counter()
    for name, _, fields, stamp_bits, rec_bytes in banks:
        depth = depths[name]
        width = stamp_bits + sum(w for _, w in fields)
        counts[name] += 1
        bits[name] += width * depth
        wire[name] += 12 + rec_bytes * depth
    print("Depth per source", depths)
    print(f"{'Table':32} {'Sources':>8} {'RAM KiB':>12} {'Full dump KiB':>16}")
    for name in sorted(counts):
        print(f"{name:32} {counts[name]:8} {bits[name]/8192:12.2f} {wire[name]/1024:16.2f}")
    print(f"{'Total':32} {len(banks):8} {sum(bits.values())/8192:12.2f} {(8+sum(wire.values()))/1024:16.2f}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    report(parser.parse_args().manifest)
