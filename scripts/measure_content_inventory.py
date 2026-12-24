"""Focused, local measurement harness for the bounded content inventory.

Fixture creation, the measurement parent and the inventory worker are kept
separate. No system cache is flushed and the engine is expected to spawn no
descendants. This is a development measurement, not the C1.7 benchmark suite.
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from cw.core.content_inventory import inventory_content_tree

SCALES = (100, 1_000, 10_000, 21_070, 100_000)
SMALL_FILE_BYTES = 128
LARGE_FILE_COUNT = 8
LARGE_FILE_BYTES = 8 * 1024 * 1024
PSS_INTERVAL_SECONDS = 0.02
WORKER_TIMEOUT_SECONDS = 300
MIN_FREE_DISK_BYTES = 1 * 1024 * 1024 * 1024
MIN_AVAILABLE_MEMORY_BYTES = 512 * 1024 * 1024


def _read_kib_field(path: Path, field: str) -> int | None:
    try:
        for line in path.read_text(encoding="ascii").splitlines():
            if line.startswith(f"{field}:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def _proc_tree(root_pid: int) -> list[int]:
    found = [root_pid]
    queue = [root_pid]
    while queue:
        pid = queue.pop()
        children_path = Path(f"/proc/{pid}/task/{pid}/children")
        try:
            children = [int(value) for value in children_path.read_text(encoding="ascii").split()]
        except (OSError, ValueError):
            continue
        for child in children:
            if child not in found:
                found.append(child)
                queue.append(child)
    return found


def _proc_io(pid: int) -> dict[str, int] | None:
    try:
        values: dict[str, int] = {}
        for line in Path(f"/proc/{pid}/io").read_text(encoding="ascii").splitlines():
            key, value = line.split(":", 1)
            values[key.strip()] = int(value.strip())
        return values
    except (OSError, ValueError):
        return None


def _worker(root: Path) -> int:
    started = time.monotonic()
    cpu_started = time.process_time()
    evidence = inventory_content_tree(root, root_reference="scale-fixture")
    usage = resource.getrusage(resource.RUSAGE_SELF)
    max_rss = int(usage.ru_maxrss)
    if sys.platform != "darwin":
        max_rss *= 1024
    output = {
        "evidence": evidence,
        "worker": {
            "wall_seconds": time.monotonic() - started,
            "cpu_seconds": time.process_time() - cpu_started,
            "user_cpu_seconds": usage.ru_utime,
            "system_cpu_seconds": usage.ru_stime,
            "ru_maxrss_bytes": max_rss,
            "rss_unit_note": "Linux ru_maxrss reported as bytes after KiB normalization",
        },
    }
    print(json.dumps(output, sort_keys=True, separators=(",", ":")))
    return 0 if evidence["status"] == "COMPLETE" else 2


def _monitor_worker(root: Path) -> dict[str, Any]:
    command = [sys.executable, str(Path(__file__).resolve()), "--worker", str(root)]
    started = time.monotonic()
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    max_tree_rss = 0
    max_tree_pss = 0
    max_process_count = 0
    pss_samples = 0
    rss_samples = 0
    io_last: dict[str, int] | None = None
    procfs_available = Path("/proc/self/smaps_rollup").exists()
    timed_out = False
    while process.poll() is None:
        if time.monotonic() - started >= WORKER_TIMEOUT_SECONDS:
            timed_out = True
            # Terminate only the process group created for this worker.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            break
        pids = _proc_tree(process.pid) if procfs_available else [process.pid]
        current_rss = 0
        current_pss = 0
        pss_seen = False
        for pid in pids:
            proc = Path(f"/proc/{pid}")
            rss = _read_kib_field(proc / "status", "VmRSS") if procfs_available else None
            if rss is not None:
                current_rss += rss
            pss = _read_kib_field(proc / "smaps_rollup", "Pss") if procfs_available else None
            if pss is not None:
                current_pss += pss
                pss_seen = True
            if pid == process.pid:
                io_last = _proc_io(pid) or io_last
        if current_rss:
            rss_samples += 1
            max_tree_rss = max(max_tree_rss, current_rss)
        if pss_seen:
            pss_samples += 1
            max_tree_pss = max(max_tree_pss, current_pss)
        max_process_count = max(max_process_count, len(pids))
        time.sleep(PSS_INTERVAL_SECONDS)
    stdout, stderr = process.communicate()
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError:
        payload = {}
    failure = None
    if timed_out:
        failure = f"worker exceeded {WORKER_TIMEOUT_SECONDS} seconds; owned process group was terminated"
    elif not payload:
        failure = f"inventory worker emitted invalid or empty JSON: {stderr[-2000:]}"
    return {
        "return_code": process.returncode,
        "timed_out": timed_out,
        "failure": failure,
        "parent_wall_seconds": time.monotonic() - started,
        "sample_interval_seconds": PSS_INTERVAL_SECONDS,
        "rss_peak_tree_sampled_bytes": max_tree_rss or None,
        "pss_peak_tree_sampled_bytes": max_tree_pss or None,
        "rss_sample_count": rss_samples,
        "pss_sample_count": pss_samples,
        "max_process_count_observed": max_process_count,
        "procfs_available": procfs_available,
        "io_last_observed": io_last,
        "worker": payload.get("worker"),
        "evidence": payload.get("evidence"),
        "stderr": stderr[-2000:],
    }


def _create_small_fixture(root: Path, file_count: int) -> int:
    root.mkdir()
    payload = b"cw-content-inventory-small-v1\0".ljust(SMALL_FILE_BYTES, b"x")
    for index in range(file_count):
        path = root / f"item-{index:06d}.bin"
        with path.open("xb") as stream:
            stream.write(payload)
    return file_count * len(payload)


def _create_large_fixture(root: Path) -> int:
    root.mkdir()
    seed = b"cw-large-inventory-v1\0"
    payload = (seed * ((LARGE_FILE_BYTES + len(seed) - 1) // len(seed)))[:LARGE_FILE_BYTES]
    for index in range(LARGE_FILE_COUNT):
        with (root / f"large-{index:02d}.bin").open("xb") as stream:
            for offset in range(0, len(payload), 256 * 1024):
                stream.write(payload[offset : offset + 256 * 1024])
    return len(payload) * LARGE_FILE_COUNT


def _capacity_check(path: Path, file_count: int) -> tuple[bool, str]:
    usage = shutil.disk_usage(path)
    statvfs = os.statvfs(path)
    needed_inodes = int(file_count * 1.2) + 1_000
    if usage.free < MIN_FREE_DISK_BYTES:
        return False, f"free disk below {MIN_FREE_DISK_BYTES} bytes"
    if statvfs.f_favail < needed_inodes:
        return False, f"available inodes {statvfs.f_favail} below estimated need {needed_inodes}"
    available_memory = None
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                available_memory = int(line.split()[1]) * 1024
                break
    except (OSError, ValueError, IndexError):
        pass
    if file_count >= 100_000 and available_memory is None:
        return False, "MemAvailable is unavailable; 100k case is not authorized by preflight"
    if file_count >= 100_000 and available_memory < MIN_AVAILABLE_MEMORY_BYTES:
        return False, f"available memory {available_memory} below {MIN_AVAILABLE_MEMORY_BYTES} bytes"
    return True, (
        f"preflight free_bytes={usage.free} available_inodes={statvfs.f_favail} "
        f"available_memory_bytes={available_memory}"
    )


def _run_scenario(label: str, root: Path, payload_bytes: int, runs: int) -> dict[str, Any]:
    executions = []
    for index in range(runs):
        execution = _monitor_worker(root)
        execution["repeat_index"] = index + 1
        execution["cache_condition"] = (
            "fixture-created-before-run; no cache flush; OS page-cache residency not directly measured"
        )
        executions.append(execution)
    return {
        "scenario": label,
        "status": "MEASURED"
        if all(item["return_code"] == 0 and not item["timed_out"] for item in executions)
        else "FAILED",
        "file_count": (executions[-1].get("evidence") or {}).get("observed", {}).get("file_count"),
        "directory_count": (executions[-1].get("evidence") or {}).get("observed", {}).get("directory_count"),
        "payload_bytes": payload_bytes,
        "depth_max": 1,
        "engine_temporary_storage_bytes": 0,
        "invocations_of_ai": 0,
        "runs": executions,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=3, choices=(1, 2, 3))
    parser.add_argument("--worker", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker is not None:
        return _worker(args.worker)

    reports: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="cw-content-inventory-bench-") as temp:
        fixture_parent = Path(temp)
        for count in SCALES:
            allowed, reason = _capacity_check(fixture_parent, count)
            if not allowed:
                reports.append({"scenario": f"many-small-{count}", "status": "NOT_RUN", "reason": reason})
                continue
            root = fixture_parent / f"many-small-{count}"
            fixture_started = time.monotonic()
            payload_bytes = _create_small_fixture(root, count)
            fixture_duration = time.monotonic() - fixture_started
            report = _run_scenario(f"many-small-{count}", root, payload_bytes, args.runs)
            report["capacity_preflight"] = reason
            report["fixture_creation_seconds"] = fixture_duration
            reports.append(report)
        root = fixture_parent / "few-large-8x8MiB"
        fixture_started = time.monotonic()
        payload_bytes = _create_large_fixture(root)
        report = _run_scenario("few-large-8x8MiB", root, payload_bytes, args.runs)
        report["fixture_creation_seconds"] = time.monotonic() - fixture_started
        reports.append(report)
    print(
        json.dumps(
            {
                "schema": "cw.content-inventory.measurement.v1",
                "measurement_scope": "single inventory worker; parent fixture creation and PSS sampler reported separately",
                "parent_process_included_in_worker_memory": False,
                "descendants_expected": 0,
                "system_cache_flushed": False,
                "reports": reports,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0 if all(item.get("status", "MEASURED") == "MEASURED" for item in reports) else 2


if __name__ == "__main__":
    raise SystemExit(main())
