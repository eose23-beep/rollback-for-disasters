"""Clean-room pytest suite for cleanharness (Tracks 1-3 shared core)."""
from __future__ import annotations

import codecs
import json
import os
from pathlib import Path
import sys
import time

import pytest

from cleanharness import (
    ArtifactTape,
    GateVerdict,
    ManifestCAS,
    NDJSONSidecar,
    run_kill_switch_funnel,
    sha256_bytes,
)


def test_manifest_cas_dedup_verify_and_shard(tmp_path: Path) -> None:
    cas = ManifestCAS(tmp_path / "cas", max_links=3)
    payload = b"quantum-tape-bytes-v1"
    d1, p1 = cas.put_bytes(payload)
    d2, p2 = cas.put_bytes(payload)
    assert d1 == d2 == sha256_bytes(payload)
    assert p1 == p2
    assert cas.verify_blob(d1)

    # Create 4 hardlinks to trigger shard rollover before max_links=3
    links = [cas.materialize_hardlink(d1, tmp_path / "work" / f"f{i}.bin") for i in range(4)]
    assert all(p.read_bytes() == payload for p in links)
    shard_blobs = list((tmp_path / "cas" / "blobs" / d1[:2]).glob(f"{d1}*.blob"))
    assert len(shard_blobs) >= 2
    assert all(b.stat().st_nlink <= 3 for b in shard_blobs)

    mdigest, _ = cas.put_manifest({"track": "vqcc", "q": 907, "ok": True})
    assert cas.get_manifest(mdigest) == {"ok": True, "q": 907, "track": "vqcc"}


def test_artifact_tape_roundtrip(tmp_path: Path) -> None:
    cas = ManifestCAS(tmp_path / "cas")
    tape = ArtifactTape(cas)
    e1 = tape.record_bytes(b"branch-a", kind="sandbox_snap", git_sha="6f8d049", seed=42, latency_ms=1.25)
    e2 = tape.record_bytes(b"circuit-b", kind="kmb_bundle", git_sha="6f8d049", seed=7, latency_ms=3.5)
    assert len(tape.load_entries()) == 2
    assert [e.digest for e in tape.load_entries(kind="sandbox_snap")] == [e1.digest]
    assert [e.digest for e in tape.load_entries(kind="kmb_bundle")] == [e2.digest]


def test_kill_switch_funnel_fast_reject() -> None:
    calls: list[str] = []

    def s0(path: str | Path) -> GateVerdict:
        calls.append("s0")
        return GateVerdict(True, "S0_static", 1.0, {"q": 907})

    def s1(path: str | Path) -> GateVerdict:
        calls.append("s1")
        return GateVerdict(False, "S1_paired_rank", 1e12, {"reason": "salt_regression"})

    def s2(path: str | Path) -> GateVerdict:
        calls.append("s2")
        return GateVerdict(True, "S2_full_kickmix", 1.0, {})

    verdict, hist = run_kill_switch_funnel("cand.kmb", [("S0", s0), ("S1", s1), ("S2", s2)])
    assert not verdict.passed
    assert verdict.stage == "S1_paired_rank"
    assert calls == ["s0", "s1"]
    assert len(hist) == 2
    assert all("elapsed_ms" in h.diagnostics for h in hist)


def test_ndjson_sidecar_rpc_and_deadline(tmp_path: Path) -> None:
    worker = tmp_path / "echo_worker.py"
    worker.write_text(
        "import json, sys, time\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if req['method'] == 'echo':\n"
        "        out = {'id': req['id'], 'result': {'v': req['params']['v'] * 2}}\n"
        "    elif req['method'] == 'sleep':\n"
        "        time.sleep(req['params']['sec'])\n"
        "        out = {'id': req['id'], 'result': {'slept': True}}\n"
        "    else:\n"
        "        out = {'id': req['id'], 'error': 'unknown_method'}\n"
        "    sys.stdout.write(json.dumps(out) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    env = dict(os.environ, CUDA_VISIBLE_DEVICES="-1", PYTHONUTF8="1")
    with NDJSONSidecar([sys.executable, "-u", str(worker)], env=env, default_timeout_s=2.0) as sc:
        assert sc.call("echo", {"v": 21}) == {"v": 42}
        with pytest.raises(RuntimeError, match="unknown_method"):
            sc.call("nope", {})
        t0 = time.perf_counter()
        with pytest.raises(TimeoutError):
            sc.call("sleep", {"sec": 2.0}, timeout_s=0.15)
        assert (time.perf_counter() - t0) < 1.0


def test_cleanroom_hygiene() -> None:
    for path in (Path(__file__), Path(__file__).with_name("cleanharness.py")):
        raw = path.read_bytes()
        assert not raw.startswith(codecs.BOM_UTF8)
        text = raw.decode("utf-8")
        assert "\u2013" not in text and "\u2014" not in text
