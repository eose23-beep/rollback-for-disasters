"""Clean-room zero-dependency shared verification harness for Tracks 1-3.

Provides three composable primitives using Python 3.11 standard library only:
1. ManifestCAS & ArtifactTape: content-addressed SHA-256 storage with immutable
   provenance sidecars and NTFS-safe hardlink ceiling guards (st_nlink < 1000).
2. NDJSONSidecar: framed newline-delimited JSON subprocess RPC with monotonic
   request IDs, per-call deadlines, and out-of-band stderr capture.
3. KillSwitchPipeline: 3-stage fast-falsification funnel returning structured
   GateVerdict envelopes before expensive simulation or container builds.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

MAX_HARDLINK_COUNT = 1000


def canonical_json(obj: Any) -> str:
    """Serialize obj deterministically for content-addressing and audit hashes."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


@dataclass(frozen=True)
class GateVerdict:
    passed: bool
    stage: str
    cost_metric: float
    diagnostics: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def run_kill_switch_funnel(
    candidate_path: str | Path,
    stages: Sequence[Tuple[str, Callable[[str | Path], GateVerdict]]],
) -> Tuple[GateVerdict, List[GateVerdict]]:
    """Run Stage0 -> Stage1 -> Stage2 gates, fast-rejecting on first failure."""
    if not stages:
        raise ValueError("stages must contain at least one gate")
    history: List[GateVerdict] = []
    final: Optional[GateVerdict] = None
    for stage_name, check_fn in stages:
        t0 = time.perf_counter()
        verdict = check_fn(candidate_path)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        enriched = GateVerdict(
            passed=bool(verdict.passed),
            stage=verdict.stage or stage_name,
            cost_metric=float(verdict.cost_metric),
            diagnostics={**verdict.diagnostics, "elapsed_ms": elapsed_ms},
        )
        history.append(enriched)
        final = enriched
        if not enriched.passed:
            return enriched, history
    assert final is not None
    return final, history


@dataclass(frozen=True)
class TapeEntry:
    digest: str
    kind: str
    size_bytes: int
    git_sha: str
    seed: int
    latency_ms: float
    resources: Dict[str, Any]
    metadata: Dict[str, Any]
    timestamp_ns: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ManifestCAS:
    """Immutable content-addressed blob store with NTFS 1,000-link shard guard."""

    def __init__(self, root: Path, *, max_links: int = MAX_HARDLINK_COUNT) -> None:
        self.root = Path(root).resolve()
        self.blobs_dir = self.root / "blobs"
        self.manifests_dir = self.root / "manifests"
        self.max_links = int(max_links)
        if self.max_links < 2:
            raise ValueError("max_links must be >= 2")
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.manifests_dir.mkdir(parents=True, exist_ok=True)

    def _blob_path(self, digest: str, shard: int = 0) -> Path:
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise ValueError(f"Invalid SHA-256 digest: {digest!r}")
        suffix = "" if shard == 0 else f"_s{shard}"
        return self.blobs_dir / digest[:2] / f"{digest}{suffix}.blob"

    def _set_readonly(self, path: Path) -> None:
        try:
            os.chmod(path, 0o444)
        except OSError:
            pass

    def _write_blob_atomic(self, target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(f".tmp.{os.getpid()}.{time.time_ns()}")
        tmp.write_bytes(data)
        self._set_readonly(tmp)
        os.replace(tmp, target)

    def put_bytes(self, data: bytes) -> Tuple[str, Path]:
        digest = sha256_bytes(data)
        path = self._blob_path(digest, 0)
        if not path.exists():
            self._write_blob_atomic(path, data)
        return digest, path

    def put_file(self, src: Path) -> Tuple[str, Path]:
        src = Path(src)
        data = src.read_bytes()
        return self.put_bytes(data)

    def _select_linkable_blob(self, digest: str) -> Path:
        shard = 0
        base = self._blob_path(digest, 0)
        if not base.exists():
            raise FileNotFoundError(f"Blob missing from CAS: {digest}")
        while True:
            cand = self._blob_path(digest, shard)
            if not cand.exists():
                self._write_blob_atomic(cand, base.read_bytes())
                return cand
            st = cand.stat()
            if st.st_nlink < self.max_links:
                return cand
            shard += 1

    def materialize_hardlink(self, digest: str, dest: Path) -> Path:
        """Link immutable CAS blob into dest, sharding before NTFS 1,023 limit."""
        blob = self._select_linkable_blob(digest)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest.unlink()
        try:
            os.link(blob, dest)
        except OSError:
            shutil.copy2(blob, dest)
            self._set_readonly(dest)
        return dest

    def verify_blob(self, digest: str) -> bool:
        path = self._blob_path(digest, 0)
        if not path.exists():
            return False
        return sha256_file(path) == digest

    def put_manifest(self, manifest: Mapping[str, Any]) -> Tuple[str, Path]:
        payload = canonical_json(manifest).encode("utf-8")
        digest = sha256_bytes(payload)
        path = self.manifests_dir / f"{digest}.json"
        if not path.exists():
            tmp = path.with_suffix(f".tmp.{os.getpid()}.{time.time_ns()}")
            tmp.write_bytes(payload)
            self._set_readonly(tmp)
            os.replace(tmp, path)
        return digest, path

    def get_manifest(self, digest: str) -> Dict[str, Any]:
        path = self.manifests_dir / f"{digest}.json"
        data = path.read_bytes()
        if sha256_bytes(data) != digest:
            raise RuntimeError(f"Manifest integrity mismatch for {digest}")
        return json.loads(data.decode("utf-8"))


class ArtifactTape:
    """Append-only NDJSON provenance tape backed by ManifestCAS."""

    def __init__(self, cas: ManifestCAS, tape_path: Optional[Path] = None) -> None:
        self.cas = cas
        self.tape_path = Path(tape_path) if tape_path is not None else (cas.root / "artifact_tape.ndjson")
        self.tape_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def record_bytes(
        self,
        data: bytes,
        *,
        kind: str,
        git_sha: str = "unknown",
        seed: int = 0,
        latency_ms: float = 0.0,
        resources: Optional[Mapping[str, Any]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> TapeEntry:
        digest, _ = self.cas.put_bytes(data)
        entry = TapeEntry(
            digest=digest,
            kind=str(kind),
            size_bytes=len(data),
            git_sha=str(git_sha),
            seed=int(seed),
            latency_ms=round(float(latency_ms), 3),
            resources=dict(resources or {}),
            metadata=dict(metadata or {}),
            timestamp_ns=time.time_ns(),
        )
        sidecar = self.cas.manifests_dir / f"entry_{digest}.json"
        if not sidecar.exists():
            sidecar.write_text(canonical_json(entry.to_dict()), encoding="utf-8")
        line = canonical_json(entry.to_dict()) + "\n"
        with self._lock:
            with self.tape_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
                fh.flush()
        return entry

    def load_entries(self, *, kind: Optional[str] = None) -> List[TapeEntry]:
        if not self.tape_path.exists():
            return []
        out: List[TapeEntry] = []
        for raw in self.tape_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line:
                continue
            obj = json.loads(line)
            if kind is not None and obj.get("kind") != kind:
                continue
            out.append(TapeEntry(**obj))
        return out


class NDJSONSidecar:
    """Out-of-band newline-delimited JSON RPC worker with hard per-call deadlines."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: Optional[Path] = None,
        env: Optional[Mapping[str, str]] = None,
        default_timeout_s: float = 10.0,
    ) -> None:
        self.argv = list(argv)
        self.cwd = str(cwd) if cwd is not None else None
        self.env = dict(env) if env is not None else None
        self.default_timeout_s = float(default_timeout_s)
        self._proc: Optional[subprocess.Popen[str]] = None
        self._stdout_q: "queue.Queue[Optional[str]]" = queue.Queue()
        self._stderr_lines: List[str] = []
        self._next_id = 1
        self._lock = threading.Lock()
        self._reader_t: Optional[threading.Thread] = None
        self._stderr_t: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._proc is not None:
            return
        self._proc = subprocess.Popen(
            self.argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            cwd=self.cwd,
            env=self.env,
            close_fds=(os.name != "nt"),
        )
        self._reader_t = threading.Thread(target=self._pump_stdout, daemon=True)
        self._stderr_t = threading.Thread(target=self._pump_stderr, daemon=True)
        self._reader_t.start()
        self._stderr_t.start()

    def _pump_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for line in self._proc.stdout:
            self._stdout_q.put(line)
        self._stdout_q.put(None)

    def _pump_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        for line in self._proc.stderr:
            if len(self._stderr_lines) < 200:
                self._stderr_lines.append(line.rstrip("\n"))

    def call(self, method: str, params: Optional[Mapping[str, Any]] = None, *, timeout_s: Optional[float] = None) -> Dict[str, Any]:
        if self._proc is None:
            self.start()
        assert self._proc is not None and self._proc.stdin is not None
        deadline = float(timeout_s if timeout_s is not None else self.default_timeout_s)
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
            frame = canonical_json({"id": req_id, "method": method, "params": dict(params or {})}) + "\n"
            t0 = time.perf_counter()
            self._proc.stdin.write(frame)
            self._proc.stdin.flush()
            while True:
                remaining = deadline - (time.perf_counter() - t0)
                if remaining <= 0:
                    raise TimeoutError(f"NDJSONSidecar timeout after {deadline:.2f}s waiting for id={req_id}")
                try:
                    raw = self._stdout_q.get(timeout=remaining)
                except queue.Empty as exc:
                    raise TimeoutError(f"NDJSONSidecar timeout after {deadline:.2f}s waiting for id={req_id}") from exc
                if raw is None:
                    raise RuntimeError(f"NDJSONSidecar exited unexpectedly; stderr={self._stderr_lines[-5:]}")
                raw_s = raw.strip()
                if not raw_s:
                    continue
                resp = json.loads(raw_s)
                if resp.get("id") != req_id:
                    continue
                if "error" in resp and resp["error"] is not None:
                    raise RuntimeError(f"NDJSONSidecar RPC error: {resp['error']}")
                return dict(resp.get("result", {}))

    def stderr_tail(self, limit: int = 10) -> List[str]:
        return list(self._stderr_lines[-limit:])

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2.0)

    def __enter__(self) -> "NDJSONSidecar":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
