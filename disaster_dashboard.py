"""Live Interactive Command-Center Dashboard for Rollback for Disasters.

Serves an interactive dark-mode SVG IEEE-39 Power Grid + Hospital Water Network + Rollback DAG UI:
  GET  /              Command-center live HTML5/SVG app
  GET  /api/topology  IEEE-39 node coordinates, edges, and life-safety facility metadata
  GET  /api/session   Latest speculative rollback session (or runs one on demand)
  POST /api/run       Re-run live USGS + IEEE-39 + EPANET + PubChem CoW rollback session
  POST /api/promote   Human-in-the-loop explicit operator approval gate (persisted in SQLite WAL)

Supports `--selftest` (exits 0 in <5s with clean Windows SQLite and HTTP server teardown).
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from typing import Any, Dict, Optional
import urllib.request

from disaster_rollback_agent import run_disaster_rollback_session
from disaster_twin import export_topology_for_ui

INDEX_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Rollback for Disasters | Live Grid &amp; Water Safety Twin</title>
<style>
  :root {
    --bg: #070b12; --card: #0f1623; --border: #1f2b3f; --text: #e6eefb;
    --muted: #8ea0be; --red: #ff3b5c; --amber: #ffb020; --green: #00e599; --cyan: #38bdf8;
  }
  * { box-sizing: border-box; font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif; }
  body { margin: 0; background: var(--bg); color: var(--text); }
  header {
    display: flex; justify-content: space-between; align-items: center; padding: 14px 22px;
    border-bottom: 1px solid var(--border); background: #0a101b;
  }
  .brand { font-size: 18px; font-weight: 800; letter-spacing: 0.4px; }
  .brand span { color: var(--green); }
  .controls { display: flex; gap: 10px; align-items: center; }
  button {
    border: 1px solid var(--border); background: #162235; color: var(--text);
    padding: 9px 14px; border-radius: 8px; cursor: pointer; font-weight: 700; font-size: 13px;
  }
  button.primary { background: linear-gradient(135deg,#0ea5e9,#00e599); color: #041019; border: none; }
  button.promote { background: linear-gradient(135deg,#00e599,#10b981); color: #041019; border: none; }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  .grid { display: grid; grid-template-columns: 1.45fr 1fr; gap: 16px; padding: 16px 22px; }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 14px 16px; }
  .kpis { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; margin-bottom: 14px; }
  .kpi { background: #0b111c; border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; }
  .kpi .lbl { font-size: 11px; text-transform: uppercase; color: var(--muted); }
  .kpi .val { font-size: 20px; font-weight: 800; margin-top: 4px; }
  .ok { color: var(--green); } .bad { color: var(--red); } .warn { color: var(--amber); } .cy { color: var(--cyan); }
  svg { width: 100%; height: 420px; background: #060a10; border-radius: 10px; border: 1px solid var(--border); }
  .branch-list { display: flex; flex-direction: column; gap: 8px; max-height: 440px; overflow-y: auto; }
  .branch {
    border: 1px solid var(--border); border-radius: 10px; padding: 10px 12px; background: #0b111c;
    cursor: pointer; transition: border-color .15s, transform .15s;
  }
  .branch:hover { border-color: var(--cyan); }
  .branch.active { border-color: var(--green); box-shadow: 0 0 0 1px var(--green) inset; }
  .branch.rb { border-left: 4px solid var(--red); }
  .branch.pass { border-left: 4px solid var(--green); }
  .pill { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; }
  .pill.rb { background: rgba(255,59,92,.18); color: var(--red); }
  .pill.pass { background: rgba(0,229,153,.18); color: var(--green); }
  .meta { font-size: 12px; color: var(--muted); margin-top: 4px; }
  .banner { margin-top: 10px; padding: 10px 12px; border-radius: 8px; background: #0b111c; border: 1px solid var(--border); font-size: 13px; }
</style>
</head>
<body>
<header>
  <div class="brand">ROLLBACK FOR <span>DISASTERS</span> <span style="font-weight:400;color:#8ea0be;font-size:13px;">IEEE-39 AC Grid + EPANET Water + USGS Live + PubChem GHS</span></div>
  <div class="controls">
    <button class="primary" id="btnReplay">Replay Rollback Sequence</button>
    <button id="btnRerun">Re-Run Live USGS Sim</button>
    <button class="promote" id="btnPromote" disabled>Approve &amp; Promote Winner</button>
  </div>
</header>
<div class="grid">
  <div class="card">
    <div class="kpis">
      <div class="kpi"><div class="lbl">Critical Survival</div><div class="val" id="kSurv">--</div></div>
      <div class="kpi"><div class="lbl">Thermal Overloads</div><div class="val" id="kOv">--</div></div>
      <div class="kpi"><div class="lbl">Hospital Water</div><div class="val" id="kPsi">--</div></div>
      <div class="kpi"><div class="lbl">CoW Rollback</div><div class="val cy" id="kRb">--</div></div>
    </div>
    <svg id="gridSvg" viewBox="0 0 1000 600"></svg>
    <div class="banner" id="statusBanner">Loading live USGS earthquake &amp; IEEE-39 topology...</div>
  </div>
  <div class="card">
    <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
      <strong>Speculative CoW Rollback DAG</strong>
      <span class="meta" id="dagMeta"></span>
    </div>
    <div class="branch-list" id="branchList"></div>
    <div class="banner" id="promoteBanner">Human-in-the-Loop Gate: Waiting for operator review.</div>
  </div>
</div>
<script>
let TOPO = null, SESS = null, ACTIVE_ID = null;

function renderMap(ev, title, rbMs) {
  if (!TOPO || !ev) return;
  const svg = document.getElementById('gridSvg');
  const pos = {};
  TOPO.nodes.forEach(n => { pos[n.bus] = n; });
  let html = '';
  TOPO.edges.forEach(e => {
    const a = pos[e.from_bus], b = pos[e.to_bus];
    const ld = (ev.line_loadings && ev.line_loadings[String(e.line)]) || 0;
    let col = '#2a3a54', w = 2;
    if (!ev.converged || ld > 100) { col = '#ff3b5c'; w = 4.2; }
    else if (ld > 85) { col = '#ffb020'; w = 3.0; }
    else if (ld > 0) { col = '#00e599'; w = 2.4; }
    html += `<line x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" stroke="${col}" stroke-width="${w}" stroke-opacity="0.85" />`;
  });
  TOPO.nodes.forEach(n => {
    const vm = (ev.bus_voltages && ev.bus_voltages[String(n.bus)]) || 0;
    const isFac = !!n.facility;
    const r = isFac ? 11 : 5.5;
    let fill = '#38bdf8';
    if (!ev.converged || vm < 0.92) fill = '#ff3b5c';
    else if (vm < 0.95) fill = '#ffb020';
    else fill = '#00e599';
    html += `<circle cx="${n.x}" cy="${n.y}" r="${r}" fill="${fill}" stroke="#070b12" stroke-width="2" />`;
    if (isFac) {
      html += `<text x="${n.x + 14}" y="${n.y + 4}" fill="#e6eefb" font-size="11" font-weight="700">Bus ${n.bus}: ${n.facility.key.toUpperCase()}</text>`;
    }
  });
  svg.innerHTML = html;

  const surv = ev.critical_survival_pct;
  document.getElementById('kSurv').innerHTML = `<span class="${surv===100?'ok':'bad'}">${surv}%</span>`;
  document.getElementById('kOv').innerHTML = `<span class="${ev.overloaded_lines_count===0&&ev.converged?'ok':'bad'}">${ev.converged?ev.overloaded_lines_count:'COLLAPSE'}</span>`;
  const psi = ev.water ? ev.water.hospital_pressure_psi : 0;
  document.getElementById('kPsi').innerHTML = `<span class="${psi>=20?'ok':'bad'}">${psi} psi</span>`;
  document.getElementById('kRb').textContent = rbMs != null ? `${rbMs} ms` : (ev.passed ? 'COMMIT READY' : 'BASELINE');
  document.getElementById('statusBanner').innerHTML =
    `<strong>${title}</strong> &bull; Score: <strong>${ev.safety_score}</strong> &bull; Max Line: <strong>${ev.max_line_loading_pct}%</strong> &bull; Min V: <strong>${ev.min_bus_vm_pu} pu</strong> &bull; Hazmat Bus 11: <strong>${ev.hazmat && ev.hazmat.safe ? 'SAFE' : 'BREACH'}</strong>`;
}

function renderBranches() {
  const list = document.getElementById('branchList');
  list.innerHTML = '';
  const baseDiv = document.createElement('div');
  baseDiv.className = 'branch rb' + (ACTIVE_ID === 'baseline' ? ' active' : '');
  baseDiv.innerHTML = `<div><span class="pill rb">EARTHQUAKE SHOCK</span> <strong>Unmitigated Baseline</strong></div>
    <div class="meta">Survival: ${SESS.baseline.critical_survival_pct}% | Overloads: ${SESS.baseline.overloaded_lines_count} | Water: ${SESS.baseline.water.hospital_pressure_psi} psi</div>`;
  baseDiv.onclick = () => { ACTIVE_ID = 'baseline'; renderMap(SESS.baseline, 'Unmitigated Seismic Shock', null); renderBranches(); };
  list.appendChild(baseDiv);

  SESS.branches.forEach(b => {
    const isPass = b.eval.passed;
    const div = document.createElement('div');
    div.className = `branch ${isPass?'pass':'rb'}` + (ACTIVE_ID === b.plan_id ? ' active' : '');
    div.innerHTML = `<div><span class="pill ${isPass?'pass':'rb'}">${b.action}</span> <strong>${b.title}</strong></div>
      <div class="meta">Score ${b.eval.safety_score} | Overloads ${b.eval.overloaded_lines_count} | Water ${b.eval.water.hospital_pressure_psi} psi | ${b.rollback_ms!=null ? 'Rolled back in '+b.rollback_ms+' ms' : 'Safe to promote'} | SHA ${b.receipt_sha256}</div>`;
    div.onclick = () => { ACTIVE_ID = b.plan_id; renderMap(b.eval, b.title, b.rollback_ms); renderBranches(); };
    list.appendChild(div);
  });
  document.getElementById('dagMeta').textContent = `${SESS.scenario.title} | ${SESS.metrics.rolled_back_count}/${SESS.metrics.branches_tested} rolled back`;
  document.getElementById('btnPromote').disabled = !SESS.winner_plan_id;
}

async function replaySequence() {
  if (!SESS) return;
  ACTIVE_ID = 'baseline'; renderMap(SESS.baseline, 'Unmitigated Seismic Shock', null); renderBranches();
  for (const b of SESS.branches) {
    await new Promise(r => setTimeout(r, 950));
    ACTIVE_ID = b.plan_id;
    renderMap(b.eval, b.title, b.rollback_ms);
    renderBranches();
  }
}

async function loadAll(rerun=false) {
  if (!TOPO) TOPO = await (await fetch('/api/topology')).json();
  SESS = await (await fetch(rerun ? '/api/run' : '/api/session', {method: rerun ? 'POST' : 'GET'})).json();
  ACTIVE_ID = SESS.winner_plan_id || 'baseline';
  const win = SESS.winner || {eval: SESS.baseline, title: 'Baseline', rollback_ms: null};
  renderMap(win.eval, win.title, win.rollback_ms);
  renderBranches();
}

document.getElementById('btnReplay').onclick = replaySequence;
document.getElementById('btnRerun').onclick = () => loadAll(true);
document.getElementById('btnPromote').onclick = async () => {
  const resp = await (await fetch('/api/promote', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({plan_id: SESS.winner_plan_id, operator: 'Grid Control Operator'})
  })).json();
  document.getElementById('promoteBanner').innerHTML =
    `<strong class="ok">PROMOTED BY OPERATOR</strong> &bull; Plan: <code>${resp.plan_id}</code> &bull; Audit Receipt: <code>${resp.approval_sha256}</code>`;
};
loadAll(false);
</script>
</body>
</html>
"""


class DisasterStateStore:
    """Thread-safe SQLite WAL audit store with guaranteed connection closure on Windows."""

    def __init__(self, db_path: Path, *, offline: bool = False) -> None:
        self.db_path = Path(db_path)
        self.offline = offline
        self._lock = threading.Lock()
        self._topology = export_topology_for_ui()
        self._latest_session: Optional[Dict[str, Any]] = None
        self._init_db()

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(str(self.db_path), timeout=5.0)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS disaster_promotions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts_utc REAL NOT NULL,
                    event_id TEXT NOT NULL,
                    plan_id TEXT NOT NULL,
                    operator TEXT NOT NULL,
                    safety_score REAL NOT NULL,
                    approval_sha256 TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def get_topology(self) -> Dict[str, Any]:
        return self._topology

    def get_or_run_session(self, *, force_rerun: bool = False) -> Dict[str, Any]:
        with self._lock:
            if self._latest_session is None or force_rerun:
                self._latest_session = run_disaster_rollback_session(
                    live_usgs=not self.offline,
                    live_pubchem=not self.offline,
                    live_gemini=False,
                )
            return self._latest_session

    def promote(self, plan_id: str, operator: str) -> Dict[str, Any]:
        sess = self.get_or_run_session(force_rerun=False)
        branch = next((b for b in sess["branches"] if b["plan_id"] == plan_id and b["eval"]["passed"]), None)
        if branch is None:
            raise ValueError(f"Cannot promote unverified or failing plan: {plan_id}")
        ts = time.time()
        payload = f"{ts:.3f}|{sess['scenario']['event_id']}|{plan_id}|{operator}|{branch['receipt_sha256']}"
        sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]
        with self._lock:
            with closing(sqlite3.connect(str(self.db_path), timeout=5.0)) as conn:
                conn.execute(
                    "INSERT INTO disaster_promotions (ts_utc, event_id, plan_id, operator, safety_score, approval_sha256) VALUES (?, ?, ?, ?, ?, ?)",
                    (ts, sess["scenario"]["event_id"], plan_id, operator, float(branch["eval"]["safety_score"]), sha),
                )
                conn.commit()
        return {
            "promoted": True,
            "plan_id": plan_id,
            "operator": operator,
            "event_id": sess["scenario"]["event_id"],
            "safety_score": branch["eval"]["safety_score"],
            "approval_sha256": sha,
        }


def make_server(host: str, port: int, store: DisasterStateStore) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, obj: Any) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/":
                raw = INDEX_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            elif self.path == "/api/topology":
                self._send_json(HTTPStatus.OK, store.get_topology())
            elif self.path == "/api/session":
                self._send_json(HTTPStatus.OK, store.get_or_run_session(force_rerun=False))
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def do_POST(self) -> None:
            n = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(n) if n > 0 else b"{}"
            if self.path == "/api/run":
                self._send_json(HTTPStatus.OK, store.get_or_run_session(force_rerun=True))
            elif self.path == "/api/promote":
                try:
                    req = json.loads(body.decode("utf-8") or "{}")
                    res = store.promote(str(req.get("plan_id", "")), str(req.get("operator", "operator")))
                    self._send_json(HTTPStatus.OK, res)
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found"})

    return ThreadingHTTPServer((host, port), Handler)


def run_selftest() -> int:
    t0 = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="disaster_dash_") as tmp:
        store = DisasterStateStore(Path(tmp) / "disaster_audit.db", offline=True)
        srv = make_server("127.0.0.1", 0, store)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                assert r.status == 200 and b"ROLLBACK FOR" in r.read()
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/topology", timeout=5) as r:
                topo = json.loads(r.read())
                assert len(topo["nodes"]) == 39 and len(topo["edges"]) == 35
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/session", timeout=20) as r:
                sess = json.loads(r.read())
                assert sess["winner_plan_id"] == "branch_6_optimal_coordinated"
                assert sess["metrics"]["rolled_back_count"] == 4
                assert sess["metrics"]["critical_survival_after_pct"] == 100.0
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/promote",
                data=json.dumps({"plan_id": sess["winner_plan_id"], "operator": "selftest"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as r:
                prom = json.loads(r.read())
                assert prom["promoted"] is True and len(prom["approval_sha256"]) == 20
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3.0)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    print(f"DISASTER_DASHBOARD_SELFTEST PASS ({elapsed_ms} ms)")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Rollback for Disasters live web command center")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return run_selftest()
    store = DisasterStateStore(Path("disaster_audit.db"), offline=args.offline)
    srv = make_server(args.host, args.port, store)
    print(f"Rollback for Disasters UI live at http://{args.host}:{args.port}/")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
