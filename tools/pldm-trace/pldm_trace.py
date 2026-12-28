#!/usr/bin/env python3
"""Unified offline CLI for PLDM1 Palladium trace manifests and snapshots.

Subcommands:
  budget        Estimate logical RAM and worst-case dump size from pldm-trace.tsv
  extract       Extract PLDM1 snapshot(s) from text-mode palladium.log
  occupancy     Report per-table bank occupancy and deduplication savings
  decode        Decode PLDM1 snapshot(s) to SQLite trace.db (with optional --lifetime)
  slice         Indexed cycle-range slice (and optional decode) over multi-chunk trace.bin
  cute-summary  Fast scan of all CUTE* events across trace.bin
"""
import argparse
from collections import Counter, defaultdict
import os
from pathlib import Path
import re
import sqlite3
import struct
from tempfile import TemporaryDirectory

STAGES = (
    "AtFetch", "AtDecode", "AtRename", "AtDispQue", "AtIssueQue",
    "AtIssueArb", "AtIssueReadReg", "AtFU", "AtBypassVal", "AtWriteVal", "AtCommit",
)


# ---------------------------------------------------------------------------
# Shared PLDM1 manifest & binary helpers
# ---------------------------------------------------------------------------

def identifier(name):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError(f"bad identifier {name!r}")
    return f'"{name}"'


def schema_ex(path):
    """Parse pldm-trace.tsv, returning (depths, banks) where each bank is
    (table, site, fields, stamp_bits, rec_bytes)."""
    header, *rows = path.read_text().splitlines()
    version, depth, *entries = header.split("\t")
    depth = int(depth)
    if version != "PLDM1" or not rows or not 4 <= depth <= 2**24 or depth & (depth - 1):
        raise ValueError("invalid PLDM1 header")
    overrides = {}
    for entry in entries:
        name, size = entry.split("=")
        value = int(size)
        if name in overrides or not 4 <= value <= 2**24 or value & (value - 1):
            raise ValueError(f"invalid depth override {entry}")
        overrides[name] = value
    banks = []
    tables = {}
    for row in rows:
        bank, table, site, layout = row.split("\t")
        identifier(table)
        items = layout.split(",")
        stamp_bits = 48
        if items and items[0] == "STAMP:32":
            stamp_bits = 32
            items = items[1:]
        fields = []
        for item in items:
            name, width = item.split(":")
            identifier(name)
            fields.append((name, int(width)))
        total_bits = stamp_bits + sum(w for _, w in fields)
        rec_bytes = 8 if (stamp_bits == 32 and total_bits <= 64) else 16 * ((total_bits + 127) // 128)
        sig = (stamp_bits, fields)
        if (int(bank) != len(banks) or tables.setdefault(table, sig) != sig
                or any(not 1 <= w <= 64 for _, w in fields)
                or total_bits > 128 * 65536):
            raise ValueError(f"inconsistent layout for bank {bank}")
        banks.append((table, site, fields, stamp_bits, rec_bytes))
    if overrides.keys() - tables.keys():
        raise ValueError("unused depth override")
    return {name: overrides.get(name, depth) for name in tables}, banks


def read_exact(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("truncated snapshot")
    return data


def check_complete_snapshot(snapshot):
    marker = snapshot.parent / f"{snapshot.name}.incomplete"
    if marker.exists():
        raise ValueError(f"snapshot marked incomplete ({marker})")


# ---------------------------------------------------------------------------
# budget
# ---------------------------------------------------------------------------

def report_budget(path):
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


# ---------------------------------------------------------------------------
# extract (text-mode GFIFO log -> PLDM1 binary)
# ---------------------------------------------------------------------------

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


def cmd_extract(args):
    if bool(args.snapshot) == bool(args.split_dir):
        raise SystemExit("specify either snapshot or --split-dir")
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


# ---------------------------------------------------------------------------
# occupancy
# ---------------------------------------------------------------------------

def report_occupancy(manifest, snapshot):
    check_complete_snapshot(snapshot)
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
            for expected, (name, _, _, stamp_bits, size) in enumerate(banks):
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
              max(n - d for n, _, d, _ in rows), sum(duplicates) * sizes[0])


# ---------------------------------------------------------------------------
# decode & LifeTimeCommitTrace reconstruction
# ---------------------------------------------------------------------------

def reconstruct_lifetime(db):
    """Reassemble single-core PerfCCT events from a contiguous capture window."""
    stages = ", ".join(f"{name} INTEGER NOT NULL" for name in STAGES)
    db.execute(f"""CREATE TABLE LifeTimeCommitTrace (
        ID INTEGER PRIMARY KEY AUTOINCREMENT, SN INTEGER NOT NULL, UopIdx INTEGER NOT NULL,
        {stages}, DisAsm INTEGER NOT NULL, PC INTEGER NOT NULL)""")
    fetch = {}
    for tick, rank, pc, code in db.execute(
            "SELECT STAMP,RANK,ADDRESS,CODEBITS FROM PldmFetch ORDER BY STAMP,RANK"):
        sn = tick << 8 | rank
        if not tick or not 1 <= rank <= 255 or sn in fetch:
            raise ValueError(f"invalid fetch tag {sn}")
        fetch[sn] = tick, pc, code
    ordered = list(fetch)
    index = {sn: i for i, sn in enumerate(ordered)}
    positions = {}
    for sn, uop, stage, tick in db.execute(
            "SELECT SN,UOP,STAGE,STAMP FROM PldmPosition ORDER BY STAMP"):
        if sn not in fetch and (not ordered or sn < ordered[0]):
            continue  # older instruction in flight when capture started
        if sn not in fetch or tick < fetch[sn][0] or not 0 < stage < len(STAGES) - 1:
            raise ValueError(f"invalid position for {sn}")
        positions.setdefault(sn, {}).setdefault(uop, {}).setdefault(stage, tick)
    previous = 0
    skipped = 0
    for start, count, commit in db.execute(
            "SELECT SNFIRST,INSTCOUNT,STAMP FROM PldmCommit ORDER BY STAMP,SNFIRST"):
        if start not in index and (not ordered or start < ordered[0]):
            skipped += 1
            continue
        if start not in index or count < 1 or index[start] + count > len(ordered):
            raise ValueError(f"incomplete commit block at {start}")
        # Ranks restart each cycle. A compressed ROB entry may span fetch groups.
        for sn in ordered[index[start]:index[start] + count]:
            tick, pc, code = fetch[sn]
            if sn <= previous or commit < tick:
                raise ValueError(f"out-of-order commit at {sn}")
            previous = sn
            uops = positions.get(sn, {})
            for uop in range(max(uops, default=0) + 1):
                times = [0] * len(STAGES)
                times[0], times[1], times[-1] = tick, uops.get(0, {}).get(1, 0), commit
                for stage, value in uops.get(uop, {}).items():
                    if value > commit:
                        raise ValueError(f"late position for {sn}")
                    times[stage] = value
                row = (sn, uop, *times, code, pc)
                db.execute(f'INSERT INTO LifeTimeCommitTrace VALUES (NULL,{",".join("?"*len(row))})', row)
    if skipped:
        print(f"Skipped {skipped} commit blocks starting before the first captured fetch")


def decode_snapshot(manifest, snapshot, target, adapters=()):
    check_complete_snapshot(snapshot)
    depths, banks = schema_ex(manifest)
    # Stage under the destination directory. Publish only a complete validated DB.
    with TemporaryDirectory(dir=str(target.parent)) as tmp, snapshot.open("rb") as stream:
        path = Path(tmp) / "trace.db"
        db = sqlite3.connect(str(path))
        try:
            tables = {}
            compact_tags = set()
            for table, _, fields, stamp_bits, _ in banks:
                if table in tables:
                    continue
                if (table == "PldmPosition" and stamp_bits == 32 and
                        set(k for k, _ in fields) == {"FETCHLO", "RANK", "UOP", "STAGE"}):
                    compact_tags.add(table)
                    out_fields = [("SN", 56), ("UOP", 8), ("STAGE", 8)]
                elif (table == "PldmCommit" and stamp_bits == 32 and
                      dict(fields) == {"FETCHLO": 16, "RANK": 8, "INSTCOUNT": 8}):
                    compact_tags.add(table)
                    # Preserve the full Chisel bundle's SQLite column order.
                    out_fields = [("INSTCOUNT", 16), ("SNFIRST", 56)]
                else:
                    out_fields = fields
                tables[table] = out_fields
                cols = "".join(f"{identifier(k)} INT NOT NULL," for k, _ in out_fields)
                db.execute(f'CREATE TABLE IF NOT EXISTS {identifier(table)} ('
                           f'ID INTEGER PRIMARY KEY AUTOINCREMENT,{cols}STAMP INT NOT NULL,SITE TEXT)')
                names = ",".join(identifier(k) for k, _ in out_fields)
                staging = identifier("tmp_" + table)
                db.execute(f'CREATE TEMP TABLE IF NOT EXISTS {staging} ({names}, STAMP, SITE)')

            previous = [-1] * len(banks)
            chunks = 0
            while True:
                magic = stream.read(8)
                if not magic:
                    if chunks == 0:
                        raise ValueError("truncated snapshot")
                    break
                if magic != b"PLDM1\0\0\0":
                    raise ValueError("snapshot magic mismatch" if chunks == 0 else "trailing bytes in snapshot")
                chunks += 1
                for bank, (table, site, fields, stamp_bits, size) in enumerate(banks):
                    index, count, lost = struct.unpack("<III", read_exact(stream, 12))
                    if index != bank or count > depths[table] or lost:
                        raise ValueError(f"expected bank {bank}, got {index}, count={count}, dropped={lost}")
                    if count == 0:
                        continue
                    staging = identifier("tmp_" + table)
                    compact_tag = table in compact_tags
                    compact_fetch = table == "PldmFetch" and stamp_bits == 32
                    out_ncols = len(tables[table])
                    placeholders = ",".join("?" * (out_ncols + 2))
                    stamp_mask = (1 << stamp_bits) - 1
                    rows = []
                    for _ in range(count):
                        word = int.from_bytes(read_exact(stream, size), "little")
                        raw_stamp = word & stamp_mask
                        word >>= stamp_bits
                        if stamp_bits == 32 and previous[bank] >= 0:
                            hi = previous[bank] & ~0xFFFFFFFF
                            stamp = hi | raw_stamp
                            if stamp <= previous[bank]:
                                stamp += (1 << 32)
                        else:
                            stamp = raw_stamp
                        values = []
                        for name, width in fields:
                            value = word & ((1 << width) - 1)
                            if compact_fetch and name == "ADDRESS" and width == 56 and value & (1 << 55):
                                value -= 1 << 56  # canonical PC as a signed SQLite integer
                            values.append(value if value < 2**63 else value - 2**64)
                            word >>= width
                        if word or stamp <= previous[bank]:
                            raise ValueError(f"bad padding or non-increasing stamp in bank {bank}")
                        previous[bank] = stamp
                        if compact_tag:
                            by_name = dict(zip((k for k, _ in fields), values))
                            delta = (stamp - by_name["FETCHLO"]) & 0xFFFF
                            sn = ((stamp - delta) << 8) | by_name["RANK"]
                            if table == "PldmPosition":
                                values = [sn, by_name["UOP"], by_name["STAGE"]]
                            else:
                                values = [by_name["INSTCOUNT"], sn]
                        rows.append((*values, stamp, site))
                    db.executemany(f'INSERT INTO {staging} VALUES ({placeholders})', rows)

            for table, out_fields in tables.items():
                names = ",".join(identifier(k) for k, _ in out_fields)
                staging = identifier("tmp_" + table)
                db.execute(f'INSERT INTO main.{identifier(table)} SELECT NULL,{names},STAMP,SITE '
                           f'FROM {staging} ORDER BY STAMP,rowid')
            for adapt in adapters:
                adapt(db)
            db.commit()
        finally:
            db.close()
        os.link(path, target)


def cmd_decode(args):
    adapters = [reconstruct_lifetime] if args.lifetime else []
    decode_snapshot(args.manifest, args.snapshot, args.target, adapters)


# ---------------------------------------------------------------------------
# slice & cute-summary
# ---------------------------------------------------------------------------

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
    check_complete_snapshot(args.trace_bin)
    if args.out_dir.exists():
        raise SystemExit(f"Output directory already exists: {args.out_dir}")
    if args.clean_log is not None and not args.clean_log.is_file():
        raise SystemExit(f"Clean log not found: {args.clean_log}")

    chunks = load_chunks(args.chunks)
    selected = [
        c for c in chunks
        if c["records"] > 0 and c["max_stamp"] >= args.start and c["min_stamp"] <= args.end
    ]
    if not selected:
        raise SystemExit(f"No recorded events overlap [{args.start}, {args.end}]")
    # Preserve contiguous chunks between first and last matching chunk.
    first_idx, last_idx = selected[0]["chunk"], selected[-1]["chunk"]
    selected = chunks[first_idx:last_idx + 1]
    nonempty = [c for c in selected if c["records"] > 0]

    args.out_dir.mkdir(parents=True, exist_ok=False)
    slice_bin = args.out_dir / "trace.bin"
    with args.trace_bin.open("rb") as src, slice_bin.open("xb") as dst:
        for c in selected:
            src.seek(c["offset"])
            remaining = c["bytes"]
            while remaining > 0:
                buf = src.read(min(remaining, 4 << 20))
                if not buf:
                    raise ValueError("unexpected EOF in trace.bin")
                dst.write(buf)
                remaining -= len(buf)
    if args.clean_log is not None:
        min_s = min(c["min_stamp"] for c in nonempty)
        max_s = max(c["max_stamp"] for c in nonempty)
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
          f"stamps=[{min(c['min_stamp'] for c in nonempty)}..{max(c['max_stamp'] for c in nonempty)}] "
          f"-> {slice_bin} ({slice_bin.stat().st_size / (1024*1024):.2f} MB)")
    if args.decode:
        adapters = [reconstruct_lifetime] if args.lifetime else []
        db_path = args.out_dir / "trace.db"
        decode_snapshot(args.manifest, slice_bin, db_path, adapters)
        print(f"Decoded -> {db_path} ({db_path.stat().st_size / (1024*1024):.2f} MB)")


def cmd_cute_summary(args):
    check_complete_snapshot(args.trace_bin)
    if args.out_db is not None and args.out_db.exists():
        raise SystemExit(f"Output DB already exists: {args.out_db}")

    depths, banks = schema_ex(args.manifest)
    bank_meta = []
    for table, site, fields, stamp_bits, size in banks:
        is_cute = table.startswith("CUTE")
        bank_meta.append((table, site, fields, stamp_bits, size, is_cute))

    counts = {}
    min_stamp = {}
    max_stamp = {}
    file_size = args.trace_bin.stat().st_size

    def scan(events_db):
        chunks = 0
        with args.trace_bin.open("rb") as stream:
            while True:
                magic = stream.read(8)
                if not magic:
                    if chunks == 0:
                        raise ValueError("truncated snapshot")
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
                        skip = count * size
                        if stream.tell() + skip > file_size:
                            raise ValueError(f"truncated snapshot in bank {expected} of chunk {chunks}")
                        stream.seek(skip, os.SEEK_CUR)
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
        return chunks

    if args.out_db is not None:
        with TemporaryDirectory(dir=str(args.out_db.parent)) as tmp:
            tmp_db = Path(tmp) / "cute.db"
            events_db = sqlite3.connect(str(tmp_db))
            try:
                for table, _, fields, _, _, is_cute in bank_meta:
                    if not is_cute:
                        continue
                    cols = "".join(f'"{k}" INT NOT NULL,' for k, _ in fields)
                    events_db.execute(f'CREATE TABLE IF NOT EXISTS "{table}" ('
                                      f'ID INTEGER PRIMARY KEY AUTOINCREMENT,{cols}STAMP INT NOT NULL,SITE TEXT)')
                chunks = scan(events_db)
                events_db.commit()
            finally:
                events_db.close()
            os.link(tmp_db, args.out_db)
    else:
        chunks = scan(None)

    print(f"Scanned {chunks} chunks:")
    for table in sorted(counts):
        extra = f" stamps=[{min_stamp[table]}..{max_stamp[table]}]" if table in min_stamp else ""
        print(f"  {table:24} {counts[table]:12d}{extra}")


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd")
    sub.required = True

    p_budget = sub.add_parser("budget", help="estimate logical RAM and worst-case dump size")
    p_budget.add_argument("manifest", type=Path)
    p_budget.set_defaults(func=lambda a: report_budget(a.manifest))

    p_extract = sub.add_parser("extract", help="extract PLDM1 snapshot(s) from text-mode palladium.log")
    p_extract.add_argument("log", type=Path)
    p_extract.add_argument("snapshot", type=Path, nargs="?",
                           help="output PLDM1 file (single window or concatenated chunks)")
    p_extract.add_argument("--split-dir", type=Path,
                           help="write each window to window-NNNN.bin and summary windows.tsv")
    p_extract.add_argument("--allow-trailing-incomplete", action="store_true",
                           help="ignore a final unfinished snapshot when sim ends mid-export")
    p_extract.set_defaults(func=cmd_extract)

    p_occ = sub.add_parser("occupancy", help="report per-table bank occupancy and dedup savings")
    p_occ.add_argument("manifest", type=Path)
    p_occ.add_argument("snapshot", type=Path)
    p_occ.set_defaults(func=lambda a: report_occupancy(a.manifest, a.snapshot))

    p_dec = sub.add_parser("decode", help="decode PLDM1 snapshot to SQLite trace.db")
    p_dec.add_argument("manifest", type=Path)
    p_dec.add_argument("snapshot", type=Path)
    p_dec.add_argument("target", type=Path)
    p_dec.add_argument("--lifetime", action="store_true", help="reconstruct PerfCCT LifeTimeCommitTrace")
    p_dec.set_defaults(func=cmd_decode)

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

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
