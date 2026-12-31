#!/usr/bin/env python3
"""
Clean-room isolated JSON stdin/stdout policy sidecar (pure Python 3.11+ stdlib).

Runs an optional out-of-process anomalyco/blood (MIT, v0.0.28 pre-alpha) worker
when `blood` is installed, with scrubbed CPU-only environment, bounded output,
strict JSON schema validation, and hard timeout. Falls back deterministically
to a built-in Python policy engine (or denies when `fail_closed=True`) when the
Blood binary is unavailable, times out, fails, or emits malformed output.

Zero Docker dependency, zero GPU/AI VRAM usage, zero imports from proprietary
codebases, and zero raw secret echoing in verdicts.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

SCHEMA_VERSION = "1"
POLICY_VERSION = "cleanroom-policy-v1"
IS_WINDOWS = os.name == "nt"
DEFAULT_TIMEOUT_S = 3.0
MAX_TIMEOUT_S = 5.0
DEFAULT_MAX_OUTPUT_BYTES = 262_144
MAX_INPUT_BYTES = 524_288

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if IS_WINDOWS else 0

WIN_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

SAFE_BASE_ENV_KEYS = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "OS",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "PROCESSOR_IDENTIFIER",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
        "PYTHONDONTWRITEBYTECODE",
        "TERM",
    }
)

CPU_ONLY_ENV_OVERRIDES: Dict[str, str] = {
    "CUDA_VISIBLE_DEVICES": "",
    "NVIDIA_VISIBLE_DEVICES": "void",
    "GGML_CUDA_DISABLE": "1",
    "GGML_CUDA_NO_PINNED": "1",
    "HIP_VISIBLE_DEVICES": "",
    "ROCR_VISIBLE_DEVICES": "",
    "JAX_PLATFORMS": "cpu",
    "USE_GPU": "0",
    "NO_COLOR": "1",
}

SECRET_NAME_RE = re.compile(
    r"(?i)(?:^|_)(?:key|apikey|token|secret|password|passwd|pwd|cred|credential|credentials|"
    r"auth|authorization|cookie|cookies|session|bearer|private|cert|pem|dsn|webhook|"
    r"pat|sid|signature|access_key|secret_key|client_secret|connection_string)(?:$|_)"
)

SECRET_PREFIX_RE = re.compile(
    r"(?i)^(?:AWS_|AZURE_|GCP_|GOOGLE_API|GOOGLE_APPLICATION|OPENAI_|ANTHROPIC_|GEMINI_|"
    r"HF_|HUGGINGFACE_|GH_|GITHUB_|GITLAB_|CLOUDFLARE_|CF_|VERCEL_|STRIPE_|TWILIO_|"
    r"SLACK_|DISCORD_|SENDGRID_|OPENROUTER_|PERPLEXITY_|GROK_|XAI_|MISTRAL_|COHERE_|"
    r"FIRECRAWL_|TAVILY_|NOTION_|KAGGLE_|DATABASE_URL|REDIS_URL|MONGO_URL|PGPASSWORD)"
)

PROXY_ENV_RE = re.compile(r"(?i)^(?:https?|all|no|ftp)_proxy$")

SECRET_VALUE_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("sk", re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b")),
    ("ghp", re.compile(r"\bghp_[A-Za-z0-9]{12,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b")),
    ("glpat", re.compile(r"\bglpat-[A-Za-z0-9_\-]{12,}\b")),
    ("aiza", re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b")),
    ("ya29", re.compile(r"\bya29\.[0-9A-Za-z_\-\.]{16,}\b")),
    ("akia", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("kgat", re.compile(r"\bKGAT_[A-Za-z0-9_\-]{12,}\b")),
    ("hf", re.compile(r"\bhf_[A-Za-z0-9]{12,}\b")),
    ("xox", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{12,}\b")),
    ("xai", re.compile(r"\bxai-[A-Za-z0-9\-]{12,}\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
)

FORBIDDEN_CMD_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("forbidden_docker_command", re.compile(r"(?i)(?:^|[\s;&|\"'`(])docker(?:d|\.exe)?(?:\s|$|[\"'`);&|])")),
    ("forbidden_destructive_rm", re.compile(r"(?i)\brm\s+-[a-z]*r[a-z]*f[a-z]*\s+/(?:\s|$|\*)")),
    ("forbidden_disk_wipe", re.compile(r"(?i)\b(?:Format-Volume|Clear-Disk|Remove-Partition|diskpart|mkfs\.\w+)\b")),
    ("forbidden_boot_edit", re.compile(r"(?i)\bbcdedit\b")),
    ("forbidden_host_escape", re.compile(r"(?i)\b(?:nsenter|chroot|sc\s+create|schtasks\s+/create)\b")),
)

HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _file_sha256(path: Path) -> Optional[str]:
    try:
        if not path.is_file():
            return None
        h = hashlib.sha256()
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _is_secret_env_name(name: str) -> bool:
    return bool(SECRET_NAME_RE.search(name) or SECRET_PREFIX_RE.search(name))


def _detect_secret_tags(text: str) -> List[str]:
    if not text:
        return []
    tags: List[str] = []
    for tag, pattern in SECRET_VALUE_PATTERNS:
        if pattern.search(text):
            tags.append(f"secret_pattern:{tag}")
    return tags


def _contains_any_secret(text: str) -> bool:
    if not text:
        return False
    return any(pattern.search(text) for _, pattern in SECRET_VALUE_PATTERNS)


def _scrub_child_env(base_env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    source = os.environ if base_env is None else base_env
    clean: Dict[str, str] = {}
    for key, value in source.items():
        upper = key.upper()
        if PROXY_ENV_RE.match(key):
            continue
        if _is_secret_env_name(key):
            continue
        if upper not in SAFE_BASE_ENV_KEYS:
            continue
        if _contains_any_secret(value):
            continue
        clean[key] = value
    for key, value in CPU_ONLY_ENV_OVERRIDES.items():
        clean[key] = value
    return clean


def _check_path_hygiene(raw_path: str) -> List[str]:
    violations: List[str] = []
    if not isinstance(raw_path, str):
        return ["path_invalid_type"]
    if "\x00" in raw_path:
        return ["path_nul_byte"]
    stripped = raw_path.strip()
    if not stripped:
        return ["path_empty"]
    if stripped.startswith(("/", "\\")):
        violations.append("path_absolute")
    elif WIN_DRIVE_RE.match(stripped):
        violations.append("path_absolute_drive")
    normalized = stripped.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p != ""]
    for part in parts:
        if part == "..":
            violations.append("path_traversal")
            continue
        if part.startswith("\\\\") or ":" in part:
            violations.append("path_alt_stream_or_unc")
        stem = part.split(".", 1)[0].rstrip(" .").upper()
        if stem in WIN_RESERVED_NAMES:
            violations.append("path_reserved_device")
    if _contains_any_secret(raw_path):
        violations.append("path_contains_secret_pattern")
    return violations


def _check_manifest(manifest: Any) -> List[str]:
    if manifest is None:
        return []
    if not isinstance(manifest, dict):
        return ["manifest_invalid_type"]
    violations: List[str] = []
    files_obj = manifest.get("files") if isinstance(manifest.get("files"), dict) else manifest
    if not isinstance(files_obj, dict):
        return ["manifest_invalid_files"]
    for rel_path, entry in files_obj.items():
        violations.extend(_check_path_hygiene(str(rel_path)))
        if isinstance(entry, str):
            digest = entry
        elif isinstance(entry, dict):
            digest = entry.get("sha256")
            if digest is None:
                continue
        else:
            violations.append("manifest_entry_invalid")
            continue
        if not isinstance(digest, str) or not HEX64_RE.match(digest):
            violations.append("manifest_bad_sha256")
    return violations


@dataclasses.dataclass(frozen=True)
class SidecarRequest:
    """Clean-room policy check request passed to the isolated sidecar."""

    action: str = "exec"
    paths: Tuple[str, ...] = ()
    command: str = ""
    env_keys: Tuple[str, ...] = ()
    manifest: Optional[Dict[str, Any]] = None
    payload_preview: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "action": self.action,
            "paths": list(self.paths),
            "command": self.command,
            "env_keys": list(self.env_keys),
            "manifest": self.manifest,
            "payload_preview": self.payload_preview,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SidecarRequest":
        if not isinstance(data, Mapping):
            raise ValueError("request must be a JSON object")
        paths_raw = data.get("paths") or ()
        env_raw = data.get("env_keys") or ()
        if not isinstance(paths_raw, (list, tuple)):
            raise ValueError("paths must be a list of strings")
        if not isinstance(env_raw, (list, tuple)):
            raise ValueError("env_keys must be a list of strings")
        manifest = data.get("manifest")
        if manifest is not None and not isinstance(manifest, dict):
            raise ValueError("manifest must be a JSON object or null")
        return cls(
            action=str(data.get("action", "exec")),
            paths=tuple(str(p) for p in paths_raw),
            command=str(data.get("command", "")),
            env_keys=tuple(str(k) for k in env_raw),
            manifest=manifest,
            payload_preview=str(data.get("payload_preview", "")),
        )


@dataclasses.dataclass(frozen=True)
class SidecarVerdict:
    """Structured policy check verdict returned by Blood CLI or deterministic fallback."""

    allowed: bool
    engine: str
    latency_ms: float
    violations: Tuple[str, ...]
    policy_hash: str
    fallback_reason: Optional[str] = None
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allowed": self.allowed,
            "engine": self.engine,
            "latency_ms": round(self.latency_ms, 3),
            "violations": list(self.violations),
            "policy_hash": self.policy_hash,
            "fallback_reason": self.fallback_reason,
            "schema_version": self.schema_version,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True)


def evaluate_python_fallback(request: SidecarRequest) -> List[str]:
    """Deterministic clean-room policy engine used when Blood CLI is unavailable."""
    violations: List[str] = []
    if not request.action or len(request.action) > 64:
        violations.append("action_invalid")
    for path in request.paths:
        violations.extend(_check_path_hygiene(path))
    if request.command:
        for code, pattern in FORBIDDEN_CMD_PATTERNS:
            if pattern.search(request.command):
                violations.append(code)
        violations.extend(_detect_secret_tags(request.command))
    for key in request.env_keys:
        if _is_secret_env_name(key):
            violations.append(f"secret_env_key_requested")
    if request.payload_preview:
        violations.extend(_detect_secret_tags(request.payload_preview))
    violations.extend(_check_manifest(request.manifest))
    return sorted(set(violations))


def _sanitize_violation_labels(raw_items: Sequence[Any]) -> List[str]:
    cleaned: List[str] = []
    for item in raw_items:
        label = str(item).strip()
        if not label:
            continue
        if _contains_any_secret(label) or len(label) > 96:
            cleaned.append("redacted_violation")
        else:
            cleaned.append(label)
    return sorted(set(cleaned))


def _parse_and_validate_verdict_json(raw_stdout: bytes, max_output_bytes: int) -> Tuple[bool, Tuple[str, ...]]:
    if len(raw_stdout) > max_output_bytes:
        raise ValueError("sidecar_output_exceeded_limit")
    text = raw_stdout.decode("utf-8", errors="strict").strip()
    if not text:
        raise ValueError("sidecar_empty_output")
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ValueError("sidecar_output_not_object")
    if not isinstance(payload.get("allowed"), bool):
        raise ValueError("sidecar_missing_bool_allowed")
    if not isinstance(payload.get("engine"), str) or not payload["engine"].strip():
        raise ValueError("sidecar_missing_engine")
    raw_violations = payload.get("violations")
    if not isinstance(raw_violations, list):
        raise ValueError("sidecar_missing_violations_list")
    if "schema_version" in payload and str(payload["schema_version"]) != SCHEMA_VERSION:
        raise ValueError("sidecar_schema_version_mismatch")
    violations = tuple(_sanitize_violation_labels(raw_violations))
    allowed = payload["allowed"] and len(violations) == 0
    return allowed, violations


class BloodPolicySidecar:
    """Out-of-process JSON stdin/stdout policy checker backed by Blood CLI + Python fallback."""

    def __init__(
        self,
        blood_bin: Optional[str] = None,
        sidecar_script: Optional[Path] = None,
        blood_args: Optional[Sequence[str]] = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        fail_closed: bool = False,
    ) -> None:
        env_bin = os.environ.get("BLOOD_BIN")
        resolved_bin = blood_bin if blood_bin is not None else (env_bin or shutil.which("blood"))
        self.blood_bin: Optional[str] = resolved_bin or None
        self.sidecar_script: Path = (
            Path(sidecar_script)
            if sidecar_script is not None
            else Path(__file__).with_name("sidecar_checker.blood")
        )
        self.blood_args: Optional[Tuple[str, ...]] = tuple(blood_args) if blood_args is not None else None
        self.timeout_s: float = max(0.05, min(float(timeout_s), MAX_TIMEOUT_S))
        self.max_output_bytes: int = max(1024, int(max_output_bytes))
        self.fail_closed: bool = bool(fail_closed)
        self._script_sha256: Optional[str] = _file_sha256(self.sidecar_script)
        self.policy_hash: str = self._compute_policy_hash()

    def _compute_policy_hash(self) -> str:
        spec = {
            "policy_version": POLICY_VERSION,
            "schema_version": SCHEMA_VERSION,
            "secret_tags": [tag for tag, _ in SECRET_VALUE_PATTERNS],
            "forbidden_cmds": [tag for tag, _ in FORBIDDEN_CMD_PATTERNS],
            "sidecar_script_sha256": self._script_sha256 or "missing",
        }
        digest = hashlib.sha256(json.dumps(spec, sort_keys=True).encode("utf-8")).hexdigest()
        return digest

    def _build_command(self) -> List[str]:
        if not self.blood_bin:
            raise FileNotFoundError("blood binary not configured")
        if self.blood_args is not None:
            return [self.blood_bin, *self.blood_args]
        return [self.blood_bin, "run", str(self.sidecar_script)]

    def status(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "schema_version": SCHEMA_VERSION,
            "policy_version": POLICY_VERSION,
            "policy_hash": self.policy_hash,
            "blood_bin_found": bool(self.blood_bin and (Path(self.blood_bin).exists() or shutil.which(self.blood_bin))),
            "blood_bin": self.blood_bin,
            "sidecar_script": str(self.sidecar_script),
            "sidecar_script_exists": self.sidecar_script.is_file(),
            "sidecar_script_sha256": self._script_sha256,
            "fallback_ready": True,
            "fail_closed": self.fail_closed,
            "timeout_s": self.timeout_s,
            "max_output_bytes": self.max_output_bytes,
            "gpu_isolation": {
                "CUDA_VISIBLE_DEVICES": "",
                "GGML_CUDA_DISABLE": "1",
                "USE_GPU": "0",
            },
        }

    def _invoke_blood_cli(self, payload_bytes: bytes) -> Tuple[bool, Tuple[str, ...]]:
        cmd = self._build_command()
        proc = subprocess.run(
            cmd,
            input=payload_bytes,
            capture_output=True,
            timeout=self.timeout_s,
            env=_scrub_child_env(),
            shell=False,
            check=False,
            creationflags=CREATE_NO_WINDOW,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"blood_exit_{proc.returncode}")
        return _parse_and_validate_verdict_json(proc.stdout, self.max_output_bytes)

    def _fallback_or_deny(
        self,
        request: SidecarRequest,
        reason: str,
        start_ns: int,
    ) -> SidecarVerdict:
        elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
        if self.fail_closed:
            return SidecarVerdict(
                allowed=False,
                engine="fail_closed",
                latency_ms=elapsed_ms,
                violations=(f"sidecar_unavailable:{reason}",),
                policy_hash=self.policy_hash,
                fallback_reason=reason,
            )
        violations = tuple(evaluate_python_fallback(request))
        elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
        return SidecarVerdict(
            allowed=len(violations) == 0,
            engine="python_fallback",
            latency_ms=elapsed_ms,
            violations=violations,
            policy_hash=self.policy_hash,
            fallback_reason=reason,
        )

    def evaluate(self, request: SidecarRequest) -> SidecarVerdict:
        start_ns = time.perf_counter_ns()
        payload_bytes = json.dumps(request.to_dict(), sort_keys=True).encode("utf-8")
        if len(payload_bytes) > MAX_INPUT_BYTES:
            elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
            return SidecarVerdict(
                allowed=False,
                engine="python_fallback" if not self.fail_closed else "fail_closed",
                latency_ms=elapsed_ms,
                violations=("request_exceeds_max_bytes",),
                policy_hash=self.policy_hash,
                fallback_reason="input_too_large",
            )
        if not self.blood_bin:
            return self._fallback_or_deny(request, "blood_binary_not_found", start_ns)
        if self.blood_args is None and not self.sidecar_script.is_file():
            return self._fallback_or_deny(request, "blood_script_not_found", start_ns)
        try:
            allowed, violations = self._invoke_blood_cli(payload_bytes)
        except subprocess.TimeoutExpired:
            return self._fallback_or_deny(request, "blood_timeout", start_ns)
        except FileNotFoundError:
            return self._fallback_or_deny(request, "blood_binary_not_found", start_ns)
        except OSError:
            return self._fallback_or_deny(request, "blood_os_error", start_ns)
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            tag = str(exc) if str(exc).startswith("sidecar_") else "invalid_json"
            return self._fallback_or_deny(request, f"blood_{tag}", start_ns)
        except RuntimeError as exc:
            tag = str(exc) if str(exc).startswith("blood_exit_") else "runtime_error"
            return self._fallback_or_deny(request, tag, start_ns)
        elapsed_ms = (time.perf_counter_ns() - start_ns) / 1_000_000.0
        return SidecarVerdict(
            allowed=allowed,
            engine="blood_cli",
            latency_ms=elapsed_ms,
            violations=violations,
            policy_hash=self.policy_hash,
            fallback_reason=None,
        )


def _load_request_arg(raw_arg: str) -> SidecarRequest:
    text = sys.stdin.read() if raw_arg == "-" else raw_arg
    data = json.loads(text)
    return SidecarRequest.from_dict(data)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Clean-room isolated Blood CLI JSON policy sidecar (zero Docker, zero GPU)."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--status", action="store_true", help="Print JSON sidecar health and policy hash")
    mode.add_argument(
        "--check-json",
        metavar="JSON_OR_DASH",
        help="Evaluate a JSON SidecarRequest string or '-' to read from stdin",
    )
    parser.add_argument("--blood-bin", default=None, help="Explicit path to blood executable")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="Subprocess timeout (<=5.0s)")
    parser.add_argument("--fail-closed", action="store_true", help="Deny if Blood CLI is unavailable or fails")
    args = parser.parse_args(argv)

    sidecar = BloodPolicySidecar(
        blood_bin=args.blood_bin,
        timeout_s=args.timeout,
        fail_closed=args.fail_closed,
    )
    if args.status:
        print(json.dumps(sidecar.status(), indent=2, sort_keys=True))
        return 0
    try:
        request = _load_request_arg(args.check_json)
    except (ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": f"invalid_request:{type(exc).__name__}"}))
        return 2
    verdict = sidecar.evaluate(request)
    print(verdict.to_json())
    return 0 if verdict.allowed else 3


if __name__ == "__main__":
    raise SystemExit(main())
