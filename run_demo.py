#!/usr/bin/env python3
"""One-command end-to-end showcase for Undo for Science.

Exercises:
1. cleanharness: ManifestCAS + ArtifactTape + kill-switch fast-rejection funnel
2. composable_sandbox: hardlink-CoW SandboxManager + WarmPool + Win32 Job Object / CPU-only exec cage
3. demo_undo_bridge: BloodPolicySidecar + HypothesisRunner rollback/commit cycle
4. kinetics_sim: 5 chemical ODE protocols (flawed -> rollback, fixed -> commit)
5. circuit_sim: 5 MNA analog circuit benchmarks (pass rate & target error)
6. gemini_agent: parallel branch rollback DAG + SQLite WAL SHA-256 ledger
"""
from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

from blood_sidecar import BloodPolicySidecar
import circuit_sim
from cleanharness import (
    ArtifactTape,
    GateVerdict,
    ManifestCAS,
    run_kill_switch_funnel,
)
from composable_sandbox import (
    IS_WINDOWS,
    ResourceBudget,
    SandboxManager,
    run_benchmark,
)
from demo_undo_bridge import VERIFIER as BRIDGE_VERIFIER, Hypothesis, HypothesisRunner
import gemini_agent
import kinetics_sim


def _stage_cleanharness(root: Path) -> dict[str, Any]:
    cas = ManifestCAS(root / "cas")
    tape = ArtifactTape(cas)
    payload = json.dumps(kinetics_sim.PROTOCOLS["exotherm_runaway"]["fixed"], sort_keys=True).encode("utf-8")
    t0 = time.perf_counter()
    entry = tape.record_bytes(payload, kind="protocol_manifest", git_sha="local", seed=42)
    link_dest = root / "linked" / "exotherm_fixed.json"
    cas.materialize_hardlink(entry.digest, link_dest)
    cas_ms = (time.perf_counter() - t0) * 1000.0
    assert cas.verify_blob(entry.digest)
    assert link_dest.read_bytes() == payload

    def s0_syntax(_path: str | Path) -> GateVerdict:
        return GateVerdict(True, "S0_schema", 0.1, {"bytes": len(payload)})

    def s1_safety(_path: str | Path) -> GateVerdict:
        return GateVerdict(False, "S1_thermal_bound", 1e6, {"reason": "exceeds_T_boil"})

    def s2_full_ode(_path: str | Path) -> GateVerdict:
        raise AssertionError("Stage 2 must not execute after Stage 1 rejection")

    verdict, history = run_kill_switch_funnel(link_dest, [("S0", s0_syntax), ("S1", s1_safety), ("S2", s2_full_ode)])
    return {
        "blob_sha256": entry.digest,
        "tape_entries": len(tape.load_entries()),
        "cas_roundtrip_ms": round(cas_ms, 3),
        "funnel_passed": verdict.passed,
        "funnel_stopped_at": verdict.stage,
        "stages_run": len(history),
    }


def _stage_sandbox_and_cage(root: Path) -> dict[str, Any]:
    bench = run_benchmark(root / "bench", file_count=20, file_bytes=2048, iterations=20, pool_size=4)
    mgr = SandboxManager(root / "cage", default_budget=ResourceBudget(max_memory_mb=256, max_timeout_s=5.0))
    try:
        sb = mgr.create_sandbox(files={"probe.txt": "clean"})
        rc = mgr.exec(
            sb.sandbox_id,
            [
                sys.executable,
                "-c",
                "import json, os; print(json.dumps({'cuda': os.environ.get('CUDA_VISIBLE_DEVICES'), 'ggml': os.environ.get('GGML_CUDA_DISABLE')}))",
            ],
            base_env={
                "PATH": os.environ.get("PATH", ""),
                "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                "OPENAI_API_KEY": "sk-" + "Z" * 24,
                "CUDA_VISIBLE_DEVICES": "0",
            },
        )
        assert rc.ok and rc.cpu_only and rc.vram_mb == 0.0 and not rc.docker_used
        probe = json.loads(rc.stdout)
        assert probe["cuda"] == "" and probe["ggml"] == "1"
        if IS_WINDOWS:
            assert rc.memory_enforced == "win32_job_object"
        cage_info = {
            "memory_enforced": rc.memory_enforced,
            "scrubbed_env_count": rc.scrubbed_env_count,
            "cpu_only": rc.cpu_only,
            "vram_mb": rc.vram_mb,
            "docker_used": rc.docker_used,
            "exec_ms": round(rc.duration_ms, 3),
        }
        mgr.destroy(sb.sandbox_id)
    finally:
        mgr.purge_all_for_teardown()
    return {
        "hardlink_inode_shared": bench["hardlink_inode_shared"],
        "clone_cold_ms": bench["clone_cold_ms"],
        "warm_acquire_ms": bench["warm_acquire_ms"],
        "snapshot_ms": bench["snapshot_ms"],
        "rollback_ms": bench["rollback_ms"],
        "fork_ms": bench["fork_ms"],
        "sub_60ms_warm_p95": bench["sub_60ms_warm_p95"],
        "sub_60ms_clone_p95": bench["sub_60ms_clone_p95"],
        "process_cage": cage_info,
    }


def _stage_undo_bridge(root: Path) -> dict[str, Any]:
    mgr = SandboxManager(root / "bridge")
    try:
        source = mgr.create_sandbox(files={"verify.py": BRIDGE_VERIFIER, "data.txt": "1"})
        runner = HypothesisRunner(mgr, BloodPolicySidecar())
        report = json.loads(
            runner.run(
                source.sandbox_id,
                [
                    Hypothesis("escape", "3", "../data.txt"),
                    Hypothesis("flat", "0"),
                    Hypothesis("inverse", "-1"),
                    Hypothesis("linear", "3"),
                ],
            )
        )
        statuses = {r["name"]: r["status"] for r in report["results"]}
        assert statuses["escape"] == "denied"
        assert statuses["flat"] == "rolled_back"
        assert statuses["inverse"] == "rolled_back"
        assert statuses["linear"] == "committed"
        rollback_times = [round(r["rollback_ms"], 3) for r in report["results"] if "rollback_ms" in r]
        return {
            "baseline_score": report["baseline"]["score"],
            "winner": report["winner"],
            "winner_score": report["baseline"]["score"] + report["gain"],
            "gain": report["gain"],
            "statuses": statuses,
            "rollback_ms": rollback_times,
        }
    finally:
        mgr.purge_all_for_teardown()


def _stage_kinetics(root: Path) -> dict[str, Any]:
    mgr = SandboxManager(root / "kinetics")
    try:
        rows: list[dict[str, Any]] = []
        flawed_yields: list[float] = []
        fixed_yields: list[float] = []
        for name, pair in kinetics_sim.PROTOCOLS.items():
            seed = mgr.create_sandbox(files={"protocol.json": json.dumps(pair["flawed"], sort_keys=True)})
            base_snap = mgr.snapshot(seed.sandbox_id, label=f"{name}_base")

            child_a, _ = mgr.fork(seed.sandbox_id, label=f"{name}_flawed")
            flawed = kinetics_sim.evaluate_protocol(pair["flawed"])
            tr0 = time.perf_counter()
            if not flawed["passed"]:
                mgr.rollback(child_a.sandbox_id, base_snap.snapshot_id)
            rb_ms = (time.perf_counter() - tr0) * 1000.0
            mgr.destroy(child_a.sandbox_id)

            child_b, _ = mgr.fork(seed.sandbox_id, label=f"{name}_fixed")
            mgr.write_file(child_b.sandbox_id, "protocol.json", json.dumps(pair["fixed"], sort_keys=True))
            fixed = kinetics_sim.evaluate_protocol(pair["fixed"])
            assert not flawed["passed"] and fixed["passed"]
            mgr.write_file(seed.sandbox_id, "protocol.json", json.dumps(pair["fixed"], sort_keys=True))
            mgr.snapshot(seed.sandbox_id, parent_snapshot_id=base_snap.snapshot_id)
            mgr.destroy(child_b.sandbox_id)
            mgr.destroy(seed.sandbox_id)

            flawed_yields.append(flawed["yield_pct"])
            fixed_yields.append(fixed["yield_pct"])
            rows.append(
                {
                    "protocol": name,
                    "flawed_yield_pct": flawed["yield_pct"],
                    "fixed_yield_pct": fixed["yield_pct"],
                    "flawed_tmax_k": flawed["t_max_k"],
                    "fixed_tmax_k": fixed["t_max_k"],
                    "rollback_ms": round(rb_ms, 3),
                    "violations_caught": flawed["invariant_violations"],
                }
            )
        mean_flawed = round(sum(flawed_yields) / len(flawed_yields), 2)
        mean_fixed = round(sum(fixed_yields) / len(fixed_yields), 2)
        return {
            "pass_rate_before": "0/5 (0%)",
            "pass_rate_after": "5/5 (100%)",
            "mean_flawed_yield_pct": mean_flawed,
            "mean_fixed_yield_pct": mean_fixed,
            "mean_yield_gain_pct": round(mean_fixed - mean_flawed, 2),
            "protocols": rows,
        }
    finally:
        mgr.purge_all_for_teardown()


def _stage_circuits() -> dict[str, Any]:
    benches = circuit_sim.build_benchmarks()
    base_pass = 0
    fix_pass = 0
    base_errs: list[float] = []
    fix_errs: list[float] = []
    rows: list[dict[str, Any]] = []
    for name, flawed, fixed, spec in benches:
        ok0, m0, f0 = circuit_sim.verify(flawed, spec)
        ok1, m1, f1 = circuit_sim.verify(fixed, spec)
        assert not ok0 and ok1, f"Circuit benchmark {name} unexpected result: {f0} / {f1}"
        base_pass += int(ok0)
        fix_pass += int(ok1)
        base_errs.append(m0["rel_err"] * 100.0)
        fix_errs.append(m1["rel_err"] * 100.0)
        rows.append(
            {
                "benchmark": name,
                "err_before_pct": round(m0["rel_err"] * 100.0, 2),
                "err_after_pct": round(m1["rel_err"] * 100.0, 2),
                "violations_caught": f0,
            }
        )
    n = len(benches)
    return {
        "pass_rate_before": f"{base_pass}/{n} ({100 * base_pass / n:.0f}%)",
        "pass_rate_after": f"{fix_pass}/{n} ({100 * fix_pass / n:.0f}%)",
        "mean_error_before_pct": round(sum(base_errs) / n, 2),
        "mean_error_after_pct": round(sum(fix_errs) / n, 2),
        "benchmarks": rows,
    }


def _stage_agent(root: Path, *, live_gemini: bool = False) -> dict[str, Any]:
    workspace: dict[str, Any] = {"temp_c": 45.0, "ph": 5.2, "catalyst_mg": 5.0, "yield_pct": 42.0}
    initial_yield = workspace["yield_pct"]
    use_live = live_gemini and bool(os.environ.get("GEMINI_API_KEY", "").strip())
    propose_fn = (
        gemini_agent.gemini_or_replay_proposer
        if use_live
        else (lambda _ws, n: gemini_agent._offline_replay_hypotheses(n))
    )
    ledger = gemini_agent.WALAuditLedger(str(root / "agent_audit.sqlite3"))
    try:
        agent = gemini_agent.SelfVerifyingScienceAgent(
            snapshot_fn=copy.deepcopy,
            restore_fn=lambda dst, src: (dst.clear(), dst.update(copy.deepcopy(src))) and None,
            policy_fn=gemini_agent.default_policy,
            execute_fn=gemini_agent.default_execute,
            propose_fn=propose_fn,
            ledger=ledger,
        )
        summary = agent.run_cycle(workspace, n_candidates=4)
        rows = ledger.fetch_all()
    finally:
        ledger.close()

    rolled_back = [r for r in rows if r["status"].startswith("ROLLED_BACK")]
    committed = [r for r in rows if r["status"] == "COMMITTED"]
    if not use_live:
        assert len(rolled_back) == 3 and len(committed) == 1
    else:
        assert len(rolled_back) + len(committed) == len(rows) and len(rows) >= 1
    assert all(len(r["audit_sha256"]) == 64 for r in rows)
    mode = "live_gemini" if use_live else "offline_replay"
    return {
        "proposer_mode": mode,
        "winner": summary["winner"],
        "initial_yield_pct": initial_yield,
        "final_yield_pct": workspace["yield_pct"],
        "yield_gain_pct": round(workspace["yield_pct"] - initial_yield, 2),
        "rolled_back": len(rolled_back),
        "committed": len(committed),
        "outcomes": [
            {
                "id": r["hypothesis_id"],
                "status": r["status"],
                "latency_ms": round(r["latency_ms"], 3),
                "audit_sha256_prefix": r["audit_sha256"][:12],
            }
            for r in rows
        ],
    }


def _print_report(report: dict[str, Any]) -> None:
    print("=== Undo for Science :: End-to-End Verification Showcase ===")
    ch = report["cleanharness"]
    print(
        f"[1] ManifestCAS + Funnel : blob={ch['blob_sha256'][:12]}... "
        f"({ch['cas_roundtrip_ms']:.3f} ms) | funnel stopped at {ch['funnel_stopped_at']} "
        f"after {ch['stages_run']}/3 stages"
    )
    sb = report["sandbox"]
    cage = sb["process_cage"]
    print(
        f"[2] Composable Sandbox   : hardlink_shared={sb['hardlink_inode_shared']} | "
        f"warm_acquire p50={sb['warm_acquire_ms']['p50']:.3f} ms p95={sb['warm_acquire_ms']['p95']:.3f} ms | "
        f"clone p50={sb['clone_cold_ms']['p50']:.3f} ms p95={sb['clone_cold_ms']['p95']:.3f} ms"
    )
    print(
        f"                           snapshot p50={sb['snapshot_ms']['p50']:.3f} ms p95={sb['snapshot_ms']['p95']:.3f} ms | "
        f"rollback p50={sb['rollback_ms']['p50']:.3f} ms p95={sb['rollback_ms']['p95']:.3f} ms | "
        f"fork p50={sb['fork_ms']['p50']:.3f} ms"
    )
    print(
        f"                           cage={cage['memory_enforced']} cpu_only={cage['cpu_only']} "
        f"scrubbed={cage['scrubbed_env_count']} vram_mb={cage['vram_mb']} docker={cage['docker_used']}"
    )
    br = report["undo_bridge"]
    print(
        f"[3] Undo Bridge + Policy : baseline={br['baseline_score']} -> winner={br['winner']} "
        f"score={br['winner_score']} (+{br['gain']}) | rollback_ms={br['rollback_ms']}"
    )
    kin = report["kinetics_sim"]
    print(
        f"[4] Chemical Kinetics    : pass {kin['pass_rate_before']} -> {kin['pass_rate_after']} | "
        f"mean yield {kin['mean_flawed_yield_pct']:.2f}% -> {kin['mean_fixed_yield_pct']:.2f}% "
        f"(+{kin['mean_yield_gain_pct']:.2f}%)"
    )
    for row in kin["protocols"]:
        print(
            f"    - {row['protocol']:<20} {row['flawed_yield_pct']:5.2f}% -> {row['fixed_yield_pct']:5.2f}% | "
            f"Tmax {row['flawed_tmax_k']:5.1f}K -> {row['fixed_tmax_k']:5.1f}K | "
            f"rollback={row['rollback_ms']:.3f} ms"
        )
    ckt = report["circuit_sim"]
    print(
        f"[5] Circuit MNA Sim      : pass {ckt['pass_rate_before']} -> {ckt['pass_rate_after']} | "
        f"mean err {ckt['mean_error_before_pct']:.2f}% -> {ckt['mean_error_after_pct']:.2f}%"
    )
    ag = report["agent_dag"]
    print(
        f"[6] Science Agent DAG    : mode={ag['proposer_mode']} winner={ag['winner']} | "
        f"yield {ag['initial_yield_pct']:.1f}% -> {ag['final_yield_pct']:.2f}% (+{ag['yield_gain_pct']:.2f}%) | "
        f"rolled_back={ag['rolled_back']} committed={ag['committed']}"
    )
    print(f"Total elapsed: {report['total_elapsed_ms']:.1f} ms")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Undo for Science end-to-end showcase")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON report")
    parser.add_argument("--live-gemini", action="store_true", help="Call live Gemini API when GEMINI_API_KEY is set")
    args = parser.parse_args(argv)

    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="undo_for_science_demo_") as td:
        root = Path(td)
        report: dict[str, Any] = {
            "cleanharness": _stage_cleanharness(root),
            "sandbox": _stage_sandbox_and_cage(root),
            "undo_bridge": _stage_undo_bridge(root),
            "kinetics_sim": _stage_kinetics(root),
            "circuit_sim": _stage_circuits(),
            "agent_dag": _stage_agent(root, live_gemini=args.live_gemini),
        }
    report["total_elapsed_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
