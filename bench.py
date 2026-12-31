#!/usr/bin/env python3
"""Reproducible latency benchmark for Undo for Science sandbox primitives.

Measures live p50, p95, p99, min, and max latencies for:
- warm_acquire: promoting a pre-warmed hardlink-CoW sandbox slot
- cold_clone: materializing a new sandbox from an immutable CAS snapshot
- snapshot: sealing workspace state into SHA-256 content-addressed storage
- rollback: atomic staging-directory rename swap back to a base snapshot

Usage:
    python bench.py --iterations 50
    python bench.py --iterations 1000 --files 25 --file-bytes 4096 --json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import stat
import sys
import tempfile
import time
from typing import Any

from composable_sandbox import (
    IS_WINDOWS,
    ResourceBudget,
    SandboxManager,
    WarmPool,
    _percentiles,
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run_bench(
    *,
    iterations: int = 50,
    file_count: int = 25,
    file_bytes: int = 4096,
    pool_size: int = 8,
) -> dict[str, Any]:
    if iterations < 1:
        raise ValueError("iterations must be >= 1")
    if file_count < 1:
        raise ValueError("file_count must be >= 1")
    if file_bytes < 1:
        raise ValueError("file_bytes must be >= 1")
    if pool_size < 1:
        raise ValueError("pool_size must be >= 1")

    with tempfile.TemporaryDirectory(prefix="undo_bench_") as td:
        root = Path(td) / "lab"
        budget = ResourceBudget(
            max_concurrent_sandboxes=max(64, pool_size + 16),
            max_snapshots=max(256, iterations + 32),
        )
        mgr = SandboxManager(root, default_budget=budget)
        try:
            files = {
                f"src/mod_{i:02d}.py": (f"# module {i}\nVALUE = {i}\n" + ("x" * file_bytes))[:file_bytes]
                for i in range(file_count)
            }
            seed = mgr.create_sandbox(files=files, label="bench_seed")
            base_snap = mgr.snapshot(seed.sandbox_id, label="bench_base")

            # Verify hardlink inode sharing and read-only seal on the CAS blob.
            probe = mgr.clone(base_snap.snapshot_id, label="inode_probe")
            sample_rel = "src/mod_00.py"
            sample_file = probe.workspace_path / sample_rel
            ref_sha = mgr._conn.execute(
                "SELECT sha256 FROM blob_refs WHERE sandbox_id = ? AND rel_path = ?",
                (probe.sandbox_id, sample_rel),
            ).fetchone()["sha256"]
            blob_path = mgr._blob_path(str(ref_sha))
            hardlink_shared = os.lstat(sample_file).st_ino == os.lstat(blob_path).st_ino
            blob_readonly = not (os.lstat(blob_path).st_mode & stat.S_IWRITE)
            mgr.destroy(probe.sandbox_id)

            cold_clone_ms: list[float] = []
            snapshot_ms: list[float] = []
            rollback_ms: list[float] = []
            warm_acquire_ms: list[float] = []

            for i in range(iterations):
                t0 = time.perf_counter()
                h = mgr.clone(base_snap.snapshot_id, label=f"cold_{i}")
                cold_clone_ms.append((time.perf_counter() - t0) * 1000.0)

                mgr.write_file(h.sandbox_id, "src/delta.txt", f"delta-{i}")

                ts0 = time.perf_counter()
                mgr.snapshot(h.sandbox_id, label=f"snap_{i}")
                snapshot_ms.append((time.perf_counter() - ts0) * 1000.0)

                tr0 = time.perf_counter()
                mgr.rollback(h.sandbox_id, base_snap.snapshot_id)
                rollback_ms.append((time.perf_counter() - tr0) * 1000.0)

                mgr.destroy(h.sandbox_id)

            pool = WarmPool(mgr, base_snap.snapshot_id, capacity=pool_size, auto_refill=False)
            try:
                remaining = iterations
                while remaining > 0:
                    pool.prewarm()
                    batch = min(pool_size, remaining)
                    acquired = []
                    for i in range(batch):
                        tw0 = time.perf_counter()
                        wh = pool.acquire(label=f"warm_{i}")
                        warm_acquire_ms.append((time.perf_counter() - tw0) * 1000.0)
                        acquired.append(wh.sandbox_id)
                    for sid in acquired:
                        mgr.destroy(sid)
                    remaining -= batch
            finally:
                pool.close()

            mgr.destroy(seed.sandbox_id)
            integrity_ok = bool(mgr.verify_snapshot_integrity(base_snap.snapshot_id)["ok"])
        finally:
            mgr.purge_all_for_teardown()

    report: dict[str, Any] = {
        "hardware": {
            "os": platform.platform(),
            "machine": platform.machine(),
            "processor": platform.processor() or "unknown",
            "cpu_count": os.cpu_count(),
            "python": sys.version.split()[0],
        },
        "workload": {
            "iterations": iterations,
            "file_count": file_count,
            "file_bytes": file_bytes,
            "total_workspace_bytes": file_count * file_bytes,
            "pool_size": pool_size,
        },
        "cas": {
            "hardlink_inode_shared": hardlink_shared,
            "blob_readonly_sealed": blob_readonly,
            "integrity_verified": integrity_ok,
            "digest_algorithm": "sha256",
            "rollback_mechanism": (
                "staging-directory os.rename swap with SQLite WAL ledger commit "
                "(no per-file directory fsync on Windows NTFS)"
                if IS_WINDOWS
                else "staging-directory os.rename swap with SQLite WAL ledger commit"
            ),
            "write_isolation": (
                "write_file detaches hardlinks atomically; exec detaches all tracked "
                "hardlinks into private read-only copies when isolate_hardlinks=True"
            ),
        },
        "latencies_ms": {
            "warm_acquire": _percentiles(sorted(warm_acquire_ms)),
            "cold_clone": _percentiles(sorted(cold_clone_ms)),
            "snapshot": _percentiles(sorted(snapshot_ms)),
            "rollback": _percentiles(sorted(rollback_ms)),
        },
        "vram_mb": 0.0,
        "docker_used": False,
    }
    canonical = json.dumps(report, sort_keys=True, separators=(",", ":")).encode("utf-8")
    report["report_sha256"] = _sha256_bytes(canonical)
    return report


def _print_human(report: dict[str, Any]) -> None:
    hw = report["hardware"]
    wl = report["workload"]
    cas = report["cas"]
    lat = report["latencies_ms"]
    print("=== Undo for Science :: Live Latency Benchmark ===")
    print(
        f"Hardware : {hw['os']} | {hw['machine']} | CPUs={hw['cpu_count']} | "
        f"Python {hw['python']}"
    )
    print(f"CPU      : {hw['processor']}")
    print(
        f"Workload : {wl['iterations']} iterations | {wl['file_count']} files x "
        f"{wl['file_bytes']} B ({wl['total_workspace_bytes']} B) | pool={wl['pool_size']}"
    )
    print("-" * 70)
    print(f"{'Operation':<16} {'n':>6} {'min ms':>10} {'p50 ms':>10} {'p95 ms':>10} {'p99 ms':>10}")
    print("-" * 70)
    for key in ("warm_acquire", "cold_clone", "snapshot", "rollback"):
        row = lat[key]
        print(
            f"{key:<16} {int(row['count']):>6} {row['min']:>10.3f} "
            f"{row['p50']:>10.3f} {row['p95']:>10.3f} {row['p99']:>10.3f}"
        )
    print("-" * 70)
    print(
        f"CAS      : sha256 | hardlink_shared={cas['hardlink_inode_shared']} | "
        f"blob_readonly={cas['blob_readonly_sealed']} | integrity_ok={cas['integrity_verified']}"
    )
    print(f"Rollback : {cas['rollback_mechanism']}")
    print(f"CoW Note : {cas['write_isolation']}")
    print(f"Overhead : vram_mb={report['vram_mb']} | docker_used={report['docker_used']}")
    print(f"Report   : sha256={report['report_sha256']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Benchmark Undo for Science CoW sandbox latencies")
    parser.add_argument("--iterations", type=int, default=50, help="Measured samples per operation")
    parser.add_argument("--files", type=int, default=25, help="Files per workspace")
    parser.add_argument("--file-bytes", type=int, default=4096, help="Bytes per file")
    parser.add_argument("--pool-size", type=int, default=8, help="WarmPool capacity")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)

    report = run_bench(
        iterations=args.iterations,
        file_count=args.files,
        file_bytes=args.file_bytes,
        pool_size=args.pool_size,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_human(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
