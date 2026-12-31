# Undo for Science

Ephemeral copy-on-write scientific verification with deterministic rollback, policy gating, and SHA-256 SQLite WAL audit receipts. Zero Docker daemon, zero GPU VRAM required.

Built for the Cerebral Valley x Google DeepMind Hackathon.

## Architecture

- [`cleanharness.py`](cleanharness.py): Content-addressed `ManifestCAS` (with NTFS hardlink shard ceiling), append-only `ArtifactTape`, `NDJSONSidecar` RPC wrapper, and 3-stage `run_kill_switch_funnel` fast-rejection gate.
- [`composable_sandbox.py`](composable_sandbox.py): `SandboxManager` and `WarmPool` providing hardlink-CoW snapshots, clones, forks, atomic staging-directory rollback, strict path/reparse-point guards, CPU-only secret-scrubbed execution environments, Win32 Job Object limits (`CREATE_SUSPENDED` attachment on Windows; `RLIMIT_AS` on POSIX), and a SQLite WAL lifecycle ledger.
- [`blood_sidecar.py`](blood_sidecar.py) and [`sidecar_checker.blood`](sidecar_checker.blood): Out-of-process JSON stdin/stdout policy gate with deterministic Python fallback when the optional `blood` CLI binary is not installed.
- [`demo_undo_bridge.py`](demo_undo_bridge.py): `HypothesisRunner` linking `BloodPolicySidecar`, `SandboxManager`, `WarmPool`, and isolated verifier execution.
- [`kinetics_sim.py`](kinetics_sim.py): Stiff chemical reaction kinetics simulator (`scipy.integrate.solve_ivp`, Radau) with 5 flawed/fixed protocol benchmarks covering exotherm runaway, catalyst poisoning, pH/stoichiometry imbalance, premature quench, and solvent boiling.
- [`circuit_sim.py`](circuit_sim.py): Modified Nodal Analysis (MNA) analog circuit simulator with 5 flawed/fixed benchmarks covering power dissipation, RC cutoff, RLC resonance, and op-amp rail/gain limits.
- [`gemini_agent.py`](gemini_agent.py): Parallel branch evaluator (`SelfVerifyingScienceAgent`) with policy and invariant rollback plus `WALAuditLedger`. Uses `google-genai` (`gemini-3.5-flash-lite`, configurable via `GEMINI_MODEL`) when `GEMINI_API_KEY` is set, and deterministic offline replay otherwise.
- [`dashboard.py`](dashboard.py): Self-contained HTTP dashboard backed by SQLite WAL, running real CoW forks, policy checks, and `kinetics_sim` evaluations on every verification round.
- [`bench.py`](bench.py): Reproducible live latency benchmark printing hardware specs, p50/p95/p99 latencies (`warm_acquire`, `cold_clone`, `snapshot`, `rollback`), CAS/hardlink verification, and a SHA-256 report digest.
- [`run_demo.py`](run_demo.py): One-command end-to-end showcase exercising every module above and printing measured latencies, yields, pass rates, and audit statuses.
- [`DEMO_SCRIPT_3MIN.md`](DEMO_SCRIPT_3MIN.md): Three-minute no-slides live demo script (Maya kinetics overshoot, 4 parallel branches, NaN/invariant auto-rollback, RLC circuit domain, human-in-the-loop Promote gate).
- [`LICENSE`](LICENSE): MIT License.

## Requirements

- Python 3.11+
- `numpy`, `scipy`, `pytest` (see [`requirements.txt`](requirements.txt))
- Optional: `google-genai` and `GEMINI_API_KEY` for live Gemini proposals in `gemini_agent.py`

```powershell
C:\Python311\python.exe -m pip install -r requirements.txt
```

## Quick Start

Run from the repository root (`undo_for_science/`):

```powershell
# End-to-end verification showcase (offline deterministic replay, --json, or --live-gemini)
C:\Python311\python.exe run_demo.py
C:\Python311\python.exe run_demo.py --json
C:\Python311\python.exe run_demo.py --live-gemini

# Full pytest suite
C:\Python311\python.exe -m pytest -v

# Live latency benchmark (50 iterations by default, 1000 for full audit)
C:\Python311\python.exe bench.py --iterations 50
C:\Python311\python.exe bench.py --iterations 1000 --json

# Individual standalone self-tests
C:\Python311\python.exe kinetics_sim.py
C:\Python311\python.exe circuit_sim.py
C:\Python311\python.exe gemini_agent.py
C:\Python311\python.exe dashboard.py --selftest

# Interactive local dashboard (http://127.0.0.1:8080)
C:\Python311\python.exe dashboard.py --host 127.0.0.1 --port 8080 --db undo_ledger.sqlite3
```

## Safety and Hygiene

- Subprocess sandboxes run with `CUDA_VISIBLE_DEVICES=""`, secret/proxy stripping, and `shell=False`.
- No Docker daemon is required or invoked.
- Policy sidecar blocks path traversal, absolute/drive paths, destructive/container commands, and credential patterns without echoing secret payloads.
- SQLite connections in `dashboard.py` close explicitly via `contextlib.closing` so WAL/SHM handles release cleanly on Windows.
- Hardlink isolation: CAS blobs are sealed read-only (`stat.S_IREAD`). `write_file` detaches hardlinks atomically before mutation, and `exec` detaches all tracked hardlinks into private read-only copies by default (`isolate_hardlinks=True`).
- Atomic rollback: rollback materializes a staging directory and swaps it into place via `os.rename`, followed by a SQLite WAL ledger commit (no per-file directory `fsync` on Windows NTFS).
- Security scope: process-level isolation uses scrubbed CPU-only env vars, `shell=False`, Win32 Job Objects (`CREATE_SUSPENDED`) or POSIX `RLIMIT_AS`, and symlink/reparse guards. Full VM isolation for hostile untrusted binaries is future work.

## Prior Work / Built During Hackathon

- Third-party dependencies: Python 3.11+ standard library, `numpy`, `scipy`, `pytest`, and optional `google-genai` (live Gemini proposals only). No competitor sandbox source code is vendored.
- Reusable local clean-room primitives adapted into this repository: `cleanharness.py` (CAS/tape/RPC/funnel), `composable_sandbox.py` (CoW sandbox manager and warm pool), `blood_sidecar.py` / `sidecar_checker.blood` (JSON policy sidecar with deterministic Python fallback), and `demo_undo_bridge.py`.
- Built and calibrated for this hackathon submission: `kinetics_sim.py` (calibrated dilute exothermic ODE benchmarks), `circuit_sim.py` (MNA circuit benchmarks), `gemini_agent.py` (parallel branch rollback DAG updated for `gemini-3.5-flash-lite` + deterministic offline replay), `dashboard.py` (live CoW + kinetics HTTP dashboard with explicit SQLite WAL closing), `bench.py`, `run_demo.py`, and `DEMO_SCRIPT_3MIN.md`.
- Note on hackathon rules: verify the official event rules page and disclose any pre-existing primitive modules honestly in your submission form.

## Clean-Room Statement

This repository is an independent clean-room implementation licensed under the [MIT License](LICENSE). No proprietary source code, closed-source SDK code, GPL/copyleft source code, credentials, or private datasets are included. All benchmarks and chemical/circuit protocols use synthetic mathematical models and public physical equations only. References to external tools or platforms rely solely on publicly documented interfaces.
