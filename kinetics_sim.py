#!/usr/bin/env python3
"""Clean-room chemical reaction kinetics and lab-protocol simulator."""

from __future__ import annotations

import json
import math
import sys
from typing import Any

import numpy as np
from scipy.integrate import solve_ivp

R_GAS = 8.314462618
T_REF = 320.0
K_MAIN_0 = 0.30
EA_MAIN = 40000.0
K_SIDE_0 = 0.0001
EA_SIDE = 110000.0
K_POISON = 0.018
MASS_TOL = 1e-6
CONC_TOL = -1e-9

BASE_PARAMS: dict[str, Any] = {
    "A0": 1.0,
    "B0": 1.25,
    "C0": 0.05,
    "poison_ratio": 0.02,
    "pH": 7.0,
    "T0": 315.0,
    "T_jacket": 315.0,
    "UA_Cp": 0.08,
    "dH_Cp": 90.0,
    "t_quench": 600.0,
    "T_ceiling": 350.0,
    "T_boil": 348.0,
    "max_poison_ratio": 0.20,
    "min_pH": 5.5,
    "max_pH": 8.5,
    "min_quench_time": 120.0,
}


def _make_params(protocol_id: str, **overrides: Any) -> dict[str, Any]:
    cfg = dict(BASE_PARAMS)
    cfg["protocol_id"] = protocol_id
    cfg.update(overrides)
    return cfg


PROTOCOLS: dict[str, dict[str, dict[str, Any]]] = {
    "exotherm_runaway": {
        "flawed": _make_params(
            "exotherm_runaway",
            UA_Cp=0.012,
            T0=332.0,
            T_jacket=332.0,
            T_ceiling=350.0,
            T_boil=355.0,
        ),
        "fixed": _make_params(
            "exotherm_runaway",
            UA_Cp=0.08,
            T0=315.0,
            T_jacket=315.0,
            T_ceiling=350.0,
            T_boil=355.0,
        ),
    },
    "catalyst_poisoning": {
        "flawed": _make_params("catalyst_poisoning", poison_ratio=0.85),
        "fixed": _make_params("catalyst_poisoning", poison_ratio=0.02),
    },
    "ph_stoich_imbalance": {
        "flawed": _make_params("ph_stoich_imbalance", pH=5.2, B0=0.65),
        "fixed": _make_params("ph_stoich_imbalance", pH=7.0, B0=1.25),
    },
    "premature_quench": {
        "flawed": _make_params("premature_quench", t_quench=75.0),
        "fixed": _make_params("premature_quench", t_quench=600.0),
    },
    "solvent_boiling": {
        "flawed": _make_params(
            "solvent_boiling",
            T0=340.0,
            T_jacket=342.0,
            UA_Cp=0.03,
            T_boil=345.0,
            T_ceiling=380.0,
        ),
        "fixed": _make_params(
            "solvent_boiling",
            T0=315.0,
            T_jacket=315.0,
            UA_Cp=0.08,
            T_boil=345.0,
            T_ceiling=380.0,
        ),
    },
}


def _ode_rhs(_t: float, y: np.ndarray, p: dict[str, Any]) -> list[float]:
    a_conc, b_conc, _p_conc, _s_conc, c_act, temp = y
    a_pos = max(float(a_conc), 0.0)
    b_pos = max(float(b_conc), 0.0)
    c_pos = max(float(c_act), 0.0)
    t_safe = max(float(temp), 200.0)

    inv_dt = (1.0 / t_safe) - (1.0 / T_REF)
    ph_factor = math.exp(-(((float(p["pH"]) - 7.0) / 2.0) ** 2))
    k_main = K_MAIN_0 * math.exp(-(EA_MAIN / R_GAS) * inv_dt) * ph_factor
    k_side = K_SIDE_0 * math.exp(-(EA_SIDE / R_GAS) * inv_dt)

    r_main = k_main * c_pos * a_pos * b_pos
    r_side = k_side * a_pos
    r_pois = K_POISON * float(p["poison_ratio"]) * c_pos

    da = -(r_main + r_side)
    db = -r_main
    dp = r_main
    ds = r_side
    dc = -r_pois
    dt = float(p["dH_Cp"]) * (r_main + 1.5 * r_side) - float(p["UA_Cp"]) * (
        t_safe - float(p["T_jacket"])
    )
    return [da, db, dp, ds, dc, dt]


def check_invariants(
    sol_y: np.ndarray, params: dict[str, Any]
) -> tuple[list[str], float, float, float]:
    violations: list[str] = []
    a0 = float(params["A0"])
    mass_sum = sol_y[0] + sol_y[2] + sol_y[3]
    mass_err = float(np.max(np.abs(mass_sum - a0)))
    min_conc = float(np.min(sol_y[:5]))
    t_max = float(np.max(sol_y[5]))

    if mass_err >= MASS_TOL:
        violations.append(f"mass_conservation_error:{mass_err:.2e}>={MASS_TOL:.0e}")
    if min_conc < CONC_TOL:
        violations.append(f"negative_concentration:{min_conc:.2e}")
    if t_max > float(params["T_ceiling"]):
        violations.append(f"thermal_ceiling_exceeded:{t_max:.2f}K>{params['T_ceiling']:.2f}K")
    if t_max > float(params["T_boil"]):
        violations.append(f"solvent_boiling_exceeded:{t_max:.2f}K>{params['T_boil']:.2f}K")
    if float(params["poison_ratio"]) > float(params["max_poison_ratio"]):
        violations.append(
            f"catalyst_poison_ratio_exceeded:{params['poison_ratio']:.2f}>{params['max_poison_ratio']:.2f}"
        )
    if not (float(params["min_pH"]) <= float(params["pH"]) <= float(params["max_pH"])):
        violations.append(
            f"ph_out_of_bounds:{params['pH']:.2f} not in [{params['min_pH']:.1f},{params['max_pH']:.1f}]"
        )
    if float(params["t_quench"]) < float(params["min_quench_time"]):
        violations.append(
            f"premature_quench:{params['t_quench']:.1f}s<{params['min_quench_time']:.1f}s"
        )
    return violations, mass_err, min_conc, t_max


def evaluate_protocol(params: dict[str, Any]) -> dict[str, Any]:
    y0 = [
        float(params["A0"]),
        float(params["B0"]),
        0.0,
        0.0,
        float(params["C0"]),
        float(params["T0"]),
    ]
    t_end = float(params["t_quench"])
    t_eval = np.linspace(0.0, t_end, 200)
    sol = solve_ivp(
        fun=lambda t, y: _ode_rhs(t, y, params),
        t_span=(0.0, t_end),
        y0=y0,
        method="Radau",
        t_eval=t_eval,
        rtol=1e-9,
        atol=1e-11,
    )
    if not sol.success:
        raise RuntimeError(f"ODE integration failed: {sol.message}")

    violations, mass_err, min_conc, t_max = check_invariants(sol.y, params)
    final_y = sol.y[:, -1]
    yield_pct = 100.0 * float(final_y[2]) / float(params["A0"])
    passed = (len(violations) == 0) and (yield_pct >= 92.0)

    return {
        "protocol_id": str(params.get("protocol_id", "custom")),
        "passed": bool(passed),
        "yield_pct": round(yield_pct, 3),
        "t_max_k": round(t_max, 3),
        "mass_balance_err": float(f"{mass_err:.3e}"),
        "min_concentration": float(f"{min_conc:.3e}"),
        "invariant_violations": violations,
        "final_state": {
            "A": round(float(final_y[0]), 6),
            "B": round(float(final_y[1]), 6),
            "P": round(float(final_y[2]), 6),
            "S": round(float(final_y[3]), 6),
            "C_act": round(float(final_y[4]), 6),
            "T": round(float(final_y[5]), 3),
        },
    }


def _run_self_test() -> int:
    summary: dict[str, Any] = {}
    flawed_yields: list[float] = []
    for name, pair in PROTOCOLS.items():
        flawed = evaluate_protocol(pair["flawed"])
        fixed = evaluate_protocol(pair["fixed"])
        flawed_yields.append(flawed["yield_pct"])
        assert not flawed["passed"], f"{name} flawed unexpectedly passed"
        assert len(flawed["invariant_violations"]) >= 1, f"{name} flawed missing violations"
        assert 50.0 <= flawed["yield_pct"] <= 70.0, f"{name} flawed yield out of range: {flawed['yield_pct']}"
        assert fixed["passed"], f"{name} fixed failed: {fixed}"
        assert len(fixed["invariant_violations"]) == 0, f"{name} fixed has violations: {fixed['invariant_violations']}"
        assert fixed["yield_pct"] >= 92.0, f"{name} fixed yield < 92%: {fixed['yield_pct']}"
        summary[name] = {"flawed": flawed, "fixed": fixed}

    mean_flawed = sum(flawed_yields) / len(flawed_yields)
    assert 55.0 <= mean_flawed <= 65.0, f"Mean flawed yield {mean_flawed:.2f}% outside 55-65%"
    print(json.dumps({"mean_flawed_yield_pct": round(mean_flawed, 2), "protocols": summary}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(_run_self_test())
