# 3-Minute Live Demo Script (No Slides): Rollback for Disasters

**Format:** Single-take screen recording with live browser UI (`http://127.0.0.1:8765`) + terminal side-by-side. Zero slides, zero speed-ups.

## 0:00 - 0:30 | The Human Stakes, Live USGS Shock & Multimodal Intake
- **On screen:** Open `disaster_dashboard.py` showing the live **USGS M6.0 Earthquake** banner, the **IEEE 39-Bus power grid** glowing crimson (`0.0%` critical survival, `4` overloaded lines max `137.8%`, `0.0 psi` hospital water), and the **6-Fold Bessel-Snell Caustic Stability Core** fracturing red (`A3 CUSP FRACTURE / BLACKOUT`).
- **Voiceover:** "Minutes after a magnitude 6 earthquake hits, regional grid operator Elena has four life-safety assets going dark at once: Mercy Regional Trauma Hospital on Bus 7, the municipal water pump station on Bus 6, 911 Dispatch on Bus 3, and an ammonia cold-storage plant on Bus 11. One bad AI switching order triggers a cascading blackout or drops hospital fire-flow below 20 psi. AI agents proposing emergency plans need a real physics undo button. This is Rollback for Disasters."

## 0:30 - 1:05 | Voice + Damage Photo -> Structured FaultSpec JSON & EOP Citations
- **On screen:** Click **Substation Fire Photo** (or drag-drop a damage photo / click **Mic Voice** barge-in and speak *"Transformer fire Line 15 and ruptured northern water main near Mercy Hospital"*). Show the extracted **FaultSpec JSON** (real pixel thermal telemetry + tripped lines/gens) and cited **EOP-SEISMIC-39** safety rules populating live.
- **Voiceover:** "Elena drops a field substation photo or speaks a radio dispatch. Gemini extracts a strict FaultSpec JSON grounded against Utility EOP-SEISMIC-39 rules and live PubChem Ammonia CID 222 hazmat data, then immediately forks six competing switching plans into isolated pure-Python Copy-on-Write sandboxes."

## 1:05 - 1:55 | Live Speculative CoW Rollback & Caustic Stability Lock
- **On screen:** Click **Replay Rollback Sequence** so the IEEE-39 grid AND the **6-Fold Caustic Stability Core** animate through each branch (red fracture -> amber stress -> emerald 6-fold equilibrium star snap).
- **Voiceover:** "Every branch runs real `pandapower` AC Newton-Raphson power flow and `wntr` EPANET hospital water hydraulics before touching a single breaker. Watch what happens: Branch 1 drops hospital and pump feeders - rolled back in 8 milliseconds. Branch 2 opens overloaded Line 6 and collapses the grid - rolled back in 8 milliseconds. Branch 3 cuts Ammonia Bus 11 - hazmat violation, rolled back. Branch 4 fixes the grid but ignores the broken water main - hospital pressure stalls at 0.7 psi, rolled back. Branch 6 coordinates surgical load shedding, generator redispatch, substation capacitors, and the southern water tie-valve. Critical survival jumps from 0% to 100%, overloads drop from 4 to 0, hospital water rises to 71.9 psi, the caustic core snaps into 6-fold equilibrium, and it saves 649 megawatts over the heavy fallback. The AI was wrong four times. It cost 8 milliseconds instead of a city."
- **Quick adaptive-physics proof (optional 10s click):** Click **Ammonia Bus 11 Placard** (`1.17x` extreme thermal surge): show the real AC solver catch a `106.6%` thermal overload even on surgical Branch 6, rolling back `5/6` plans and automatically promoting conservative Branch 5 (`78.1%` max loading, `100%` survival).

## 1:55 - 2:35 | Human-in-the-Loop Gate & Sub-10ms Benchmark Proof
- **On screen:** Click **Approve & Promote Winner** -> green `PROMOTED BY OPERATOR` banner with 20-char SHA-256 SQLite WAL audit receipt. Switch to terminal and run `python bench.py --iterations 50`.
- **Voiceover:** "Nothing touches production switching gear until Elena clicks Promote, sealing a cryptographic SHA-256 receipt in SQLite WAL. Under the hood, this runs in pure Python with zero Docker and zero GPU VRAM: 0.08 millisecond p50 warm acquire, 5.9 millisecond snapshots, and 8 millisecond rollbacks, backed by 92 passing automated tests."

## 2:35 - 3:00 | Multi-Domain Generality & Close
- **On screen:** Run `python run_demo.py` briefly (showing chemical kinetics ODEs and MNA analog circuits verified by the exact same sandbox engine) and show the MIT repo.
- **Voiceover:** "Because the Copy-on-Write rollback engine is domain-agnostic, one verified core protects power grids, hospital water loops, chemical reactors, and analog circuits. Rollback for Disasters is open source under the MIT License, built fresh this week with real USGS, IEEE-39, EPANET, and PubChem physics."

## Pre-Recording Verification Checklist
- [ ] Run `.venv\Scripts\python.exe -m pytest -q` -> confirm `92 passed`.
- [ ] Run `.venv\Scripts\python.exe disaster_dashboard.py --selftest` -> confirm `DISASTER_DASHBOARD_SELFTEST PASS`.
- [ ] Run `.venv\Scripts\python.exe disaster_rollback_agent.py` -> verify live `usgs_live_api` and `pubchem_live_api`.
- [ ] Launch `.venv\Scripts\python.exe disaster_dashboard.py` -> verify `http://127.0.0.1:8765/` loads cleanly in Chrome with WebGL2 caustic core active before recording.
