"""Verification test suite for Rollback for Disasters (M6 Pareto Champion)."""
from __future__ import annotations

import disaster_dashboard
from disaster_rollback_agent import candidate_mitigation_branches, run_disaster_rollback_session
from disaster_twin import (
    CRITICAL_FACILITIES,
    build_seismic_scenario,
    evaluate_disaster_plan,
    export_topology_for_ui,
)


def test_ieee39_topology_and_critical_pins():
    topo = export_topology_for_ui()
    assert len(topo["nodes"]) == 39
    assert len(topo["edges"]) == 35
    pinned = {n["bus"] for n in topo["nodes"] if n["facility"] is not None}
    assert pinned == {int(v["bus"]) for v in CRITICAL_FACILITIES.values()}


def test_unmitigated_earthquake_triggers_real_blackout_and_water_collapse():
    scen = build_seismic_scenario()
    res = evaluate_disaster_plan(scen, None)
    assert res["passed"] is False
    assert res["verdict"] == "ROLLBACK_REQUIRED"
    assert res["overloaded_lines_count"] >= 4
    assert res["water"]["hospital_pressure_psi"] < 20.0
    assert res["critical_survival_pct"] < 100.0


def test_flawed_branches_caught_and_optimal_plan_passes_all_physics():
    scen = build_seismic_scenario()
    results = {p.plan_id: evaluate_disaster_plan(scen, p) for p in candidate_mitigation_branches()}
    assert results["branch_1_blind_local_shed"]["passed"] is False
    assert results["branch_2_open_overloaded_line"]["passed"] is False
    assert results["branch_3_cut_hazmat_industrial"]["passed"] is False
    assert results["branch_3_cut_hazmat_industrial"]["hazmat"]["safe"] is False
    assert results["branch_4_grid_only_no_water"]["passed"] is False
    assert results["branch_4_grid_only_no_water"]["water"]["meets_nfpa_20psi"] is False

    heavy = results["branch_5_heavy_shed_safe"]
    opt = results["branch_6_optimal_coordinated"]
    assert heavy["passed"] is True
    assert opt["passed"] is True
    assert opt["overloaded_lines_count"] == 0
    assert opt["critical_survival_pct"] == 100.0
    assert opt["water"]["hospital_pressure_psi"] >= 50.0
    assert opt["hazmat"]["safe"] is True
    assert opt["safety_score"] > heavy["safety_score"]
    assert opt["non_critical_shed_mw"] < heavy["non_critical_shed_mw"]


def test_cow_rollback_session_executes_sub_60ms_rollbacks_with_receipts():
    sess = run_disaster_rollback_session(live_usgs=False, live_pubchem=False, live_gemini=False)
    m = sess["metrics"]
    assert sess["winner_plan_id"] == "branch_6_optimal_coordinated"
    assert m["branches_tested"] == 6
    assert m["rolled_back_count"] == 4
    assert m["passing_count"] == 2
    assert m["max_rollback_ms"] < 60.0
    assert m["critical_survival_before_pct"] == 0.0
    assert m["critical_survival_after_pct"] == 100.0
    assert m["overloads_before"] >= 4 and m["overloads_after"] == 0
    assert m["hospital_psi_before"] < 20.0 and m["hospital_psi_after"] >= 50.0
    assert all(len(b["receipt_sha256"]) == 16 for b in sess["branches"])


def test_disaster_dashboard_selftest_end_to_end():
    assert disaster_dashboard.run_selftest() == 0
