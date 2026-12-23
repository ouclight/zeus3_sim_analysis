"""Summarize one zero-skew Zeus CycleSim launch per directory. No replay or mutation."""
import argparse
import csv
import json
from pathlib import Path


def merge(spans):
    out = []
    for start, end in sorted(spans):
        if out and start <= out[-1][1]:
            out[-1][1] = max(out[-1][1], end)
        else:
            out.append([start, end])
    return out


def duration(spans):
    return sum(end - start for start, end in spans)


def rows(path, required):
    with path.open(encoding="utf-8") as f:
        reader = csv.DictReader(f, delimiter="\t")
        if not required <= set(reader.fieldnames or []):
            raise ValueError(f"Missing columns in {path}")
        yield from reader


def core_stats(file, meta, prefix):
    fe = meta["frontend"]
    cycles = int(fe["cycles"])
    if (meta["error"] or meta["truncated"] or meta["launch_skew"] != 0
            or fe["ended"] != 1 or cycles <= 0 or fe.get("drain_stalled")
            or any(v for k, v in fe.items() if k.endswith("_failed"))):
        raise ValueError(f"Failed, incomplete or nonzero-skew trace: {file}")
    spans = {}
    lanes = {}
    for row in rows(file.with_suffix(".commands.tsv"), {"unit","instance","start","done"}):
        start, end = int(row["start"]), int(row["done"])
        if not 0 <= start <= end <= cycles:
            raise ValueError(f"Invalid command interval in {file}: {start}, {end}")
        if start == end:
            continue
        unit = row["unit"]
        spans.setdefault(unit, []).append((start, end))
        if unit == "VP":
            lanes.setdefault(row["instance"], []).append((start, end))
    if not spans:
        raise ValueError(f"No timed commands in {file}")
    union = {k: merge(v) for k,v in spans.items()}
    active = {k: duration(v) for k,v in union.items()}
    combined = merge(union.get("VP", []) + union.get("PE", []))
    overlap = active.get("VP",0) + active.get("PE",0) - duration(combined)
    vp = union.get("VP", [])
    gaps = sorted(((b[0]-a[1],a[1],b[0]) for a,b in zip(vp,vp[1:])),reverse=True)
    result = dict(cycles=cycles, commands={k:len(v) for k,v in spans.items()},
                  active=active, vp_lanes={k:duration(merge(v)) for k,v in lanes.items()},
                  pe_vp_overlap=overlap, vp_internal_gaps_length_start_end=gaps[:5],
                  fetch_stall=fe.get("fetch_stall"))
    if prefix:
        bars = [int(r["done"]) for r in rows(file.with_suffix(".ct.tsv"), {"word","done"})
                if r["word"].lower().removeprefix("0x").startswith(prefix)]
        edges = [0,*bars,cycles]
        if not bars or edges != sorted(edges):
            raise ValueError(f"Missing or invalid CT markers in {file}")
        result.update(markers=bars, segment_cycles=[y-x for x,y in zip(edges,edges[1:])])
    return result


def read(folder, count, prefix):
    cores = {}
    launches = set()
    for f in sorted(folder.glob("*core[0-9]*.json")):
        if not f.stem.rsplit("core",1)[-1].isdigit():
            continue
        m = json.loads(f.read_text())
        core = int(m["core"])
        launches.add((m["pid"],m["device"],m["launch"],m["kernel"]))
        if core in cores or not f.stem.endswith(f"core{core}"):
            raise ValueError(f"Duplicate or mismatched core: {f}")
        cores[core] = core_stats(f,m,prefix)
    if len(launches)!=1 or set(cores)!=set(range(count)):
        raise ValueError(f"Expected one launch and cores 0..{count-1} in {folder}")
    cycles = max(v["cycles"] for v in cores.values())
    return dict(kernel=next(iter(launches))[3], cores=cores, cycles=cycles,
                slow_cores=sorted(k for k,v in cores.items() if v["cycles"]==cycles))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("baseline",type=Path)
    ap.add_argument("candidate",nargs="?",type=Path)
    ap.add_argument("--cores",type=int,default=2)
    ap.add_argument("--ct-prefix",help="Validated hexadecimal marker prefix, e.g. 1e21 for GDN")
    args=ap.parse_args()
    try:
        prefix=(args.ct_prefix or "").lower().removeprefix("0x")
        if args.ct_prefix is not None and (not prefix or any(c not in "0123456789abcdef" for c in prefix)):
            raise ValueError("Invalid CT prefix")
        a=read(args.baseline,args.cores,prefix)
        report={"baseline":a}
        if args.candidate:
            b=read(args.candidate,args.cores,prefix)
            if a["kernel"]!=b["kernel"]:
                raise ValueError("Different kernel names; inspect each trace separately")
            report.update(candidate=b, saved_cycles=a["cycles"]-b["cycles"],
                          reduction_pct=round(100*(1-b["cycles"]/a["cycles"]),4))
        print(json.dumps(report,indent=2,ensure_ascii=False))
    except (OSError,ValueError,KeyError,TypeError,csv.Error) as exc:
        ap.error(str(exc))


if __name__ == "__main__":
    main()
