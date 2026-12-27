"""Report source occupancy and simulate per-source duplicate suppression."""
import argparse
from collections import defaultdict
from pathlib import Path
import struct

from decode import read_exact, schema_ex


def report(manifest, snapshot):
    depths, banks = schema_ex(manifest)
    groups = defaultdict(list)
    chunks = 0
    with snapshot.open("rb") as stream:
        while True:
            magic = stream.read(8)
            if not magic:
                if chunks == 0:
                    raise ValueError("truncated snapshot")
                break
            if magic != b"PLDM1\0\0\0":
                raise ValueError("bad magic" if chunks == 0 else "trailing data")
            chunks += 1
            for expected, (name, _, fields, stamp_bits, size) in enumerate(banks):
                index, count, lost = struct.unpack("<III", read_exact(stream, 12))
                if index != expected or count > depths[name]:
                    raise ValueError(f"bad header at bank {expected}")
                stamp_bytes = stamp_bits // 8
                last = None
                duplicates = 0
                for _ in range(count):
                    data = read_exact(stream, size)[stamp_bytes:]
                    duplicates += data == last
                    last = data
                groups[name].append((count, lost, duplicates, size))
    if chunks > 1:
        print(f"chunks={chunks}")
    print("table active/banks records lost peak/depth adjacent_equal peak_after saved_bytes")
    for name, rows in groups.items():
        counts, losses, duplicates, sizes = zip(*rows)
        print(name, f"{sum(bool(n) for n in counts)}/{len(rows)}", sum(counts),
              sum(losses), f"{max(counts)}/{depths[name]}", sum(duplicates),
              max(n-d for n, _, d, _ in rows), sum(duplicates)*sizes[0])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args()
    report(args.manifest, args.snapshot)
