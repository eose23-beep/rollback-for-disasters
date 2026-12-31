"""Unit tests for the clean-room isolated Blood CLI JSON policy sidecar."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

import blood_sidecar
from blood_sidecar import BloodPolicySidecar, SidecarRequest, _scrub_child_env


HERE = Path(__file__).resolve().parent


def _write_shim(tmp_path: Path, body: str, name: str = "shim.py") -> Path:
    shim = tmp_path / name
    shim.write_text(body, encoding="utf-8")
    return shim


def test_status_and_fallback_allow_clean_request() -> None:
    sidecar = BloodPolicySidecar(blood_bin="", fail_closed=False)
    status = sidecar.status()
    assert status["ok"] is True
    assert status["fallback_ready"] is True
    assert status["sidecar_script_exists"] is True
    assert len(status["policy_hash"]) == 64

    req = SidecarRequest(
        action="exec",
        paths=("src/app.py", "tests/test_app.py"),
        command="python src/app.py",
        env_keys=("PYTHONUTF8",),
        manifest={"files": {"src/app.py": {"sha256": "a" * 64}}},
        payload_preview="clean diagnostic payload",
    )
    v1 = sidecar.evaluate(req)
    v2 = sidecar.evaluate(req)
    assert v1.allowed is True
    assert v1.engine == "python_fallback"
    assert v1.violations == ()
    assert v1.fallback_reason == "blood_binary_not_found"
    assert v1.policy_hash == v2.policy_hash
    assert v1.latency_ms >= 0.0


@pytest.mark.parametrize(
    "bad_path,expected_tag",
    [
        ("../secret.txt", "path_traversal"),
        ("subdir\\..\\..\\escape.txt", "path_traversal"),
        ("C:\\Windows\\System32\\cmd.exe", "path_absolute_drive"),
        ("/etc/passwd", "path_absolute"),
        ("CON", "path_reserved_device"),
        ("logs/NUL.txt", "path_reserved_device"),
    ],
)
def test_fallback_denies_path_violations(bad_path: str, expected_tag: str) -> None:
    sidecar = BloodPolicySidecar(blood_bin="")
    verdict = sidecar.evaluate(SidecarRequest(action="write", paths=(bad_path,)))
    assert verdict.allowed is False
    assert verdict.engine == "python_fallback"
    assert expected_tag in verdict.violations


@pytest.mark.parametrize(
    "bad_cmd,expected_tag",
    [
        ("docker run alpine sh", "forbidden_docker_command"),
        ("dockerd --debug", "forbidden_docker_command"),
        ("rm -rf /", "forbidden_destructive_rm"),
        ("Format-Volume -DriveLetter C", "forbidden_disk_wipe"),
    ],
)
def test_fallback_denies_forbidden_commands(bad_cmd: str, expected_tag: str) -> None:
    sidecar = BloodPolicySidecar(blood_bin="")
    verdict = sidecar.evaluate(SidecarRequest(action="exec", command=bad_cmd))
    assert verdict.allowed is False
    assert expected_tag in verdict.violations


def test_fallback_denies_secrets_without_echoing_raw_values() -> None:
    fake_sk = "sk-" + "TestFakeTokenValue987654321"
    fake_kgat = "KGAT_" + "0123456789abcdef01234567"
    fake_hf = "hf_" + "abcdefghijklmnopqrstuvwxyz"
    sidecar = BloodPolicySidecar(blood_bin="")
    verdict = sidecar.evaluate(
        SidecarRequest(
            action="exec",
            command=f"echo {fake_sk}",
            env_keys=("OPENAI_API_KEY",),
            payload_preview=f"{fake_kgat} {fake_hf}",
        )
    )
    assert verdict.allowed is False
    assert "secret_pattern:sk" in verdict.violations
    assert "secret_pattern:kgat" in verdict.violations
    assert "secret_pattern:hf" in verdict.violations
    assert "secret_env_key_requested" in verdict.violations
    rendered = verdict.to_json()
    assert fake_sk not in rendered
    assert fake_kgat not in rendered
    assert fake_hf not in rendered


def test_fallback_validates_manifest_sha256() -> None:
    sidecar = BloodPolicySidecar(blood_bin="")
    verdict = sidecar.evaluate(
        SidecarRequest(
            action="snapshot_verify",
            manifest={"files": {"../bad.txt": {"sha256": "not-a-sha"}}},
        )
    )
    assert verdict.allowed is False
    assert "path_traversal" in verdict.violations
    assert "manifest_bad_sha256" in verdict.violations


def test_out_of_process_blood_cli_roundtrip_and_env_scrubbing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-ShouldNeverLeakIntoChild123456")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")

    shim = _write_shim(
        tmp_path,
        """
import json, os, sys
req = json.loads(sys.stdin.read())
assert os.environ.get("CUDA_VISIBLE_DEVICES") == "", "GPU not masked"
assert os.environ.get("GGML_CUDA_DISABLE") == "1", "GGML CUDA not disabled"
assert "OPENAI_API_KEY" not in os.environ, "secret leaked"
assert "HTTP_PROXY" not in os.environ, "proxy leaked"
bad = any(".." in p for p in req.get("paths", []))
out = {
    "allowed": not bad,
    "engine": "blood_cli",
    "violations": ["path_traversal"] if bad else [],
    "schema_version": "1",
}
sys.stdout.write(json.dumps(out))
""",
    )
    sidecar = BloodPolicySidecar(blood_bin=sys.executable, blood_args=(str(shim),), timeout_s=3.0)
    ok_verdict = sidecar.evaluate(SidecarRequest(action="exec", paths=("src/main.py",)))
    assert ok_verdict.allowed is True
    assert ok_verdict.engine == "blood_cli"
    assert ok_verdict.fallback_reason is None
    assert ok_verdict.violations == ()

    bad_verdict = sidecar.evaluate(SidecarRequest(action="write", paths=("../escape.txt",)))
    assert bad_verdict.allowed is False
    assert bad_verdict.engine == "blood_cli"
    assert bad_verdict.violations == ("path_traversal",)


def test_timeout_nonzero_and_malformed_json_fallback_and_fail_closed(tmp_path: Path) -> None:
    timeout_shim = _write_shim(tmp_path, "import time; time.sleep(2.0)\n", "timeout.py")
    fail_shim = _write_shim(tmp_path, "import sys; sys.exit(7)\n", "fail.py")
    malformed_shim = _write_shim(tmp_path, "print('not-json')\n", "badjson.py")

    for shim, expected_reason in (
        (timeout_shim, "blood_timeout"),
        (fail_shim, "blood_exit_7"),
        (malformed_shim, "blood_invalid_json"),
    ):
        fb = BloodPolicySidecar(blood_bin=sys.executable, blood_args=(str(shim),), timeout_s=0.15, fail_closed=False)
        v_fb = fb.evaluate(SidecarRequest(action="exec", paths=("clean.py",)))
        assert v_fb.allowed is True
        assert v_fb.engine == "python_fallback"
        assert v_fb.fallback_reason == expected_reason

        fc = BloodPolicySidecar(blood_bin=sys.executable, blood_args=(str(shim),), timeout_s=0.15, fail_closed=True)
        v_fc = fc.evaluate(SidecarRequest(action="exec", paths=("clean.py",)))
        assert v_fc.allowed is False
        assert v_fc.engine == "fail_closed"
        assert v_fc.fallback_reason == expected_reason


def test_cli_status_and_check_json() -> None:
    env = _scrub_child_env(os.environ)
    env["BLOOD_BIN"] = ""
    status_proc = subprocess.run(
        [sys.executable, str(HERE / "blood_sidecar.py"), "--status"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert status_proc.returncode == 0
    data = json.loads(status_proc.stdout)
    assert data["ok"] is True
    assert data["fallback_ready"] is True

    deny_proc = subprocess.run(
        [sys.executable, str(HERE / "blood_sidecar.py"), "--check-json", '{"paths":["../x"]}'],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert deny_proc.returncode == 3
    verdict = json.loads(deny_proc.stdout)
    assert verdict["allowed"] is False
    assert "path_traversal" in verdict["violations"]


def test_clean_room_static_hygiene() -> None:
    for fname in ("blood_sidecar.py", "sidecar_checker.blood", "test_blood_sidecar.py"):
        raw = (HERE / fname).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {fname}"
        text = raw.decode("utf-8")
        assert "\u2014" not in text and "\u2013" not in text, f"Dash found in {fname}"
