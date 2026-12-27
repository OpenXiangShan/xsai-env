"""Reassemble single-core PerfCCT events from a contiguous capture window."""

STAGES = ("AtFetch", "AtDecode", "AtRename", "AtDispQue", "AtIssueQue",
          "AtIssueArb", "AtIssueReadReg", "AtFU", "AtBypassVal", "AtWriteVal", "AtCommit")


def reconstruct(db):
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
        if sn not in fetch or tick < fetch[sn][0] or not 0 < stage < len(STAGES)-1:
            raise ValueError(f"invalid position for {sn}")
        positions.setdefault(sn, {}).setdefault(uop, {}).setdefault(stage, tick)
    previous = 0
    skipped = 0
    for start, count, commit in db.execute(
            "SELECT SNFIRST,INSTCOUNT,STAMP FROM PldmCommit ORDER BY STAMP,SNFIRST"):
        if start not in index and (not ordered or start < ordered[0]):
            skipped += 1
            continue
        if start not in index or count < 1 or index[start]+count > len(ordered):
            raise ValueError(f"incomplete commit block at {start}")
        # Ranks restart each cycle. A compressed ROB entry may span fetch groups.
        for sn in ordered[index[start]:index[start]+count]:
            tick, pc, code = fetch[sn]
            if sn <= previous or commit < tick:
                raise ValueError(f"out-of-order commit at {sn}")
            previous = sn
            uops = positions.get(sn, {})
            for uop in range(max(uops, default=0)+1):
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
