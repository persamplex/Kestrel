"""Conservative cgroup-aware capacity planning for bounded resource pools."""
import math
import os
from pathlib import Path

MIB = 1024 * 1024


def cpu_budget(root=Path("/sys/fs/cgroup")):
    try:
        available = float(len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        available = float(os.cpu_count() or 1)
    try:
        quota, period = (root / "cpu.max").read_text().split()
        if quota != "max":
            available = min(available, int(quota) / int(period))
    except (OSError, ValueError, ZeroDivisionError):
        pass
    return max(.1, available)


def memory_budget(root=Path("/sys/fs/cgroup")):
    try:
        value = int((root / "memory.max").read_text().strip())
        if value > 0:
            return value
    except (OSError, ValueError):
        pass
    return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")


def plan(*, requested, max_workers, min_workers, max_tabs, warm, memory_high,
         reserve_mib, per_tab_mib, workers_per_cpu, cpu_limit, ram_limit):
    # These are budgeting assumptions, not measured per-tab guarantees.
    memory_tabs = math.floor((ram_limit * memory_high - reserve_mib * MIB) / (per_tab_mib * MIB))
    tabs = min(max_tabs, memory_tabs)
    cpu_workers = max(1, math.floor(cpu_limit * workers_per_cpu))
    ceiling = min(max_workers, tabs, cpu_workers, requested if requested is not None else max_workers)
    if tabs < 2 or ceiling < min_workers:
        raise ValueError("resource budget too small for configured minimum")
    return dict(capacity=tabs, workers=ceiling, min_workers=min_workers,
                warm=min(warm,tabs-1), cpu_limit=cpu_limit, ram_limit_bytes=ram_limit,
                cpu_worker_cap=cpu_workers, memory_tab_cap=memory_tabs,
                requested_workers=requested if requested is not None else "auto")
