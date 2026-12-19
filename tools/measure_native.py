#!/usr/bin/env python3
"""Measure the active native UI and backend without changing their state."""
from pathlib import Path
import json
import sys
import time

import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from native_backend import NativePaths

paths = NativePaths.default()
session = json.loads((paths.runtime / "ui-session.json").read_text())
frontend = psutil.Process(session["pid"])
backends = []
for process in psutil.process_iter(["pid", "exe"]):
    try:
        if process.info["exe"] and Path(process.info["exe"]).resolve() == paths.binary.resolve():
            backends.append(process)
    except (OSError, psutil.Error):
        pass

processes = [frontend, *backends]
def cpu_total(process):
    value = process.cpu_times()
    return value.user + value.system + getattr(value, "children_user", 0) + getattr(value, "children_system", 0)
before = sum(cpu_total(process) for process in processes)
before_ui = cpu_total(frontend)
start = time.monotonic()
time.sleep(3)
elapsed = time.monotonic() - start
after = sum(cpu_total(process) for process in processes)
after_ui = cpu_total(frontend)

result = {"renderer": "Qt Quick software", "sample_seconds": round(elapsed, 2),
          "frontend_rss_mib": round(frontend.memory_info().rss / (1024 * 1024), 1),
          "backend_rss_mib": round(sum(process.memory_info().rss for process in backends) / (1024 * 1024), 1),
          "frontend_idle_cpu_percent_one_core": round(100 * (after_ui - before_ui) / elapsed, 2),
          "idle_cpu_percent_one_core": round(100 * (after - before) / elapsed, 2)}
try:
    result["frontend_pss_mib"] = round(frontend.memory_full_info().pss / (1024 * 1024), 1)
except (AttributeError, psutil.Error):
    pass
target = paths.log.parent / "native-performance.json"
target.write_text(json.dumps(result, ensure_ascii=False, indent=2))
print(json.dumps(result, ensure_ascii=False))
