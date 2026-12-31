# 3-Minute Live Demo Script (No Slides): Rollback for Disasters

**Format:** Single-take screen recording with live browser UI (`http://127.0.0.1:8765`) + terminal side-by-side. Zero slides, zero speed-ups.

## 0:00 - 0:25 | The Human Stakes & Real Data Input
- **On screen:** Open `disaster_dashboard.py` showing the live **USGS M6.0 Earthquake** banner and the **IEEE 39-Bus power grid** glowing crimson red (`0.0%` critical survival, `4` overloaded transmission lines max `137.8%`, `0.0 psi` hospital water pressure).
- **Voiceover:** "Minutes after a magnitude 6 earthquake hits, regional grid operator Elena has four life-safety assets going dark at once: Mercy Regional Trauma Hospital on Bus 7, the municipal water pump station on Bus 6, 911 Dispatch on Bus 3, and an ammonia cold-storage plant on Bus 11. One bad switching order triggers a cascading blackout or drops hospital fire-flow below 20 psi. AI agents proposing emergency plans need a real physics undo button. This is Rollback for Disasters."

## 0:25 - 1:35 | Live Speculative CoW Rollback Sequence
- **On screen:** Click **Replay Rollback Sequence** on the SVG command center.
- **Voiceover:** "Gemini reads the live USGS earthquake feed, the utility Emergency Operating Procedure, and the live PubChem GHS hazard record for Ammonia CID 222. It branches six competing switching and water-rerouting plans into isolated pure-Python Copy-on-Write sandboxes, verifying every branch with real `pandapower` AC Newton-Raphson power flow and `wntr` EPANET hospital water hydraulics."
- **As branches animate red -> snap back -> green:**
  - "Branch 1 blindly sheds Buses 6 and 7: Mercy Hospital blacks out and water drops to 0 psi. Caught and rolled back in 8.2 milliseconds."
  - "Branch 2 opens overloaded Line 6 directly: triggers a full AC voltage collapse. Rolled back in 8.1 milliseconds."
  - "Branch 3 cuts industrial Bus 11 without checking PubChem CID 222: ammonia refrigeration breach. Rolled back in 8.0 milliseconds."
  - "Branch 4 stabilizes the power grid but forgets the ruptured northern water main: hospital pressure stalls at 0.7 psi. Rolled back in 7.8 milliseconds."
  - "Branch 6 coordinates surgical non-critical shedding, curtails Generators 1, 2, and 3 to unload Lines 16 and 21, energizes substation capacitors, and opens the southern seismic water tie-valve. Critical survival jumps from 0% to 100%, thermal overloads drop from 4 to 0, hospital water jumps from 0 to 71.9 psi, and it saves 649 megawatts over the conservative fallback."

## 1:35 - 2:20 | Human-in-the-Loop Gate & Live Benchmark Proof
- **On screen:** Click **Approve & Promote Winner** -> watch green `PROMOTED BY OPERATOR` banner with 20-char SHA-256 SQLite WAL audit receipt. Switch briefly to terminal and run `python bench.py --iterations 50`.
- **Voiceover:** "Nothing touches production switching gear until Elena clicks Promote, sealing a cryptographic SHA-256 audit receipt. Under the hood, this runs in pure Python with zero Docker and zero GPU VRAM: measured right now at 0.08 millisecond p50 warm acquire, 5.9 millisecond snapshots, and 8 millisecond branch rollbacks, backed by 87 passing automated tests."

## 2:20 - 3:00 | Multi-Domain Generality & Close
- **On screen:** Briefly run `python run_demo.py` (showing the same sandbox engine also verifying chemical kinetics ODEs and analog circuits) and show the public MIT GitHub repo.
- **Voiceover:** "Because the rollback engine is domain-agnostic, the same verified core protects power grids, hospital water loops, chemical reactors, and analog circuits. Rollback for Disasters is open source under the MIT License, built fresh this week with real USGS, IEEE-39, EPANET, and PubChem physics."

## Pre-Recording Verification Checklist
- [ ] Run `.venv\Scripts\python.exe -m pytest -q` -> confirm `87 passed`.
- [ ] Run `.venv\Scripts\python.exe disaster_rollback_agent.py` -> verify live `usgs_live_api` and `pubchem_live_api`.
- [ ] Launch `.venv\Scripts\python.exe disaster_dashboard.py` -> verify `http://127.0.0.1:8765/` loads cleanly in Chrome before recording.
