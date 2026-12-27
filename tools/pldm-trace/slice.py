"""O(1) slice and fast CUTE summary over large multi-chunk PLDM1 trace.bin files."""
import argparse
import os
from pathlib import Path
import re
import sqlite3
import struct

from decode import decode, read_exact, schema_ex


def load_chunks(path):
    header, *rows = path.read_text().splitlines()
    cols = header.split("\t")
    chunks = []
    for row in rows:
        if not row:
            continue
        vals = dict(zip(cols, map(int, row.split("\t"))))
        chunks.append(vals)
    return chunks


def cmd_slice(args):
    chunks = load_chunks(args.chunks)
    selected = [c for c in chunks if c["max_stamp"] >= args.start and c["min_stamp"] <= args.end]
    if not selected:
        raise SystemExit(f"No chunks overlap [{args.start}, {args.end}]")
    # Ensure contiguous range of chunks
    first_idx, last_idx = selected[0]["chunk"], selected[-1]["chunk"]
    selected = chunks[first_idx:last_idx + 1]
    args.out_dir.mkdir(parents=True, exist_ok=True)
    slice_bin = args.out_dir / "trace.bin"
    with args.trace_bin.open("rb") as src, slice_bin.open("wb") as dst:
        for c in selected:
            src.seek(c["offset"])
            remaining = c["bytes"]
            while remaining > 0:
                buf = src.read(min(remaining, 4 << 20))
                if not buf:
                    raise ValueError("unexpected EOF in trace.bin")
                dst.write(buf)
                remaining -= len(buf)
    # Build a compatible palladium.log for xsai-prof covering the sliced chunks
    if args.clean_log and args.clean_log.is_file():
        min_s = min(c["min_stamp"] for c in selected if c["min_stamp"] > 0)
        max_s = max(c["max_stamp"] for c in selected)
        clear_cycle = max(0, min_s - 2)
        slice_len = max_s - min_s + 1
        out_lines = []
        freeze_re = re.compile(r"SNAP_(FREEZE|DONE)\b")
        for line in args.clean_log.read_text(errors="replace").splitlines():
            if freeze_re.search(line):
                continue
            if "+snapshot-begin=" in line:
                line = re.sub(r"\+snapshot-begin=\d+", f"+snapshot-begin={clear_cycle}", line)
                line = re.sub(r"\+snapshot-length=\d+", f"+snapshot-length={slice_len}", line)
            out_lines.append(line)
        _, banks = schema_ex(args.manifest)
        for c in selected:
            out_lines.append(f"SNAP_FREEZE {c['frozen']} {slice_len} {len(banks)}")
            out_lines.append(f"SNAP_DONE {c['done']}")
        (args.out_dir / "palladium.log").write_text("\n".join(out_lines) + "\n")
    (args.out_dir / "pldm-trace.tsv").write_bytes(args.manifest.read_bytes())
    print(f"Sliced {len(selected)} chunks [{first_idx}..{last_idx}] "
          f"stamps=[{selected[0]['min_stamp']}..{selected[-1]['max_stamp']}] "
          f"-> {slice_bin} ({slice_bin.stat().st_size / (1024*1024):.2f} MB)")
    if args.decode:
        adapters = []
        if args.lifetime:
            from lifetime import reconstruct
            adapters.append(reconstruct)
        db_path = args.out_dir / "trace.db"
        if db_path.exists():
            db_path.unlink()
        decode(args.manifest, slice_bin, db_path, adapters)
        print(f"Decoded -> {db_path} ({db_path.stat().st_size / (1024*1024):.2f} MB)")


def cmd_cute_summary(args):
    depths, banks = schema_ex(args.manifest)
    bank_meta = []
    for table, site, fields, stamp_bits, size in banks:
        is_cute = table.startswith("CUTE")
        bank_meta.append((table, site, fields, stamp_bits, size, is_cute))

    counts = {}
    min_stamp = {}
    max_stamp = {}
    events_db = None
    if args.out_db:
        if args.out_db.exists():
            args.out_db.unlink()
        events_db = sqlite3.connect(str(args.out_db))
        for table, _, fields, _, _, is_cute in bank_meta:
            if not is_cute:
                continue
            cols = "".join(f'"{k}" INT NOT NULL,' for k, _ in fields)
            events_db.execute(f'CREATE TABLE IF NOT EXISTS "{table}" ('
                              f'ID INTEGER PRIMARY KEY AUTOINCREMENT,{cols}STAMP INT NOT NULL,SITE TEXT)')

    chunks = 0
    with args.trace_bin.open("rb") as stream:
        while True:
            magic = stream.read(8)
            if not magic:
                break
            if magic != b"PLDM1\0\0\0":
                raise ValueError(f"bad magic at chunk {chunks}")
            chunks += 1
            for expected, (table, site, fields, stamp_bits, size, is_cute) in enumerate(bank_meta):
                index, count, lost = struct.unpack("<III", read_exact(stream, 12))
                if index != expected or count > depths[table] or lost:
                    raise ValueError(f"bad bank {expected} in chunk {chunks}: count={count} lost={lost}")
                counts[table] = counts.get(table, 0) + count
                if not count:
                    continue
                if not is_cute:
                    stream.seek(count * size, os.SEEK_CUR)
                    continue
                placeholders = ",".join("?" * (len(fields) + 2))
                stamp_mask = (1 << stamp_bits) - 1
                rows = []
                for _ in range(count):
                    word = int.from_bytes(read_exact(stream, size), "little")
                    stamp = word & stamp_mask
                    word >>= stamp_bits
                    if table not in min_stamp or stamp < min_stamp[table]:
                        min_stamp[table] = stamp
                    if table not in max_stamp or stamp > max_stamp[table]:
                        max_stamp[table] = stamp
                    if events_db is not None:
                        values = []
                        for _, width in fields:
                            val = word & ((1 << width) - 1)
                            values.append(val if val < 2**63 else val - 2**64)
                            word >>= width
                        rows.append([*values, stamp, site])
                if events_db is not None and rows:
                    events_db.executemany(f'INSERT INTO "{table}" VALUES (NULL,{placeholders})', rows)
    if events_db is not None:
        events_db.commit()
        events_db.close()
    print(f"Scanned {chunks} chunks:")
    for table in sorted(counts):
        extra = f" stamps=[{min_stamp[table]}..{max_stamp[table]}]" if table in min_stamp else ""
        print(f"  {table:24} {counts[table]:12d}{extra}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd")
    sub.required = True

    p_slice = sub.add_parser("slice", help="extract and optionally decode a cycle range")
    p_slice.add_argument("manifest", type=Path)
    p_slice.add_argument("trace_bin", type=Path)
    p_slice.add_argument("chunks", type=Path)
    p_slice.add_argument("start", type=int)
    p_slice.add_argument("end", type=int)
    p_slice.add_argument("out_dir", type=Path)
    p_slice.add_argument("--clean-log", type=Path)
    p_slice.add_argument("--decode", action="store_true")
    p_slice.add_argument("--lifetime", action="store_true")
    p_slice.set_defaults(func=cmd_slice)

    p_cute = sub.add_parser("cute-summary", help="fast scan of all CUTE events across entire trace.bin")
    p_cute.add_argument("manifest", type=Path)
    p_cute.add_argument("trace_bin", type=Path)
    p_cute.add_argument("--out-db", type=Path, help="optional SQLite DB for all CUTE events")
    p_cute.set_defaults(func=cmd_cute_summary)

    ns = parser.parse_args()
    ns.func(ns)
