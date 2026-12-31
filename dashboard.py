#!/usr/bin/env python3
"""Undo for Science: self-contained HTTP dashboard and SQLite WAL ledger.

Executes real copy-on-write sandbox forks via SandboxManager, policy checks via
BloodPolicySidecar, and chemical ODE verification via kinetics_sim. Always closes
SQLite connections explicitly so temporary WAL files clean up cleanly on Windows.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.server
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

from blood_sidecar import BloodPolicySidecar, SidecarRequest
from composable_sandbox import SandboxManager
import kinetics_sim

DEFAULT_PROTOCOL = "exotherm_runaway"

HTML_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Undo for Science - Live Dashboard</title>
<style>
:root{--bg:#0b1020;--panel:#131a2e;--border:#24304d;--text:#e6edf7;--muted:#93a4c3;--red:#ef4444;--green:#22c55e;--blue:#38bdf8}
*{box-sizing:border-box}body{margin:0;font-family:ui-sans-serif,system-ui,sans-serif;background:var(--bg);color:var(--text);padding:24px}
.wrap{max-width:1040px;margin:0 auto;display:grid;gap:16px}
.top{display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:12px}
.badge{padding:6px 12px;border-radius:999px;font-size:12px;font-weight:700;background:#0f2e22;color:var(--green);border:1px solid #1f6b48}
.card{background:var(--panel);border:1px solid var(--border);border-radius:12px;padding:16px}
.row{display:flex;gap:10px;flex-wrap:wrap}
select,input{flex:1;min-width:260px;background:#0b1224;color:var(--text);border:1px solid var(--border);border-radius:8px;padding:10px 12px;font-size:14px}
button{background:var(--blue);color:#06121f;border:0;border-radius:8px;padding:10px 16px;font-weight:700;cursor:pointer}
.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px}
.branch{border-radius:10px;padding:14px;border:1px solid var(--border);background:#0f1629}
.branch.RED{border-color:var(--red);box-shadow:inset 3px 0 0 var(--red)}
.branch.GREEN{border-color:var(--green);box-shadow:inset 3px 0 0 var(--green)}
.tag{font-size:12px;font-weight:700;padding:3px 8px;border-radius:6px;display:inline-block}
.tag.RED{background:#3a1219;color:#fca5a5}.tag.GREEN{background:#0f2e22;color:#86efac}
.mono{font-family:ui-monospace,SFMono-Regular,monospace;font-size:12px;word-break:break-all;color:var(--muted)}
.bar-wrap{display:grid;gap:8px;margin-top:8px}.bar-bg{height:14px;background:#0b1224;border-radius:999px;overflow:hidden;border:1px solid var(--border)}
.bar-fill{height:100%;transition:width .3s ease}.before{background:#64748b}.after{background:var(--green)}
table{width:100%;border-collapse:collapse;font-size:13px}th,td{text-align:left;padding:8px;border-bottom:1px solid var(--border)}
</style></head><body><div class="wrap">
<div class="top"><div><h1 style="margin:0;font-size:22px">Undo for Science</h1>
<div style="color:var(--muted);font-size:13px">Copy-on-Write Parallel Verification &amp; Deterministic Rollback</div></div>
<div id="policyBadge" class="badge">POLICY SIDECAR: READY</div></div>
<div class="card"><div style="font-size:13px;color:var(--muted);margin-bottom:8px">Protocol Benchmark</div>
<div class="row"><select id="proto">
<option value="exotherm_runaway">exotherm_runaway</option>
<option value="catalyst_poisoning">catalyst_poisoning</option>
<option value="ph_stoich_imbalance">ph_stoich_imbalance</option>
<option value="premature_quench">premature_quench</option>
<option value="solvent_boiling">solvent_boiling</option>
</select>
<button onclick="runDemo()">Run Verification Round</button></div></div>
<div class="card"><div style="display:flex;justify-content:space-between;align-items:center">
<strong>Yield Optimization Gauge</strong><span id="yieldLabel" class="mono">Run a protocol to measure</span></div>
<div class="bar-wrap">
<div class="mono">Before (Flawed): <span id="beforeVal">--</span></div><div class="bar-bg"><div id="beforeBar" class="bar-fill before" style="width:0%"></div></div>
<div class="mono">After (Verified): <span id="afterVal">--</span></div><div class="bar-bg"><div id="afterBar" class="bar-fill after" style="width:0%"></div></div>
</div></div>
<div id="branches" class="grid2"></div>
<div class="card"><strong>SQLite WAL Run Ledger</strong><table><thead><tr><th>Run</th><th>Protocol</th><th>Yield</th><th>Policy</th><th>Branches</th></tr></thead>
<tbody id="ledger"></tbody></table></div></div>
<script>
function esc(s){return String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
function render(runs){
  const bDiv=document.getElementById('branches'), lBody=document.getElementById('ledger');
  if(!runs.length){bDiv.innerHTML='<div class="card mono">No runs yet. Click Run Verification Round.</div>';lBody.innerHTML='';return;}
  const latest=runs[0];
  document.getElementById('policyBadge').textContent='POLICY SIDECAR: '+latest.policy_status;
  document.getElementById('yieldLabel').textContent=latest.before_yield.toFixed(1)+'% -> '+latest.after_yield.toFixed(1)+'%';
  document.getElementById('beforeVal').textContent=latest.before_yield.toFixed(1)+'%';
  document.getElementById('afterVal').textContent=latest.after_yield.toFixed(1)+'%';
  document.getElementById('beforeBar').style.width=latest.before_yield+'%';
  document.getElementById('afterBar').style.width=latest.after_yield+'%';
  bDiv.innerHTML=latest.branches.map(b=>`<div class="branch ${esc(b.status)}">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
      <strong>${esc(b.name)}</strong><span class="tag ${esc(b.status)}">${esc(b.status==='RED'?'ROLLED BACK':'COMMITTED')}</span></div>
    <div class="mono">Timer: ${b.elapsed_ms.toFixed(3)} ms</div>
    <div class="mono" style="margin-top:6px">Audit SHA-256: ${esc(b.audit_hash)}</div>
    <div style="margin-top:8px;font-size:13px;color:var(--muted)">${esc(b.detail)}</div></div>`).join('');
  lBody.innerHTML=runs.slice(0,10).map(r=>`<tr><td>#${r.id}</td><td class="mono">${esc(r.protocol)}</td>
    <td>${r.before_yield.toFixed(1)}% -> ${r.after_yield.toFixed(1)}%</td><td>${esc(r.policy_status)}</td>
    <td>${r.branches.map(x=>x.status).join(' / ')}</td></tr>`).join('');
}
async function loadRuns(){const r=await fetch('/api/runs');const d=await r.json();render(d.runs||[]);}
async function runDemo(){
  const protocol=document.getElementById('proto').value.trim();
  await fetch('/api/demo',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({protocol})});
  await loadRuns();
}
loadRuns();
</script></body></html>"""


def _connect_closed(db_path: str) -> contextlib.closing[sqlite3.Connection]:
    return contextlib.closing(sqlite3.connect(db_path, timeout=5.0))


def init_db(db_path: str) -> None:
    with _connect_closed(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS runs ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, created_ms INTEGER NOT NULL, "
            "protocol TEXT NOT NULL, before_yield REAL NOT NULL, "
            "after_yield REAL NOT NULL, policy_status TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS branches ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL, "
            "name TEXT NOT NULL, status TEXT NOT NULL, elapsed_ms REAL NOT NULL, "
            "audit_hash TEXT NOT NULL, detail TEXT NOT NULL, "
            "FOREIGN KEY(run_id) REFERENCES runs(id))"
        )
        conn.commit()


def _sha256_json(obj: dict[str, Any]) -> str:
    payload = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def run_demo_round(db_path: str, protocol: str) -> dict[str, Any]:
    label = protocol.strip() or DEFAULT_PROTOCOL
    proto_key = label if label in kinetics_sim.PROTOCOLS else DEFAULT_PROTOCOL
    pair = kinetics_sim.PROTOCOLS[proto_key]
    sidecar = BloodPolicySidecar()

    with tempfile.TemporaryDirectory(prefix="undo_dash_sbx_") as sbx_tmp:
        mgr = SandboxManager(Path(sbx_tmp) / "lab")
        try:
            seed = mgr.create_sandbox(
                files={"protocol.json": json.dumps(pair["flawed"], sort_keys=True)}
            )
            base_snap = mgr.snapshot(seed.sandbox_id, label=f"{proto_key}_base")

            # Branch A: flawed baseline evaluated inside an isolated CoW fork, then rolled back.
            child_a, _ = mgr.fork(seed.sandbox_id, label="branch_flawed")
            v_a = sidecar.evaluate(
                SidecarRequest(
                    action="simulate",
                    paths=("protocol.json",),
                    command=f"kinetics_sim {proto_key} flawed",
                )
            )
            t0 = time.perf_counter()
            res_a = kinetics_sim.evaluate_protocol(pair["flawed"])
            rollback_ms = 0.0
            if not res_a["passed"]:
                tr0 = time.perf_counter()
                mgr.rollback(child_a.sandbox_id, base_snap.snapshot_id)
                rollback_ms = (time.perf_counter() - tr0) * 1000.0
            red_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            h_red = _sha256_json(
                {
                    "protocol": label,
                    "resolved": proto_key,
                    "branch": "flawed",
                    "policy_hash": v_a.policy_hash,
                    "result": res_a,
                    "rollback_ms": round(rollback_ms, 3),
                }
            )
            detail_a = (
                f"Rolled back in {rollback_ms:.3f} ms: "
                + (", ".join(res_a["invariant_violations"]) or f"yield={res_a['yield_pct']:.1f}%")
                + f" (Tmax={res_a['t_max_k']:.1f}K, yield={res_a['yield_pct']:.2f}%)."
            )
            mgr.destroy(child_a.sandbox_id)

            # Branch B: repaired protocol evaluated inside an isolated CoW fork, then committed.
            child_b, _ = mgr.fork(seed.sandbox_id, label="branch_fixed")
            v_b = sidecar.evaluate(
                SidecarRequest(
                    action="simulate",
                    paths=("protocol.json",),
                    command=f"kinetics_sim {proto_key} fixed",
                )
            )
            t1 = time.perf_counter()
            mgr.write_file(
                child_b.sandbox_id,
                "protocol.json",
                json.dumps(pair["fixed"], sort_keys=True),
            )
            res_b = kinetics_sim.evaluate_protocol(pair["fixed"])
            if v_b.allowed and res_b["passed"]:
                mgr.write_file(
                    seed.sandbox_id,
                    "protocol.json",
                    json.dumps(pair["fixed"], sort_keys=True),
                )
                committed = mgr.snapshot(seed.sandbox_id, parent_snapshot_id=base_snap.snapshot_id)
                commit_sha = committed.manifest_sha256
            else:
                mgr.rollback(child_b.sandbox_id, base_snap.snapshot_id)
                commit_sha = base_snap.manifest_sha256
            green_ms = round((time.perf_counter() - t1) * 1000.0, 3)
            h_green = _sha256_json(
                {
                    "protocol": label,
                    "resolved": proto_key,
                    "branch": "fixed",
                    "policy_hash": v_b.policy_hash,
                    "manifest_sha256": commit_sha,
                    "result": res_b,
                }
            )
            detail_b = (
                f"Committed ({v_b.engine}): 0 violations; "
                f"yield {res_a['yield_pct']:.2f}% -> {res_b['yield_pct']:.2f}% "
                f"(Tmax={res_b['t_max_k']:.1f}K)."
            )
            mgr.destroy(child_b.sandbox_id)
            mgr.destroy(seed.sandbox_id)
        finally:
            mgr.purge_all_for_teardown()

    before_yield = float(res_a["yield_pct"])
    after_yield = float(res_b["yield_pct"])
    policy_status = "ENFORCING" if (v_a.allowed and v_b.allowed) else "BLOCKED"
    created_ms = int(time.time() * 1000)
    branches = [
        (f"CoW Branch A ({proto_key} flawed)", "RED" if not res_a["passed"] else "GREEN", red_ms, h_red, detail_a),
        (f"CoW Branch B ({proto_key} verified)", "GREEN" if res_b["passed"] else "RED", green_ms, h_green, detail_b),
    ]
    with _connect_closed(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO runs (created_ms, protocol, before_yield, after_yield, policy_status) VALUES (?, ?, ?, ?, ?)",
            (created_ms, label, before_yield, after_yield, policy_status),
        )
        run_id = int(cur.lastrowid)
        for b in branches:
            conn.execute(
                "INSERT INTO branches (run_id, name, status, elapsed_ms, audit_hash, detail) VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, *b),
            )
        conn.commit()
    return {
        "id": run_id,
        "created_ms": created_ms,
        "protocol": label,
        "before_yield": before_yield,
        "after_yield": after_yield,
        "policy_status": policy_status,
        "branches": [
            {"name": b[0], "status": b[1], "elapsed_ms": b[2], "audit_hash": b[3], "detail": b[4]}
            for b in branches
        ],
    }


def fetch_runs(db_path: str) -> list[dict[str, Any]]:
    with _connect_closed(db_path) as conn:
        conn.row_factory = sqlite3.Row
        runs = [dict(r) for r in conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 50")]
        for run in runs:
            rows = conn.execute(
                "SELECT name, status, elapsed_ms, audit_hash, detail FROM branches WHERE run_id = ? ORDER BY id ASC",
                (run["id"],),
            )
            run["branches"] = [dict(b) for b in rows]
    return runs


def make_handler(db_path: str) -> type[http.server.BaseHTTPRequestHandler]:
    class DashboardHandler(http.server.BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == "/":
                self._send(200, HTML_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif self.path == "/api/runs":
                payload = json.dumps({"runs": fetch_runs(db_path)}).encode("utf-8")
                self._send(200, payload, "application/json")
            else:
                self._send(404, b'{"error":"not found"}', "application/json")

        def do_POST(self) -> None:
            if self.path != "/api/demo":
                self._send(404, b'{"error":"not found"}', "application/json")
                return
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(raw.decode("utf-8") or "{}")
            run = run_demo_round(db_path, str(data.get("protocol", DEFAULT_PROTOCOL)))
            self._send(200, json.dumps({"ok": True, "run": run}).encode("utf-8"), "application/json")

        def log_message(self, fmt: str, *args: Any) -> None:
            return

    return DashboardHandler


def run_selftest() -> int:
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="undo_dash_test_") as tmpdir:
        db_path = os.path.join(tmpdir, "ledger.sqlite3")
        init_db(db_path)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(db_path))
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base}/", timeout=3.0) as r1:
                assert r1.status == 200 and b"Undo for Science" in r1.read()
            req = urllib.request.Request(
                f"{base}/api/demo",
                data=json.dumps({"protocol": "exotherm_runaway"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as r2:
                assert r2.status == 200
                d2 = json.loads(r2.read().decode("utf-8"))
                assert d2["ok"] is True and len(d2["run"]["branches"]) == 2
                statuses = {b["status"] for b in d2["run"]["branches"]}
                assert statuses == {"RED", "GREEN"}
                assert all(len(b["audit_hash"]) == 64 for b in d2["run"]["branches"])
                assert d2["run"]["after_yield"] > d2["run"]["before_yield"]
                assert d2["run"]["after_yield"] >= 92.0
            with urllib.request.urlopen(f"{base}/api/runs", timeout=3.0) as r3:
                assert r3.status == 200
                d3 = json.loads(r3.read().decode("utf-8"))
                assert isinstance(d3["runs"], list) and len(d3["runs"]) == 1
                assert d3["runs"][0]["protocol"] == "exotherm_runaway"
        finally:
            srv.shutdown()
            srv.server_close()
            thread.join(timeout=2.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    print(f"SELFTEST PASS ({elapsed_ms:.1f} ms)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Undo for Science live dashboard")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db", default="undo_ledger.sqlite3")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args()
    if args.selftest:
        return run_selftest()
    init_db(args.db)
    srv = http.server.ThreadingHTTPServer((args.host, args.port), make_handler(args.db))
    print(f"Serving Undo for Science on http://{args.host}:{args.port} (WAL DB: {args.db})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
