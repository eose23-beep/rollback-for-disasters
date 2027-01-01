# Rollback for Disasters (Built on Undo for Science)

**Sub-10ms Speculative Copy-on-Write Rollback for Earthquake Power-Grid, Hospital Water, and Hazmat Response.**

When a major earthquake strikes, utility operators have minutes to choose switching, load-shedding, and water-rerouting actions before cascading transmission overloads black out trauma hospitals and drop municipal water pressure below fire-flow minimums. Standard AI agents propose plausible plans that can trigger real AC voltage collapse or kill refrigeration at pressurized chemical facilities.

**Rollback for Disasters** pairs **Gemini multimodal field intake** (turning voice reports, damage photos, EOP PDFs, live USGS earthquake telemetry, and PubChem GHS hazmat records into validated `FaultSpec` JSON with `EOP-SEISMIC-39` citations) with a **zero-Docker, pure-Python hardlink Copy-on-Write (CoW) sandbox** (`0.081 ms` p50 warm acquire, `~8.0 ms` branch rollback, `0.0 MB` VRAM). Every candidate mitigation plan runs inside an isolated CoW fork against **three coupled real-physics verifiers** before an operator ever touches a switch:

1. **Multimodal Field Intake (`multimodal_intake.py`):** Accepts voice barge-in transcripts, uploaded damage photos, or EOP PDFs (`POST /api/intake`), extracting strict `FaultSpec` JSON + `EOP-SEISMIC-39` citations via `google-genai` (when `GEMINI_API_KEY` is configured) or deterministic Pillow vision + NLP telemetry offline.
2. **Real Seismic Intake (`USGS Earthquake Hazards GeoJSON API`):** Pulls live M5.5+ events and estimates peak ground acceleration (`pga_g`).
3. **Real AC Power Flow & Thermal Cascade (`pandapower` IEEE 39-Bus New England Grid):** Runs iterative Newton-Raphson AC power flow with thermal relay tripping (`>115%`) across 39 buses and 35 lines, protecting 4 life-safety facilities (Bus 7 Mercy Trauma Hospital, Bus 6 Municipal Water Pump Station, Bus 3 Emergency 911 Dispatch, Bus 11 Apex Ammonia Cold-Storage).
4. **Real Municipal Hospital Water Hydraulics (`wntr` EPANET Pressure-Driven Demand):** Couples Bus 6 power directly to the main booster pump and models a ruptured northern water trunk (`P_MAIN_1`) against NFPA/FEMA `>= 20 psi` hospital fire-flow requirements.
5. **Real Hazmat Safety Guard (`PubChem PUG REST`):** Verifies GHS hazard constraints for Ammonia (`CID 222`, `H3N`) on Bus 11 so no switching branch cuts industrial refrigeration.
6. **Live 6-Fold Bessel-Snell Caustic Stability Core:** Real-time WebGL2 (with safe fresh-canvas Canvas2D fallback) optical stability visualizer that fractures crimson on blackout collapse, pulses amber on thermal/water stress, and snaps cleanly into a 6-fold equilibrium star on verified rollback promotion.

## Measured Live Results (IEEE-39 + EPANET + USGS M6.0 + PubChem CID 222)

| Metric | Before Mitigation (Quake Shock) | After CoW Speculative Rollback (`branch_6_optimal_coordinated`) |
| :--- | :---: | :---: |
| **Critical Facility Survival** | `0.0%` (`0/4`) | **`100.0%` (`4/4`)** |
| **Thermal Line Overloads (`>100%`)** | `4` (`max 137.8%` -> AC blackout collapse) | **`0` (`max 96.7%`)** |
| **Minimum Bus Voltage** | `0.000 pu` (voltage collapse) | **`0.982 pu`** |
| **Hospital Water Pressure (`wntr` PDD)** | `0.0 psi` | **`71.92 psi`** (`>= 20 psi` NFPA floor) |
| **Hazmat Bus 11 (`Ammonia CID 222`)** | `BREACH` | **`SAFE`** |
| **Composite Safety Score** | `0.00` | **`97.35 / 100`** (`649 MW` less commercial shed than heavy fallback) |
| **Catastrophic Branches Rolled Back** | N/A | **`4/6` caught & rolled back (`mean 8.02 ms`, `max 8.22 ms`)** |
| **Adaptive Surge Proof (`1.17x` Ammonia Preset)** | `106.6%` thermal breach on surgical `branch_6` | **`5/6` rolled back -> auto-promotes `branch_5_heavy_shed_safe` (`78.1%` max, `100%` survival)** |

## Quickstart

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt

# 1. Run live USGS + PubChem + IEEE-39 + EPANET CoW rollback agent
.venv/Scripts/python disaster_rollback_agent.py

# 2. Launch interactive command-center dashboard (http://127.0.0.1:8765)
.venv/Scripts/python disaster_dashboard.py

# 3. Verify all 92 automated tests + standalone sandbox benchmarks
.venv/Scripts/python -m pytest -q
.venv/Scripts/python bench.py --iterations 50
.venv/Scripts/python disaster_dashboard.py --selftest
```

## Architecture & Repository Layout

- `multimodal_intake.py`: Voice + damage photo/PDF -> validated `FaultSpec` JSON extractor (`google-genai` multimodal API + deterministic Pillow pixel-feature fallback), `EOP-SEISMIC-39` rule catalog, and 1-click field sample generator.
- `disaster_twin.py`: Live USGS GeoJSON + PubChem PUG REST intake, IEEE 39-bus `pandapower` AC thermal cascade solver, and coupled `wntr` EPANET pressure-driven water simulator.
- `disaster_rollback_agent.py`: Speculative CoW branch runner (`SandboxManager`), dynamic `FaultSpec` scenario injection, Gemini multimodal EOP/PDF/image planner (`--live-gemini`, deterministic verified replay default), SHA-256 branch receipts, and human-in-the-loop Promote contract.
- `disaster_dashboard.py`: Interactive dark-mode HTML5/SVG + WebGL2 6-Fold Caustic Core command center (`GET /`, `/api/topology`, `/api/session`, `/api/eop`, `POST /api/intake`, `POST /api/run`, `POST /api/promote`) with SQLite WAL audit persistence and zero external CDN dependencies.
- `composable_sandbox.py`, `cleanharness.py`, `blood_sidecar.py`, `demo_undo_bridge.py`: Zero-Docker hardlink-CoW sandbox, read-only SHA-256 `ManifestCAS`, `WarmPool`, Win32 Job Object / POSIX process cage, and policy sidecar.
- `kinetics_sim.py`, `circuit_sim.py`, `gemini_agent.py`, `dashboard.py`, `run_demo.py`, `bench.py`: Secondary science benchmarks (chemical kinetics ODEs, MNA analog circuits, and `p50`/`p99` sandbox latency profiler).
- `test_multimodal_intake.py`, `test_disaster_twin.py`, `test_composable_sandbox.py`, `test_cleanharness.py`, `test_blood_sidecar.py`, `test_demo_undo_bridge.py`: `92` end-to-end automated verification tests.
- `DEMO_SCRIPT_3MIN.md`: Exact 3-minute no-slides live video script for judging.

## Prior Work / Built During Hackathon

- Built fresh during the December 31, 2026 - January 10, 2027 Cerebral Valley x Google DeepMind New Year Gemini Hackathon window (`git log` starts Dec 31, 2026).
- Uses only standard open-source scientific Python libraries (`numpy`, `scipy`, `networkx`, `pandapower`, `wntr`, `pypdf`, `pillow`, `google-genai`, `pytest`) and open public government/scientific endpoints (USGS Earthquake Hazards API, PubChem PUG REST, IEEE 39-Bus test system).

## Clean-Room Statement & Security Scope

- 100% original clean-room implementation under the MIT License (`LICENSE`). Zero proprietary or competitor sandbox source code is used or referenced.
- **Honest isolation note:** Rollback uses staging-directory `os.rename` swaps backed by read-only hardlinked `ManifestCAS` blobs and a SQLite WAL ledger (without per-file NTFS directory fsync). Process execution uses Win32 Job Objects / POSIX resource limits with scrubbed CPU-only environments; full hardware-virtualized VM isolation for adversarial untrusted binaries is explicitly out of scope and noted as future work.
