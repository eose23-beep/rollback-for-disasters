#!/usr/bin/env python3
"""Clean-room self-verifying science agent with parallel branch rollback and SQLite WAL ledger."""

from __future__ import annotations

import concurrent.futures
import copy
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List

SnapshotFn = Callable[[Dict[str, Any]], Dict[str, Any]]
RestoreFn = Callable[[Dict[str, Any], Dict[str, Any]], None]
PolicyFn = Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]
ExecuteFn = Callable[[Dict[str, Any], Dict[str, Any]], Dict[str, Any]]
ProposeFn = Callable[[Dict[str, Any], int], List[Dict[str, Any]]]


class WALAuditLedger:
    """SQLite WAL ledger recording millisecond latency and SHA-256 audit hashes."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_ms INTEGER NOT NULL,
                hypothesis_id TEXT NOT NULL,
                status TEXT NOT NULL,
                score REAL NOT NULL,
                yield_pct REAL NOT NULL,
                latency_ms REAL NOT NULL,
                violations TEXT NOT NULL,
                audit_sha256 TEXT NOT NULL
            )
            """
        )
        self.conn.commit()

    def record(
        self,
        hypothesis_id: str,
        status: str,
        score: float,
        yield_pct: float,
        latency_ms: float,
        violations: List[str],
    ) -> str:
        ts_ms = int(time.time() * 1000)
        payload = {
            "ts_ms": ts_ms,
            "hypothesis_id": hypothesis_id,
            "status": status,
            "score": round(score, 6),
            "yield_pct": round(yield_pct, 6),
            "latency_ms": round(latency_ms, 3),
            "violations": violations,
        }
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        self.conn.execute(
            """
            INSERT INTO audit_log
                (ts_ms, hypothesis_id, status, score, yield_pct, latency_ms, violations, audit_sha256)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ts_ms, hypothesis_id, status, score, yield_pct, latency_ms, json.dumps(violations), digest),
        )
        self.conn.commit()
        return digest

    def fetch_all(self) -> List[Dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT hypothesis_id, status, score, yield_pct, latency_ms, violations, audit_sha256 "
            "FROM audit_log ORDER BY id ASC"
        )
        keys = ["hypothesis_id", "status", "score", "yield_pct", "latency_ms", "violations", "audit_sha256"]
        return [dict(zip(keys, row)) for row in cur.fetchall()]

    def close(self) -> None:
        self.conn.close()


def _offline_replay_hypotheses(n: int) -> List[Dict[str, Any]]:
    return [
        {"id": "hyp_1_overtemp", "temp_c": 165.0, "ph": 7.0, "catalyst_mg": 12.0},
        {"id": "hyp_2_bad_ph", "temp_c": 68.0, "ph": 15.2, "catalyst_mg": 12.0},
        {"id": "hyp_3_low_cat", "temp_c": 50.0, "ph": 6.8, "catalyst_mg": 0.5},
        {"id": "hyp_4_optimal", "temp_c": 72.0, "ph": 7.1, "catalyst_mg": 15.0},
    ][:n]


def gemini_or_replay_proposer(workspace: Dict[str, Any], n: int) -> List[Dict[str, Any]]:
    """Use google-genai when GEMINI_API_KEY is set; otherwise return deterministic offline replay."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if api_key:
        from google import genai  # type: ignore

        model = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
        client = genai.Client(api_key=api_key)
        prompt = (
            f"Given reaction workspace JSON {json.dumps(workspace)}, propose {n} candidate protocol "
            "fixes as a JSON array of objects with keys: id, temp_c, ph, catalyst_mg."
        )
        resp = client.models.generate_content(
            model=model,
            contents=prompt,
            config={"response_mime_type": "application/json"},
        )
        text = (resp.text or "").strip()
        if text.startswith("```"):
            lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```")]
            text = "\n".join(lines).strip()
        return json.loads(text)[:n]
    return _offline_replay_hypotheses(n)


class SelfVerifyingScienceAgent:
    """Executes candidate protocol fixes in parallel branches with rollback and WAL auditing."""

    def __init__(
        self,
        snapshot_fn: SnapshotFn,
        restore_fn: RestoreFn,
        policy_fn: PolicyFn,
        execute_fn: ExecuteFn,
        propose_fn: ProposeFn,
        ledger: WALAuditLedger,
    ) -> None:
        self.snapshot_fn = snapshot_fn
        self.restore_fn = restore_fn
        self.policy_fn = policy_fn
        self.execute_fn = execute_fn
        self.propose_fn = propose_fn
        self.ledger = ledger

    def _eval_branch(self, base_snap: Dict[str, Any], hyp: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.perf_counter()
        branch_state = self.snapshot_fn(base_snap)
        verdict = self.policy_fn(branch_state, hyp)
        if not verdict.get("allowed", False):
            return {
                "hypothesis_id": hyp["id"],
                "status": "ROLLED_BACK_POLICY",
                "score": 0.0,
                "yield_pct": float(base_snap.get("yield_pct", 0.0)),
                "latency_ms": (time.perf_counter() - t0) * 1000.0,
                "violations": list(verdict.get("violations", ["policy_denied"])),
                "state": base_snap,
            }
        result = self.execute_fn(branch_state, hyp)
        latency_ms = (time.perf_counter() - t0) * 1000.0
        base_yield = float(base_snap.get("yield_pct", 0.0))
        if not result.get("invariants_ok", False) or float(result.get("yield_pct", 0.0)) <= base_yield:
            return {
                "hypothesis_id": hyp["id"],
                "status": "ROLLED_BACK_INVARIANT",
                "score": float(result.get("score", 0.0)),
                "yield_pct": base_yield,
                "latency_ms": latency_ms,
                "violations": list(result.get("violations", ["invariant_or_yield_failed"])),
                "state": base_snap,
            }
        return {
            "hypothesis_id": hyp["id"],
            "status": "CANDIDATE_VALID",
            "score": float(result["score"]),
            "yield_pct": float(result["yield_pct"]),
            "latency_ms": latency_ms,
            "violations": [],
            "state": result["state"],
        }

    def run_cycle(self, workspace: Dict[str, Any], n_candidates: int = 4) -> Dict[str, Any]:
        base_snap = self.snapshot_fn(workspace)
        hypotheses = self.propose_fn(base_snap, n_candidates)
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(hypotheses))) as pool:
            outcomes = list(pool.map(lambda h: self._eval_branch(base_snap, h), hypotheses))

        valid = [o for o in outcomes if o["status"] == "CANDIDATE_VALID"]
        winner = max(valid, key=lambda o: o["score"]) if valid else None

        for o in outcomes:
            if winner is not None and o["hypothesis_id"] == winner["hypothesis_id"]:
                self.restore_fn(workspace, winner["state"])
                o["status"] = "COMMITTED"
            else:
                if o["status"] == "CANDIDATE_VALID":
                    o["status"] = "ROLLED_BACK_SUBOPTIMAL"
            o["audit_sha256"] = self.ledger.record(
                o["hypothesis_id"], o["status"], o["score"], o["yield_pct"], o["latency_ms"], o["violations"]
            )

        if winner is None:
            self.restore_fn(workspace, base_snap)
        return {"winner": winner["hypothesis_id"] if winner else None, "outcomes": outcomes}


def default_policy(state: Dict[str, Any], hyp: Dict[str, Any]) -> Dict[str, Any]:
    violations: List[str] = []
    if hyp["temp_c"] > 120.0:
        violations.append("temp_exceeds_safety_limit_120C")
    if hyp["catalyst_mg"] < 0.0:
        violations.append("negative_catalyst_mass")
    return {"allowed": len(violations) == 0, "violations": violations}


def default_execute(state: Dict[str, Any], hyp: Dict[str, Any]) -> Dict[str, Any]:
    new_state = copy.deepcopy(state)
    new_state.update({"temp_c": hyp["temp_c"], "ph": hyp["ph"], "catalyst_mg": hyp["catalyst_mg"]})
    if not (0.0 <= hyp["ph"] <= 14.0):
        return {"state": new_state, "invariants_ok": False, "score": 0.0, "yield_pct": 0.0, "violations": ["ph_out_of_physical_bounds"]}
    temp_eff = max(0.0, 1.0 - abs(hyp["temp_c"] - 72.0) / 50.0)
    ph_eff = max(0.0, 1.0 - abs(hyp["ph"] - 7.0) / 5.0)
    cat_eff = min(1.0, hyp["catalyst_mg"] / 15.0)
    yield_pct = round(92.0 * temp_eff * ph_eff * cat_eff, 2)
    new_state["yield_pct"] = yield_pct
    return {"state": new_state, "invariants_ok": True, "score": yield_pct / 100.0, "yield_pct": yield_pct, "violations": []}


def run_self_test() -> int:
    os.environ.pop("GEMINI_API_KEY", None)
    workspace: Dict[str, Any] = {"temp_c": 45.0, "ph": 5.2, "catalyst_mg": 5.0, "yield_pct": 42.0}
    initial_yield = workspace["yield_pct"]

    with tempfile.TemporaryDirectory() as tmpdir:
        ledger = WALAuditLedger(os.path.join(tmpdir, "audit.sqlite3"))
        try:
            agent = SelfVerifyingScienceAgent(
                snapshot_fn=copy.deepcopy,
                restore_fn=lambda dst, src: (dst.clear(), dst.update(copy.deepcopy(src))) and None,
                policy_fn=default_policy,
                execute_fn=default_execute,
                propose_fn=gemini_or_replay_proposer,
                ledger=ledger,
            )
            summary = agent.run_cycle(workspace, n_candidates=4)
            rows = ledger.fetch_all()
        finally:
            ledger.close()

    rolled_back = [r for r in rows if r["status"].startswith("ROLLED_BACK")]
    committed = [r for r in rows if r["status"] == "COMMITTED"]
    assert len(rolled_back) == 3, f"Expected 3 rollbacks, got {len(rolled_back)}"
    assert len(committed) == 1, f"Expected 1 commit, got {len(committed)}"
    assert workspace["yield_pct"] > initial_yield, "Expected positive yield jump"
    assert all(len(r["audit_sha256"]) == 64 and r["latency_ms"] >= 0.0 for r in rows)

    print(
        json.dumps(
            {
                "winner": summary["winner"],
                "initial_yield_pct": initial_yield,
                "final_yield_pct": workspace["yield_pct"],
                "yield_jump_pct": round(workspace["yield_pct"] - initial_yield, 2),
                "rolled_back_count": len(rolled_back),
                "committed_count": len(committed),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(run_self_test())
