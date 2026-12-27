"""Decode a frozen PLDM1 snapshot (single or concatenated chunks). No reference DB required."""
import argparse
import os
import re
import sqlite3
import struct
from pathlib import Path
from tempfile import TemporaryDirectory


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
    if version != "PLDM1" or not rows or not 2 <= depth <= 2**24 or depth & (depth - 1):
        raise ValueError("invalid PLDM1 header")
    overrides = {}
    for entry in entries:
        name, size = entry.split("=")
        value = int(size)
        if name in overrides or not 2 <= value <= 2**24 or value & (value - 1):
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


def schema(path):
    depths, banks = schema_ex(path)
    return depths, [(t, s, f) for t, s, f, _, _ in banks]


def read_exact(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("truncated snapshot")
    return data


def decode(manifest, snapshot, target, adapters=()):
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("manifest", "snapshot", "target"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--lifetime", action="store_true", help="reconstruct PerfCCT from pipeline events")
    options = parser.parse_args()
    adapters = []
    if options.lifetime:
        from lifetime import reconstruct
        adapters.append(reconstruct)
    decode(options.manifest, options.snapshot, options.target, adapters)
