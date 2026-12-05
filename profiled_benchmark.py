"""Benchmark existing authorized HTTP endpoints and record Linux cgroup v2 resource deltas.

Measures CPU consumed during each request (including container background tasks)
and memory snapshots, not peak memory or model-inference CPU. No secret values,
response bodies, or request identifiers are persisted. Uses existing sample().
"""
import argparse
import json
import os
import subprocess
import tempfile
from pathlib import Path
from statistics import median

from paired_benchmark import sample, summary


def cgroup_for_container(container):
    pid = int(subprocess.check_output(
        ["docker", "inspect", "--format", "{{.State.Pid}}", container], text=True))
    if pid <= 0:
        raise RuntimeError("Container is not running")
    for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines():
        if line.startswith("0::"):
            root = Path("/sys/fs/cgroup").resolve()
            cg = (root / line.split("::", 1)[1].lstrip("/")).resolve()
            if cg != root and root in cg.parents and (cg / "cpu.stat").is_file():
                return cg
    raise RuntimeError("Container cgroup v2 is unavailable")


def snapshot(cg):
    cpu = dict(line.split() for line in (cg / "cpu.stat").read_text().splitlines())
    return {
        "usage_usec": int(cpu["usage_usec"]),
        "throttled_usec": int(cpu.get("throttled_usec", 0)),
        "memory_bytes": int((cg / "memory.current").read_text().strip()),
    }


def resource_delta(before, after, duration):
    usage = after["usage_usec"] - before["usage_usec"]
    throttle = after["throttled_usec"] - before["throttled_usec"]
    if usage < 0 or throttle < 0 or duration <= 0:
        raise ValueError("Invalid resource counters or duration")
    return {
        "cpu_seconds": round(usage / 1e6, 6),
        "cpu_average_cores": round(usage / 1e6 / duration, 4),
        "throttled_seconds": round(throttle / 1e6, 6),
        "memory_before_mib": round(before["memory_bytes"] / 2**20, 2),
        "memory_after_mib": round(after["memory_bytes"] / 2**20, 2),
    }


def paired_stats(rows):
    pairs = {}
    for row in rows:
        key = (row.get("batch", 0), row["pair"])
        pair = pairs.setdefault(key, {})
        if row["engine"] in pair:
            raise ValueError("Duplicate engine in pair")
        pair[row["engine"]] = row
    deltas = []
    for pair in pairs.values():
        a, b = pair.get("V10"), pair.get("Kestrel")
        if a and b and a["ok"] and b["ok"]:
            deltas.append(round(b["seconds"] - a["seconds"], 3))
    return {
        "pairs_seen": len(pairs),
        "valid_pairs": len(deltas),
        "kestrel_wins": sum(d < 0 for d in deltas),
        "v10_wins": sum(d > 0 for d in deltas),
        "ties": sum(d == 0 for d in deltas),
        "median_delta_seconds": round(median(deltas), 3) if deltas else None,
        "deltas_seconds": deltas,
    }


def atomic_report(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as fp:
        temp = Path(fp.name)
        try:
            json.dump(data, fp, indent=2)
            fp.write("\n")
            fp.flush()
            os.fsync(fp.fileno())
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def report(rows):
    return {
        "samples": rows,
        "summary": {name: summary([r for r in rows if r["engine"] == name])
                    for name in ("V10", "Kestrel")},
        "paired": paired_stats(rows),
        "resource_note": "cgroup totals including background tasks; memory is endpoint snapshots, not peak",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--a", required=True)
    parser.add_argument("--b", required=True)
    parser.add_argument("--container-a", required=True)
    parser.add_argument("--container-b", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--expect", required=True)
    parser.add_argument("--pairs", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=25)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.pairs < 1 or args.timeout <= 0:
        parser.error("pairs and timeout must be positive")
    endpoints = [
        ("V10", args.a, os.environ["BENCH_KEY_A"], cgroup_for_container(args.container_a)),
        ("Kestrel", args.b, os.environ["BENCH_KEY_B"], cgroup_for_container(args.container_b)),
    ]
    rows = []
    for i in range(args.pairs):
        for name, url, key, cg in (endpoints if i % 2 == 0 else endpoints[::-1]):
            before = snapshot(cg)
            row = sample(name, url, key, args.model, args.prompt, args.expect, args.timeout)
            row["pair"] = i + 1
            try:
                row["resources"] = resource_delta(before, snapshot(cg), row["seconds"])
            except (OSError, ValueError, KeyError) as error:
                row["resource_error"] = type(error).__name__
            rows.append(row)
            atomic_report(args.output, report(rows))
            print(json.dumps(row), flush=True)
    print(json.dumps(report(rows)["paired"], indent=2), flush=True)


if __name__ == "__main__":
    main()