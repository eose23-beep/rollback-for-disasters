"""Undo for Science. A trusted verify.py reads data.txt and prints a JSON number."""

import hashlib
import json
import math
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from blood_sidecar import BloodPolicySidecar, SidecarRequest
from composable_sandbox import SandboxError, SandboxManager, WarmPool


@dataclass(frozen=True)
class Hypothesis:
    name: str
    content: str
    path: str = "data.txt"


def digest(data):
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


class HypothesisRunner:
    """Use an exclusively held sandbox and a fixed, read-only verifier contract."""

    def __init__(self, manager: SandboxManager, sidecar: BloodPolicySidecar):
        self.manager = manager
        self.sidecar = sidecar

    def _score(self, sid, record):
        result = self.manager.exec(
            sid, [sys.executable, "-I", "-B", "-S", "verify.py"],
            base_env={k: os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ},
        )
        record.update(exec_sha256=result.receipt_sha256, exit_code=result.exit_code,
                      limits=result.memory_enforced, cpu_only=result.cpu_only)
        if (not result.ok or result.output_truncated or not result.cpu_only
                or result.cuda_visible_devices or result.symlink_violation
                or not result.disk_budget_ok
                or (os.name == "nt" and result.memory_enforced != "win32_job_object")):
            raise ValueError("verification failed")
        value = json.loads(result.stdout)
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("invalid score")
        record["score"] = value
        return value

    def _trial(self, source, patch, record):
        manager = self.manager
        child, base = manager.fork(source)
        sid = child.sandbox_id
        record.update(branch=sid, base_sha256=base.manifest_sha256)
        try:
            try:
                manager.write_file(sid, patch.path, patch.content)
                score = self._score(sid, record)
                if manager.read_file(sid, patch.path) != patch.content.encode():
                    raise ValueError("input changed")
            except (SandboxError, OSError, ValueError, OverflowError, RecursionError) as exc:
                start = time.perf_counter_ns()
                manager.rollback(sid, base.snapshot_id)
                elapsed = (time.perf_counter_ns() - start) / 1e6
                record.update(status="rolled_back", rollback_ms=elapsed,
                              within_target=elapsed < 60, error=type(exc).__name__)
                return None
            record["status"] = "passed"
            return score
        finally:
            manager.destroy(sid)

    def run(self, source: str, hypotheses) -> str:
        records = []
        approved = []
        summary = dict(baseline={}, results=records, winner=None)
        for patch in hypotheses:
            verdict = self.sidecar.evaluate(SidecarRequest(
                action="exec", paths=(patch.path, "verify.py"),
                command="python -I -B -S verify.py\n" + patch.content,
                payload_preview=patch.content,
            ))
            record = dict(name=patch.name, path=patch.path, status="denied",
                          policy=verdict.to_dict(), patch_sha256=digest(patch.content))
            records.append(record)
            if verdict.allowed and patch.path == "data.txt":
                approved.append((patch, record))
            elif verdict.allowed:
                record["error"] = "unsupported_target"

        if approved:
            manager = self.manager
            base = manager.snapshot(source)
            with WarmPool(manager, base.snapshot_id, capacity=1, auto_refill=False) as pool:
                sid = pool.acquire().sandbox_id
                try:
                    baseline = self._score(sid, summary["baseline"])
                finally:
                    manager.destroy(sid)
            best = None
            for patch, record in approved:
                score = self._trial(source, patch, record)
                if score is not None and (best is None or score > best[1]["score"]):
                    best = patch, record
            if best:
                patch, record = best
                try:
                    manager.write_file(source, patch.path, patch.content)
                    if manager.read_file(source, patch.path) != patch.content.encode():
                        raise ValueError("commit mismatch")
                    committed = manager.snapshot(source, parent_snapshot_id=base.snapshot_id)
                except Exception:
                    manager.rollback(source, base.snapshot_id)
                    raise
                record.update(status="committed", manifest_sha256=committed.manifest_sha256)
                summary.update(winner=patch.name, gain=record["score"] - baseline)

        for record in records:
            record["receipt_sha256"] = digest(json.dumps(record, sort_keys=True))
        return json.dumps(summary, sort_keys=True, allow_nan=False)


VERIFIER = """import json
import os
from pathlib import Path

assert os.environ.get("CUDA_VISIBLE_DEVICES") == ""
assert "EXPERIMENT_TOKEN" not in os.environ
slope = float(Path("data.txt").read_text())
samples = [(1, 3), (2, 6), (3, 9)]
loss = sum((slope * x - y) ** 2 for x, y in samples)
print(json.dumps(100 - loss))
raise SystemExit(int(loss > 60))
"""


def main():
    with tempfile.TemporaryDirectory() as directory:
        manager = SandboxManager(Path(directory) / "lab")
        try:
            source = manager.create_sandbox(files={"verify.py": VERIFIER, "data.txt": "1"})
            runner = HypothesisRunner(manager, BloodPolicySidecar())
            print(runner.run(source.sandbox_id, [
                Hypothesis("flat", "0"), Hypothesis("inverse", "-1"),
                Hypothesis("linear", "3"),
            ]))
        finally:
            manager.purge_all_for_teardown()


if __name__ == "__main__":
    main()
