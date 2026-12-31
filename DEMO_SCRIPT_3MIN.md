# Undo for Science: 3-Minute No-Slides Demo Script

Format: single-take live UI + terminal recording, no slides, visible system clock. Quote only the exact numbers printed live on screen during the run.

## 0:00-0:20 | The Person and the Problem
Screen: Live dashboard (`http://127.0.0.1:8080`) and clean terminal side by side.

> "This is Maya, a grad student in chemical kinetics. Her AI assistant just edited her rate-constant model, her reaction simulation overshot its thermal limit, and she lost the morning. AI agents doing science need an undo button. This is Undo for Science."

## 0:20-0:45 | Prove It Is Fast (Live Terminal)
Action: Run `python bench.py --iterations 50` live in the terminal (use `--iterations 1000` for full audit captures).

> "This runs in pure Python with zero Docker and zero GPU VRAM. Every number on screen is measured live on this machine right now: warm acquire, snapshot, and atomic rollback latencies at p50 and p99. Files live in a read-only SHA-256 content-addressed store and are hardlinked across snapshots; any write or subprocess detaches its own copy first so historical snapshots stay sealed, and rollback swaps a staging directory in via rename and commits to SQLite WAL."

## 0:45-1:40 | Four Parallel Kinetics Branches + Auto-Rollback
Action: Run `python run_demo.py` (or `--live-gemini` with `GEMINI_API_KEY` set) and trigger `exotherm_runaway` in the dashboard.

> "I ask the agent why this reaction overshoots. It proposes four candidate protocol changes and evaluates them in parallel branches, each snapshotted from the same root. A deterministic verifier checks physics invariants and ODE yields, not an LLM grading itself. Over-temperature, out-of-bounds pH or NaN, and low-catalyst branches fail policy or invariant checks and automatically roll back to the clean root. The red branches collapse in milliseconds; only the verified optimal branch stays green with a SHA-256 audit receipt."

## 1:40-2:20 | Second Domain: RLC and Analog Circuits
Action: Point to section `[5] Circuit MNA Sim` in `run_demo.py` output (or run `python circuit_sim.py`).

> "Same verification engine, different physics domain: Modified Nodal Analysis analog circuits including voltage-divider power, RC cutoff, RLC band-pass resonance, and op-amp rail limits. Failing edits violate power, rail, or frequency targets and roll back; passing edits hit the spec and drop mean target error from 67.12% to 0.20%, lifting pass rate from 0/5 to 5/5."

## 2:20-2:45 | Human-in-the-Loop Promote Gate
Action: Inspect the RED (rolled back) and GREEN (verified) cards, SHA-256 receipts, and SQLite WAL run ledger in the dashboard UI.

> "Nothing touches Maya's working protocol until she reviews the diff, invariant diagnostics, and SHA-256 audit hash and promotes the winning branch. Every rejected branch can be inspected or replayed from the WAL ledger."

## 2:45-3:00 | Close
Action: Leave the dashboard ledger and `LICENSE` / `README.md` visible.

> "Agents will run millions of experiments, and every single one should be undoable. Undo for Science is MIT-licensed, clean-room, and reproducible with a single command."

## Pre-Recording Checklist
- Verify `python -m pytest -v` and `python dashboard.py --selftest` exit `0`.
- Keep `python run_demo.py` offline replay mode ready as fallback if a live Gemini call is slow or rate-limited, and label cached/replay mode clearly on screen.
- State security scope honestly if asked: simulation runs in a scrubbed CPU-only subprocess with Win32 Job Object / POSIX `RLIMIT_AS` limits and no proxy/secret env vars; full VM isolation for untrusted native binaries is future work.
