"""Unit and E2E tests for Multimodal Photo/Voice -> FaultSpec JSON + EOP-SEISMIC-39 intake."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import tempfile
import threading
import urllib.request

import disaster_dashboard
from disaster_rollback_agent import run_disaster_rollback_session
from disaster_twin import build_seismic_scenario
from multimodal_intake import (
    EOP_SECTIONS,
    SAMPLE_INCIDENT_PRESETS,
    analyze_image_features,
    apply_fault_spec_to_scenario,
    decode_base64_payload,
    extract_fault_spec,
    generate_sample_incident_png,
)


def test_sample_incident_pngs_have_distinct_real_pixel_signatures():
    fire = analyze_image_features(generate_sample_incident_png("substation_fire"))
    water = analyze_image_features(generate_sample_incident_png("water_main_rupture"))
    hazmat = analyze_image_features(generate_sample_incident_png("ammonia_hazmat"))

    assert fire["parsed"] is True and fire["format"] == "PNG"
    assert fire["fire_thermal_ratio"] > 0.10
    assert water["parsed"] is True and water["flood_blue_ratio"] > 0.20
    assert hazmat["parsed"] is True and hazmat["hazmat_yellow_ratio"] > 0.10
    assert len({fire["sha256_prefix"], water["sha256_prefix"], hazmat["sha256_prefix"]}) == 3


def test_extract_fault_spec_from_photo_voice_and_data_uri():
    raw_png = generate_sample_incident_png("ammonia_hazmat")
    data_uri = "data:image/png;base64," + base64.b64encode(raw_png).decode("ascii")
    assert decode_base64_payload(data_uri) == raw_png

    spec = extract_fault_spec(
        transcript="Ammonia refrigeration voltage sag on Bus 11 after Line 15 and Gen 4 tripped",
        image_bytes=raw_png,
        filename="bus11_placard.png",
        mime_type="image/png",
        use_live_gemini=False,
    )
    assert spec.source_mode == "deterministic_local_vision"
    assert spec.hazmat_threat_level == "CRITICAL"
    assert 15 in spec.tripped_lines
    assert 4 in spec.tripped_gens
    assert any("EOP-SEISMIC-39 §1.4" in c for c in spec.eop_citations)
    assert spec.vision_telemetry["hazmat_yellow_ratio"] > 0.10


def test_all_presets_run_real_coupled_physics_and_cow_rollbacks():
    base = build_seismic_scenario()
    expected = {
        "substation_fire": ("branch_6_optimal_coordinated", 4),
        "water_main_rupture": ("branch_6_optimal_coordinated", 4),
        # At 1.17x surge, real pandapower AC detects Line thermal overload (106.6%) on surgical branch_6,
        # rolls back 5/6 plans, and automatically promotes conservative branch_5_heavy_shed_safe!
        "ammonia_hazmat": ("branch_5_heavy_shed_safe", 5),
    }
    for preset_key in SAMPLE_INCIDENT_PRESETS:
        spec = extract_fault_spec(preset=preset_key, use_live_gemini=False)
        scen = apply_fault_spec_to_scenario(base, spec)
        assert scen.event_id.endswith(spec.incident_id)
        sess = run_disaster_rollback_session(
            live_usgs=False,
            live_pubchem=False,
            live_gemini=False,
            custom_fault_spec=spec,
        )
        exp_winner, exp_rb = expected[preset_key]
        assert sess["fault_spec"]["incident_id"] == spec.incident_id
        assert sess["winner_plan_id"] == exp_winner
        assert sess["metrics"]["rolled_back_count"] == exp_rb
        assert sess["metrics"]["critical_survival_after_pct"] == 100.0
        assert sess["metrics"]["hospital_psi_after"] >= 50.0


def test_corrupt_image_bytes_fail_gracefully_without_crash():
    feat = analyze_image_features(b"not-a-valid-image-payload")
    assert feat["parsed"] is False
    spec = extract_fault_spec(
        transcript="Water main rupture near hospital",
        image_bytes=b"not-a-valid-image-payload",
        filename="corrupt.png",
        mime_type="image/png",
    )
    assert spec.water_main_ruptured is True
    assert len(spec.eop_citations) >= 4


def test_http_intake_and_eop_endpoints_with_promote_gate():
    with tempfile.TemporaryDirectory(prefix="intake_e2e_") as tmp:
        store = disaster_dashboard.DisasterStateStore(Path(tmp) / "audit.db", offline=True)
        srv = disaster_dashboard.make_server("127.0.0.1", 0, store)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/eop", timeout=5) as r:
                eop = json.loads(r.read())
                assert eop["eop_id"] == "EOP-SEISMIC-39"
                assert set(EOP_SECTIONS.keys()).issubset(set(eop["sections"].keys()))

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/intake",
                data=json.dumps({"preset": "water_main_rupture"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as r:
                res = json.loads(r.read())
                assert res["fault_spec"]["water_main_ruptured"] is True
                assert res["session"]["winner_plan_id"] == "branch_6_optimal_coordinated"

            prom_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/promote",
                data=json.dumps({"plan_id": "branch_6_optimal_coordinated", "operator": "qa_test"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(prom_req, timeout=5) as r:
                prom = json.loads(r.read())
                assert prom["promoted"] is True and len(prom["approval_sha256"]) == 20

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/alert_card?receipt={prom['approval_sha256']}",
                timeout=5,
            ) as r:
                ctype = r.headers.get("Content-Type", "")
                svg = r.read().decode("utf-8")
                assert r.status == 200 and "image/svg+xml" in ctype
                assert "EMERGENCY OPERATIONS VERIFIED BROADCAST CARD" in svg
                assert prom["approval_sha256"] in svg
                assert "100.0%" in svg and "71.92 psi" in svg
                assert "SAFE (BUS 11 ONLINE)" in svg

            # Verify query-string receipt escaping blocks raw SVG/script injection
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/alert_card?receipt=%3Cscript%3Ealert(1)%3C/script%3E",
                timeout=5,
            ) as r:
                svg_esc = r.read().decode("utf-8")
                assert "<script>" not in svg_esc
                assert "&lt;script&gt;" in svg_esc
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3.0)
