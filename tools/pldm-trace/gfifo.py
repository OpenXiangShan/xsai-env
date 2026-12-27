"""Extract one or more complete SnapshotStream dumps from a Palladium console log."""
import argparse
from pathlib import Path
import re
import struct


def extract_all(lines, allow_trailing_incomplete=False):
    windows = []
    result = None
    frozen = length = banks = None
    headers = records = pieces = 0

    for line in lines:
        marker = re.search(r"SNAP_(FREEZE|WORD|DONE)\b(.*)", line)
        if not marker:
            continue
        kind, args = marker.groups()
        if kind == "FREEZE":
            if frozen is not None:
                raise ValueError("duplicate freeze")
            frozen, length, banks = map(int, args.split())
            result = bytearray()
            headers = records = pieces = 0
            continue
        if frozen is None:
            raise ValueError("missing freeze")
        if kind == "DONE":
            done = int(args)
            if not result or not headers or headers != banks or pieces < records:
                raise ValueError("incomplete snapshot")
            meta = {
                "index": len(windows),
                "frozen": frozen,
                "done": done,
                "length": length,
                "banks": banks,
                "records": records,
                "bytes": len(result),
                "export_cycles": done - frozen,
            }
            print(f"window[{meta['index']}]: length={length} cycles, banks={banks}, "
                  f"records={records}, bytes={len(result)}, export={done-frozen} cycles")
            windows.append((meta, bytes(result)))
            result = None
            frozen = length = banks = None
            continue
        size, word = (int(x, 16) for x in args.split())
        if not result:
            if size != 8 or word != int.from_bytes(b"PLDM1\0\0\0", "little"):
                raise ValueError("bad magic")
        elif size == 12:
            bank, count, lost = struct.unpack("<III", word.to_bytes(12, "little"))
            if bank != headers or lost:
                raise ValueError(f"expected bank {headers}, got {bank}, dropped={lost}")
            headers += 1
            records += count
        elif size in (8, 16, 24, 32, 40, 48, 56, 64) and headers:
            pieces += size // 8
        else:
            raise ValueError("bad frame")
        result.extend(word.to_bytes(size, "little"))

    if frozen is not None and not allow_trailing_incomplete:
        raise ValueError("incomplete snapshot")
    if not windows:
        raise ValueError("incomplete snapshot")
    return windows


def extract(lines):
    windows = extract_all(lines)
    if len(windows) != 1:
        raise ValueError("multiple snapshots")
    return windows[0][1]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("log", type=Path)
    parser.add_argument("snapshot", type=Path, nargs="?",
                        help="output PLDM1 file (single window or concatenated chunks)")
    parser.add_argument("--split-dir", type=Path,
                        help="write each window to window-NNNN.bin and summary windows.tsv")
    parser.add_argument("--allow-trailing-incomplete", action="store_true",
                        help="ignore a final unfinished snapshot when sim ends mid-export")
    args = parser.parse_args()
    if bool(args.snapshot) == bool(args.split_dir):
        parser.error("specify either snapshot or --split-dir")
    with args.log.open(errors="replace") as log:
        windows = extract_all(log, allow_trailing_incomplete=args.allow_trailing_incomplete)
    if args.split_dir:
        args.split_dir.mkdir(parents=True, exist_ok=True)
        rows = ["index\tfrozen\tdone\tlength\trecords\tbytes\texport_cycles\tfile\n"]
        for meta, payload in windows:
            name = f"window-{meta['index']:04d}.bin"
            with (args.split_dir / name).open("xb") as out:
                out.write(payload)
            rows.append(
                f"{meta['index']}\t{meta['frozen']}\t{meta['done']}\t{meta['length']}\t"
                f"{meta['records']}\t{meta['bytes']}\t{meta['export_cycles']}\t{name}\n"
            )
        (args.split_dir / "windows.tsv").write_text("".join(rows))
    else:
        with args.snapshot.open("xb") as out:
            for _, payload in windows:
                out.write(payload)
