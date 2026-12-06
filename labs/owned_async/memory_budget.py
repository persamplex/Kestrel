"""Read the actual cgroup v2 resource counters; fail closed on unknown limit."""
from pathlib import Path
import os

def snapshot(root=Path("/sys/fs/cgroup")):
    def number(name):
        try:
            return int((root/name).read_text().strip())
        except (OSError,ValueError):
            return None
    cpu = {}
    try:
        cpu = {k:int(v) for k,v in (line.split() for line in (root/"cpu.stat").read_text().splitlines())}
    except (OSError,ValueError):
        pass
    rss = 0
    count = 0
    for p in Path("/proc").glob("[0-9]*"):
        try:
            if "chrom" not in (p/"comm").read_text().lower():
                continue
            status = (p/"status").read_text().splitlines()
            rss += next((int(s.split()[1])*1024 for s in status if s.startswith("VmRSS:")),0)
            count += 1
        except (OSError,ValueError):
            continue
    return dict(memory_bytes=number("memory.current"), limit_bytes=number("memory.max"),
                cpu_usec=cpu.get("usage_usec"), chromium_rss_bytes=rss, chromium_processes=count)

def memory_ratio():
    root=Path("/sys/fs/cgroup")
    try:
        return int((root/"memory.current").read_text())/int((root/"memory.max").read_text())
    except (OSError,ValueError,ZeroDivisionError):
        return 1.0
